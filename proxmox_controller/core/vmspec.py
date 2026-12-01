"""What a new VM is made of: the operating-system profiles and the Proxmox API parameters for one that boots an ISO
image. Shared by the New VM window and the connector."""

from __future__ import annotations

import os
import re
from urllib.parse import unquote, urlsplit

VMNAME = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,61}[A-Za-z0-9])?$")

# operating-system profiles: Proxmox's OS type and sensible starting sizes
PROFILES = {
    "linux": {"label": "Linux", "ostype": "l26", "cores": 2, "memory": 2048, "disk": 32},
    "win11": {"label": "Windows 11 / Server 2022 or newer", "ostype": "win11", "cores": 4, "memory": 8192, "disk": 64},
    "other": {"label": "Other", "ostype": "other", "cores": 1, "memory": 1024, "disk": 16},
}
WINDOWS = ("win11",)  # Windows 10 is not offered: Microsoft ended it in October 2025 (the user's decision, 01/12)
# Windows 10 by its name: Win10_22H2_….iso, "Windows 10 Pro", a volume-licence SW_DVD9_Win_Pro_10_22H2….ISO — or
# Microsoft's own build-numbered name of a client ISO, 10240 to 19045 (19045.2006…CLIENTENTERPRISEEVAL….iso; Windows
# 11 starts at 22000, Server 2022 is 20348)
WINDOWS_10 = re.compile(r"(?<![a-z])win(?:dows)?[ _.-]?(?:(?:pro|home|ent|enterprise|edu|education|ltsc|iot)[ _.-]?)*"
                        r"10(?!\d)|^1\d{4}\.\d+\.\d{6}-\d{4}\..*client", re.IGNORECASE)
NO_WINDOWS_10 = ("Windows 10 cannot install itself here: Microsoft ended it in October 2025. Use a Windows 11 ISO (or "
                 "Server 2022 or newer)")  # (each caller adds how to install it by hand instead)
# Without a CPU type the API gives QEMU's oldest, kvm64 (Proxmox's own web UI picks this one instead): no SSE4.2 or AVX,
# which Windows 11 24H2 needs to start at all, and without which video and a desktop drawn without a GPU crawl
# (measured 24/10 on a ready-made Ubuntu Desktop: 100 % CPU, broken sound). "host" passes all of the host's CPU.
DEFAULT_CPU = "x86-64-v2-AES"


def vm_params(*, vmid: int, name: str, profile: str, iso: str, virtio_iso: str, cores: int, host_cpu: bool,
              memory: int, disk_gb: int, storage: str, bridge: str, agent: bool, onboot: bool, start: bool) -> dict:
    """The Proxmox API parameters for a new VM that boots an ISO image.

    Windows only has drivers for the fast VirtIO disk and network on the separate VirtIO disc. Without that disc
    the VM gets a SATA disk and an Intel e1000e card, which Windows knows by itself, so the installer finds both."""
    windows = profile in WINDOWS
    fast = not windows or bool(virtio_iso)
    disk = "scsi0" if fast else "sata0"
    p = {"vmid": vmid, "name": name, "ostype": PROFILES[profile]["ostype"], "cores": cores, "memory": memory,
         "scsihw": "virtio-scsi-single",
         disk: f"{storage}:{disk_gb}," + ("iothread=1,discard=on" if fast else "discard=on"),
         "ide2": f"{iso},media=cdrom",
         "net0": f"{'virtio' if fast else 'e1000e'},bridge={bridge},firewall=1",
         "boot": f"order={disk};ide2;net0", "onboot": onboot, "start": start}
    p["cpu"] = "host" if host_cpu else DEFAULT_CPU
    if agent:
        p["agent"] = "1"
    if profile == "win11":  # Windows 11 insists on UEFI with Secure Boot and a TPM 2.0
        p.update(bios="ovmf", machine="q35", efidisk0=f"{storage}:1,efitype=4m,pre-enrolled-keys=1",
                 tpmstate0=f"{storage}:1,version=v2.0")
    if windows and virtio_iso:
        p["ide0"] = f"{virtio_iso},media=cdrom"
    return p


def is_virtio_disc(volid: str) -> bool:
    """Red Hat's VirtIO drivers disc (virtio-win-0.1.285.iso): drivers for Windows, not a system to install."""
    return "virtio" in volid.rsplit("/", 1)[-1].lower()


MICROSOFT_ISO = re.compile(r"(?:x64|x86|arm64)fre", re.IGNORECASE)  # its own names: …SERVER_EVAL_x64FRE_en-us.iso


def looks_like_windows(volid: str) -> bool:
    """An ISO whose name says Windows (Win11_25H2_English_x64.iso, windows-server-2025.iso…) — or is Microsoft's own
    name of one, with no "win" in it: its build flavour (SERVER_EVAL_x64FRE_en-us.iso, the free Windows Server 2022,
    live test 01/12), or a Windows 10 build number (19045.2006…CLIENTENTERPRISEEVAL….iso: is_windows_10)."""
    name = volid.rsplit("/", 1)[-1].lower()
    return ("win" in name or bool(MICROSOFT_ISO.search(name)) or is_windows_10(volid)) and not is_virtio_disc(volid)


def is_server_iso(volid: str) -> bool:
    """A Windows ISO whose name says Server (SERVER_EVAL_x64FRE_en-us.iso, en-us_windows_server_2022_….iso) — not
    Ubuntu's live-server one."""
    return looks_like_windows(volid) and "server" in volid.rsplit("/", 1)[-1].lower()


def is_windows_10(text: str) -> bool:
    """Whether an ISO's name or an edition says Windows 10 (Win10_22H2_English_x64v1.iso, "Windows 10 Pro")."""
    return bool(WINDOWS_10.search(text.rsplit("/", 1)[-1]))


VIRTIO_AS_SYSTEM = ("That ISO image is the VirtIO drivers disc, which has no Windows on it: choose the Windows ISO "
                    "as the ISO image (the VirtIO disc goes under VirtIO drivers).")


def iso_name_from_url(url: str) -> str:
    name = os.path.basename(unquote(urlsplit(url.strip()).path))
    return re.sub(r"[^A-Za-z0-9._-]", "_", name)

"""The setup disc of a new VM — Windows' answer file (core/winsetup.py) or an Ubuntu desktop's cloud-init
(core/cloudseed.py) — from the moment it is uploaded until it is taken away again.

It holds the user's password (Windows: in its "hidden" form; Ubuntu: as a hash), so it stays on the host only while
the VM needs it: the app remembers it (settings "setup_discs") and, each time it reads the host, takes away the discs
whose VM is set up — its QEMU guest agent answers (both setups install the agent last) — or that waited long enough
(a VM without the agent: it has run READY_UPTIME_S; with it: AGENT_GIVE_UP_S), or whose VM is gone. Taking it away:
the CD drive is emptied and the file deleted, with the user's token (Claude's has no Datastore.Allocate)."""

from __future__ import annotations

import re
import secrets
import time

from . import autoinstall, screen, store
from .isofs import make_iso
from .pve import CertificateMismatch, ConnectionFailed, Pve, PveError

PREFIX = "pvc-setup-"
SLOTS = ("ide3", "ide1", "ide0", "sata5", "sata4", "sata3")  # CD drives a new VM may take: the first one free
READY_UPTIME_S = 30 * 60      # no agent will tell: by then the installer has long read the disc
AGENT_GIVE_UP_S = 3 * 3600    # the agent never answered (its install failed): the disc has done its part anyway
LOG_MAX = 1 << 20  # boot-prompt.log: begun again past 1 MiB
BOOT_PROMPT_WAIT_S = 300  # Windows' "Press any key to boot from CD or DVD…" stays ~5 s: ~55 s after a cold start on
                          # the user's host (24/10), ~10 s after a restart — watched for, not guessed


def disc_name(vmid: int) -> str:
    """A new name each time: Proxmox refuses to replace a file, and an old VM's disc may still be there."""
    return f"{PREFIX}{int(vmid)}-{secrets.token_hex(3)}.iso"


def free_slot(params: dict) -> str:
    for slot in SLOTS:
        if slot not in params:
            return slot
    raise ValueError("no free CD drive for the setup disc")


def storage_of(volid: str) -> str:
    return volid.split(":", 1)[0]


def upload(pve: Pve, node: str, storage: str, vmid: int, files: dict[str, bytes], label: str) -> str:
    """Makes the disc, puts it on `storage` (one that takes ISO images) and returns its volid."""
    name = disc_name(vmid)
    upid = pve.upload_data(node, storage, name, make_iso(files, label))
    if isinstance(upid, str) and upid.startswith("UPID:"):
        pve.wait_task(node, upid, timeout=300, poll=0.5)  # (a small file: done at once)
    return f"{storage}:iso/{name}"


def delete(pve: Pve, node: str, volid: str) -> None:
    """Deletes the disc's file; already gone is as good."""
    try:
        upid = pve.delete_volume(node, storage_of(volid), volid)
    except PveError as e:
        if "does not exist" in str(e) or e.status == 404:
            return
        raise
    if isinstance(upid, str) and upid.startswith("UPID:"):
        pve.wait_task(node, upid, timeout=120)


def entry(host_id: str, node: str, vmid: int, volid: str, drive: str, agent: bool, kind: str = "",
          booted: bool = True) -> dict:
    """What the app remembers of a disc, to take it away later (agent: the setup installs the guest agent). kind: the
    question the setup's installer asks at its first start, which the app answers (FIRST_QUESTIONS; "" none);
    booted: that start has happened, with the app watching for the question."""
    return {"host": host_id, "node": node, "vmid": int(vmid), "volid": volid, "drive": drive, "agent": bool(agent),
            "made": int(time.time()), "kind": kind, "booted": bool(booted)}


# The installers' one question at their first start, answered by the app (the user's exceptions, 24/10 and 25/10:
# no second approval, whatever the Console switch says). A VM made without starting it once had nobody to answer it
# when it was started later: Windows went on to the network boot (01/12, VM 332).
FIRST_QUESTIONS = {"windows": "presses Enter at the installer's 'Press any key to boot from CD or DVD'",
                   "ubuntu": "types yes at the installer's 'Continue with autoinstall? (yes|no)'"}


def awaiting_starts(entries, host_id: str, vmid: int) -> list[dict]:
    """The setup discs of a VM number whose first start has not come: usually one. Two when a VM made without being
    started was deleted and made again with the same number before the tidying took the old disc away — only the
    one the VM holds is its own (held_entry)."""
    return [e for e in entries or []
            if e.get("host") == host_id and int(e.get("vmid", -1)) == int(vmid) and e.get("kind") in FIRST_QUESTIONS
            and not e.get("booted", True)]  # (a disc remembered before 1.3.0 has neither: not watched)


def awaiting_start(entries, host_id: str, vmid: int) -> dict | None:
    found = awaiting_starts(entries, host_id, vmid)
    return found[-1] if found else None


def holds_disc(cfg: dict, e: dict) -> bool:
    """Whether the VM (its config) is the one the disc was made for: it still holds the disc in its drive. Proxmox
    gives a deleted VM's number to the next new one, and a disc's entry stays until the next tidying (second eye,
    01/12: the keys meant for a new Windows VM's installer must never reach another VM's console)."""
    return bool(e.get("volid")) and str(cfg.get(e.get("drive", ""), "")).split(",")[0] == e["volid"]


def held_entry(cfg: dict, entries) -> dict | None:
    """Of a VM number's entries, the one whose disc the VM (cfg) holds — or None: none of them is this VM's."""
    return next((e for e in entries or [] if holds_disc(cfg, e)), None)


def mark_booted(entries, host_id: str, vmid: int, booted: bool = True, volid: str | None = None) -> None:
    """Marks the first start of a VM that installs itself as come (False: taken back, the start failed) — of the one
    disc `volid` when given."""
    for e in entries or []:
        if (e.get("host") == host_id and int(e.get("vmid", -1)) == int(vmid) and e.get("kind") in FIRST_QUESTIONS
                and (volid is None or e.get("volid") == volid)):
            e["booted"] = bool(booted)


def retire_older(entries, new: dict) -> None:
    """A new VM's disc remembered: the entries of the same host and number before it belong to a VM that is gone
    (Proxmox gives a number to one VM at a time), so their first start will never come. They stay, for the tidying
    to delete their discs."""
    for e in entries or []:
        if (e is not new and e.get("host") == new.get("host") and int(e.get("vmid", -1)) == int(new.get("vmid", -2))
                and e.get("volid") != new.get("volid") and e.get("kind") in FIRST_QUESTIONS):
            e["booted"] = True


class NotHeld(PveError):
    """The VM no longer holds the setup disc (or is gone): nothing is sent to it."""


def _gone(e: PveError) -> bool:
    return e.status == 404 or "does not exist" in str(e)


def _transient(e: PveError) -> bool:
    """A host slow or away for a moment (tried again), not a refusal: a token without the right (401/403) or a
    certificate that is not the confirmed one end the watch."""
    if isinstance(e, CertificateMismatch) or e.status in (401, 403) or _gone(e):
        return False
    return isinstance(e, ConnectionFailed) or e.status == 0 or e.status >= 500


class OnlyIfHeld:
    """A client for a watch on a VM that installs itself: its console opens only while the VM still holds the disc —
    a watch lasts minutes, and the number may be given to another VM meanwhile (second eye, 01/12). Not held, or the
    VM gone: NotHeld, which ends the watch. Its config not read this time (the host slow to answer): OSError, which
    screen.answer_prompt takes as a console to open again a second later."""

    def __init__(self, pve, node: str, vmid: int, disc: dict):
        self.pve, self.node, self.vmid, self.disc = pve, node, int(vmid), disc

    def holds(self) -> bool:
        return holds_disc(self.pve.guest_config(self.node, "qemu", self.vmid), self.disc)

    def open_vnc(self, *args, **kwargs):
        try:
            held = self.holds()
        except PveError as e:
            if _gone(e):
                raise NotHeld(f"VM {self.vmid} is gone: nothing more is sent to it.") from e
            if _transient(e):
                raise OSError(f"VM {self.vmid}'s config could not be read ({e})") from e
            raise
        if not held:
            raise NotHeld(f"VM {self.vmid} no longer holds its setup disc: nothing more is sent to it.")
        try:
            return self.pve.open_vnc(*args, **kwargs)
        except PveError as e:  # (the console's own request: the same — a slow host is tried again, the disc first)
            if _transient(e):
                raise OSError(f"VM {self.vmid}'s console could not be opened ({e})") from e
            raise

    def __getattr__(self, name):
        return getattr(self.pve, name)


def first_question_wait(kind: str) -> int:
    """How long after a start the question may still come (and its watch goes on)."""
    return BOOT_PROMPT_WAIT_S if kind == "windows" else autoinstall.QUESTION_WAIT_S


RUNNING_WAIT_S = 600  # Bulk Start starts guests one after the other, with their boot order's delays


def answer_first_question(pve: Pve, node: str, vmid: int, kind: str, poll: float = 2.0,
                          disc: dict | None = None) -> bool | None:
    """Watches a VM that has just started — or is about to, in a Bulk Start — for its installer's question
    (FIRST_QUESTIONS) and answers it: True when answered, False when it did not come (or the VM no longer holds
    `disc`); None when the VM never ran (its start failed in Proxmox — no memory, storage away…): its first start is
    still to come. With `disc`, nothing is sent once the VM no longer holds it (OnlyIfHeld)."""
    if disc is not None:
        pve = OnlyIfHeld(pve, node, vmid, disc)
    end = time.monotonic() + RUNNING_WAIT_S
    while True:  # (its console opens only once it runs)
        try:
            if pve.guest_status(node, "qemu", vmid) == "running":
                break
        except PveError as e:
            if not _transient(e):  # (gone, or refused: nothing to wait for — and no start to take back)
                return False
        if time.monotonic() > end:
            return None
        time.sleep(poll)
    while disc is not None:  # (its config read again while the host does not answer — not given up at once)
        try:
            if not pve.holds():
                return False
            break
        except PveError as e:
            if not _transient(e) or time.monotonic() > end:
                return False
            time.sleep(poll)
    if kind == "windows":
        return bool(answer_boot_prompt(pve, node, vmid))
    return bool(autoinstall.answer_question(pve, node, vmid))


QUESTION_BAND = 0.09   # Windows writes its question in the top 9% of the screen …
BELOW_BAND = 0.16      # … and the firmware its "No bootable option" lines right under it: the part watched
# Windows' question missed: the firmware's Boot Manager, then the DVD — second in its list, as the app's VMs boot their
# disk first (order=scsi0;ide2) — and Enter at once and again for a few seconds, as the user found works (24/10: the
# question comes ~2 s after the DVD is chosen and waits ~5 s)
BOOT_MANAGER_STEPS = (("enter", 0.0), ("down", 2.5), ("enter", 0.8)) + (("enter", 0.5),) * 7
KEY_PAGE_WAIT_S = 480  # Setup's product key page came ~1 min after the boot question was answered (24/10)


def prompt_measure(w: int, h: int, bgra: bytes) -> dict:
    """What the screen's top shows, every 4th pixel each way: white samples in the question's band (words) and how far
    left they start; samples under it that are not black (below), and of those the grey ones and how far left they
    start (the firmware's own messages)."""
    out = {"words": 0, "left": w, "below": 0, "grey": 0, "grey_left": w}
    if not w or not h or len(bgra) < w * h * 4:
        return out
    band, under, step = int(h * QUESTION_BAND), int(h * BELOW_BAND), 4
    for y in range(0, under, step):
        row = y * w * 4
        for x in range(0, w, step):
            i = row + x * 4
            b, g, r = bgra[i], bgra[i + 1], bgra[i + 2]
            hi, lo = max(r, g, b), min(r, g, b)
            if y < band:
                if lo >= 0xC8:
                    out["words"] += 1
                    out["left"] = min(out["left"], x)
            elif hi > 0x30:
                out["below"] += 1
                if 0x60 <= hi < 0xC8 and hi - lo < 0x20:
                    out["grey"] += 1
                    out["grey_left"] = min(out["grey_left"], x)
    return out


def boot_prompt_on(w: int, h: int, bgra: bytes) -> bool:
    """Whether the screen shows Windows' "Press any key to boot from CD or DVD": white words at the top, set in from
    the left edge (Windows indents its question), with nothing under them. Only the top of the screen counts — the
    part asked for often (the rest may be old). The firmware's logo and boot menu leave the top empty; its grey "No
    bootable option…" lines come under the question once it is gone; QEMU's "Guest has not initialized the display
    (yet)." (white, at the top, before the firmware starts — taken for the question in the first live test) begins at
    the edge."""
    m = prompt_measure(w, h, bgra)
    return m["words"] >= 20 and m["below"] <= 3 and m["left"] >= w * 0.06


def boot_prompt_missed(w: int, h: int, bgra: bytes) -> bool:
    """Whether the firmware says the question went unanswered: grey lines from the left edge under the question
    ("BdsDxe: No bootable option or device was found." / "Press any key to enter the Boot Manager Menu.")."""
    m = prompt_measure(w, h, bgra)
    return m["grey"] >= 15 and m["grey_left"] <= w * 0.02


def answer_boot_prompt(pve: Pve, node: str, vmid: int, timeout: float | None = None) -> bool:
    """Presses Enter at Windows' boot question of a VM that has just been started from its installer disc, the
    moment it shows; if it was missed, through the firmware's Boot Manager (screen.answer_prompt). Then answers
    Setup's product key page, which an answer file without a key does not skip. True when the boot question was
    answered, or the key page was (a BIOS VM with an empty disk boots the DVD without the question). What it saw goes to
    boot-prompt.log in the app's data folder, each line with the VM's number: added to (two VMs may be watched at once —
    a Bulk Start), and begun again once it passes LOG_MAX bytes."""
    path = store.data_dir() / "boot-prompt.log"
    measured: list[dict] = [{}]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        big = path.exists() and path.stat().st_size > LOG_MAX
        out = open(path, "w" if big else "a", encoding="utf-8")
    except OSError:
        out = None

    def judge(w: int, h: int, bgra: bytes) -> bool:
        measured[0] = prompt_measure(w, h, bgra)
        return boot_prompt_on(w, h, bgra)

    def log(line: str) -> None:
        if out is not None:
            out.write(f"{time.strftime('%H:%M:%S')} VM {vmid}: {line}"
                      + (f"  {measured[0]}" if line.startswith("update") else "") + "\n")
            out.flush()

    def open_console():
        return pve.open_vnc(node, "qemu", vmid)

    try:
        answered = screen.answer_prompt(open_console, judge, ("enter",),
                                        BOOT_PROMPT_WAIT_S if timeout is None else timeout, top=BELOW_BAND,
                                        missed=boot_prompt_missed, recovery=BOOT_MANAGER_STEPS, log=log)
        # then Setup's product key page, answered as the user would: "I don't have a product key" — also when the
        # question never showed: a BIOS VM (Windows 10) whose disk is empty boots the DVD without asking, and its
        # Setup waited at that page for someone (the live test of 01/12)
        log("watching for Setup's product key page" + ("" if answered else " all the same"))
        keyed = screen.answer_prompt(open_console, product_key_page, product_key_keys,
                                     KEY_PAGE_WAIT_S if timeout is None else timeout, refresh=1.0,
                                     top=KEY_PAGE_ROWS, first_after=1.5, again_after=1.0, settle=8.0, log=log)
        return bool(answered or keyed)
    finally:
        if out is not None:
            out.close()


def ready(e: dict, g: dict | None, agent_answers) -> bool:
    """Whether the disc can go: its VM is gone, or set up (the agent answers), or waited long enough."""
    if g is None:
        return True
    if g.get("status") != "running":
        return False
    uptime = int(g.get("uptime") or 0)
    if not e.get("agent"):
        return uptime >= READY_UPTIME_S
    return uptime >= AGENT_GIVE_UP_S or agent_answers()


def take_away(pve: Pve, e: dict, exists: bool) -> None:
    """Empties the VM's CD drive (if it still holds the disc) and deletes the file. Proxmox puts a drive it is given
    into the boot order (the first live test: order=scsi0;ide2;net0;ide3, waiting for the next start): taken out
    again, as it was."""
    node, vmid, volid, drive = e["node"], int(e["vmid"]), e["volid"], e["drive"]
    if exists:
        cfg = pve.guest_config(node, "qemu", vmid)
        if str(cfg.get(drive, "")).split(",")[0] == volid:
            pve.update_config(node, "qemu", vmid, {drive: "none,media=cdrom"})
            boot = str(pve.guest_config(node, "qemu", vmid).get("boot", ""))
            if boot.startswith("order="):
                order = [d for d in boot[len("order="):].split(";") if d]
                if drive in order:
                    pve.update_config(node, "qemu", vmid,
                                      {"boot": "order=" + ";".join(d for d in order if d != drive)})
    delete(pve, node, volid)


def tidy(pve: Pve, entries: list[dict], guests: list[dict]) -> tuple[set[str], list[str]]:
    """Takes away the discs that may go (see ready). Returns their volids and what was done, in words; a disc that
    could not be taken away now is tried again the next time."""
    by_id = {int(g["vmid"]): g for g in guests if g.get("type") == "qemu"}
    gone, said = set(), []
    for e in entries:
        g = by_id.get(int(e["vmid"]))
        try:
            if not ready(e, g, lambda: pve.agent_ping(e["node"], int(e["vmid"]))):
                continue
            take_away(pve, e, g is not None)
        except PveError:
            continue
        gone.add(e["volid"])
        name = f"VM {e['vmid']}" + (f" ({g.get('name', '')})" if g else "")
        said.append(f"{name}: setup finished — its setup disc was taken away" if g else
                    f"{name} is gone: its setup disc was deleted too")
    return gone, said


def is_setup_disc(volid: str) -> bool:
    return bool(re.search(rf"[:/]{PREFIX}\d+-[0-9a-f]+\.iso$", volid))


KEY_PAGE_ROWS = 0.56  # the part of the screen watched for Setup's product key page (its dialog's top and the field)
# Where the key field is in Setup's white dialog, from its top-left: rows below its top, columns from its left.
KEY_FIELDS = {
    "11": ((140, 185), (42, 392)),  # Windows 11 25H2's Setup, "Product key" (24/10, 1280 × 800)
    # Windows 10 22H2's "Activate Windows" (01/12, 1024 × 768): the field 240–481, its keyboard button after it
    "10": ((225, 270), (50, 280)),
}


def _key_page_layout(w: int, h: int, bgra: bytes) -> str | None:
    """Which of Setup's product key pages the screen shows — "11" or "10" (KEY_FIELDS) — or None.
    Known by their place, not their words (they follow the ISO's language): the white dialog on Setup's purple and, in
    it, the one-line field the key goes in — its top and bottom border, two rows across the field's width about 20
    rows apart; on Windows 10 also the keyboard button's two sides beside it. Only the top KEY_PAGE_ROWS of the screen
    are looked at."""
    if w < 800 or h < 600 or len(bgra) < w * h * 4:
        return None

    def at(x: int, y: int) -> tuple[int, int, int]:
        i = (y * w + x) * 4
        return bgra[i + 2], bgra[i + 1], bgra[i]

    r, g, b = at(8, int(h * 0.3))  # beside the dialog: Setup's purple
    if not (r < 60 and g < 30 and 60 <= b <= 120):
        return None
    limit = int(h * KEY_PAGE_ROWS)
    # the dialog's body: white for rows on end (its frame has a white edge of one row above the title bar)
    top = next((y for y in range(int(h * 0.05), limit) if all(min(at(w // 2, y + k)) >= 0xF0 for k in range(6))),
               None)
    if top is None:
        return None
    left = next((x for x in range(0, w // 2) if min(at(x, top + 60)) >= 0xF0), None)
    if left is None:
        return None
    for layout, ((y0, y1), (dx0, dx1)) in KEY_FIELDS.items():
        x0, x1 = left + dx0, left + dx1
        if x1 + 60 >= w:
            continue
        span = len(range(x0, x1, 2))
        borders = [y for y in range(top + y0, min(top + y1, limit))
                   if sum(1 for x in range(x0, x1, 2) if min(at(x, y)) < 0xF0) >= 0.95 * span]
        if not (len(borders) >= 2 and 15 <= borders[-1] - borders[0] <= 25):
            continue
        if layout == "10":  # the keyboard button: dark at both its sides, half way down the field
            middle = (borders[0] + borders[-1]) // 2
            if not all(min(at(x, middle)) < 0xC0 for x in (left + 289, left + 339)):
                continue
        return layout
    return None


def product_key_page(w: int, h: int, bgra: bytes) -> bool:
    """Whether the screen shows Windows Setup's product key page, which Setup shows even with an answer file when it
    names no key (Windows 11 25H2, 24/10; Windows 10 22H2, 01/12 — the user wants no key in it, not even Microsoft's
    generic one)."""
    return _key_page_layout(w, h, bgra) is not None


def product_key_keys(w: int, h: int, bgra: bytes) -> tuple:
    """On the product key page, "I don't have a product key". Windows 11: Tab while the key field has the focus (its
    bottom border blue), then Enter on what has it next (the border grey) — looking first, each time: a Tab pressed
    again blind would move on to "Privacy statement". Windows 10: Alt+I, the link's own letter — a Tab there goes to
    the on-screen keyboard's button, and Enter opened the keyboard (the live test of 01/12)."""
    if _key_page_layout(w, h, bgra) == "10":
        return ("alt+i",)
    limit = int(h * KEY_PAGE_ROWS)

    def at(x: int, y: int) -> tuple[int, int, int]:
        i = (y * w + x) * 4
        return bgra[i + 2], bgra[i + 1], bgra[i]

    top = next((y for y in range(int(h * 0.05), limit) if all(min(at(w // 2, y + k)) >= 0xF0 for k in range(6))), 0)
    left = next((x for x in range(0, w // 2) if min(at(x, top + 60)) >= 0xF0), 0)
    x = left + 210
    bottom = [at(x, y) for y in range(top + 160, min(top + 185, limit)) if min(at(x, y)) < 0xF0]
    focused = any(b > 150 and r < 60 for r, g, b in bottom)
    return ("tab",) if focused else ("enter",)

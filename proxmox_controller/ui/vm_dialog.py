"""The new-VM form — install from an ISO image (Windows 11's UEFI and TPM included; Windows can install itself), make
a ready Ubuntu from its cloud image, or copy a template — and getting ISO images onto the host: downloaded by the host
itself from a web address, or uploaded from this computer."""

from __future__ import annotations

import os
import re
import threading
from typing import Callable

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (QButtonGroup, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
                               QHBoxLayout, QLineEdit, QProgressDialog, QRadioButton, QSpinBox, QVBoxLayout, QWidget)

from ..core import autoinstall, cloudseed, cloudvm, setupdisc, staticnet, timezones, ubuntu_releases, winsetup
from ..core.pve import Pve, PveError, q, upload_name
from ..core.vmspec import (NO_WINDOWS_10, PROFILES, VIRTIO_AS_SYSTEM, VMNAME, WINDOWS,  # noqa: F401 (tests too)
                           is_server_iso, is_virtio_disc, is_windows_10, iso_name_from_url, looks_like_windows,
                           vm_params)
from .startup_fields import StartupFields
from .vm_hardware import HardwareFields
from .widgets import FlowLayout, ScrollBody, button, confirm, error, fit_to_width, gib, label
from .worker import Runner

ISO_NAME = re.compile(r"^[A-Za-z0-9._-]+\.iso$", re.IGNORECASE)
URL = re.compile(r"^https?://\S+$")
SHA256 = re.compile(r"^[0-9a-fA-F]{64}$")
VIRTIO_URL = "https://fedorapeople.org/groups/virt/virtio-win/direct-downloads/stable-virtio/virtio-win.iso"
DOWNLOAD_TIMEOUT_S = 4 * 3600
WINDOWS_10_BY_HAND = NO_WINDOWS_10 + " — or untick Installs itself and install it by hand."

class _Relay(QObject):
    """Carries upload progress from the worker thread to the window (object: sizes pass 2 GB)."""
    progressed = Signal(object, object)


class _Steps(QObject):
    """What a creating job is doing, said from its thread and shown on the window's status line (the user, 26/10:
    the window sat ~15 s after Create without a word — mostly the host copying Ubuntu's image)."""
    said = Signal(str)


POLL_S = 0.5  # how often a creating job asks whether its Proxmox task is done (a second at most was lost each time)


class _Busy:
    def busy(self, text: str) -> None:
        self.status.setText(text)
        self.setEnabled(False)

    def idle(self, text: str = "") -> None:
        self.status.setText(text)
        self.setEnabled(True)


# -- downloading an ISO onto the host --------------------------------------------------------------

class DownloadIsoDialog(_Busy, QDialog):
    """The host downloads an ISO image from a web address straight into one of its storages."""

    def __init__(self, parent: QWidget, client: Callable[[], Pve], runner: Runner, node: str, storages: list[str],
                 url: str = "", filename: str = ""):
        super().__init__(parent)
        self.client, self.runner, self.node = client, runner, node
        self.volid = ""
        self.setWindowTitle("Download an ISO Image")
        self.setModal(True)
        lay = QVBoxLayout(self)
        lay.setSpacing(12)
        lay.addWidget(label("The Proxmox host downloads the image itself, straight into its storage — nothing passes "
                            "through this computer. Paste the image's direct download address.", "dim", wrap=True))
        form = QFormLayout()
        form.setVerticalSpacing(8)
        self.url = QLineEdit(url)
        self.url.setPlaceholderText("https://releases.ubuntu.com/24.04/ubuntu-24.04.1-live-server-amd64.iso")
        self.filename = QLineEdit(filename or iso_name_from_url(url))
        self.filename.setPlaceholderText("name.iso")
        self._auto_name = not filename
        self.url.textChanged.connect(self._url_changed)
        self.filename.textEdited.connect(lambda *_: setattr(self, "_auto_name", False))
        self.storage = QComboBox()
        self.storage.addItems(storages)
        self.checksum = QLineEdit()
        self.checksum.setPlaceholderText("SHA-256 (optional) — the host checks the file against it")
        form.addRow("Address", self.url)
        form.addRow("File name", self.filename)
        form.addRow("Save to storage", self.storage)
        form.addRow("Checksum", self.checksum)
        lay.addLayout(form)
        self.status = label("", "dim", wrap=True)
        lay.addWidget(self.status)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.go = buttons.addButton("Download", QDialogButtonBox.ButtonRole.AcceptRole)
        self.go.setProperty("kind", "suggested")
        buttons.accepted.connect(self.download)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)
        fit_to_width(self, 560)

    def _url_changed(self, text: str) -> None:
        if self._auto_name:
            self.filename.setText(iso_name_from_url(text))

    def check(self) -> str:
        if not URL.match(self.url.text().strip()):
            return "Paste a web address that starts with https:// (or http://)."
        if not ISO_NAME.match(self.filename.text().strip()):
            return "The file name must end in .iso and use letters, digits, '.', '-' and '_' only."
        if not self.storage.currentText():
            return "No storage on this host accepts ISO images."
        if self.checksum.text().strip() and not SHA256.match(self.checksum.text().strip()):
            return "A SHA-256 checksum is 64 hexadecimal characters (or leave it empty)."
        return ""

    def download(self) -> None:
        problem = self.check()
        if problem:
            error(self, "Download", problem)
            return
        pve, node = self.client(), self.node
        url, name, storage = self.url.text().strip(), self.filename.text().strip(), self.storage.currentText()
        checksum = self.checksum.text().strip().lower()

        def job():
            upid = pve.download_url(node, storage, url, name, checksum=checksum)
            pve.wait_task(node, upid, timeout=DOWNLOAD_TIMEOUT_S, poll=2.0)
            return f"{storage}:iso/{name}"

        def finished(volid, err):
            if err is not None:
                self.idle()
                error(self, "Download", str(err))
                return
            self.volid = volid
            self.accept()

        self.busy(f"The host is downloading {name}. Large images take a while.")
        self.runner.run(job, finished)


def size_words(release: str) -> str:
    """" (about 626 MB)", or "" where the size is not known."""
    mb = ubuntu_releases.size_mb(release)
    return f" (about {mb} MB)" if mb else ""


# -- the new VM ------------------------------------------------------------------------------------

class CreateVmDialog(_Busy, QDialog):
    def __init__(self, parent: QWidget, client: Callable[[], Pve], runner: Runner, nodes: list[str],
                 remember: Callable[[dict], None] | None = None, known_ips: set[str] | frozenset = frozenset()):
        super().__init__(parent)
        self.client, self.runner, self.nodes = client, runner, nodes
        self.remember = remember or (lambda disc: None)  # keeps a setup disc, for the app to take away later
        self.known_ips = known_ips  # the guests' addresses the app knows: not offered as a static IP
        self.created: tuple[int, str] | None = None
        self.done_text = ""  # what the main window says once it is made
        # (node, vmid): an installer was started that waits for keys — Windows' boot question or Ubuntu's
        # "Continue with autoinstall?" (boot_kind "windows" | "ubuntu")
        self.boot_keys: tuple[str, int] | None = None
        self.boot_kind = ""
        self.made_disc: dict | None = None  # the setup disc of a VM made — kept even when its start then failed
        self.host_net: dict = {}  # the host's own network (core/staticnet.host_network)
        self.iso_storages: list[str] = []
        self.import_storages: list[str] = []
        self.cloud_images: list[dict] = []
        self.template_cfg: dict = {}
        self.setWindowTitle("New VM")
        self.setModal(True)
        lay = QVBoxLayout(self)
        lay.setSpacing(12)

        source = QHBoxLayout()
        source.setSpacing(16)
        self.from_iso = QRadioButton("Install from an ISO image")
        self.from_cloud = QRadioButton("Ready-made Ubuntu")
        self.from_cloud.setToolTip("From Ubuntu's official cloud image: no installer, ready in about a minute (the "
                                   "desktop installs itself on the first start)")
        self.from_template = QRadioButton("Copy a template")
        self.from_iso.setChecked(True)
        group = QButtonGroup(self)
        for radio in (self.from_iso, self.from_cloud, self.from_template):
            group.addButton(radio)
            source.addWidget(radio)
        source.addStretch(1)
        lay.addLayout(source)

        self.form = form = QFormLayout()
        form.setVerticalSpacing(8)
        self.node = QComboBox()
        self.node.addItems(nodes)
        self.vmid = QSpinBox()
        self.vmid.setRange(100, 999999999)
        self.name = QLineEdit()
        self.name.setPlaceholderText("my-vm")
        self.profile = QComboBox()
        for key, prof in PROFILES.items():
            self.profile.addItem(prof["label"], key)
        self.iso = QComboBox()
        self.iso.currentIndexChanged.connect(lambda *_: self.iso.setToolTip(self.iso.currentText()))
        self.iso_chosen = ""  # the ISO the user picked, uploaded or downloaded: a Windows one stays (_pick_windows_iso)
        self.iso.activated.connect(lambda *_: setattr(self, "iso_chosen", self.iso.currentData() or ""))
        self.download_btn = button("Download…", tooltip="The host downloads an ISO image from a web address")
        self.download_btn.clicked.connect(self.download_iso)
        self.upload_btn = button("Upload…", tooltip="Send an ISO image from this computer to the host")
        self.upload_btn.clicked.connect(self.upload_iso)
        iso_row = QHBoxLayout()
        iso_row.setSpacing(8)
        iso_row.addWidget(self.iso, 1)
        iso_row.addWidget(self.download_btn)
        iso_row.addWidget(self.upload_btn)
        self.virtio = QComboBox()
        self.virtio.currentIndexChanged.connect(lambda *_: self.virtio.setToolTip(self.virtio.currentText()))
        self.virtio_btn = button("Get VirtIO ISO", tooltip="The host downloads Red Hat's VirtIO drivers disc "
                                                           "(virtio-win.iso, about 700 MB) from fedorapeople.org")
        self.virtio_btn.clicked.connect(self.get_virtio)
        virtio_row = QHBoxLayout()
        virtio_row.setSpacing(8)
        virtio_row.addWidget(self.virtio, 1)
        virtio_row.addWidget(self.virtio_btn)
        # Windows, or an Ubuntu Server ISO, that installs itself (answers on a disc of its own)
        self.unattended = QCheckBox("Installs itself")
        self.unattended.setToolTip("Answers on a small disc of its own: no setup questions — the app presses the one "
                                   "key the installer still asks for. The app deletes that disc (it holds the "
                                   "password) once the system is ready.")
        self.unattended.setChecked(True)
        self.edition = QComboBox()
        self.edition.setEditable(True)
        self.edition.addItems(winsetup.EDITIONS)
        self.edition.setToolTip("The edition as the installer lists it (Remote Desktop needs Pro, Education, "
                                "Enterprise or Server)")
        self.language = QComboBox()
        self.language.setEditable(True)
        self.language.addItems(winsetup.LANGUAGES)
        self.language.setToolTip("Windows' language — the ISO's own (read from its name); the keyboard is English (US)")
        win_row = QHBoxLayout()
        win_row.setSpacing(8)
        win_row.addWidget(self.unattended)
        win_row.addWidget(self.edition, 1)
        win_row.addWidget(self.language)
        # a ready-made Ubuntu
        self.release = QComboBox()  # the LTS releases offered now (core/ubuntu_releases), read again below
        for v in ubuntu_releases.releases():
            self.release.addItem(f"{v} LTS", v)
        self.runner.run(ubuntu_releases.refresh, self._releases_read)
        self.cloud_edition = QComboBox()
        self.cloud_edition.addItem("Server", "server")
        self.cloud_edition.addItem("Desktop", "desktop")
        self.image_btn = button("Get Image", tooltip="The host downloads Ubuntu's official cloud image, once")
        self.image_btn.clicked.connect(self.get_image)
        self.image_state = label("", "dim")
        cloud_row = QHBoxLayout()
        cloud_row.setSpacing(8)
        cloud_row.addWidget(self.release)
        cloud_row.addWidget(self.cloud_edition)
        cloud_row.addWidget(self.image_btn)
        cloud_row.addWidget(self.image_state)
        cloud_row.addStretch(1)
        # the user of either
        self.user = QLineEdit("user")
        self.user.setPlaceholderText("User name")
        self.user.setMaximumWidth(150)
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.password.setPlaceholderText("Password")
        self.password2 = QLineEdit()
        self.password2.setEchoMode(QLineEdit.EchoMode.Password)
        self.password2.setPlaceholderText("Again")
        user_row = QHBoxLayout()  # one row: the window is tall enough already
        user_row.setSpacing(8)
        user_row.addWidget(self.user, 1)
        user_row.addWidget(self.password, 1)
        user_row.addWidget(self.password2, 1)
        self.ssh_key = QLineEdit()
        self.ssh_key.setPlaceholderText("ssh-ed25519 AAAA… (optional)")
        self.rdp = QCheckBox("Remote Desktop")
        self.rdp.setToolTip("Sign in from another computer with a Remote Desktop app (RDP, port 3389) — with this user "
                            "and password")
        self.dark = QCheckBox("Dark theme")
        self.sudo_password = QCheckBox("sudo asks for the password")  # (a ready-made Ubuntu's own sudo asks for none)
        self.sudo_password.setToolTip("As a normal Ubuntu: sudo asks for this user's password. Unticked: sudo without "
                                      "a password, as Ubuntu's cloud image sets it up.")
        self.sudo_password.setChecked(True)
        options_row = QHBoxLayout()
        options_row.setSpacing(16)
        options_row.addWidget(self.rdp)
        options_row.addWidget(self.dark)
        options_row.addWidget(self.sudo_password)
        options_row.addStretch(1)
        # a fixed address of its own (Ubuntu): only the address — the rest is the host's own network
        self.static = QCheckBox("Static IP")
        self.static.setToolTip("A fixed address of its own instead of the network's DHCP. The network's size, the "
                               "gateway and the DNS servers are the Proxmox host's own (those of the bridge).")
        self.static_ip = QLineEdit()
        self.static_ip.setPlaceholderText("192.168.1.50")
        # room for a whole address, however narrow the window (the user's test, 26/10: it shrank to ".50") — measured
        # with the theme's font and padding (polished first), the field's own margins taken from its size hint
        self.static_ip.ensurePolished()
        fm = self.static_ip.fontMetrics()
        margins = self.static_ip.sizeHint().width() - 17 * fm.horizontalAdvance("x")
        self.static_ip.setFixedWidth(fm.horizontalAdvance("255.255.255.255") + margins + 6)
        self.static_note = label("", "dim")
        ticked = QWidget()  # the tick and the address stay together …
        pair = QHBoxLayout(ticked)
        pair.setContentsMargins(0, 0, 0, 0)
        pair.setSpacing(8)
        pair.addWidget(self.static)
        pair.addWidget(self.static_ip)
        static_row = QWidget()  # … and what goes with the address moves under them where the row is too narrow
        flow = FlowLayout(static_row, spacing=8)
        flow.addWidget(ticked)
        flow.addWidget(self.static_note)
        self.template = QComboBox()
        self.full = QCheckBox("Full copy (stands on its own; a linked copy shares the template's disk)")
        self.full.setChecked(True)
        self.cores = QSpinBox()
        self.cores.setRange(1, 512)
        self.host_cpu = QCheckBox("Host's CPU type (fastest)")
        self.host_cpu.setToolTip("The VM sees this host's own processor with all its features — the fastest, and what "
                                 "a desktop needs for smooth video. Unticked: x86-64-v2-AES, which any recent host "
                                 "runs, for a VM that moves between hosts with different processors.")
        self.memory = QSpinBox()
        self.memory.setRange(64, 4 * 1024 * 1024)
        self.memory.setSingleStep(512)
        self.memory.setSuffix(" MiB")
        self.disk = QSpinBox()
        self.disk.setRange(1, 65536)
        self.disk.setSuffix(" GiB")
        self.storage = QComboBox()
        self.disk_label = label("on")
        disk_row = QHBoxLayout()
        disk_row.setSpacing(8)
        disk_row.addWidget(self.disk)
        disk_row.addWidget(self.disk_label)
        disk_row.addWidget(self.storage, 1)
        self.bridge = QComboBox()
        self.bridge.setEditable(True)
        self.agent = QCheckBox("QEMU guest agent (lets the app show its address)")
        self.agent.setToolTip("Also install qemu-guest-agent inside the VM (Windows: from the VirtIO drivers disc).")
        self.agent.setChecked(True)
        self.onboot = QCheckBox("Start at boot")
        self.start = QCheckBox("Start it when it is created")
        self.start.setChecked(True)
        if len(nodes) > 1:
            form.addRow("Node", self.node)
        form.addRow("ID", self.vmid)
        form.addRow("Name", self.name)
        form.addRow("Template", self.template)
        form.addRow("", self.full)
        form.addRow("Operating system", self.profile)
        form.addRow("ISO image", iso_row)
        form.addRow("VirtIO drivers", virtio_row)
        form.addRow("Setup", win_row)
        form.addRow("Ubuntu", cloud_row)
        form.addRow("User", user_row)
        form.addRow("SSH key", self.ssh_key)
        form.addRow("", options_row)
        cores_row = QHBoxLayout()
        cores_row.setSpacing(12)
        cores_row.addWidget(self.cores, 1)
        cores_row.addWidget(self.host_cpu)
        form.addRow("CPU cores", cores_row)
        form.addRow("Memory", self.memory)
        form.addRow("Disk", disk_row)
        form.addRow("Network bridge", self.bridge)
        form.addRow("", static_row)
        self.static_flow = flow
        self.hw = HardwareFields(form)
        self.hw.set_defaults()
        # the hardware rows folded into one line until Change… — they are rarely changed, and the window must fit a
        # 768-high screen (the user's choice, 26/10: 905 points tall with them, ~700 without)
        self.hw_open = False
        self.hw_summary = label("", "dim", wrap=True)
        self.hw_change = button("Change…", tooltip="The display, the pointer, the sound and USB devices")
        self.hw_change.clicked.connect(self._open_hardware)
        hw_row = QHBoxLayout()
        hw_row.setSpacing(8)
        hw_row.addWidget(self.hw_summary, 1)
        hw_row.addWidget(self.hw_change, 0, Qt.AlignmentFlag.AlignTop)
        form.insertRow(self._row_of(self.hw.display), "Hardware", hw_row)
        form.addRow("", self.agent)
        start_row = QHBoxLayout()
        start_row.setSpacing(16)
        start_row.addWidget(self.onboot)
        start_row.addWidget(self.start)
        start_row.addStretch(1)
        form.addRow("", start_row)
        self.startup = StartupFields(form, self.onboot, lambda: fit_to_width(self, 600))
        middle = QVBoxLayout()  # the form and its hint: they scroll on a screen too short for them (ScrollBody)
        middle.setSpacing(12)
        middle.addLayout(form)
        self.hint = label("", "caption", wrap=True)
        middle.addWidget(self.hint)
        self.body = ScrollBody(middle)
        lay.addWidget(self.body, 1)
        self.status = label("", "dim", wrap=True)
        lay.addWidget(self.status)
        self.steps = _Steps()
        self.steps.said.connect(self.status.setText)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.create_btn = buttons.addButton("Create", QDialogButtonBox.ButtonRole.AcceptRole)
        self.create_btn.setProperty("kind", "suggested")
        buttons.accepted.connect(self.create)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)

        self.profile.currentIndexChanged.connect(lambda *_: self._profile_changed())
        self.iso.currentIndexChanged.connect(lambda *_: self._iso_changed())
        self.static.toggled.connect(lambda *_: self._static_changed())
        self.bridge.currentTextChanged.connect(lambda *_: self._static_changed())
        self.virtio.currentIndexChanged.connect(lambda *_: self._mode_changed())  # (the hint says what it lacks)
        self.unattended.toggled.connect(lambda *_: self._mode_changed())
        self.edition.currentTextChanged.connect(lambda *_: self._mode_changed())  # (a typed Windows 10 edition)
        self.release.currentIndexChanged.connect(lambda *_: self._show_image())
        self.cloud_edition.currentIndexChanged.connect(lambda *_: self._cloud_edition_changed())
        self.from_iso.toggled.connect(lambda *_: self._source_changed())
        self.from_cloud.toggled.connect(lambda *_: self._source_changed())
        self.template.currentIndexChanged.connect(lambda *_: self._template_changed())
        self.full.toggled.connect(lambda *_: self._mode_changed())
        self.node.currentTextChanged.connect(lambda *_: self.load())
        self._profile_changed()
        self._static_changed()
        fit_to_width(self, 600)
        self.load()

    # -- loading -----------------------------------------------------------------------------------

    def current_node(self) -> str:
        return self.node.currentText()

    def load(self, select_iso: str = "") -> None:
        pve, node = self.client(), self.current_node()
        self.busy("Reading ISO images, storage, networks, USB devices and templates…")

        def usb():
            try:
                return pve.usb_devices(node)
            except PveError:
                return None  # the list says so; creating the VM still works

        def net():
            try:
                return staticnet.host_network(pve, node)
            except PveError:
                return {}  # no static address then (the note says why)

        self.runner.run(lambda: {"id": pve.next_id(),  # (an old VM's setup disc is not one to install from)
                                 "isos": [i for i in pve.isos(node) if not setupdisc.is_setup_disc(i["volid"] or "")],
                                 "iso_storages": [s["storage"] for s in pve.storages(node, content="iso")],
                                 "import_storages": [s["storage"] for s in pve.storages(node, content="import")],
                                 "images": pve.images(node),
                                 "storage": pve.storages(node, content="images"), "bridges": pve.bridges(node),
                                 "templates": [g for g in pve.guests() if g.get("template") and g["type"] == "qemu"
                                               and g.get("node") == node], "usb": usb(), "net": net()},
                        lambda data, err: self._loaded(data, err, select_iso))

    def _loaded(self, data, err, select_iso: str = "") -> None:
        if err is not None:
            self.idle()
            error(self, "New VM", str(err))
            return
        self.vmid.setValue(int(data["id"]))
        self.iso_storages = data["iso_storages"]
        self.import_storages = data["import_storages"]
        self.cloud_images = data["images"]
        self.host_net = data.get("net") or {}
        self._show_image()
        chosen = self.hw.chosen()
        self.hw.set_devices(data["usb"] or [], chosen)
        if data["usb"] is None:
            self.hw.usb.addItem("Could not read the host's USB devices.")
        several = len({i["storage"] for i in data["isos"]}) > 1
        for combo, keep, first in ((self.iso, select_iso or self.iso.currentData(), None),
                                   (self.virtio, self.virtio.currentData(), "None")):
            combo.blockSignals(True)
            combo.clear()
            if first:
                combo.addItem(first, "")
            for i in data["isos"]:
                file = i["volid"].split("/")[-1]
                combo.addItem(f"{file}  ({i['storage']})" if several else file, i["volid"])
            index = combo.findData(keep) if keep else -1
            if combo is self.virtio and index < 0:  # a VirtIO disc already on the host is the obvious choice
                index = next((n for n in range(combo.count()) if "virtio" in (combo.itemData(n) or "").lower()), 0)
            combo.setCurrentIndex(max(index, 0))
            combo.blockSignals(False)
        keep = self.storage.currentData()
        self.storage.clear()
        for st in data["storage"]:
            free = (st.get("total", 0) - st.get("used", 0))
            self.storage.addItem(f"{st['storage']}  ({gib(free)} free)", st["storage"])
        if keep and self.storage.findData(keep) >= 0:
            self.storage.setCurrentIndex(self.storage.findData(keep))
        current = self.bridge.currentText()
        self.bridge.clear()
        self.bridge.addItems(data["bridges"] or ["vmbr0"])
        if current:
            self.bridge.setCurrentText(current)
        keep = self.template.currentData()
        self.template.blockSignals(True)
        self.template.clear()
        for t in sorted(data["templates"], key=lambda t: t["vmid"]):
            self.template.addItem(f"{t.get('name', '')} ({t['vmid']})", t["vmid"])
        if keep is not None and self.template.findData(keep) >= 0:
            self.template.setCurrentIndex(self.template.findData(keep))
        self.template.blockSignals(False)
        has_templates = self.template.count() > 0
        self.from_template.setEnabled(has_templates)
        self.from_template.setToolTip("" if has_templates else "There are no VM templates on this host. Turn a VM "
                                                                 "into one in Proxmox: right-click → Convert to template.")
        if not has_templates and self.from_template.isChecked():
            self.from_iso.setChecked(True)
        self.idle("" if data["isos"] or not self.from_iso.isChecked()
                  else "There are no ISO images on this host yet: use Download… or Upload… first.")
        if self.profile.currentData() in WINDOWS and not select_iso:
            self._pick_windows_iso()
        self._iso_changed()
        self._static_changed()
        if self.from_template.isChecked():
            self._template_changed()

    # -- what the form shows -----------------------------------------------------------------------

    def _profile_changed(self) -> None:
        prof = PROFILES[self.profile.currentData()]
        self.cores.setValue(prof["cores"])
        self.memory.setValue(prof["memory"])
        self.disk.setValue(prof["disk"])
        if self.profile.currentData() in WINDOWS:
            self.edition.setCurrentText(winsetup.DEFAULT_EDITION)
            self._pick_windows_iso()
        self._mode_changed()

    def _pick_windows_iso(self) -> None:
        """Windows: the ISO image moves to a Windows ISO on the host, where the one chosen is not one (the VirtIO disc
        was once picked by mistake there, in the user's test of 24/10 — the two lists sit one above the other) — not
        to a Windows 10 one, which sorts first (Win10_… before Win11_…) and cannot install itself. One chosen to be
        installed by hand stays (second eye #25: a reload put Windows 11 in its place, unsaid), and so does a Windows
        one the user chose (#26: chosen while the OS was still Linux, then Windows 11 picked): the hint and Create then
        say that Windows 10 cannot install itself, rather than another ISO taking its place unsaid. One that is no
        Windows ISO (an Ubuntu one, chosen for Linux) still makes way for a Windows ISO, as since 24/10. The app's own
        pick suits the edition (second eye #30): a Server ISO only for a Server edition — Create refuses Windows 11 Pro
        on one — and an evaluation ISO last (its images are "… Evaluation": no Windows 11 Pro on Enterprise's)."""
        edition = self.edition.currentText()

        def rank(volid: str) -> tuple | None:  # the smaller the better; None: not one to install from here
            if not looks_like_windows(volid) or is_windows_10(volid):
                return None
            return is_server_iso(volid) != winsetup.is_server(edition), "eval" in volid.rsplit("/", 1)[-1].lower()

        current = self.iso.currentData() or ""
        if looks_like_windows(current) and (current == self.iso_chosen or not self.unattended.isChecked()):
            return
        ranks = [rank(self.iso.itemData(n) or "") for n in range(self.iso.count())]
        best = min((r for r in ranks if r is not None), default=None)
        if best is not None and rank(current) != best:
            self.iso.setCurrentIndex(ranks.index(best))

    def _iso_changed(self) -> None:
        if self.iso.currentData():
            self.language.setCurrentText(winsetup.language_of_iso(self.iso.currentData()))
        self._mode_changed()  # (an Ubuntu Server ISO can install itself)

    def _open_hardware(self) -> None:
        self.hw_open = True
        self._mode_changed()

    def _static_changed(self) -> None:
        on = self.static.isChecked()
        self.static_ip.setVisible(on)
        self.static_note.setVisible(on)
        self.static_note.setText(staticnet.describe(self.static_info()))
        fit_to_width(self, 600)

    def static_info(self) -> dict | None:
        """What a static address on the chosen bridge takes from the host (core/staticnet.for_bridge)."""
        return staticnet.for_bridge(self.host_net, self.bridge.currentText().strip() or "vmbr0")

    def static_settings(self) -> dict | None:
        """The fixed address to write, or None for DHCP (checked already)."""
        if not (self.static.isChecked() and self.static_offered()):
            return None
        return staticnet.settings(self.static_ip.text(), self.static_info())

    def static_offered(self) -> bool:
        return self.from_cloud.isChecked() or self.linux_setup()

    def _cloud_edition_changed(self) -> None:
        size = cloudvm.SIZES[self.cloud_edition.currentData()]
        self.host_cpu.setChecked(size["host_cpu"])
        self.cores.setValue(size["cores"])
        self.memory.setValue(size["memory"])
        self.disk.setValue(size["disk"])
        self._mode_changed()

    def windows_setup(self) -> bool:
        """Windows from an ISO that installs itself."""
        return self.from_iso.isChecked() and self.profile.currentData() in WINDOWS and self.unattended.isChecked()

    def windows_10_setup(self) -> bool:
        """Windows 10 (its ISO or a typed edition) asked to install itself, which it no longer does here."""
        return self.windows_setup() and (is_windows_10(self.iso.currentData() or "")
                                         or is_windows_10(self.edition.currentText()))

    def linux_iso(self) -> bool:
        """An Ubuntu Server ISO for a Linux VM: one that can install itself (core/autoinstall.py)."""
        return (self.from_iso.isChecked() and self.profile.currentData() == "linux"
                and autoinstall.is_server_iso(self.iso.currentData() or ""))

    def linux_setup(self) -> bool:
        return self.linux_iso() and self.unattended.isChecked()

    def desktop(self) -> bool:
        return self.from_cloud.isChecked() and self.cloud_edition.currentData() == "desktop"

    def _releases_read(self, versions, err) -> None:
        """Ubuntu's image index read (at most once a day): a new LTS shows, a release past its support goes."""
        have = [self.release.itemData(i) for i in range(self.release.count())]
        if err is not None or not versions or versions == have:
            return
        chosen = self.release.currentData()
        self.release.blockSignals(True)
        self.release.clear()
        for v in versions:
            self.release.addItem(f"{v} LTS", v)
        self.release.setCurrentIndex(max(0, self.release.findData(chosen)))
        self.release.blockSignals(False)
        self._show_image()

    def _show_image(self) -> None:
        there = bool(cloudvm.find_image(self.cloud_images, self.release.currentData()))
        self.image_state.setText("image on the host" if there else "")
        self.image_btn.setVisible(not there)

    def _mode_changed(self) -> None:
        iso, cloud = self.from_iso.isChecked(), self.from_cloud.isChecked()
        copy = not iso and not cloud
        windows = iso and self.profile.currentData() in WINDOWS
        setup, desktop = self.windows_setup(), self.desktop()
        lsetup = self.linux_setup()  # an Ubuntu Server ISO that installs itself
        form = self.form
        for field, visible in ((self.template, copy), (self.full, copy), (self.profile, iso), (self.iso, iso),
                               (self.virtio, windows), (self.unattended, windows or self.linux_iso()),
                               (self.release, cloud), (self.user, setup or cloud or lsetup),
                               (self.ssh_key, cloud or lsetup), (self.rdp, setup or cloud),
                               (self.static, cloud or lsetup)):
            form.setRowVisible(self._row_of(field), visible)
        self.edition.setVisible(windows)
        self.language.setVisible(windows)
        self.edition.setEnabled(setup)
        self.language.setEnabled(setup)
        self.dark.setVisible(setup or desktop)
        self.sudo_password.setVisible(cloud)  # (an ISO's own installer makes sudo ask already)
        self.rdp.setEnabled(setup or desktop)
        if cloud and not desktop:
            self.rdp.setChecked(False)
        self.rdp.setToolTip("" if setup or not cloud or desktop else "Remote Desktop needs the Desktop edition")
        self.host_cpu.setVisible(not copy)  # a copy keeps the template's
        form.setRowVisible(self._row_of(self.agent), iso and not lsetup)  # (that setup installs the agent)
        # (a copy keeps the template's display, sound and USB; a cloud VM gets its own)
        self.hw.set_visible(iso and self.hw_open)
        form.setRowVisible(self._row_of(self.hw_summary), iso and not self.hw_open)
        self.hw_summary.setText(self.hw.summary())
        self.disk.setVisible(not copy)  # a copy keeps the template's disk size
        self.disk_label.setText("Copy to" if copy else "on")
        self.storage.setEnabled(not copy or self.full.isChecked())  # a linked copy lives next to its template
        if copy:
            self.hint.setText("The copy keeps the template's disks and settings; CPU and memory are changed after "
                              "copying if you set different values here.")
        elif cloud and desktop:
            self.hint.setText("On the first start it installs the desktop and the guest agent by itself (10–20 "
                              "minutes), then restarts into the login screen. The app then deletes its setup disc.")
        elif lsetup:
            self.hint.setText("No setup questions: the app types yes at the installer's “Continue with autoinstall?” "
                              "and deletes the setup disc (it holds the password) once the guest agent answers. The "
                              "whole disk, the guest agent, OpenSSH and the updates — about 15 minutes.")
        elif cloud:
            self.hint.setText("On the first start it installs the updates and the guest agent by itself (2–5 "
                              "minutes; it restarts once if an update needs it). The app then deletes its setup disc.")
        elif self.windows_10_setup():
            self.hint.setText(WINDOWS_10_BY_HAND)
        elif setup:
            self.hint.setText("Windows 11 gets UEFI with Secure Boot and a TPM 2.0. No keys, no setup questions: the "
                              "app presses Enter at “Press any key to boot from CD” and deletes the answer disc (it "
                              "holds the password) once Windows is ready." +
                              ("" if self.virtio.currentData() else " Without the VirtIO disc: slower disk and "
                               "network drivers, and no guest agent."))
        elif windows:
            self.hint.setText("Windows 11 gets UEFI with Secure Boot and a TPM 2.0. Without the VirtIO drivers disc "
                              "the disk and network use slower drivers Windows already has (SATA, Intel e1000e)." +
                              (" With it, Setup shows the disk once you load its driver: Load driver → the VirtIO "
                               "disc → vioscsi\\w11\\amd64 (2k22 or 2k25 for Server)."
                               if self.virtio.currentData() else ""))
        else:
            self.hint.setText("After it starts, open its Console to install the operating system.")
        fit_to_width(self, 600)

    def _source_changed(self) -> None:
        if self.from_cloud.isChecked():
            self._cloud_edition_changed()
        elif self.from_iso.isChecked():
            self._profile_changed()
        self._mode_changed()
        if self.from_template.isChecked():  # start from the chosen template's CPU and memory
            self._template_changed()

    def _row_of(self, field: QWidget) -> int:
        """The form row whose field contains `field` (rows with a layout as their field, such as the ISO row)."""
        for row in range(self.form.rowCount()):
            item = self.form.itemAt(row, QFormLayout.ItemRole.FieldRole)
            if item is None:
                continue
            if item.widget() is field or (item.widget() is not None and item.widget().isAncestorOf(field)):
                return row
            lay = item.layout()
            if lay is not None and any(lay.itemAt(i).widget() is field for i in range(lay.count())):
                return row
        return -1

    def _template_changed(self) -> None:
        vmid = self.template.currentData()
        if vmid is None:
            return
        pve, node = self.client(), self.current_node()

        def done(cfg, err):
            self.template_cfg = cfg or {}
            if cfg:
                self.cores.setValue(int(cfg.get("cores", self.cores.value())))
                self.memory.setValue(int(cfg.get("memory", self.memory.value())))
                if not self.name.text().strip():
                    self.name.setPlaceholderText(f"{cfg.get('name', 'vm')}-copy")

        self.runner.run(lambda: pve.guest_config(node, "qemu", vmid), done)

    # -- ISO images --------------------------------------------------------------------------------

    def download_iso(self, url: str = "", filename: str = "") -> None:
        if not self.iso_storages:
            error(self, "Download", "No storage on this host accepts ISO images.")
            return
        dlg = DownloadIsoDialog(self, self.client, self.runner, self.current_node(), self.iso_storages, url, filename)
        dlg.finished.connect(lambda result: self._after_download(dlg, result))
        dlg.open()
        self.download_dialog = dlg

    def _after_download(self, dlg: DownloadIsoDialog, result: int) -> None:
        if result == QDialog.DialogCode.Accepted and dlg.volid:
            if "virtio" not in dlg.volid.lower():
                self.iso_chosen = dlg.volid
            self.load(select_iso=dlg.volid if "virtio" not in dlg.volid.lower() else "")

    def get_virtio(self) -> None:
        if not self.iso_storages:
            error(self, "VirtIO drivers", "No storage on this host accepts ISO images.")
            return
        if any("virtio-win.iso" in (self.virtio.itemData(i) or "") for i in range(self.virtio.count())):
            error(self, "VirtIO drivers", "virtio-win.iso is already on the host — choose it in the list.")
            return
        if not confirm(self, "Download the VirtIO drivers disc?",
                       f"The host downloads virtio-win.iso (about 700 MB) from fedorapeople.org into "
                       f"“{self.iso_storages[0]}”.", "Download"):
            return
        pve, node, storage = self.client(), self.current_node(), self.iso_storages[0]

        def job():
            pve.wait_task(node, pve.download_url(node, storage, VIRTIO_URL, "virtio-win.iso"),
                          timeout=DOWNLOAD_TIMEOUT_S, poll=2.0)

        def finished(_r, err):
            if err is not None:
                self.idle()
                error(self, "VirtIO drivers", str(err))
                return
            self.load(select_iso=self.iso.currentData() or "")

        self.busy("The host is downloading virtio-win.iso…")
        self.runner.run(job, finished)

    def get_image(self) -> None:
        release = self.release.currentData()
        if not self.import_storages:
            error(self, "Ubuntu cloud image", "No storage on this host takes disk images to import (content "
                  "“Import”). In Proxmox: Datacenter → Storage → local → Edit → Content → Import.")
            return
        storage = self.import_storages[0]
        if not confirm(self, "Download Ubuntu's cloud image?",
                       f"The host downloads Ubuntu {release} Server's official cloud image"
                       f"{size_words(release)} from cloud-images.ubuntu.com into “{storage}”, once. "
                       "New VMs are then made from it in about a minute.", "Download"):
            return
        pve, node = self.client(), self.current_node()

        def job():
            pve.wait_task(node, pve.download_url(node, storage, cloudvm.CLOUD_URL.format(v=release),
                                                 cloudvm.image_name(release), content="import"),
                          timeout=DOWNLOAD_TIMEOUT_S, poll=2.0)

        def finished(_r, err):
            if err is not None:
                self.idle()
                error(self, "Ubuntu cloud image", str(err))
                return
            self.load(select_iso=self.iso.currentData() or "")

        self.busy(f"The host is downloading Ubuntu {release}'s cloud image…")
        self.runner.run(job, finished)

    def upload_iso(self) -> None:
        if not self.iso_storages:
            error(self, "Upload", "No storage on this host accepts ISO images.")
            return
        path, _ = QFileDialog.getOpenFileName(self, "Upload an ISO Image", os.path.expanduser("~"),
                                              "ISO images (*.iso *.ISO)")
        if not path:
            return
        try:
            name = upload_name(path)
        except ValueError as e:
            error(self, "Upload", str(e))
            return
        storage = self.iso_storages[0]
        volid = f"{storage}:iso/{name}"
        if self.iso.findData(volid) >= 0:
            error(self, "Upload", f"{name} is already on the host — choose it in the list.")
            return
        size = os.path.getsize(path)
        pve, node = self.client(), self.current_node()
        stop = threading.Event()
        relay = _Relay(self)
        progress = QProgressDialog(f"Uploading {name} to {storage}…", "Cancel", 0, 1000, self)
        progress.setWindowTitle("Upload")
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        progress.canceled.connect(stop.set)
        relay.progressed.connect(lambda sent, total: (
            progress.setValue(int(1000 * sent / total) if total else 1000),
            progress.setLabelText(f"Uploading {name} to {storage}…\n{gib(sent)} of {gib(total)}")))
        progress.show()
        self.upload_progress = progress

        def job():
            upid = pve.upload(node, storage, path, progress=relay.progressed.emit, cancelled=stop.is_set)
            pve.wait_task(node, upid, timeout=1800, poll=1.0)  # the host moves the file into place

        def finished(_r, err):
            progress.close()
            if err is not None:
                if not stop.is_set():
                    error(self, "Upload", str(err))
                self.idle()
                return
            self.iso_chosen = volid
            self.load(select_iso=volid)

        self.busy(f"Uploading {name} ({gib(size)})…")
        self.runner.run(job, finished)

    # -- creating ----------------------------------------------------------------------------------

    def check(self) -> str:
        name = self.name.text().strip()
        if not VMNAME.match(name):
            return "Choose a name: letters, digits, '-' and '.' (it becomes the VM's name in Proxmox)."
        if not self.storage.currentData():
            return "No storage on this host accepts VM disks."
        if self.from_iso.isChecked() and not self.iso.currentData():
            return "Choose an ISO image (or get one with Download… or Upload…)."
        if self.from_template.isChecked() and self.template.currentData() is None:
            return "Choose a template."
        if self.from_iso.isChecked() and self.profile.currentData() in WINDOWS and is_virtio_disc(self.iso.currentData() or ""):
            return VIRTIO_AS_SYSTEM
        password, again = self.password.text(), self.password2.text()
        if self.windows_10_setup():  # (before its user and password: no use filling them in for it)
            return WINDOWS_10_BY_HAND
        if self.windows_setup():
            problem = winsetup.check_user(self.user.text(), password, self.rdp.isChecked(),
                                          self.edition.currentText().strip())
            if problem:
                return problem
            if not self.edition.currentText().strip():
                return "Choose the Windows edition (as its installer lists it)."
            if is_server_iso(self.iso.currentData() or "") and not winsetup.is_server(self.edition.currentText()):
                return winsetup.SERVER_ISO_EDITION + "."
            lang = self.language.currentText().strip()
            if lang not in winsetup.LANGUAGES and not re.fullmatch(r"[a-z]{2,3}-[A-Z]{2}", lang):
                return "The language: a code such as en-US or el-GR."
        if self.linux_setup():
            if not cloudvm.USERNAME.match(self.user.text()):
                return "The Linux user name: small letters, digits, '_' and '-', starting with a letter."
            if not password:
                return "Give the user a password (sudo asks for it)."
            if any(ord(c) < 32 for c in password):
                return "The password cannot hold control characters."
            if not self.iso_storages:
                return "No storage on this host takes ISO images, which the setup disc needs."
        if self.static.isChecked() and self.static_offered():
            problem = staticnet.check(self.static_ip.text(), self.static_info(), self.known_ips)
            if problem:
                return problem
        if self.from_cloud.isChecked():
            if not cloudvm.find_image(self.cloud_images, self.release.currentData()):
                return "Ubuntu's cloud image is not on the host yet: Get Image first."
            if not cloudvm.USERNAME.match(self.user.text()):
                return "The Linux user name: small letters, digits, '_' and '-', starting with a letter."
            if not password and self.sudo_password.isChecked():
                return "Give the user a password (sudo asks for it), or untick “sudo asks for the password”."
            if not password and (self.desktop() or not self.ssh_key.text().strip()):
                return ("Give the user a password (the desktop's login asks for it)." if self.desktop() else
                        "Give the user a password, or an SSH key to sign in with.")
            if password and any(ord(c) < 32 for c in password):
                return "The password cannot hold control characters."
            if not self.iso_storages:
                return "No storage on this host takes ISO images, which the setup disc needs."
        if (self.windows_setup() or self.linux_setup() or self.from_cloud.isChecked()) and password != again:
            return "The two passwords are not the same."
        return ""

    def params(self) -> dict:
        return vm_params(vmid=self.vmid.value(), name=self.name.text().strip(), profile=self.profile.currentData(),
                         iso=self.iso.currentData(), virtio_iso=self.virtio.currentData() or "",
                         cores=self.cores.value(), host_cpu=self.host_cpu.isChecked(), memory=self.memory.value(),
                         disk_gb=self.disk.value(), storage=self.storage.currentData(),
                         bridge=self.bridge.currentText().strip() or "vmbr0", agent=self.agent.isChecked(),
                         onboot=self.onboot.isChecked(), start=self.start.isChecked())

    def create(self) -> None:
        problem = self.check()
        if problem:
            error(self, "New VM", problem)
            return
        pve, node = self.client(), self.current_node()
        vmid, name = self.vmid.value(), self.name.text().strip()
        say = self.steps.said.emit  # (from the job's thread: shown on the status line)
        self.done_text = f"Created VM {vmid} ({name}) — open its Console to install the operating system"
        self.made_disc = None
        if self.windows_setup():
            job = self._windows_job(pve, node, vmid, name)
        elif self.linux_setup():
            job = self._linux_job(pve, node, vmid, name)
        elif self.from_cloud.isChecked():
            job = self._cloud_job(pve, node, vmid, name)
        elif self.from_iso.isChecked():
            params = {**self.params(), **self.hw.params(), **self.startup.params()}

            def job():
                say("Creating the VM…")
                pve.wait_task(node, pve.create_vm(node, params), timeout=900, poll=POLL_S)
        else:
            source, full, storage = self.template.currentData(), self.full.isChecked(), self.storage.currentData()
            changes = {k: w.value() for k, w in (("cores", self.cores), ("memory", self.memory))
                       if w.value() != int(self.template_cfg.get(k, -1))}
            if self.onboot.isChecked():
                changes["onboot"] = 1
                changes.update(self.startup.params())
            start = self.start.isChecked()

            def job():
                say("Copying the template…")
                pve.wait_task(node, pve.clone_vm(node, source, vmid, name, full=full, storage=storage), timeout=3600,
                              poll=POLL_S)
                if changes:
                    say("Setting its CPU and memory…")
                    pve.update_config(node, "qemu", vmid, changes)
                if start:
                    say("Starting it…")
                    pve.wait_task(node, pve.guest_action(node, "qemu", vmid, "start"), timeout=300, poll=POLL_S)

        def finished(result, err):
            if err is not None:
                if self.made_disc is not None:  # the VM is there, with its disc (it holds the password): taken
                    self.remember(self.made_disc)  # away later all the same — the start was what failed
                    self.made_disc = None
                self.idle()
                error(self, "New VM", str(err))
                return
            disc, started = result if isinstance(result, tuple) else (None, False)
            if disc is not None:
                self.remember(disc)
            if started and (self.windows_setup() or self.linux_setup()):
                self.boot_keys, self.boot_kind = (node, vmid), "windows" if self.windows_setup() else "ubuntu"
            self.created = (vmid, name)
            self.accept()

        self.busy(f"Creating VM {vmid} ({name})…")
        self.runner.run(job, finished)

    def _windows_job(self, pve: Pve, node: str, vmid: int, name: str) -> Callable[[], tuple]:
        """Windows that installs itself: its answer disc first (beside the Windows ISO), the VM with it, then the
        start — the main window presses Enter at the installer's question."""
        params = {**self.params(), **self.hw.params(), **self.startup.params()}
        start = params.pop("start")
        virtio, agent = bool(self.virtio.currentData()), self.agent.isChecked()
        settings = {"user": self.user.text(), "password": self.password.text(),
                    "computer": winsetup.computer_name(name),
                    "edition": winsetup.image_name(self.edition.currentText().strip(), self.iso.currentData() or ""),
                    "language": self.language.currentText().strip(),
                    "virtio": virtio, "remote_desktop": self.rdp.isChecked(), "dark": self.dark.isChecked(),
                    "guest_tools": agent}
        storage = setupdisc.storage_of(self.iso.currentData())
        self.done_text = (f"Created VM {vmid} ({name}) — Windows installs itself" +
                          (": watch it in its Console" if start else ": start it, and the app presses Enter at "
                           "“Press any key to boot from CD” itself"))

        say = self.steps.said.emit

        def job():
            say("Writing the answer disc…")
            place = timezones.region(timezones.host_zone(pve, node))
            xml = winsetup.answer_file(**settings, time_zone=place["windows"], region=place["locale"])
            drive = setupdisc.free_slot(params)
            volid = setupdisc.upload(pve, node, storage, vmid, {winsetup.ANSWER_NAME: xml.encode()}, "autounattend")
            params[drive] = f"{volid},media=cdrom"
            say("Creating the VM…")
            try:
                pve.wait_task(node, pve.create_vm(node, params), timeout=900, poll=POLL_S)
            except Exception:
                setupdisc.delete(pve, node, volid)
                raise
            disc = self.made_disc = setupdisc.entry("", node, vmid, volid, drive, virtio and agent, kind="windows",
                                                    booted=False)
            if start:
                say("Starting it…")
                pve.wait_task(node, pve.guest_action(node, "qemu", vmid, "start"), timeout=300, poll=POLL_S)
                disc["booted"] = True  # (the main window watches for the question: see finished)
            return disc, start

        return job

    def _linux_job(self, pve: Pve, node: str, vmid: int, name: str) -> Callable[[], tuple]:
        """An Ubuntu Server ISO that installs itself: its autoinstall disc first (beside the ISO), the VM with it,
        then the start — the main window types yes at the installer's question."""
        params = {**self.params(), **self.hw.params(), **self.startup.params(), "agent": "1"}
        start = params.pop("start")
        settings = {"user": self.user.text(), "password": self.password.text(),
                    "ssh_keys": [self.ssh_key.text().strip()], "static": self.static_settings()}
        storage = self.iso_storages[0]
        self.done_text = (f"Created VM {vmid} ({name}) — Ubuntu Server installs itself (about 15 minutes)" +
                          (": watch it in its Console" if start else ": start it, and the app types yes at "
                           "“Continue with autoinstall?” itself"))

        say = self.steps.said.emit

        def job():
            say("Writing the setup disc…")
            place = timezones.region(timezones.host_zone(pve, node))
            files = autoinstall.seed_files(vm_name=name, vmid=vmid, time_zone=place["iana"],
                                           keyboard=place["keyboard"], **settings)
            drive = setupdisc.free_slot(params)
            volid = setupdisc.upload(pve, node, storage, vmid, files, cloudseed.SEED_LABEL)
            params[drive] = f"{volid},media=cdrom"
            say("Creating the VM…")
            try:
                pve.wait_task(node, pve.create_vm(node, params), timeout=900, poll=POLL_S)
            except Exception:
                setupdisc.delete(pve, node, volid)
                raise
            disc = self.made_disc = setupdisc.entry("", node, vmid, volid, drive, True, kind="ubuntu", booted=False)
            if start:
                say("Starting it…")
                pve.wait_task(node, pve.guest_action(node, "qemu", vmid, "start"), timeout=300, poll=POLL_S)
                disc["booted"] = True
            return disc, start

        return job

    def _cloud_job(self, pve: Pve, node: str, vmid: int, name: str) -> Callable[[], tuple]:
        """Ubuntu from its cloud image, set up by the app's setup disc (Server and Desktop alike)."""
        desktop = self.desktop()
        rdp, dark = desktop and self.rdp.isChecked(), desktop and self.dark.isChecked()
        sudo_password = self.sudo_password.isChecked()
        static = self.static_settings()
        user, password, key = self.user.text(), self.password.text(), self.ssh_key.text().strip()
        disk, start = self.disk.value(), self.start.isChecked()
        params = {**cloudvm.vm_params(vmid=vmid, name=name, image=cloudvm.find_image(self.cloud_images,
                                                                                    self.release.currentData()),
                                      storage=self.storage.currentData(),
                                      bridge=self.bridge.currentText().strip() or "vmbr0", cores=self.cores.value(),
                                      memory=self.memory.value(), user=user, ssh_key=key, desktop=desktop,
                                      onboot=self.onboot.isChecked(), seed="pending",
                                      host_cpu=self.host_cpu.isChecked()),
                  **self.startup.params()}
        seed_storage = self.iso_storages[0] if self.iso_storages else ""
        self.done_text = (f"Created VM {vmid} ({name}) — " +
                          ("Ubuntu Desktop installs itself on the first start (10–20 minutes)" if desktop else
                           "Ubuntu Server sets itself up on the first start (2–5 minutes)"))

        say = self.steps.said.emit

        def job():
            say("Writing the setup disc…")
            place = timezones.region(timezones.host_zone(pve, node))
            files = cloudseed.seed_files(vm_name=name, vmid=vmid, user=user, password=password, ssh_keys=[key],
                                         desktop=desktop, remote_desktop=rdp, dark=dark, time_zone=place["iana"],
                                         keyboard=place["keyboard"], static=static, sudo_password=sudo_password)
            volid = setupdisc.upload(pve, node, seed_storage, vmid, files, cloudseed.SEED_LABEL)
            params["ide2"] = f"{volid},media=cdrom"
            disc = setupdisc.entry("", node, vmid, volid, "ide2", True)
            say("Copying Ubuntu's image into its disk — the longest part, about half a minute…")
            try:
                pve.wait_task(node, pve.create_vm(node, params), timeout=1800, poll=POLL_S)  # (the image first)
            except Exception:
                setupdisc.delete(pve, node, volid)
                raise
            self.made_disc = disc
            if disk > 3:  # the image's own disk is ~3.5 GB
                say(f"Growing its disk to {disk} GB…")
                pve.put(f"/nodes/{q(node)}/qemu/{int(vmid)}/resize", disk="scsi0", size=f"{disk}G")
            if start:
                say("Starting it…")
                pve.wait_task(node, pve.guest_action(node, "qemu", vmid, "start"), timeout=300, poll=POLL_S)
            return disc, start

        return job

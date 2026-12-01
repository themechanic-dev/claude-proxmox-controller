"""The main window: one Proxmox host at a time, filling the window. The hosts themselves live in Settings;
with more than one, the ☰ menu (top right) switches between them."""

from __future__ import annotations

import copy
import sys
from typing import Callable

from PySide6.QtCore import QPointF, Qt, QTimer
from PySide6.QtGui import QAction, QFont, QIcon, QKeySequence, QPainter, QPalette, QPen
from PySide6.QtWidgets import QDialog, QHBoxLayout, QMainWindow, QMenu, QStackedWidget, QToolButton, QVBoxLayout, QWidget

from .. import APP_NAME
from ..core import setupdisc, store, updates
from ..core.pve import Host, Pve
from . import geometry, theme
from .help import HelpDialog
from .host_dialog import HostDialog
from .host_view import HostView
from .settings import SettingsDialog
from .update_window import UpdateDialog, UpdateTab, short_version
from .widgets import button, card, confirm, dot_icon, error, label, resize_on_screen
from .worker import Runner

PING_EVERY_MS = 30_000
MAX_HOST_KEYS = 9  # Ctrl+1 … Ctrl+9


class MenuButton(QToolButton):
    """The ☰ button. The three lines are drawn in the theme's text colour, so they follow light and dark."""

    def __init__(self, menu: QMenu):
        super().__init__()
        self.setObjectName("menuButton")
        self.setMenu(menu)
        self.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.setFixedSize(36, 32)
        self.setToolTip("Hosts, settings and help")
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def paintEvent(self, ev) -> None:
        super().paintEvent(ev)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(self.palette().color(QPalette.ColorRole.ButtonText), 2)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        cx, cy = self.width() / 2, self.height() / 2
        for dy in (-5, 0, 5):
            p.drawLine(QPointF(cx - 7, cy + dy), QPointF(cx + 7, cy + dy))
        p.end()


def demo_command() -> tuple[str, list[str]]:
    """This program with --demo: the installed one (Windows' app, Linux's package), or the source tree's launcher."""
    if getattr(sys, "frozen", False):
        return sys.executable, ["--demo"]
    from ..core.claude_connect import ROOT
    return sys.executable, ["-I", str(ROOT / "bin" / "launch.py"), "--demo"]


class MainWindow(QMainWindow):
    def __init__(self, hosts: list[Host], make_client: Callable[[Host], Pve], demo: bool = False):
        super().__init__()
        # one host, its cards, guests with long names; reopened as it was left after that — the first time within
        # the screen (a 768-high one left its tasks under the taskbar, 01/12)
        resize_on_screen(self, 1060, 760)
        self.demo = demo
        self.hosts = hosts
        self.make_client = make_client
        self.settings = store.load_settings() if not demo else copy.deepcopy(store.SETTINGS_DEFAULTS)
        self.runner = Runner()
        self.views: dict[str, HostView] = {}
        self.state: dict[str, str] = {}
        self.tidied: set[str] = set()   # hosts whose Claude role was put back to rest since the app started
        self.tidying: set[str] = set()
        self.current_id = ""
        self.help_dialog: HelpDialog | None = None
        self.claude_window = None
        from .connector import Connector, Tokens
        self.connector = Connector(self, make_client, Tokens(demo=demo))
        self.connector.acted.connect(self._claude_acted)
        if demo:
            self._demo_claude_access()

        self.pages = QStackedWidget()
        self.setCentralWidget(self.pages)
        # a newer version (core/updates): the striped tab beside each page's ☰, and the title says it
        self.update_feed: dict | None = None
        self.update_how = ""
        self.update_tabs: list[UpdateTab] = []
        self.title_base = APP_NAME

        self.menu = QMenu(self)
        self.menu.aboutToShow.connect(self._fill_menu)
        self.actions_: dict[str, QAction] = {}
        for key, text, shortcut, slot in (("settings", "Hosts and Settings…", "Ctrl+,", self.show_settings),
                                          ("claude", "Claude Access…", "Ctrl+Shift+C", self.show_claude),
                                          ("help", "Help", "F1", self.show_help),
                                          ("refresh", "Refresh", "F5", self.refresh),
                                          ("quit", "Quit", "Ctrl+Q", self.close)):
            a = QAction(text, self)
            a.setShortcut(QKeySequence(shortcut))
            a.triggered.connect(slot)
            self.addAction(a)  # the shortcut works even while the menu is closed
            self.actions_[key] = a
        for i in range(MAX_HOST_KEYS):
            a = QAction(self)
            a.setShortcut(QKeySequence(f"Ctrl+{i + 1}"))
            a.triggered.connect(lambda _=False, i=i: self.show_host_index(i))
            self.addAction(a)

        self.empty = self._empty_page()
        self.pages.addWidget(self.empty)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.ping_timer = QTimer(self)
        self.ping_timer.timeout.connect(self.ping_all)
        self.ping_timer.start(PING_EVERY_MS)
        self.update_timer = QTimer(self)
        self.update_timer.timeout.connect(self.check_updates)
        from .recording import RecordingIndicator
        self.recording_mark = RecordingIndicator(self.runner, self.notify, self)  # a console being recorded
        self.statusBar().addPermanentWidget(self.recording_mark)
        self._restart_timer()
        self.show_host(self.settings.get("selected_host", ""))
        geometry.restore(self, "main", self.settings)  # the size and screen it was closed on
        QTimer.singleShot(200, self.ping_all)
        self.connector.start()  # (the demo's too: a socket of this computer, no network)
        if not demo:  # (the demo touches no network)
            QTimer.singleShot(1500, self._claude_tidy)
            known = updates.kept()  # what the feed said last time: the tab at once, before it is read again
            if updates.newer(known):
                self.show_update(known, "")
            QTimer.singleShot(updates.FIRST_CHECK_S * 1000, self.check_updates)
            self.update_timer.start(updates.CHECK_EVERY_S * 1000)

    # -- pages -------------------------------------------------------------------------------------

    def _empty_page(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(24, 20, 24, 24)
        top = QHBoxLayout()
        top.addStretch(1)
        top.addWidget(self._corner())
        lay.addLayout(top)
        lay.addStretch(1)
        box = card(label("No Proxmox hosts yet", "title"),
                   label("Add your first host: you need its address and an API token. Help explains how to make "
                         "the token in the Proxmox web interface.", "dim", wrap=True))
        add = button("Add Host…", "suggested")
        add.clicked.connect(lambda: self.add_host())
        demo = button("Try the Demo", tooltip="Two pretend hosts with guests, backups and tasks, kept inside the app: "
                                              "no Proxmox server needed. Claude can try its tools on them too.")
        demo.clicked.connect(self.start_demo)
        self.demo_btn = demo
        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        buttons.addWidget(add)
        buttons.addWidget(demo)
        buttons.addStretch(1)
        box.layout().addLayout(buttons)
        box.setMaximumWidth(560)
        # centred by a row, not by AlignHCenter: aligned, its height was reckoned for the page's width and the card
        # then made narrower, cutting its words off (Windows 11 and Ubuntu, 26/10); a row reckons it at its width
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(box, 100)
        row.addStretch(1)
        lay.addLayout(row)
        lay.addStretch(2)
        return w

    # -- a newer version -----------------------------------------------------------------------------

    def _corner(self) -> QWidget:
        """A page's top right: the update's tab (shown when there is one) and the ☰ menu."""
        w = QWidget()
        lay = QHBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)
        tab = UpdateTab()
        tab.clicked.connect(self.open_update)
        if self.update_feed is not None:
            tab.show_version(self.update_feed["version"])
            tab.show()
        self.update_tabs.append(tab)
        lay.addWidget(tab)
        lay.addWidget(MenuButton(self.menu))
        return w

    def set_title(self, base: str) -> None:
        self.title_base = base
        feed = self.update_feed
        self.setWindowTitle(base + (f" — Update {short_version(feed['version'])} available" if feed else ""))

    def check_updates(self) -> None:
        self.runner.run(lambda: (updates.check(), updates.how_installed()), self._updates_checked)

    def _updates_checked(self, result, err) -> None:
        if err is None and result is not None:
            feed, how = result
            self.show_update(feed if updates.newer(feed) else None, how)

    def show_update(self, feed: dict | None, how: str) -> None:
        """The tab beside every ☰, and the title — or neither, when there is no newer version."""
        self.update_feed, self.update_how = feed, how
        for tab in self.update_tabs:
            if feed is not None:
                tab.show_version(feed["version"])
            tab.setVisible(feed is not None)
        self.set_title(self.title_base)

    def open_update(self) -> None:
        if self.update_feed is not None:
            UpdateDialog(self, self.update_feed, self.update_how).exec()

    def _fill_menu(self) -> None:
        """Built each time it opens, so host names and their dots are current."""
        self.menu.clear()
        if len(self.hosts) > 1:
            for i, h in enumerate(self.hosts):
                keys = f"\tCtrl+{i + 1}" if i < MAX_HOST_KEYS else ""  # text after a tab shows as the shortcut
                a = self.menu.addAction(self.icon_for(h.id), h.name + keys)
                if h.id == self.current_id:
                    f = QFont(a.font())
                    f.setBold(True)
                    a.setFont(f)
                a.triggered.connect(lambda _=False, hid=h.id: self.show_host(hid))
            self.menu.addSeparator()
        self.menu.addAction(self.actions_["settings"])
        self.menu.addAction(self.actions_["claude"])
        self.menu.addAction(self.actions_["help"])
        self.menu.addSeparator()
        self.menu.addAction(self.actions_["quit"])

    # -- hosts -------------------------------------------------------------------------------------

    def icon_for(self, host_id: str) -> QIcon:
        c = theme.colors()
        return dot_icon({"online": c.success, "offline": c.dim, "error": c.danger}.get(self.state.get(host_id), c.warning))

    def show_host(self, host_id: str = "") -> None:
        ids = [h.id for h in self.hosts]
        suffix = " (demo)" if self.demo else ""
        if not ids:
            self.current_id = ""
            self.pages.setCurrentWidget(self.empty)
            self.set_title(APP_NAME + suffix)
            return
        h = self.hosts[ids.index(host_id) if host_id in ids else 0]
        view = self.views.get(h.id)
        if view is None:
            view = HostView(h, self.make_client, self.runner, self.notify, self.edit_host, self._set_state,
                            corner=self._corner(), prefs=self.settings, on_prefs_changed=self._save_settings,
                            on_host_changed=self._save_hosts)
            self.views[h.id] = view
            self.pages.addWidget(view)
        if h.id != self.current_id:
            view.refresh()
        self.pages.setCurrentWidget(view)
        self.current_id = h.id
        self.set_title(f"{h.name} — {APP_NAME}{suffix}")
        if self.settings.get("selected_host") != h.id:
            self.settings["selected_host"] = h.id
            self._save_settings()

    def show_host_index(self, i: int) -> None:
        if 0 <= i < len(self.hosts):
            self.show_host(self.hosts[i].id)

    def current_view(self) -> HostView | None:
        w = self.pages.currentWidget()
        return w if isinstance(w, HostView) else None

    def refresh(self) -> None:
        view = self.current_view()
        if view is not None:
            view.refresh()

    def ping_all(self) -> None:
        """Keeps the dots in the ☰ menu current. The shown host reports its own state when it loads."""
        for h in self.hosts:
            if h.id == self.current_id:
                continue
            pve = self.make_client(h)
            self.runner.run(lambda pve=pve: pve.version(),
                            lambda _r, err, hid=h.id: self._set_state(hid, "offline" if err else "online"))

    def start_demo(self) -> None:
        """The same program again, in demo mode, and this window closes — the demo then answers Claude in its place.
        Without it the demo was only `--demo` on a command line: hard to find on Windows, for anyone trying the app
        without a server, Anthropic's directory reviewers among them (01/12)."""
        from PySide6.QtCore import QProcess
        program, args = demo_command()
        self.connector.stop()  # (its socket free before the demo starts its own)
        if not QProcess.startDetached(program, args):
            self.connector.start()
            error(self, "Demo", "The demo could not be started.")
            return
        self.close()

    def _demo_claude_access(self) -> None:
        """The demo with Claude: turned on, with access set up on each pretend host, so Claude can try every tool on
        them — for anyone who has no Proxmox server, Anthropic's directory reviewers among them (30/11). Claude is
        told the hosts are pretend ones; a real Proxmox Controller already running answers instead."""
        from ..core import claude_access, claude_policy
        self.settings["claude"] = {"enabled": True}
        for h in self.hosts:
            secret, _ = claude_access.setup(self.make_client(h), claude_policy.host_switches(self.settings, h.id))
            self.connector.tokens.set(h.id, secret)

    def _set_state(self, host_id: str, state: str) -> None:
        if state:
            self.state[host_id] = state
            if state == "online":
                self._claude_tidy_host(host_id)

    def add_host(self, parent: QWidget | None = None) -> Host | None:
        dlg = HostDialog(parent or self, self.runner, self.make_client)
        if dlg.exec() != QDialog.DialogCode.Accepted or not dlg.result_host:
            return None
        self.hosts.append(dlg.result_host)
        self._save_hosts()
        self.show_host(dlg.result_host.id)
        self.notify(f"Added {dlg.result_host.name}")
        return dlg.result_host

    def edit_host(self, host: Host, parent: QWidget | None = None) -> Host | None:
        dlg = HostDialog(parent or self, self.runner, self.make_client, host)
        if dlg.exec() != QDialog.DialogCode.Accepted or not dlg.result_host:
            return None
        new = dlg.result_host
        self.hosts = [new if h.id == host.id else h for h in self.hosts]
        self._save_hosts()
        if host.id in self.views:
            self.views[host.id].set_host(new)
        if self.current_id == new.id:
            self.set_title(f"{new.name} — {APP_NAME}{' (demo)' if self.demo else ''}")
        self.notify(f"Saved {new.name}")
        return new

    def remove_host(self, host: Host, parent: QWidget | None = None) -> bool:
        if not confirm(parent or self, "Remove this host from the app?",
                       f"{host.name} ({host.address}) disappears from the app and its token is forgotten here. "
                       "Nothing changes on the host itself.", "Remove", destructive=True):
            return False
        self.hosts = [h for h in self.hosts if h.id != host.id]
        self.state.pop(host.id, None)
        view = self.views.pop(host.id, None)
        if view is not None:
            self.pages.removeWidget(view)
            view.deleteLater()
        self._save_hosts()
        self.show_host(self.current_id)
        return True

    def _save_hosts(self) -> None:
        if not self.demo:
            store.save_hosts(self.hosts)

    def remember_setup_disc(self, disc: dict) -> None:
        """A new VM's setup disc, made through the connector: kept until its host's page takes it away."""
        discs = self.settings.setdefault("setup_discs", [])
        discs.append(disc)
        setupdisc.retire_older(discs, disc)  # (an older one of the same number is a deleted VM's)
        self._save_settings()

    def awaiting_starts(self, host_id: str, vmid: int) -> list[dict]:
        """For the connector: the setup discs of a VM number whose first start has not come (copies: the kind of
        question, volid and drive) — the connector keeps the one the VM holds."""
        return [dict(e) for e in setupdisc.awaiting_starts(self.settings.get("setup_discs"), host_id, vmid)]

    def mark_booted(self, host_id: str, vmid: int, booted: bool = True, volid: str | None = None) -> None:
        setupdisc.mark_booted(self.settings.get("setup_discs"), host_id, vmid, booted, volid)
        self._save_settings()

    def _save_settings(self) -> None:
        if not self.demo:
            store.save_settings(self.settings)

    # -- misc --------------------------------------------------------------------------------------

    def notify(self, text: str) -> None:
        self.statusBar().showMessage(text, 6000)

    def show_help(self) -> None:
        if self.help_dialog is None:
            self.help_dialog = HelpDialog(self)
        self.help_dialog.show()
        self.help_dialog.raise_()
        self.help_dialog.activateWindow()

    def show_settings(self) -> None:
        SettingsDialog(self).exec()

    def show_claude(self) -> None:
        if self.claude_window is None:
            from .claude_window import ClaudeWindow
            self.claude_window = ClaudeWindow(self, self.connector, self.runner)
        else:
            self.claude_window.fill_hosts()
            self.claude_window.refresh()
        self.claude_window.show()
        self.claude_window.raise_()
        self.claude_window.activateWindow()

    def _claude_acted(self, host_id: str) -> None:
        """Claude changed something on a host: its page shows it at once."""
        view = self.views.get(host_id)
        if view is not None:
            view.details_at = 0.0
            view.refresh()

    def _claude_tidy(self) -> None:
        """Claude's role back to what the switches say at rest, on every host where it is set up: privileges lent
        to a request are not left behind if the app ended in the middle of one (a power cut), and what reading needs
        follows this version of the app."""
        for h in self.hosts:
            self._claude_tidy_host(h.id)

    def _claude_tidy_host(self, host_id: str) -> None:
        """Once a run of the app, per host — tried at the start and again each time the host is seen online until it
        worked: the computer is often up before the server, and a host still starting refuses it (measured 14/10:
        the app at 21:27:37, the host a minute later — the role stayed as it was, and nothing said so)."""
        from ..core import claude_policy
        h = next((h for h in self.hosts if h.id == host_id), None)
        if (self.demo or h is None or host_id in self.tidied or host_id in self.tidying
                or not self.connector.tokens.get(host_id)):
            return
        self.tidying.add(host_id)
        admin, switches, loans = self.make_client(h), claude_policy.host_switches(self.settings, host_id), \
            self.connector.loans

        def done(_r, err) -> None:
            self.tidying.discard(host_id)
            if err is None:
                self.tidied.add(host_id)

        self.runner.run(lambda: loans.tidy(host_id, admin, switches), done)

    def set_remember_place(self, on: bool) -> None:
        self.settings["remember_place"] = bool(on)
        self._save_settings()

    def set_console(self, how: str) -> None:
        self.settings["console"] = how
        self._save_settings()

    def set_refresh(self, seconds: int) -> None:
        self.settings["refresh_seconds"] = seconds
        self._save_settings()
        self._restart_timer()

    def _restart_timer(self) -> None:
        self.timer.start(int(self.settings["refresh_seconds"]) * 1000)

    def closeEvent(self, ev) -> None:
        geometry.remember(self, "main", self.settings, self._save_settings)
        self.timer.stop()
        self.ping_timer.stop()
        self.update_timer.stop()
        from ..core import recorder
        recorder.stop_all()  # every recording finished properly, so that its video plays
        self.runner.close()
        self.connector.stop()
        if self.help_dialog is not None:
            self.help_dialog.close()
        if self.claude_window is not None:
            self.claude_window.close()
        from . import console, graph_wall, guest_dialogs
        console.close_all()
        guest_dialogs.close_all_graphs()
        graph_wall.close_all()
        super().closeEvent(ev)

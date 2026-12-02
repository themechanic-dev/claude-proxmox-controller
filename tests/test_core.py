"""The Qt-free core: Wake-on-LAN, address and fingerprint handling, the API client against a local HTTPS
server that answers like Proxmox, settings storage and MAC discovery. No real Proxmox is touched."""

import base64
import hashlib
import io
import json
import os
import random
import re
import shutil
import socket
import ssl
import stat
import subprocess
import struct
import sys
import tempfile
import threading
import time
import unittest
import zlib
from pathlib import Path
from unittest import mock

from proxmox_controller.core import apt, ssh as sshmod
from proxmox_controller.core import (autostart, claude_access, claude_policy, connector_link, connector_tools, jobs,
                                     mcp, netinfo, screen, sounds, spice, startup, store, tasks, vault, vmhw, wol)
from proxmox_controller.core import claude_connect, ubuntu_releases, updates, web
from proxmox_controller.core import pve as T_pve
from proxmox_controller.core import (autoinstall, cloudseed, guestfiles, isofs, setupdisc, staticnet, timezones,
                                     vmspec, winsetup)
from proxmox_controller.core.des import encrypt_block, vnc_response
from proxmox_controller.core.fakevnc import FakeVncServer
from proxmox_controller.core.rfb import RfbClient, RfbError, qnum_from_evdev, qnum_from_windows
from proxmox_controller.core.websocket import WebSocket
from proxmox_controller.core.demo import DEMO_HOSTS, DemoPve
from proxmox_controller.core import pve as pve_mod
from proxmox_controller.core.pve import (CertificateMismatch, ConnectionFailed, Host, Pve, PveError, agent_enabled,
                                         fetch_fingerprint, format_fingerprint, guest_macs, normalize_fingerprint,
                                         split_address, storage_order, upload_name)

try:
    from tests.fake_server import FakePveServer, openssl_available
except ImportError:  # pragma: no cover
    openssl_available = lambda: False  # noqa: E731


class WolTest(unittest.TestCase):
    def test_mac_formats(self):
        for text in ("a0:b1:c2:d3:e4:f5", "A0-B1-C2-D3-E4-F5", "a0b1c2d3e4f5", " a0:b1:c2:d3:e4:f5 "):
            self.assertEqual(wol.normalize_mac(text), "a0:b1:c2:d3:e4:f5")
        for bad in ("a0:b1:c2:d3:e4", "zz:b1:c2:d3:e4:f5", "a0:b1-c2:d3:e4:f5", ""):
            with self.assertRaises(ValueError):
                wol.normalize_mac(bad)

    def test_mac_as_people_paste_it(self):
        # 30/11: a MAC pasted into Edit… was refused. Copied from web pages, chats, routers and terminals it comes in
        # other forms, with invisible characters, or inside the line it was copied from.
        for text in ("a0b1.c2d3.e4f5", "a0 b1 c2 d3 e4 f5", "​a0:b1:c2:d3:e4:f5﻿", "a0:b1:c2:d3:e4:f5\n",
                     "a0:b1:c2:d3:e4:f5 ", "MAC: A0-B1-C2-D3-E4-F5", "\tA0-B1-C2-D3-E4-F5\t",
                     "link/ether a0:b1:c2:d3:e4:f5 brd ff:ff:ff:ff:ff:ff", "ff:ff:ff:ff:ff:ff a0:b1:c2:d3:e4:f5"):
            self.assertEqual(wol.normalize_mac(text), "a0:b1:c2:d3:e4:f5", text)
        self.assertEqual(wol.normalize_mac("0:c:29:1:2:3"), "00:0c:29:01:02:03")  # as macOS's arp prints it
        for bad in ("a0:b1:c2:d3:e4:f5:07",  # 7 parts: not a MAC address, never its first 6
                    "2B:1E:01:0A:8C:97:D5:65:89:37:E5:74",  # a certificate fingerprint's start
                    "fe80::a0b1:c2ff:fed3:e4f5", "a0b1c2d3e4f5a6",  # IPv6, a longer hex run
                    "ff:ff:ff:ff:ff:ff", "00:00:00:00:00:00"):
            with self.assertRaises(ValueError, msg=bad):
                wol.normalize_mac(bad)

    def test_magic_packet(self):
        p = wol.magic_packet("a0:b1:c2:d3:e4:f5")
        self.assertEqual(len(p), 102)
        self.assertEqual(p[:6], b"\xff" * 6)
        self.assertEqual(p[6:12], bytes.fromhex("a0b1c2d3e4f5"))
        self.assertEqual(p[6:], bytes.fromhex("a0b1c2d3e4f5") * 16)

    def test_send_reaches_a_listener(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as rx:
            rx.bind(("127.0.0.1", 0))
            rx.settimeout(2)
            port = rx.getsockname()[1]
            self.assertEqual(wol.send("a0:b1:c2:d3:e4:f5", broadcast="127.0.0.1", ports=(port,), repeat=2), 2)
            self.assertEqual(rx.recv(200), wol.magic_packet("a0:b1:c2:d3:e4:f5"))


class AddressTest(unittest.TestCase):
    def test_split_address(self):
        self.assertEqual(split_address("192.168.1.10"), ("192.168.1.10", 8006))
        self.assertEqual(split_address("https://pve.lan:8443/"), ("pve.lan", 8443))
        self.assertEqual(split_address("[fd00::5]:8006"), ("fd00::5", 8006))
        self.assertEqual(split_address("fd00::5"), ("fd00::5", 8006))

    def test_fingerprint_forms(self):
        fp = format_fingerprint(b"hello")
        self.assertEqual(len(fp.split(":")), 32)
        self.assertEqual(normalize_fingerprint(fp.lower().replace(":", " ")), fp)


@unittest.skipUnless(openssl_available(), "needs the openssl command")
class ApiTest(unittest.TestCase):
    def setUp(self):
        self.srv = FakePveServer()
        self.fp = format_fingerprint(self.srv.cert_der)
        self.host = Host(id="h1", name="Test PVE", address=self.srv.address, token_id="root@pam!controller",
                         token_secret="secret", fingerprint=self.fp)
        self.pve = Pve(self.host, timeout=5)

    def tearDown(self):
        self.srv.close()

    def test_a_lost_answer_while_waiting_for_a_task_is_asked_for_again(self):
        fast = mock.patch.object(pve_mod, "TASK_RETRY_WAIT_S", 0.01)
        fast.start()
        self.addCleanup(fast.stop)
        upid = self.pve.guest_action("pve", "lxc", 102, "start")
        self.srv.drop = ["/status", "/status"]  # two answers lost on the way: the task goes on in Proxmox meanwhile
        self.assertEqual(self.pve.wait_task("pve", upid, timeout=5)["exitstatus"], "OK")
        self.assertEqual(self.srv.drop, [])
        lines = []  # the log's reads too
        upid = self.pve.guest_action("pve", "lxc", 102, "shutdown")
        self.srv.drop = ["/log"]
        self.pve.wait_task("pve", upid, timeout=5, poll=0.05, on_log=lines.append)
        self.assertEqual(self.srv.drop, [])
        # lost every time: it gives up after TASK_READ_TRIES reads, as a connection error
        self.srv.drop = ["/status"] * pve_mod.TASK_READ_TRIES
        before = len(self.srv.requests)
        with self.assertRaises(ConnectionFailed):
            self.pve.wait_task("pve", upid, timeout=5)
        self.assertEqual(len(self.srv.requests) - before, pve_mod.TASK_READ_TRIES)
        # what the API answers is not asked again: an unknown task is one request, and the error goes up at once
        before = len(self.srv.requests)
        with self.assertRaises(PveError) as e:
            self.pve.wait_task("pve", "UPID:pve:00000000:00000000:00000000:qmstart:999:root@pam:", timeout=5)
        self.assertNotIsInstance(e.exception, ConnectionFailed)
        self.assertEqual(len(self.srv.requests) - before, 1)

    def test_fetch_fingerprint_matches_certificate(self):
        self.assertEqual(fetch_fingerprint(self.srv.address), self.fp)

    def test_wrong_certificate_sends_nothing(self):
        self.host.fingerprint = "00:" * 31 + "00"
        with self.assertRaises(CertificateMismatch):
            self.pve.version()
        self.assertEqual(self.srv.requests, [])  # the token never left this computer

    def test_unconfirmed_certificate_refused(self):
        self.host.fingerprint = ""
        with self.assertRaises(PveError):
            self.pve.version()

    def test_version_nodes_guests(self):
        self.assertEqual(self.pve.version()["release"], "9.2")
        self.assertEqual(self.pve.nodes()[0]["node"], "pve")
        guests = {g["vmid"]: g for g in self.pve.guests()}
        self.assertEqual(guests[100]["name"], "pihole")
        self.assertEqual(guests[200]["type"], "qemu")
        self.assertEqual(self.srv.requests[0][2], "PVEAPIToken=root@pam!controller=secret")

    def test_guest_action_and_task(self):
        upid = self.pve.guest_action("pve", "lxc", 102, "start")
        self.assertTrue(upid.startswith("UPID:pve:"))
        self.assertEqual(self.pve.wait_task("pve", upid, timeout=5)["exitstatus"], "OK")
        self.assertTrue(self.srv.requests[-1][1].startswith("/nodes/pve/tasks/UPID:"))  # encoded, decoded intact
        status = {g["vmid"]: g["status"] for g in self.pve.guests()}
        self.assertEqual(status[102], "running")
        with self.assertRaises(ValueError):
            self.pve.guest_action("pve", "lxc", 102, "explode")

    def test_config_resize_and_ips(self):
        self.pve.update_config("pve", "lxc", 102, {"cores": 2, "memory": 2048, "onboot": True})
        cfg = self.pve.guest_config("pve", "lxc", 102)
        self.assertEqual((cfg["cores"], cfg["memory"], cfg["onboot"]), (2, 2048, 1))
        self.pve.resize_disk("pve", "lxc", 102, "rootfs", 4)
        self.assertIn("size=12G", self.pve.guest_config("pve", "lxc", 102)["rootfs"])
        with self.assertRaises(ValueError):
            self.pve.resize_disk("pve", "lxc", 102, "rootfs", 0)
        self.assertEqual(self.pve.interfaces("pve", "lxc", 100), ["192.0.2.10"])
        self.assertEqual(self.pve.interfaces("pve", "qemu", 201), ["192.0.2.21"])
        self.assertEqual(self.pve.interfaces("pve", "lxc", 102), [])  # stopped: unknown, not an error

    def test_create_container_flow(self):
        node = "pve"
        self.assertIn("vmbr0", self.pve.bridges(node))
        vmid = self.pve.next_id()
        self.assertEqual(vmid, 103)
        app = next(a for a in self.pve.appliances(node) if a["os"] == "alpine")
        self.pve.wait_task(node, self.pve.download_template(node, "local", app["template"]), timeout=5)
        volids = [t["volid"] for t in self.pve.templates(node)]
        self.assertIn(f"local:vztmpl/{app['template']}", volids)
        upid = self.pve.create_container(node, {"vmid": vmid, "hostname": "new-box", "ostemplate": volids[0],
                                                "cores": 2, "memory": 1024, "swap": 512, "rootfs": "local-lvm:8",
                                                "net0": "name=eth0,bridge=vmbr0,ip=dhcp", "unprivileged": True,
                                                "start": True})
        self.pve.wait_task(node, upid, timeout=5)
        new = {g["vmid"]: g for g in self.pve.guests()}[vmid]
        self.assertEqual((new["name"], new["status"], new["maxcpu"]), ("new-box", "running", 2))

    def test_snapshots(self):
        self.assertEqual([s["name"] for s in self.pve.snapshots("pve", "lxc", 101)], ["before-upgrade"])
        self.pve.create_snapshot("pve", "lxc", 101, "today", "before a change")
        self.assertEqual(len(self.pve.snapshots("pve", "lxc", 101)), 2)
        self.pve.rollback_snapshot("pve", "lxc", 101, "today")
        self.pve.delete_snapshot("pve", "lxc", 101, "today")
        self.assertEqual(len(self.pve.snapshots("pve", "lxc", 101)), 1)

    def test_isos_download_and_upload(self):
        self.assertEqual([i["volid"] for i in self.pve.isos("pve")], ["local:iso/ubuntu-24.04.1-live-server-amd64.iso"])
        self.pve.wait_task("pve", self.pve.download_url("pve", "local", "https://example.org/d12.iso", "debian-12.iso"),
                           timeout=5)
        with self.assertRaises(PveError) as ctx:  # Proxmox never overwrites a file
            self.pve.download_url("pve", "local", "https://example.org/d12.iso", "debian-12.iso")
        self.assertIn("refusing", str(ctx.exception))
        size = 3 * 65536 + 123
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "Win 11 (24H2).iso")
            with open(path, "wb") as fh:
                fh.write(os.urandom(size))
            seen = []
            upid = self.pve.upload("pve", "local", path, progress=lambda sent, total: seen.append((sent, total)),
                                   chunk=65536)
        self.pve.wait_task("pve", upid, timeout=5)
        self.assertEqual(self.srv.cluster.uploaded, {"Win_11__24H2_.iso": size})  # every byte arrived
        self.assertEqual(seen, [(65536, size), (131072, size), (196608, size), (size, size)])
        self.assertIn("local:iso/Win_11__24H2_.iso", [i["volid"] for i in self.pve.isos("pve")])
        with self.assertRaises(ValueError):
            upload_name("/home/me/notes.txt")

    def test_upload_cancelled_or_wrong_certificate(self):
        with tempfile.TemporaryDirectory() as d:  # (not NamedTemporaryFile: Windows will not open that one twice)
            path = os.path.join(d, "image.iso")
            with open(path, "wb") as fh:
                fh.write(b"x" * 300_000)
            with self.assertRaises(PveError) as ctx:
                self.pve.upload("pve", "local", path, cancelled=lambda: True)
            self.assertIn("cancelled", str(ctx.exception))
            self.assertEqual(self.srv.cluster.uploaded, {})
            sent_before = len(self.srv.requests)
            self.host.fingerprint = "00:" * 31 + "00"
            with self.assertRaises(CertificateMismatch):
                self.pve.upload("pve", "local", path)
            self.assertEqual(len(self.srv.requests), sent_before)  # not a byte, not the token

    def test_create_and_clone_vm(self):
        iso = "local:iso/ubuntu-24.04.1-live-server-amd64.iso"
        params = {"vmid": 103, "name": "web", "ostype": "l26", "cores": 2, "memory": 2048,
                  "scsihw": "virtio-scsi-single", "scsi0": "local-lvm:32,iothread=1,discard=on",
                  "ide2": f"{iso},media=cdrom", "net0": "virtio,bridge=vmbr0,firewall=1",
                  "boot": "order=scsi0;ide2;net0", "agent": "1", "start": True}
        self.pve.wait_task("pve", self.pve.create_vm("pve", params), timeout=5)
        cfg = self.pve.guest_config("pve", "qemu", 103)
        self.assertIn("size=32G", cfg["scsi0"])
        self.assertTrue(agent_enabled(cfg))
        self.assertEqual({g["vmid"]: g["status"] for g in self.pve.guests()}[103], "running")
        with self.assertRaises(PveError):  # an ISO that is not there
            self.pve.create_vm("pve", {**params, "vmid": 104, "ide2": "local:iso/nope.iso,media=cdrom"})
        self.srv.cluster.guests[103]["template"] = 1
        self.pve.wait_task("pve", self.pve.clone_vm("pve", 103, 104, "web-2", full=True, storage="local-lvm"),
                           timeout=5)
        new = {g["vmid"]: g for g in self.pve.guests()}[104]
        self.assertEqual((new["name"], new["status"], new["template"]), ("web-2", "stopped", 0))

    def test_vnc_console_through_the_api(self):
        ws, password = self.pve.open_vnc("pve", "qemu", 201)  # vncproxy, then the WebSocket upgrade
        self.assertEqual(len(password), 8)  # generate-password: not the ticket
        client = RfbClient(ws, password)
        self.assertEqual(client.handshake()[:2], (80, 60))
        self.assertEqual(client.next_update()[0][:5], ("raw", 0, 0, 80, 60))
        self.assertTrue(client.ext_keys)  # QEMU takes physical key codes
        client.key(True, 0x61, 0x1E)
        client.key(False, 0x61, 0x1E)
        client.next_update()
        self.assertEqual(self.srv.consoles[0].keys[0], ("qnum", True, 0x61, 0x1E))
        ws.close()
        upgrade = [r for r in self.srv.requests if r[1].endswith("/vncwebsocket")][0]
        self.assertEqual(upgrade[2], "PVEAPIToken=root@pam!controller=secret")  # the token, not a browser login

    def test_container_console_and_refusals(self):
        ws, password = self.pve.open_vnc("pve", "lxc", 100)
        self.assertTrue(password.startswith("PVEVNC:"))  # containers: the ticket is the password
        client = RfbClient(ws, password)
        client.handshake()
        client.next_update()
        self.assertFalse(client.ext_keys)  # vncterm: key symbols
        ws.close()
        with self.assertRaises(PveError):
            self.pve.open_vnc("pve", "lxc", 102)  # stopped
        self.srv.cluster.token = "root@pam!controller=other"  # the token stops working between the two steps
        with self.assertRaises(PveError):
            self.pve.open_vnc("pve", "qemu", 201)

    def test_spice(self):
        self.assertTrue(self.pve.has_spice("pve", 201))
        self.assertFalse(self.pve.has_spice("pve", 200))  # stopped
        cfg = self.pve.spice_config("pve", 201)
        self.assertEqual((cfg["type"], cfg["proxy"]), ("spice", f"http://{self.host.hostname}:3128"))
        text = spice.vv_text(cfg)
        self.assertTrue(text.startswith("[virt-viewer]\n"))
        self.assertIn("delete-this-file=1", text)
        self.assertIn("ca=-----BEGIN CERTIFICATE-----\\n", text)  # kept on one line, as Proxmox sends it

    def test_usb_devices_and_pending(self):
        self.assertEqual([vmhw.usb_id(d) for d in self.pve.usb_devices("pve")], ["0781:5581", "046d:c52b"])  # no hub
        self.pve.update_config("pve", "qemu", 201, {"audio0": "device=ich9-intel-hda,driver=spice",
                                                     "usb0": "host=046d:c52b"})
        self.assertEqual(self.pve.pending("pve", 201), ["audio0"])  # running: the sound card waits for a restart
        cfg = self.pve.guest_config("pve", "qemu", 201)
        self.assertEqual((cfg["audio0"], cfg["usb0"]), ("device=ich9-intel-hda,driver=spice", "host=046d:c52b"))
        self.pve.wait_task("pve", self.pve.guest_action("pve", "qemu", 201, "reboot"), timeout=5)
        self.assertEqual(self.pve.pending("pve", 201), [])
        self.pve.update_config("pve", "qemu", 201, {"delete": "audio0,usb0"})
        cfg = self.pve.guest_config("pve", "qemu", 201)
        self.assertNotIn("audio0", cfg)
        self.assertNotIn("usb0", cfg)

    def test_backups(self):
        old = self.pve.backups("pve", 101)
        self.assertEqual(len(old), 2)
        self.assertGreater(old[0]["ctime"], old[1]["ctime"])  # newest first
        self.assertEqual([b["protected"] for b in old], [0, 1])
        lines = []
        upid = self.pve.backup_now("pve", 201, "local", "snapshot", "zstd", "{{guestname}} weekly", protected=True)
        self.pve.wait_task("pve", upid, timeout=5, poll=0.05, on_log=lines.append)
        self.assertTrue(any("50%" in ln for ln in lines))
        self.assertEqual(lines[-1], "INFO: Backup job finished successfully")  # the last line is not missed
        new = self.pve.backups("pve", 201)[0]
        self.assertEqual((new["notes"], new["protected"]), ("ubuntu-desktop weekly", 1))
        with self.assertRaises(PveError):  # running: cannot be replaced
            self.pve.restore("pve", "qemu", 201, new["volid"], replace=True)
        self.pve.wait_task("pve", self.pve.restore("pve", "qemu", 205, new["volid"]), timeout=5)  # as a new VM
        self.assertEqual({g["vmid"]: g["name"] for g in self.pve.guests()}[205], "ubuntu-desktop")
        with self.assertRaises(PveError):  # protected
            self.pve.delete_backup("pve", "local", new["volid"])
        self.pve.protect_backup("pve", "local", new["volid"], False)
        self.pve.wait_task("pve", self.pve.delete_backup("pve", "local", new["volid"]), timeout=5)
        self.assertEqual(self.pve.backups("pve", 201), [])
        with self.assertRaises(ValueError):
            self.pve.backup_now("pve", 201, "local", mode="hibernate")

    def test_package_sources_over_https(self):
        """Through the real request path: Proxmox's parameter is called "path", like post()'s own argument (it broke)."""
        self.pve.change_repository("pve", "/etc/apt/sources.list.d/pve-enterprise.sources", 0, False)
        self.assertEqual(self.srv.cluster.repo_files[1]["repositories"][0]["Enabled"], 0)
        self.pve.add_repository("pve", "no-subscription")
        self.assertTrue(self.srv.cluster._repos_on("download.proxmox.com/debian/pve"))
        std = {r["handle"]: r.get("status") for r in self.pve.apt_repositories("pve")["standard-repos"]}
        self.assertEqual((std["enterprise"], std["no-subscription"], std.get("test")), (0, 1, None))

    def test_backups_of_deleted_guests(self):
        self.assertEqual(self.pve.deleted_guests_backups(), [])  # every backup's guest exists
        c = self.srv.cluster
        c.backups.append(c._backup_entry(c.guests[102], "local", time.time() - 60, "test-box", False))
        del c.guests[102]
        self.assertEqual([(b["vmid"], b["node"]) for b in self.pve.deleted_guests_backups()], [(102, "pve")])
        self.pve.wait_task("pve", self.pve.restore("pve", "lxc", 102, c.backups[-1]["volid"], unique=False), timeout=5)
        self.assertNotIn("unique", c.restored_with)  # its old MAC addresses kept
        self.assertEqual(self.pve.deleted_guests_backups(), [])  # it exists again
        self.pve.wait_task("pve", self.pve.restore("pve", "lxc", 150, c.backups[-1]["volid"]), timeout=5)
        self.assertEqual(c.restored_with["unique"], "1")  # a copy beside it: new addresses, as before

    def test_delete_backups_skips_protected_and_goes_on_after_a_failure(self):
        old = self.pve.backups("pve", 101)  # one plain, one protected
        gone = {"volid": "local:backup/vzdump-lxc-101-2020_01_01-00_00_00.tar.zst", "storage": "local"}
        failed = self.pve.delete_backups("pve", [gone] + old)
        self.assertEqual([b["volid"] for b, _ in failed], [gone["volid"]])
        self.assertIn("does not exist", failed[0][1])
        self.assertEqual([b["protected"] for b in self.pve.backups("pve", 101)], [1])

    def test_backup_jobs(self):
        self.assertEqual([j["id"] for j in self.pve.backup_jobs()], ["backup-nightly"])
        self.assertEqual(sorted(g["vmid"] for g in self.pve.not_backed_up()), [102, 200, 201])
        self.pve.create_backup_job({"schedule": "sat,sun 02:00", "storage": "local", "all": True, "exclude": "102",
                                    "mode": "snapshot", "enabled": True})
        self.assertEqual([g["vmid"] for g in self.pve.not_backed_up()], [102])
        new = next(j for j in self.pve.backup_jobs() if j["id"] != "backup-nightly")
        self.pve.update_backup_job(new["id"], {"enabled": False, "delete": "exclude"})
        changed = next(j for j in self.pve.backup_jobs() if j["id"] == new["id"])
        self.assertEqual((changed["enabled"], "exclude" in changed), (0, False))
        self.pve.delete_backup_job(new["id"])
        self.assertEqual(len(self.pve.backup_jobs()), 1)
        lines = []
        upid = self.pve.run_job_now("pve", self.pve.backup_jobs()[0])  # both of its guests, in one task
        self.pve.wait_task("pve", upid, timeout=5, poll=0.05, on_log=lines.append)
        self.assertEqual(sum("Backup job finished" in ln for ln in lines), 2)
        self.assertEqual(len(self.pve.backups("pve", 100)), 1)

    def test_bulk_start_shutdown_and_tasks(self):
        c = self.srv.cluster
        self.pve.update_config("pve", "lxc", 102, {"startup": "order=1"})
        lines = []
        upid = self.pve.start_all("pve", [200, 102])
        self.pve.wait_task("pve", upid, timeout=5, poll=0.05, on_log=lines.append)
        self.assertEqual(lines, ["Starting CT 102", "Starting VM 200", "TASK OK"])  # boot order, not the order asked
        self.assertEqual(c.last_bulk, {"vms": "200,102", "force": "1"})  # force: also those without Start at boot
        lines = []
        upid = self.pve.stop_all("pve", [100, 102, 200], timeout=60, force_stop=False)
        self.pve.wait_task("pve", upid, timeout=5, poll=0.05, on_log=lines.append)
        self.assertEqual(lines[:3], ["Stopping VM 200", "Stopping CT 100", "Stopping CT 102"])  # the reverse
        self.assertEqual((c.last_bulk["timeout"], c.last_bulk["force-stop"]), ("60", "0"))
        self.assertEqual({g["vmid"]: g["status"] for g in self.pve.guests()}[102], "stopped")
        listed = self.pve.tasks("pve", limit=10)
        self.assertEqual([t["type"] for t in listed[:2]], ["stopall", "startall"])  # newest first
        running = c.long_task("vzdump", 101, ["INFO: starting new backup job"])
        self.assertNotIn(running, [t["upid"] for t in c.list_tasks({}, "pve")])  # Proxmox's default leaves it out…
        task = next(t for t in self.pve.tasks("pve") if t["upid"] == running)  # …the app asks for it
        self.assertTrue(tasks.running(task))
        self.pve.stop_task("pve", running)
        self.assertEqual(self.srv.requests[-1][:2], ("DELETE", f"/nodes/pve/tasks/{running}"))  # encoded, intact
        with self.assertRaises(PveError) as ctx:
            self.pve.wait_task("pve", running, timeout=5)
        self.assertIn("interrupted by signal", str(ctx.exception))

    def test_errors_are_worded(self):
        with self.assertRaises(PveError) as ctx:
            self.pve.delete_guest("pve", "lxc", 100)  # running
        self.assertIn("stop it first", str(ctx.exception))
        self.srv.cluster.forbidden.add(r"POST /nodes/pve/lxc/\d+/status/.*")
        with self.assertRaises(PveError) as ctx:
            self.pve.guest_action("pve", "lxc", 100, "stop")
        self.assertEqual(ctx.exception.status, 403)
        self.assertIn("not allowed", str(ctx.exception))
        self.host.token_secret = "wrong"
        with self.assertRaises(PveError) as ctx:
            self.pve.version()
        self.assertIn("refused the API token", str(ctx.exception))

    def test_unreachable_host(self):
        dead = Host(id="x", name="Dead", address="127.0.0.1:1", fingerprint=self.fp)
        with self.assertRaises(PveError) as ctx:
            Pve(dead, timeout=2).version()
        self.assertIn("Could not reach", str(ctx.exception))


class DemoTest(unittest.TestCase):
    def test_demo_answers_like_the_api(self):
        pve = DemoPve(DEMO_HOSTS[0])
        self.assertTrue(pve.guests())
        upid = pve.guest_action("pve", "qemu", 200, "start")
        self.assertEqual(pve.wait_task("pve", upid)["exitstatus"], "OK")
        self.assertIn("console=kvm", pve.console_url("pve", "qemu", 200))


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.tmp.name, "APPDATA": self.tmp.name})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_hosts_roundtrip_secrets_apart(self):
        h = Host(id=store.new_host_id(), name="Home", address="192.168.1.10", token_id="root@pam!c",
                 token_secret="s3cret", fingerprint="AB:CD", mac="a0:b1:c2:d3:e4:f5")
        store.save_hosts([h])
        folder = store.config_dir()
        hosts_text = (folder / "hosts.json").read_text()
        self.assertNotIn("s3cret", hosts_text)
        self.assertEqual(json.loads((folder / "secrets.json").read_text())["tokens"][h.id], "s3cret")
        if os.name == "posix":  # (Windows: %APPDATA% is the user's own already)
            for name in ("hosts.json", "secrets.json"):
                self.assertEqual(stat.S_IMODE(os.stat(folder / name).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(folder).st_mode), 0o700)
        again = store.load_hosts()
        self.assertEqual(again, [h])

    @unittest.skipUnless(sys.platform.startswith("linux"), "names an fsync'd file through /proc")
    def test_writes_survive_a_power_cut(self):
        synced = []
        real_fsync = os.fsync
        with mock.patch.object(store.os, "fsync", lambda fd: (synced.append(os.path.realpath(f"/proc/self/fd/{fd}")),
                                                              real_fsync(fd))):
            store.save_settings(dict(store.SETTINGS_DEFAULTS))
        folder = os.path.realpath(store.config_dir())
        self.assertEqual(synced, [os.path.join(folder, "settings.tmp"), folder])  # the data, then the rename
        self.assertFalse(os.path.exists(os.path.join(folder, "settings.tmp")))
        order = []
        with mock.patch.object(store, "_write_private", lambda path, payload: order.append(path.name)):
            store.save_hosts([])
        self.assertEqual(order, ["secrets.json", "hosts.json"])  # never a host without its token secret

    def test_settings_keep_true_and_false(self):
        store.save_settings({**store.SETTINGS_DEFAULTS, "hide_stopped": True, "refresh_seconds": 30})
        cfg = store.load_settings()
        self.assertEqual((cfg["hide_stopped"], cfg["refresh_seconds"]), (True, 30))
        (store.config_dir() / "settings.json").write_text('{"hide_stopped": 1, "refresh_seconds": true}')
        cfg = store.load_settings()
        self.assertEqual((cfg["hide_stopped"], cfg["refresh_seconds"]), (False, 10))  # wrong types: defaults

    def test_settings_are_a_copy_of_the_defaults(self):
        """What the app fills into its settings (a window's place, Claude's switches) never goes into the defaults —
        which a demo opened later starts from (01/12: the demo opened with a size another window had saved)."""
        for _ in range(2):
            cfg = store.load_settings()  # (no file yet: the defaults)
            cfg["geometry"]["main"] = "AAAA"
            cfg["claude"]["enabled"] = True
        self.assertEqual((store.SETTINGS_DEFAULTS["geometry"], store.SETTINGS_DEFAULTS["claude"]), ({}, {}))

    def test_broken_files_are_ignored(self):
        folder = store.config_dir()
        folder.mkdir(parents=True)
        (folder / "hosts.json").write_text('{"hosts": [{"name": "no id"}, 5, {"id": "a", "address": "x"}]}')
        self.assertEqual([h.id for h in store.load_hosts()], ["a"])
        (folder / "settings.json").write_text('{"refresh_seconds": 7}')
        self.assertEqual(store.load_settings()["refresh_seconds"], 10)


class VaultTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.tmp.name, "APPDATA": self.tmp.name})
        self.env.start()
        store.lock_session()

    def tearDown(self):
        store.lock_session()  # the key must not outlive the test
        self.env.stop()
        self.tmp.cleanup()

    def test_seal_and_open(self):
        key = vault.derive("correct horse", n=1 << 10)  # a small cost: the test is about the format, not the strength
        blob = vault.seal({"tokens": {"h": "s3cret"}}, key)
        self.assertTrue(vault.is_locked(blob))
        self.assertNotIn("s3cret", json.dumps(blob))
        self.assertEqual(vault.open_with(blob, "correct horse")[0], {"tokens": {"h": "s3cret"}})
        self.assertNotEqual(blob["locked"]["nonce"], vault.seal({}, key)["locked"]["nonce"])  # never reused
        with self.assertRaises(vault.WrongPassword):
            vault.open_with(blob, "wrong horse")
        data = bytearray(base64.b64decode(blob["locked"]["data"]))
        data[0] ^= 1  # one bit changed on disk
        bad = {"locked": dict(blob["locked"], data=base64.b64encode(bytes(data)).decode())}
        with self.assertRaises(vault.WrongPassword):
            vault.open_with(bad, "correct horse")
        self.assertEqual((vault.KDF["n"], vault.KDF["r"]), (1 << 17, 8))  # what real passwords get

    def test_lock_the_store(self):
        h = Host(id="h1", name="Home", address="192.168.1.10", token_id="root@pam!c", token_secret="s3cret",
                 fingerprint="AB:CD")
        store.save_hosts([h])
        store.save_claude_token("h1", "claude-secret")
        self.assertEqual(store.secrets_state(), "plain")
        with mock.patch.object(vault, "KDF", {"n": 1 << 10, "r": 8, "p": 1}):  # quick, for the test
            with self.assertRaises(ValueError):
                store.set_password("")  # any password, but one
            store.set_password("x")  # however short
            store.set_password("correct horse")
            raw = (store.config_dir() / "secrets.json").read_text()
            self.assertEqual(store.secrets_state(), "locked")
            self.assertNotIn("s3cret", raw)
            self.assertNotIn("claude-secret", raw)
            self.assertEqual(store.load_hosts()[0].token_secret, "s3cret")  # this run keeps the key
            store.lock_session()  # the next start
            self.assertEqual(store.load_hosts()[0].token_secret, "")  # the host, but not its token
            self.assertEqual(store.claude_token("h1"), "")
            with self.assertRaises(store.Locked):
                store.save_hosts([h])  # never overwritten with nothing
            with self.assertRaises(vault.WrongPassword):
                store.unlock("wrong horse")
            store.unlock("correct horse")
            self.assertEqual((store.load_hosts()[0].token_secret, store.claude_token("h1")),
                             ("s3cret", "claude-secret"))
            store.save_hosts([h])  # saved again: still locked, Claude's token kept
            self.assertEqual(store.secrets_state(), "locked")
            self.assertEqual(store.claude_token("h1"), "claude-secret")
            store.save_hosts([])  # the host removed: its Claude token goes with it
            store.save_hosts([h])
            self.assertEqual(store.claude_token("h1"), "")
            with self.assertRaises(vault.WrongPassword):
                store.remove_password("wrong horse")
            store.remove_password("correct horse")
            self.assertEqual(store.secrets_state(), "plain")
            self.assertEqual(store.load_hosts()[0].token_secret, "s3cret")
            store.set_password("correct horse")
            store.forget_secrets()  # a forgotten password
            self.assertEqual((store.secrets_state(), store.load_hosts()[0].token_secret), ("none", ""))



class BridgeEncodingTest(unittest.TestCase):
    """MCP talks UTF-8 a line at a time, whatever the computer's code page: on Windows the bridge's pipes came in
    cp1252 — the — of the tools' descriptions went out as the byte 0x97 (measured with the built program)."""

    def test_bridge_speaks_utf8_whatever_the_code_page(self):
        messages = [{"jsonrpc": "2.0", "id": 1, "method": "initialize",
                     "params": {"protocolVersion": "2025-06-18", "clientInfo": {"name": "Δοκιμή"}}},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
        raw_in = io.BytesIO("".join(json.dumps(m, ensure_ascii=False) + "\n" for m in messages).encode("utf-8"))
        raw_out = io.BytesIO()
        stdin = io.TextIOWrapper(raw_in, encoding="cp1252")  # as Windows gives a program's pipes
        stdout = io.TextIOWrapper(raw_out, encoding="cp1252", newline="\r\n", write_through=True)
        with mock.patch.object(mcp.sys, "stdin", stdin), mock.patch.object(mcp.sys, "stdout", stdout):
            mcp.main()
        data = raw_out.getvalue()
        text = data.decode("utf-8")  # strict: every byte is UTF-8
        self.assertIn("\u2014".encode("utf-8"), data)  # the dash in the descriptions, as UTF-8
        self.assertNotIn(b"\r\n", data)  # a message a line, ended by \n alone
        answers = [json.loads(line) for line in text.splitlines()]
        self.assertEqual([a["id"] for a in answers], [1, 2])
        self.assertEqual(len(answers[1]["result"]["tools"]), len(connector_tools.TOOLS) + 1)  # + wait_for_request

    def test_askpass_gives_the_passwords_own_bytes(self):
        from proxmox_controller.core import claude_connect
        password = "κωδικός—1 & ^%"
        done = subprocess.run([*claude_connect.bridge_command(), "--askpass"], capture_output=True, timeout=60,
                              env={**os.environ, "PROXMOX_CONTROLLER_SSH_SECRET": password})
        self.assertEqual(done.stdout.rstrip(b"\r\n"), password.encode("utf-8"))


class McpBridgeTest(unittest.TestCase):
    """The bridge Claude starts: MCP over stdin/stdout, every request handed to the app (here a recorder)."""

    def talk(self, messages, call):
        out = io.StringIO()
        bridge = mcp.Bridge(out=out, call=call)
        mcp.serve([json.dumps(m) if isinstance(m, dict) else m for m in messages], bridge)
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def test_handshake_tools_and_calls(self):
        seen = []

        def call(message, timeout=600):
            seen.append(message)
            return {"result": {"content": [{"type": "text", "text": "fine"}], "isError": False}}

        out = self.talk([
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "claude-code"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "list_guests", "arguments": {"host": "h1"}}},
            {"jsonrpc": "2.0", "id": 4, "method": "nope"},
            "not json",
            {"jsonrpc": "2.0", "id": 5, "method": "ping"}], call)
        by_id = {m.get("id"): m for m in out}
        init = by_id[1]["result"]
        self.assertEqual(init["protocolVersion"], "2025-06-18")
        self.assertEqual(init["serverInfo"]["name"], "proxmox-controller")
        self.assertIn("list_hosts", init["instructions"])
        tools = {t["name"]: t for t in by_id[2]["result"]["tools"]}
        self.assertEqual(len(tools), len(connector_tools.TOOLS) + 1)
        self.assertEqual(tools["wait_for_request"]["inputSchema"]["required"], ["request"])  # the bridge's own
        self.assertNotIn("reason", tools["wait_for_request"]["inputSchema"]["properties"])
        self.assertIn("wait_for_request", init["instructions"])
        self.assertTrue(tools["list_guests"]["annotations"]["readOnlyHint"])
        self.assertTrue(tools["delete_guest"]["annotations"]["destructiveHint"])
        # Anthropic's directory asks every tool for a title, readOnlyHint and destructiveHint, and names ≤ 64 (30/11)
        self.assertEqual(set(mcp.ANNOTATIONS), set(connector_tools.TOOLS))  # a new tool is decided, not guessed
        for name, t in tools.items():
            a = t["annotations"]
            self.assertTrue(t["title"] and a["title"] == t["title"] and len(name) <= 64, name)
            self.assertIsInstance(a["readOnlyHint"], bool)
            self.assertIsInstance(a["destructiveHint"], bool)
            self.assertFalse(a["readOnlyHint"] and a["destructiveHint"], name)
            if name in connector_tools.TOOLS and connector_tools.TOOLS[name].kind in ("destroy", "host"):
                self.assertTrue(a["destructiveHint"], name)
            if name in connector_tools.TOOLS and connector_tools.TOOLS[name].kind == "read":
                self.assertTrue(a["readOnlyHint"], name)
        self.assertTrue(tools["console_screenshot"]["annotations"]["readOnlyHint"])  # it only looks
        self.assertTrue(tools["console_send"]["annotations"]["destructiveHint"])  # typing may do anything
        self.assertFalse(tools["create_vm"]["annotations"]["destructiveHint"])  # a new VM only adds
        self.assertIn("reason", tools["guest_power"]["inputSchema"]["required"])  # every non-read request says why
        self.assertNotIn("reason", tools["list_guests"]["inputSchema"]["properties"])
        self.assertEqual(by_id[3]["result"]["content"][0]["text"], "fine")
        self.assertEqual((seen[0]["tool"], seen[0]["args"], seen[0]["client"]), ("list_guests", {"host": "h1"},
                                                                                "claude-code"))
        self.assertEqual(by_id[4]["error"]["code"], -32601)
        self.assertEqual(by_id[None]["error"]["code"], -32700)
        self.assertEqual(by_id[5]["result"], {})
        newest = self.talk([{"jsonrpc": "2.0", "id": 1, "method": "initialize",
                             "params": {"protocolVersion": "1999-01-01"}}], call)
        self.assertEqual(newest[0]["result"]["protocolVersion"], mcp.PROTOCOLS[0])  # one it does not know: the newest

    def test_app_not_running_and_cancel(self):
        def closed(message, timeout=600):
            raise connector_link.AppNotRunning("no")

        out = self.talk([{"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                          "params": {"name": "list_hosts", "arguments": {}}}], closed)
        self.assertTrue(out[0]["result"]["isError"])
        self.assertIn("not running", out[0]["result"]["content"][0]["text"])
        seen, release = [], threading.Event()

        def slow(message, timeout=600):
            seen.append(message)
            if "cancel" in message:
                release.set()
                return {"result": {}}
            release.wait(5)
            return {"error": "Cancelled before the user answered."}

        out = io.StringIO()
        bridge = mcp.Bridge(out=out, call=slow)
        with mock.patch.object(mcp, "PROGRESS_EVERY_S", 0.05):
            bridge.handle({"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                           "params": {"name": "guest_power", "arguments": {}, "_meta": {"progressToken": "p1"}}})
            time.sleep(0.2)  # long enough for a few progress notes
            bridge.handle({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 9}})
            for t in bridge.threads:
                t.join(5)
        lines = [json.loads(x) for x in out.getvalue().splitlines()]
        self.assertEqual(seen[1], {"cancel": seen[0]["key"]})  # the app hears which request was given up
        progress = [m for m in lines if m.get("method") == "notifications/progress"]
        self.assertTrue(progress and progress[0]["params"]["progressToken"] == "p1")
        self.assertEqual([p["params"]["progress"] for p in progress], list(range(1, len(progress) + 1)))
        self.assertIn("Cancelled", lines[-1]["result"]["content"][0]["text"])


    def test_waiting_answered_before_the_clients_limit(self):
        # Claude's desktop app gives up on a request at 60 s (26/10), the approval window gives the user two minutes:
        # still going after ANSWER_BY_S, the request is answered "waiting", and wait_for_request gives its answer
        seen, release = [], threading.Event()

        def app(message, timeout=600):
            seen.append(message)
            if "cancel" in message:
                return {"result": {}}
            release.wait(5)
            return {"result": {"content": [{"type": "text", "text": "VM 109 made"}], "isError": False}}

        out = io.StringIO()
        bridge = mcp.Bridge(out=out, call=app)

        def ask(mid, name, arguments):
            bridge.handle({"jsonrpc": "2.0", "id": mid, "method": "tools/call",
                           "params": {"name": name, "arguments": arguments}})
            bridge.threads[-1].join(5)
            answer = [json.loads(x) for x in out.getvalue().splitlines() if json.loads(x).get("id") == mid]
            return answer[0]["result"]

        with mock.patch.object(mcp, "ANSWER_BY_S", 0.1):
            first = ask(1, "create_cloud_vm", {"host": "h1", "name": "pc-test-desktop", "reason": "a test"})
            self.assertFalse(first["isError"])
            waiting = json.loads(first["content"][0]["text"])
            self.assertEqual((waiting["status"], waiting["tool"]), ("waiting", "create_cloud_vm"))
            ticket = waiting["request"]
            again = json.loads(ask(2, "wait_for_request", {"request": ticket})["content"][0]["text"])
            self.assertEqual((again["status"], again["request"]), ("waiting", ticket))  # still not answered
            release.set()
            done = ask(3, "wait_for_request", {"request": ticket})
            self.assertEqual(done["content"][0]["text"], "VM 109 made")
            self.assertEqual(len(seen), 1)  # asked of the app once, however long Claude waited
            gone = ask(4, "wait_for_request", {"request": ticket})  # answered already: no second answer
            self.assertTrue(gone["isError"])
            self.assertIn("list_tasks", gone["content"][0]["text"])
            self.assertTrue(ask(5, "wait_for_request", {"request": "nope"})["isError"])
            # Claude stopped while waiting: the app hears which request was given up, and closes its window
            release.clear()
            ticket = json.loads(ask(6, "guest_power", {"reason": "x"})["content"][0]["text"])["request"]
            bridge.handle({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                           "params": {"name": "wait_for_request", "arguments": {"request": ticket}}})
            time.sleep(0.02)
            bridge.handle({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 7}})
            release.set()
            for t in bridge.threads:
                t.join(5)
        self.assertEqual(seen[-1], {"cancel": seen[-2]["key"]})
        self.assertEqual(seen[-2]["tool"], "guest_power")


class ConnectorLinkTest(unittest.TestCase):
    def fresh_address(self):
        """A line of the test's own: a Unix socket in a short folder (its path must be short), or on Windows a named
        pipe."""
        if connector_link.WINDOWS:
            return "\\\\.\\pipe\\pvc-test-" + os.urandom(8).hex()
        folder = tempfile.mkdtemp(dir="/tmp")
        self.addCleanup(shutil.rmtree, folder, True)
        return Path(folder) / "c.sock"

    def test_round_trip_and_privacy(self):
        path = self.fresh_address()
        server = connector_link.LinkServer(lambda m: {"echo": m["n"] * 2}, path)
        self.assertTrue(server.start())
        self.addCleanup(server.stop)
        if not connector_link.WINDOWS:
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)  # this user's alone
        self.assertEqual(connector_link.request({"n": 21}, path=path), {"echo": 42})
        self.assertEqual(connector_link.request({"n": 4}, path=path), {"echo": 8})  # one request a connection
        other = connector_link.LinkServer(lambda m: {}, path)
        self.assertFalse(other.start())  # one app answers; a second window leaves it be
        server.stop()
        if not connector_link.WINDOWS:
            self.assertFalse(path.exists())
        with self.assertRaises(connector_link.AppNotRunning):
            connector_link.request({"n": 1}, path=path)
        if not connector_link.WINDOWS:
            Path(path).touch()  # left by an app that ended in a power cut
        again = connector_link.LinkServer(lambda m: {"ok": True}, path)
        self.assertTrue(again.start())  # (Windows: the pipe's name is free again once its maker stops)
        self.addCleanup(again.stop)
        self.assertEqual(connector_link.request({}, path=path), {"ok": True})

    def test_a_failing_handler_still_answers(self):
        path = self.fresh_address()
        server = connector_link.LinkServer(lambda m: 1 / 0, path)
        self.assertTrue(server.start())
        self.addCleanup(server.stop)
        self.assertIn("ZeroDivisionError", connector_link.request({}, path=path)["error"])

    def test_pipe_name(self):
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": ""}), \
                mock.patch.object(connector_link.getpass, "getuser", return_value="DOMAIN\\Jo Doe"):
            plain = connector_link.pipe_name()
        self.assertEqual(plain, "\\\\.\\pipe\\proxmox-controller-DOMAIN_Jo_Doe")  # the same for the app and the bridge
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": "/tmp/pvc-a"}):
            a = connector_link.pipe_name()
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": "/tmp/pvc-b"}):
            b = connector_link.pipe_name()
        self.assertNotEqual(a, b)  # each test's runtime folder, its own pipe

    @unittest.skipIf(connector_link.WINDOWS, "Unix sockets")
    def test_socket_path(self):
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": "/run/user/1000"}), \
                mock.patch.object(connector_link, "_private_folder", lambda f: f):
            self.assertEqual(str(connector_link.socket_path()), "/run/user/1000/proxmox-controller/connector.sock")
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": "/very" + "/long" * 30}), \
                mock.patch.object(connector_link, "_private_folder", lambda f: f):
            self.assertTrue(str(connector_link.socket_path()).startswith(f"/tmp/proxmox-controller-{os.getuid()}/"))
        bare = {k: v for k, v in os.environ.items() if k != "XDG_RUNTIME_DIR"}
        with mock.patch.dict(os.environ, bare, clear=True), \
                mock.patch.object(connector_link, "_private_folder", lambda f: f):
            with mock.patch.object(connector_link, "user_runtime_dir", lambda: "/run/user/1000"):
                self.assertEqual(str(connector_link.socket_path()), "/run/user/1000/proxmox-controller/connector.sock")
            with mock.patch.object(connector_link, "user_runtime_dir", lambda: ""):
                self.assertTrue(str(connector_link.socket_path()).startswith("/tmp/proxmox-controller-"))

    @unittest.skipIf(connector_link.WINDOWS, "Unix sockets")
    def test_user_runtime_dir_only_when_it_is_the_users(self):
        root = tempfile.mkdtemp(dir="/tmp")
        self.addCleanup(shutil.rmtree, root, True)
        self.assertEqual(connector_link.user_runtime_dir(root), "")  # not there
        os.mkdir(os.path.join(root, str(os.getuid())))
        self.assertEqual(connector_link.user_runtime_dir(root), os.path.join(root, str(os.getuid())))
        os.mkdir(os.path.join(root, "4242"))
        with mock.patch.object(connector_link.os, "getuid", return_value=4242):
            self.assertEqual(connector_link.user_runtime_dir(root), "")  # there, but not this user's
        odd = tempfile.mkdtemp(dir="/tmp")
        self.addCleanup(shutil.rmtree, odd, True)
        Path(odd, str(os.getuid())).touch()
        self.assertEqual(connector_link.user_runtime_dir(odd), "")  # a file, not a folder

    @unittest.skipIf(connector_link.WINDOWS, "Unix sockets")
    def test_bridge_without_xdg_runtime_dir_meets_the_app(self):
        """Claude Desktop starts the bridge with a bare environment — no XDG_RUNTIME_DIR — while the app has it (the
        user's sessions all said 'not running (or is still locked)' with the app open, 17/10): both must still land
        on the same socket."""
        root = tempfile.mkdtemp(dir="/tmp")
        self.addCleanup(shutil.rmtree, root, True)
        runtime = os.path.join(root, str(os.getuid()))
        os.mkdir(runtime, 0o700)
        real = connector_link.user_runtime_dir
        with mock.patch.object(connector_link, "user_runtime_dir", lambda: real(root)):
            with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": runtime}):
                app_side = connector_link.socket_path()
            bare = {k: v for k, v in os.environ.items() if k != "XDG_RUNTIME_DIR"}
            with mock.patch.dict(os.environ, bare, clear=True):
                bridge_side = connector_link.socket_path()
            self.assertEqual(bridge_side, app_side)
            server = connector_link.LinkServer(lambda m: {"echo": m["n"]}, app_side)
            self.assertTrue(server.start())
            self.addCleanup(server.stop)
            with mock.patch.dict(os.environ, bare, clear=True):
                self.assertEqual(connector_link.request({"n": 7}), {"echo": 7})  # the bridge's own way to the app


class ScreenTest(unittest.TestCase):
    def test_picture_and_keys(self):
        DemoPve._clusters.clear()
        pve = DemoPve(DEMO_HOSTS[0])
        opener = lambda: pve.open_vnc("pve", "qemu", 201)  # noqa: E731
        w, h, pixels = screen.capture(opener)
        self.assertEqual((w, h, len(pixels)), (720, 400, 720 * 400 * 4))
        image, iw, ih = screen.png(w, h, pixels)
        self.assertEqual(image[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(struct.unpack(">II", image[16:24]), (720, 400))
        raw = zlib.decompress(image[image.index(b"IDAT") + 4:image.index(b"IEND") - 8])
        self.assertEqual(len(raw), 400 * (1 + 720 * 3))
        b, g, r, _ = pixels[:4]
        self.assertEqual(tuple(raw[1:4]), (r, g, b))  # blue-green-red becomes red-green-blue
        _, sw, sh = screen.png(2600, 4, bytes(2600 * 4 * 4))
        self.assertEqual((sw, sh), (867, 2))  # wide screens are scaled by a whole factor
        self.assertEqual(screen.send(opener, "Hi!", ["enter", "ctrl+alt+delete"]), 5)
        server = pve.cluster.consoles[-1]
        self.assertTrue(wait_for(lambda: len(server.keys) >= 18))
        syms = [k[2] for k in server.keys if k[1]]
        self.assertEqual(syms[:6], [0xFFE1, ord("H"), ord("i"), 0xFFE1, ord("!"), 0xFF0D])  # Shift for H and !
        self.assertEqual(syms[6:9], [0xFFE3, 0xFFE9, 0xFFFF])  # ctrl, alt, delete held together
        with self.assertRaises(ValueError):
            screen.send(opener, keys=["hyperspace"])  # nothing typed when a key name is wrong
        self.assertEqual(screen.send(opener, steps=[("keys", ["ctrl+l"]), ("text", "a"), ("keys", ["enter"])]), 3)
        server = pve.cluster.consoles[-1]
        self.assertTrue(wait_for(lambda: len([k for k in server.keys if k[1]]) >= 4))
        downs = [k[2] for k in server.keys if k[1]]
        self.assertEqual(downs[-4:], [0xFFE3, ord("l"), ord("a"), 0xFF0D])  # ctrl+l first, then the text, then enter
        with self.assertRaises(ValueError):
            screen.send(opener, steps=[("text", "typed?"), ("keys", ["hyperspace"])])  # checked before anything

    def test_click_scroll_and_mark(self):
        DemoPve._clusters.clear()
        pve = DemoPve(DEMO_HOSTS[0])
        opener = lambda: pve.open_vnc("pve", "qemu", 201)  # noqa: E731

        def events(n):
            srv = pve.cluster.consoles[-1]
            self.assertTrue(wait_for(lambda: len(srv.pointer) >= n))
            return srv.pointer

        self.assertEqual(screen.click(opener, 100, 50), (100, 50))
        self.assertEqual(events(3), [(0, 100, 50), (1, 100, 50), (0, 100, 50)])  # there first, press, let go
        screen.click(opener, 10, 20, "right", double=True)
        self.assertEqual([p[0] for p in events(5)], [0, 4, 0, 4, 0])
        screen.click(opener, 10, 20, scroll=-2)
        self.assertEqual([p[0] for p in events(5)], [0, 16, 0, 16, 0])  # the wheel, down
        with self.assertRaises(ValueError):
            screen.click(opener, 720, 10)  # 720 wide: 0–719
        with self.assertRaises(ValueError):
            screen.click(opener, 1, 1, "thumb")
        wide = []

        def wide_opener():  # a screen wider than the pictures: they are a third as wide, and so are the click's numbers
            mine, theirs = socket.socketpair()
            wide.append(FakeVncServer(WebSocket(theirs, client=False), "pw", 2600, 100, "wide").start())
            return WebSocket(mine), "pw"

        self.assertEqual(screen.scale_of(2600), 3)
        self.assertEqual(screen.click(wide_opener, 400, 30), (1200, 90))
        self.assertTrue(wait_for(lambda: len(wide[-1].pointer) >= 3))
        self.assertEqual(wide[-1].pointer[1], (1, 1200, 90))
        self.assertEqual(screen.click(wide_opener, 866, 0), (2598, 0))  # the picture's last column
        with self.assertRaises(ValueError):
            screen.click(wide_opener, 867, 0)
        cw, ch, part = screen.crop(4, 3, bytes(range(48)), 1, 1, 9, 2)  # kept inside the screen
        self.assertEqual((cw, ch, part), (3, 1, bytes(range(20, 32))))
        with self.assertRaises(ValueError):
            screen.crop(4, 3, bytes(48), 4, 0, 6, 2)
        w, h = 64, 48
        marked = screen.mark(w, h, bytes(w * h * 4), 32, 24)
        px = lambda x, y: marked[(y * w + x) * 4:(y * w + x) * 4 + 4]  # noqa: E731
        red = b"\x00\x00\xff\xff"
        self.assertEqual((px(32, 24), px(32 + 18, 24), px(32 + 8, 24), px(32, 24 - 8)), (bytes(4), red, red, red))
        self.assertEqual(len(marked), w * h * 4)
        screen.mark(w, h, bytes(w * h * 4), 0, 0)  # at a corner: what falls outside is left out


def wait_for(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


class ClaudeAccessTest(unittest.TestCase):
    def setUp(self):
        DemoPve._clusters.clear()
        self.admin = DemoPve(DEMO_HOSTS[0])
        self.cluster = self.admin.cluster
        self.switches = claude_policy.host_switches({}, "demo-pve")

    def claude(self, secret):
        return DemoPve(Host(id="demo-pve", name="Home", address="192.0.2.80", token_id=claude_access.TOKEN_ID,
                            token_secret=secret, fingerprint="DEMO"))

    def refused(self, fn):
        with self.assertRaises(PveError) as ctx:
            fn()
        self.assertEqual(ctx.exception.status, 403)

    def test_read_at_rest_and_lent_per_request(self):
        secret, given = claude_access.setup(self.admin, self.switches)
        self.assertEqual(given, list(claude_policy.PRIVILEGES["read"]))  # between requests: reading only
        c = self.claude(secret)
        self.assertEqual(len(c.guests()), 5)
        self.refused(lambda: c.delete_guest("pve", "lxc", 102))  # Change is Ask, Destroy Off: neither stands
        self.refused(lambda: c.guest_action("pve", "lxc", 102, "start"))
        status, _, _ = self.cluster.handle("GET", "/access/users", {}, f"PVEAPIToken={claude_access.TOKEN_ID}={secret}")
        self.assertEqual(status, 403)  # and never the users, roles or permissions themselves
        loans = claude_access.Loans()
        with loans.lend("demo-pve", self.admin, lambda: self.switches, claude_policy.PRIVILEGES["power"]):
            c.guest_action("pve", "lxc", 102, "start")  # lent for the request
            with loans.lend("demo-pve", self.admin, lambda: self.switches, claude_policy.PRIVILEGES["power"]):
                pass
            c.guest_action("pve", "lxc", 102, "stop")  # the inner request ended; the outer one still runs
        self.refused(lambda: c.guest_action("pve", "lxc", 102, "start"))  # given back
        self.assertEqual(self.cluster.roles[claude_access.ROLE], list(claude_policy.PRIVILEGES["read"]))

    def test_loans_ending_out_of_order(self):
        """Requests end in any order. One that began first and ends last must not take back what a later one was
        lent (found on the real host, 07/11: a long command, a start in between, then a copy: the copy got a 403)."""
        secret, _ = claude_access.setup(self.admin, self.switches)
        c, loans, switches = self.claude(secret), claude_access.Loans(), lambda: self.switches
        agent = "VM.GuestAgent.Unrestricted"
        command = loans.lend("demo-pve", self.admin, switches, claude_policy.PRIVILEGES["commands"])
        command.__enter__()  # a long command runs
        with loans.lend("demo-pve", self.admin, switches, claude_policy.PRIVILEGES["power"]):
            c.guest_action("pve", "lxc", 102, "start")  # a start comes and goes meanwhile
        copy = loans.lend("demo-pve", self.admin, switches, claude_policy.PRIVILEGES["files"])
        copy.__enter__()  # then a copy begins
        command.__exit__(None, None, None)  # the command ends first
        self.assertIn(agent, self.cluster.roles[claude_access.ROLE])  # the copy still holds it
        self.assertEqual(loans.lent("demo-pve"), [agent])
        copy.__exit__(None, None, None)
        self.assertEqual((loans.lent("demo-pve"), self.cluster.roles[claude_access.ROLE]),
                         ([], list(claude_policy.PRIVILEGES["read"])))

    def test_lent_on_one_storage_only(self):
        """A backup job: Proxmox wants Sys.Modify on / and Datastore.Allocate on the job's storage (measured on the real
        host, 14/11/2026) — that one lent on that storage's path alone, with a role of its own, and taken back."""
        secret, _ = claude_access.setup(self.admin, self.switches)
        c, loans, switches = self.claude(secret), claude_access.Loans(), lambda: self.switches
        job = {"schedule": "sun 04:00", "vmid": "201", "storage": "local", "enabled": 0}
        on_local = claude_access.scoped("Datastore.Allocate", "/storage/local")
        scoped_acl = lambda: [e["path"] for e in self.cluster.acl if e["roleid"] == claude_access.ROLE_SCOPED]  # noqa
        self.refused(lambda: c.create_backup_job(job))  # (Sys.Modify on /)
        with loans.lend("demo-pve", self.admin, switches, ["Sys.Modify"]):
            with self.assertRaises(PveError) as e:
                c.create_backup_job(job)  # Sys.Modify alone is not enough
            self.assertIn("/storage/local, Datastore.Allocate", str(e.exception))
        with loans.lend("demo-pve", self.admin, switches, ["Sys.Modify", on_local]):
            self.assertEqual(scoped_acl(), ["/storage/local"])
            self.assertNotIn("Datastore.Allocate", self.cluster.roles[claude_access.ROLE])  # not everywhere
            # a permission on /storage/local replaces what Claude inherits there: it must still see and use it
            # (found on the real host, 14/11: during a job request the token no longer saw the NAS)
            self.assertIn("local", [s["storage"] for s in c.backup_storages("pve")])
            with loans.lend("demo-pve", self.admin, switches, claude_policy.PRIVILEGES["change"]):  # a backup, meanwhile
                c.backup_now("pve", 201, "local")
            self.refused(lambda: c.backup_now("pve", 201, "local"))  # …and given back there too
            c.create_backup_job({**job, "id": "claude-0000beef"})
            with self.assertRaises(PveError) as e:
                c.create_backup_job({**job, "storage": "nas"})  # another storage: not lent there
            self.assertIn("/storage/nas", str(e.exception))
            with self.assertRaises(PveError):
                c.run_job_now("pve", {**job, "prune-backups": "keep-last=2", "storage": "nas"})  # pruning there: no
        self.assertIn("claude-0000beef", self.cluster.jobs)
        self.assertEqual((scoped_acl(), self.cluster.roles[claude_access.ROLE], loans.lent("demo-pve")),
                         ([], list(claude_policy.PRIVILEGES["read"]), []))  # all of it given back
        self.assertNotIn(claude_access.ROLE_SCOPED, self.cluster.roles)  # and its role gone: nothing left lying there
        self.refused(lambda: c.delete_backup_job("claude-0000beef"))
        # a loan left behind (the app stopped mid-request): the app's next start takes it away
        left = claude_access.Loans().lend("demo-pve", self.admin, switches, ["Sys.Modify", on_local])
        left.__enter__()  # (kept: a loan whose request never ended)
        self.assertEqual(scoped_acl(), ["/storage/local"])
        claude_access.Loans().tidy("demo-pve", self.admin, self.switches)  # (a new app: it knows of no loan)
        self.assertEqual((scoped_acl(), claude_access.ROLE_SCOPED in self.cluster.roles,
                          self.cluster.roles[claude_access.ROLE]), ([], False, list(claude_policy.PRIVILEGES["read"])))
        claude_access.remove(self.admin)
        self.assertNotIn(claude_access.ROLE_SCOPED, self.cluster.roles)

    def test_loans_in_any_order(self):
        """Requests of every kind beginning and ending in a shuffled order: the role holds exactly reading plus what
        the requests running at that moment were lent — never less, never more — and reading alone at the end."""
        claude_access.setup(self.admin, self.switches)
        loans, switches, rnd = claude_access.Loans(), lambda: self.switches, random.Random(7)
        read, running = set(claude_policy.PRIVILEGES["read"]), []
        for _ in range(300):
            if running and (len(running) > 4 or rnd.random() < 0.5):
                loan, _kind = running.pop(rnd.randrange(len(running)))
                loan.__exit__(None, None, None)
            else:
                kind = rnd.choice(("commands", "files", "power", "console", "change", "destroy"))
                loan = loans.lend("demo-pve", self.admin, switches, claude_policy.PRIVILEGES[kind])
                loan.__enter__()
                running.append((loan, kind))
            held = set().union(*(claude_policy.PRIVILEGES[k] for _, k in running))
            self.assertEqual(set(self.cluster.roles[claude_access.ROLE]), read | held)
        for loan, _kind in running:
            loan.__exit__(None, None, None)
        self.assertEqual((loans.lent("demo-pve"), set(self.cluster.roles[claude_access.ROLE])), ([], read))

    def test_switches_and_removal(self):
        secret, _ = claude_access.setup(self.admin, self.switches)
        c = self.claude(secret)
        self.switches["read"] = "ask"
        self.assertEqual(claude_access.sync(self.admin, self.switches), [])  # nothing at rest: the permission goes
        self.refused(lambda: c.guest_config("pve", "lxc", 100))
        self.switches["read"] = "on"
        claude_access.sync(self.admin, self.switches)
        self.assertTrue(c.guest_config("pve", "lxc", 100))
        again, _ = claude_access.setup(self.admin, self.switches)  # set up again: a new token
        with self.assertRaises(PveError):
            c.guests()  # the old secret no longer works
        claude_access.remove(self.admin)
        claude_access.remove(self.admin)  # twice: nothing left to remove is fine
        self.assertEqual(([u["userid"] for u in self.admin.get("/access/users")], self.cluster.roles,
                          self.cluster.acl), (["root@pam"], {}, []))

    def test_older_proxmox_without_the_network_privilege(self):
        self.cluster.has_access_network = False
        secret, _ = claude_access.setup(self.admin, self.switches)
        with claude_access.Loans().lend("demo-pve", self.admin, lambda: self.switches,
                                        claude_policy.PRIVILEGES["change"]):
            role = self.cluster.roles[claude_access.ROLE]
            self.assertIn("VM.Allocate", role)
            self.assertNotIn("Sys.AccessNetwork", role)  # left out rather than failing
        self.cluster.has_access_network = True
        with claude_access.Loans().lend("demo-pve", self.admin, lambda: self.switches,
                                        claude_policy.PRIVILEGES["change"]):
            self.assertIn("Sys.AccessNetwork", self.cluster.roles[claude_access.ROLE])

    def test_policy(self):
        settings = {}
        self.assertEqual(claude_policy.decide(settings, "h", "read"), "off")  # the switch for all starts off
        settings["claude"] = {"enabled": True}
        self.assertEqual([claude_policy.decide(settings, "h", k) for k in claude_policy.KEYS],
                         ["on", "ask", "ask", "off", "off", "off", "off", "off", "off"])  # the user's chosen defaults
        # (the eighth, Host commands, 17/10: Off for every new host — root on the host is the most there is)
        allow = claude_policy.Allowances()
        self.assertEqual(allow.remaining("h", "power"), 0)
        allow.grant("h", "power", 60)  # given on a request about no guest (a new VM, an ISO, the host)
        self.assertEqual(claude_policy.decide(settings, "h", "power", allow), "on")  # "for 1 hour"
        self.assertTrue(59 < round(allow.remaining("h", "power"), 6) <= 60)  # (rounded: on Windows the clock may not have ticked, and end − now is then 60 plus a hair of float)
        self.assertEqual(claude_policy.decide(settings, "h", "power", allow, [108]), "ask")  # never for a guest
        self.assertEqual(claude_policy.TEMP_ALLOW_HOURS, (1, 3, 8, 12))  # the arrow's choices (the user's, 19/10)
        self.assertEqual(claude_policy.decide(settings, "other", "power", allow), "ask")
        # hours given for guest 108 are for 108 alone (the user, 28/10): 109 is asked about again
        allow.grant("h", "console", 120, [108])
        self.assertEqual([claude_policy.decide(settings, "h", "console", allow, g) for g in ([108], [109], None)],
                         ["off"] * 3)  # (Console is Off by default: hours count only under Ask)
        claude_policy.set_switch(settings, "h", "console", "ask")
        self.assertEqual([claude_policy.decide(settings, "h", "console", allow, g) for g in ([108], [109], None)],
                         ["on", "ask", "ask"])
        self.assertEqual(claude_policy.decide(settings, "h", "console", allow, [108, 109]), "ask")  # each one
        allow.grant("h", "console", 30, [109, 110])
        self.assertEqual(claude_policy.decide(settings, "h", "console", allow, [108, 109]), "on")
        self.assertTrue(29 < round(allow.remaining("h", "console", [108, 109]), 6) <= 30)  # the shortest of them
        self.assertEqual([v for v, _ in allow.given("h", "console")], [108, 109, 110])
        self.assertEqual([v for v, _ in allow.given("h", "power")], [None])
        allow.end("h", "console")  # a click on the switch ends every guest's hours of that kind
        self.assertEqual((allow.given("h", "console"), allow.remaining("h", "power") > 0), ([], True))
        claude_policy.set_switch(settings, "h", "power", "off")
        self.assertEqual(claude_policy.decide(settings, "h", "power", allow), "off")  # Off beats an hour granted
        with self.assertRaises(ValueError):
            claude_policy.set_switch(settings, "h", "power", "maybe")


ToolError_ = connector_tools.ToolError


class ConnectorToolsTest(unittest.TestCase):
    """Each tool against the pretend cluster (here with root's token: the switches and the lending are the
    connector's part, tested in the UI tests)."""

    def setUp(self):
        DemoPve._clusters.clear()
        self.pve = DemoPve(DEMO_HOSTS[0])
        self.cluster = self.pve.cluster
        self.woken = []
        self.releases = Path(tempfile.mkdtemp())  # Ubuntu's release list: never the network, never the app's own file
        self.addCleanup(shutil.rmtree, self.releases, True)
        for patch in (mock.patch.object(ubuntu_releases, "fetch_index", side_effect=OSError("no network in tests")),
                      mock.patch.object(ubuntu_releases, "_cache_path", lambda: self.releases / "ubuntu-releases.json")):
            patch.start()
            self.addCleanup(patch.stop)

    def ctx(self, host=DEMO_HOSTS[0]):
        return connector_tools.Context(host=host, pve=self.pve, admin=self.pve,
                                       wake=lambda mac, broadcast: self.woken.append(mac))

    def run_tool(self, tool_name, /, secret="", **args):
        tool = connector_tools.TOOLS[tool_name]
        ctx = self.ctx()
        ctx.secret = secret  # (what the user would type in the app's window)
        return tool.run(ctx, connector_tools.check(tool, args))

    def words(self, tool_name, /, **args):
        tool = connector_tools.TOOLS[tool_name]
        return tool.words(self.ctx(), connector_tools.check(tool, args))

    def status(self, vmid):
        return self.cluster.guests[vmid]["status"]

    def test_arguments_are_checked(self):
        T, ToolError = connector_tools, connector_tools.ToolError
        power = T.TOOLS["guest_power"]
        for args, problem in (({"host": "h", "vmid": 1, "action": "start"}, "Missing: reason"),
                              ({"host": "h", "vmid": 1, "action": "fly", "reason": "x"}, "action must be one of"),
                              ({"host": "h", "vmid": "1", "action": "start", "reason": "x"}, "vmid must be integer"),
                              ({"host": "h", "vmid": True, "action": "start", "reason": "x"}, "vmid must be integer"),
                              ({"host": "h", "vmid": 1, "action": "start", "reason": "x", "sudo": 1}, "Unknown")):
            with self.assertRaises(ToolError) as ctx:
                T.check(power, args)
            self.assertIn(problem, str(ctx.exception))
        with self.assertRaises(ToolError):
            T.check(T.TOOLS["list_tasks"], {"host": "h", "limit": 500})  # beyond the maximum

    def test_reading(self):
        status = self.run_tool("host_status", host="demo-pve")
        self.assertEqual(status["nodes"][0]["node"], "pve")
        self.assertIn("local", [s["storage"] for s in status["nodes"][0]["storages"]])
        guests = {g["vmid"]: g for g in self.run_tool("list_guests", host="demo-pve")}
        self.assertEqual(sorted(guests), [100, 101, 102, 200, 201])
        self.assertEqual((guests[100]["ips"], guests[100]["start_at_boot"], guests[101]["tags"]),
                         (["192.0.2.10"], True, ["cloud", "prod"]))
        details = self.run_tool("guest_details", host="demo-pve", vmid=201)
        self.assertEqual(details["guest"], "VM 201 (ubuntu-desktop)")
        self.assertIn("pending_until_next_start", details)
        self.assertEqual([s["name"] for s in self.run_tool("list_snapshots", host="demo-pve", vmid=101)],
                         ["before-upgrade"])
        self.assertEqual(len(self.run_tool("list_backups", host="demo-pve", vmid=101)), 2)
        jobs = self.run_tool("list_backup_jobs", host="demo-pve")
        self.assertEqual((jobs["jobs"][0]["when"], sorted(g["vmid"] for g in jobs["guests_no_job_covers"])),
                         ("Every day at 03:00", [102, 200, 201]))
        tasks_ = self.run_tool("list_tasks", host="demo-pve", limit=5)
        self.assertEqual(tasks_[0]["what"], "VM 201 (ubuntu-desktop) — Start")
        self.assertIn("TASK OK", self.run_tool("task_log", host="demo-pve", upid=tasks_[0]["upid"])["lines"])
        usage = self.run_tool("guest_usage", host="demo-pve", vmid=101, timeframe="day")
        self.assertGreater(usage["points"], 0)
        self.assertIsNotNone(usage["cpu_percent"])
        media = self.run_tool("list_install_media", host="demo-pve")
        self.assertTrue(media["isos"] and media["container_templates"] and media["bridges"])
        with self.assertRaises(connector_tools.ToolError):
            self.run_tool("guest_details", host="demo-pve", vmid=999)

    def test_power(self):
        self.assertEqual(self.words("guest_power", host="demo-pve", vmid=100, action="stop", reason="r")[0],
                         "Stop Container 100 (pihole)")
        self.assertEqual(self.run_tool("guest_power", host="demo-pve", vmid=102, action="start", reason="r")["status"],
                         "done")
        self.assertEqual(self.status(102), "running")
        self.run_tool("bulk_power", host="demo-pve", action="shutdown", vmids=[100, 102], timeout_s=60, reason="r")
        self.assertEqual((self.status(100), self.status(102), self.cluster.last_bulk["timeout"]),
                         ("stopped", "stopped", "60"))
        self.run_tool("wake_host", host="demo-pve", reason="r")
        self.assertEqual(self.woken, [DEMO_HOSTS[0].mac])
        no_mac = Host(id="demo-pve", name="Home", address="192.0.2.80", token_id="root@pam!controller",
                      token_secret="secret", fingerprint="DEMO")
        with self.assertRaises(connector_tools.ToolError):
            connector_tools.TOOLS["wake_host"].run(self.ctx(no_mac), {"host": "demo-pve", "reason": "r"})

    def test_cpu_type(self):
        """26/10: the CPU type, which edit_guest could not change (it took a host_command with qm set)."""
        self.cluster.guests[201]["status"] = "running"
        what, lines = self.words("edit_guest", host="demo-pve", vmid=201, reason="r", changes={"cpu_type": "host"})
        self.assertIn("CPU type: kvm64 (none set: Proxmox's default) → host", lines)
        self.assertIn("Running VM: the CPU type takes effect at its next start (a reboot from Proxmox).", lines)
        out = self.run_tool("edit_guest", host="demo-pve", vmid=201, reason="r", changes={"cpu_type": "host"})
        self.assertEqual((out["changed"], self.pve.guest_config("pve", "qemu", 201)["cpu"]), (["cpu"], "host"))
        self.assertIn("next start", out["cpu_type"])
        self.pve.update_config("pve", "qemu", 201, {"cpu": "cputype=kvm64,flags=+aes;+pcid,hidden=1"})
        self.run_tool("edit_guest", host="demo-pve", vmid=201, reason="r", changes={"cpu_type": "x86-64-v2-AES"})
        self.assertEqual(self.pve.guest_config("pve", "qemu", 201)["cpu"], "x86-64-v2-AES,flags=+aes;+pcid,hidden=1")
        same = self.run_tool("edit_guest", host="demo-pve", vmid=201, reason="r", changes={"cpu_type": "x86-64-v2-AES"})
        self.assertEqual(same["changed"], [])  # (already so: other options and all)

    def test_changes(self):
        what, lines = self.words("edit_guest", host="demo-pve", vmid=100, reason="r",
                                 changes={"memory_mib": 1024, "boot_order": 2, "tags": ["dns"]})
        self.assertEqual(what, "Edit Container 100 (pihole)")
        self.assertIn("Memory (MiB): 512 → 1024", lines)
        self.run_tool("edit_guest", host="demo-pve", vmid=100, reason="r",
                      changes={"memory_mib": 1024, "boot_order": 2, "tags": ["dns"], "notes": "DNS"})
        cfg = self.pve.guest_config("pve", "lxc", 100)
        self.assertEqual((cfg["memory"], cfg["startup"], cfg["tags"], cfg["description"]),
                         (1024, "order=2", "dns", "DNS"))
        same = self.run_tool("edit_guest", host="demo-pve", vmid=100, reason="r", changes={"memory_mib": 1024})
        self.assertEqual(same["changed"], [])
        for changes in ({"swap_mib": 512}, {"colour": "red"}, {"tags": ["no spaces"]}, {}, {"cpu_type": "host; reboot"}):
            with self.assertRaises(connector_tools.ToolError):
                self.run_tool("edit_guest", host="demo-pve", vmid=201, reason="r", changes=changes)
        with self.assertRaisesRegex(connector_tools.ToolError, "cpu_type is for VMs"):
            self.run_tool("edit_guest", host="demo-pve", vmid=100, reason="r", changes={"cpu_type": "host"})
        self.run_tool("grow_disk", host="demo-pve", vmid=100, disk="rootfs", add_gb=2, reason="r")
        self.assertEqual(self.cluster.guests[100]["disk_gb"], 6)
        with self.assertRaises(connector_tools.ToolError):
            self.run_tool("take_snapshot", host="demo-pve", vmid=100, name="1 bad", reason="r")
        self.run_tool("take_snapshot", host="demo-pve", vmid=100, name="before_update", reason="r")
        self.assertIn("before_update", [s["name"] for s in self.pve.snapshots("pve", "lxc", 100)])
        self.assertEqual(self.run_tool("backup_now", host="demo-pve", vmid=100, reason="r")["status"], "done")
        self.assertEqual(len(self.pve.backups("pve", 100)), 1)
        iso = self.pve.isos("pve")[0]["volid"]
        made = self.run_tool("create_vm", host="demo-pve", name="web", iso=iso, start=True, reason="r")
        self.assertEqual((self.cluster.guests[made["vmid"]]["name"], self.status(made["vmid"])), ("web", "running"))
        template = self.pve.templates("pve")[0]["volid"]
        ct = self.run_tool("create_container", host="demo-pve", hostname="db", template=template, ip="10.0.0.5/24",
                           gateway="10.0.0.1", reason="r")
        self.assertIn("ip=10.0.0.5/24", self.pve.guest_config("pve", "lxc", ct["vmid"])["net0"])
        with self.assertRaises(connector_tools.ToolError):
            self.run_tool("create_container", host="demo-pve", hostname="db2", template=template, ip="10.0.0.5",
                          reason="r")  # no prefix
        copy = self.run_tool("clone_vm", host="demo-pve", vmid=201, new_name="ubuntu-2", reason="r")
        self.assertEqual(self.cluster.guests[copy["new_vmid"]]["name"], "ubuntu-2")
        got = self.run_tool("download_iso", host="demo-pve", url="https://example.org/debian-13.iso", reason="r")
        self.assertEqual(got["file"], "local:iso/debian-13.iso")
        backup = self.pve.backups("pve", 101)[1]["volid"]
        tool = connector_tools.TOOLS["restore_backup"]
        self.assertEqual((tool.kind_of({"replace": True}), tool.kind_of({})), ("destroy", "change"))
        with self.assertRaises(connector_tools.ToolError):
            self.run_tool("restore_backup", host="demo-pve", vmid=101, volid=backup, replace=True, reason="r")
        new = self.run_tool("restore_backup", host="demo-pve", vmid=101, volid=backup, reason="r")
        self.assertIn(new["vmid"], self.cluster.guests)

    def test_storages_in_a_set_order_disks_on_the_host_first(self):
        """Proxmox lists storages in no set order (the user's New VM offered local-lvm, then nas, 15/10): sorted by
        name — and for VM and container disks the host's own storage before a network share."""
        self.cluster.network_share = True  # (listed first by the fake, as on the user's host)
        names = lambda content=None: [s["storage"] for s in self.pve.storages("pve", content=content)]  # noqa: E731
        self.assertEqual(names("images"), ["local-lvm", "nas"])
        self.assertEqual(names("rootdir"), ["local-lvm", "nas"])
        self.assertEqual(names("backup"), ["local", "nas"])  # by name: as before the NAS came
        self.assertEqual(names("iso"), ["local", "nas"])
        self.assertEqual(names(), ["local", "local-lvm", "nas"])
        iso = self.pve.isos("pve")[0]["volid"]
        template = self.pve.templates("pve")[0]["volid"]
        self.assertIn("local-lvm:", " ".join(self.words("create_vm", host="demo-pve", name="web", iso=iso, reason="r")[1]))
        self.assertIn("disk local-lvm:", " ".join(self.words("create_container", host="demo-pve", hostname="db",
                                                             template=template, reason="r")[1]))
        made = self.run_tool("create_vm", host="demo-pve", name="web", iso=iso, reason="r")  # (not on the NAS)
        self.assertIn(made["vmid"], self.cluster.guests)
        self.assertEqual(storage_order({"storage": "x", "type": "nfs"}, "images")[0], True)  # no "shared": by type

    def test_host_command_over_the_apps_key(self):
        """A command on the host itself, as root, over the SSH key the user set up in the app — none without it, and
        none when the host's key is no longer the confirmed one; the window shows the command as it will run."""
        import dataclasses
        T = connector_tools
        tool = T.TOOLS["host_command"]
        self.assertEqual((tool.kind, claude_policy.DEFAULTS["host_commands"]), ("host_commands", "off"))
        args = T.check(tool, {"host": "demo-pve", "command": "command -v cloudflared", "reason": "r"})
        with self.assertRaises(T.ToolError) as caught:
            tool.words(self.ctx(), args)  # no SSH set up: refused before any window
        self.assertIn("Console → Connect by SSH", str(caught.exception))
        host = dataclasses.replace(DEMO_HOSTS[0], extra={"ssh": {"user": "root", "port": 2222, "key": True}})
        ctx = T.Context(host=host, pve=self.pve, admin=self.pve)
        with mock.patch.object(T.ssh, "trusted_host_key", return_value=""):
            with self.assertRaises(T.ToolError) as caught:
                tool.run(ctx, args)
        self.assertIn("no longer the one the user confirmed", str(caught.exception))
        with mock.patch.object(T.ssh, "trusted_host_key", return_value="ssh-ed25519 AAAA"), \
                mock.patch.object(T.ssh, "run_command", return_value=(1, "x" * 30000, "")) as run:
            what, details = tool.words(ctx, args)
            out = tool.run(ctx, args)
            with self.assertRaises(T.ToolError):
                tool.run(ctx, dict(args, command="   "))
        self.assertEqual(details[0], "command -v cloudflared")  # as it will run
        self.assertIn("as root", what)
        run.assert_called_once_with(host.hostname, 2222, "root", "command -v cloudflared", timeout=60)
        self.assertEqual(out["exit_code"], 1)  # a command's own failure is an answer, not an error
        self.assertTrue(out["output_shortened"])
        self.assertIn("characters left out", out["stdout"])
        self.assertLess(len(out["stdout"]), T.HOST_OUTPUT_MAX + 100)
        with mock.patch.object(T.ssh, "trusted_host_key", return_value="k"), \
                mock.patch.object(T.ssh, "run_command", side_effect=T.ssh.SshError("The host did not answer.")):
            with self.assertRaises(T.ToolError):
                tool.run(ctx, args)
        # a host saved before this switch existed starts with it Off; it lends Claude's token nothing
        saved = {"claude": {"hosts": {"h": {"read": "on", "commands": "ask"}}}}
        self.assertEqual(claude_policy.host_switches(saved, "h")["host_commands"], "off")
        self.assertEqual(claude_policy.privileges({"host_commands": "on"}), [])

    def test_task_done_with_warnings_is_done(self):
        """Proxmox ends a task that did its job, with warnings, "WARNINGS: <n>" (the user's Windows VM, 17/10: it
        started, with a word about its firmware and its drivers): done — with what the warnings say — not a failure.
        A real failure is still one."""
        warn = ["EFI disk without 'ms-cert=2023k' option", "ide0: version 0.1.285 of the VirtIO drivers is known to"]
        self.cluster.warn_next = list(warn)
        out = self.run_tool("guest_power", host="demo-pve", vmid=200, action="start", reason="r")
        self.assertEqual(out["status"], "done")
        self.assertEqual(out["warnings"], [f"WARN: {w}" for w in warn])
        self.assertIn("warnings: 2", out["note"])
        self.assertEqual(self.status(200), "running")
        self.cluster.warn_next = ["something"]
        upid = self.pve.guest_action("pve", "qemu", 200, "shutdown")
        self.assertEqual(self.pve.wait_task("pve", upid)["exitstatus"], "WARNINGS: 1")  # no PveError
        bad = self.cluster.long_task("qmstart", 200, ["starting"])
        self.cluster.finish_task(bad, "start failed: QEMU exited with code 1")
        with self.assertRaises(PveError):
            self.pve.wait_task("pve", bad)
        with self.assertRaises(connector_tools.ToolError):
            connector_tools.finish(self.ctx(), "pve", bad)

    def test_container_root_password_typed_by_the_user(self):
        """A lost root password (the user's container 200, 17/10): a new one the user types in the app's window goes
        into the container with pct exec … chpasswd over the app's SSH key — on its input, never on a command line,
        and never back to Claude. Refused before any window for a VM, a stopped container, or no SSH."""
        import dataclasses
        T = connector_tools
        tool = T.TOOLS["set_container_root_password"]
        self.assertEqual((tool.kind, tool.secret_min, tool.repeat_secret({})), ("host_commands", 5, True))
        self.assertIn("container 100", tool.secret_prompt({"vmid": 100}))
        args = T.check(tool, {"host": "demo-pve", "vmid": 100, "reason": "r"})
        with self.assertRaises(T.ToolError) as caught:
            tool.words(self.ctx(), args)  # no SSH set up
        self.assertIn("Console → Connect by SSH", str(caught.exception))
        host = dataclasses.replace(DEMO_HOSTS[0], extra={"ssh": {"user": "root", "port": 22, "key": True}})
        ctx = T.Context(host=host, pve=self.pve, admin=self.pve)
        with mock.patch.object(T.ssh, "trusted_host_key", return_value="ssh-ed25519 AAAA"), \
                mock.patch.object(T.ssh, "run_command", return_value=(0, "", "")) as run:
            for vmid, says in ((200, "is a VM"), (102, "must be running")):  # a VM; a stopped container
                with self.assertRaises(T.ToolError) as caught:
                    tool.words(ctx, dict(args, vmid=vmid))
                self.assertIn(says, str(caught.exception))
            what, details = tool.words(ctx, args)
            ctx.secret = "n3w pa$$:wörd 'x"
            out = tool.run(ctx, args)
            ctx.secret = ""
            with self.assertRaises(T.ToolError):
                tool.run(ctx, args)  # no password: nothing run
        self.assertEqual(what, "Set the root password of Container 100 (pihole)")
        self.assertTrue(details[0].startswith("pct exec 100 -- chpasswd"))
        run.assert_called_once()
        (address, port, user, script), kw = run.call_args
        self.assertEqual((address, port, user, kw["input"]), (host.hostname, 22, "root", "root:n3w pa$$:wörd 'x\n"))
        self.assertTrue(script.endswith("pct exec 100 -- chpasswd"))
        self.assertNotIn("n3w", script)  # the password is not on the command line
        self.assertNotIn("n3w", json.dumps(out, ensure_ascii=False))  # nor in what Claude is told
        self.assertIn("PermitRootLogin", out["ssh"])
        with mock.patch.object(T.ssh, "trusted_host_key", return_value="k"), \
                mock.patch.object(T.ssh, "run_command",
                                  return_value=(1, "", "chpasswd: (user root) bad 'secret9' rejected\n")):
            ctx.secret = "secret9"
            with self.assertRaises(T.ToolError) as caught:
                tool.run(ctx, args)
        self.assertIn("not changed", str(caught.exception))
        self.assertNotIn("secret9", str(caught.exception))  # even if a program echoed it

    @unittest.skipUnless(os.name == "posix", "the line runs on the Proxmox host: a POSIX shell")
    def test_container_password_script_on_the_right_node_only(self):
        """The line run on the host, with a pretend pct and uname: on the container's node the password reaches
        chpasswd on its input; on another node of a cluster nothing runs, and the reason is said plainly."""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        for name, body in (("uname", 'echo "$FAKE_NODE.example.lan"'),
                           ("pct", f'echo "$*" > {tmp}/args; cat > {tmp}/stdin')):
            with open(os.path.join(tmp, name), "w") as f:
                f.write(f"#!/bin/sh\n{body}\n")
            os.chmod(os.path.join(tmp, name), 0o700)
        script = connector_tools.chpasswd_script(100, "pve")

        def run(node):
            env = {**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}", "FAKE_NODE": node}
            return subprocess.run(["sh", "-c", script], input="root:n3w pa$$\n", env=env, capture_output=True,
                                  text=True)

        done = run("pve")
        self.assertEqual(done.returncode, 0, done.stderr)
        with open(os.path.join(tmp, "args")) as f:
            self.assertEqual(f.read(), "exec 100 -- chpasswd\n")
        with open(os.path.join(tmp, "stdin")) as f:
            self.assertEqual(f.read(), "root:n3w pa$$\n")
        os.remove(os.path.join(tmp, "args"))
        done = run("pve2")
        self.assertEqual(done.returncode, 3)
        self.assertIn("Container 100 is on node pve, but the app's SSH reaches node pve2.", done.stderr)
        self.assertFalse(os.path.exists(os.path.join(tmp, "args")))  # pct never ran

    def test_backup_jobs_claude_makes_and_changes_only_its_own(self):
        """create_backup_job gets an ID of Claude's; edit and delete only those; the user's job only the user changes;
        keep makes it a Destroy request, said plainly in the window; Run Now does not prune."""
        T, c = connector_tools, self.cluster
        made = self.run_tool("create_backup_job", host="demo-pve", schedule="sun 04:00", vmids=[201], storage="local",
                             reason="r")
        jid = made["created"]
        self.assertTrue(jid.startswith("claude-"))
        self.assertEqual({k: c.jobs[jid].get(k) for k in ("schedule", "vmid", "storage", "mode", "compress", "enabled")},
                         {"schedule": "sun 04:00", "vmid": "201", "storage": "local", "mode": "snapshot",
                          "compress": "zstd", "enabled": 1})
        self.assertEqual((made["when"], made["keeps"]), ("Sundays at 04:00", "as the storage's own rule says"))
        listed = {j["id"]: j["by_claude"] for j in self.run_tool("list_backup_jobs", host="demo-pve")["jobs"]}
        self.assertEqual(listed, {"backup-nightly": False, jid: True})
        # the kind follows keep: numbers to keep → Destroy, and the window says what goes
        tool = T.TOOLS["create_backup_job"]
        self.assertEqual((tool.kind_of({}), tool.kind_of({"keep": {"last": 0}}), tool.kind_of({"keep": {"last": 2}})),
                         ("change", "change", "destroy"))
        what, lines = self.words("create_backup_job", host="demo-pve", schedule="03:30", all=True, exclude=[102],
                                 storage="local", keep={"last": 3, "weekly": 2}, reason="r")
        self.assertEqual(what, "Create a backup job: Every day at 03:30")
        self.assertIn("Guests: All except test-box", lines)
        self.assertTrue(any(ln.startswith("⚠ Keeps 3 last, 2 weekly: after each run Proxmox deletes the older") for ln in lines))
        # edit: before → after; switching to all drops the list
        what, lines = self.words("edit_backup_job", host="demo-pve", id=jid, schedule="mon..fri 21:30", enabled=False,
                                 reason="r")
        self.assertIn("When: Sundays at 04:00 → Monday to Friday at 21:30", lines)
        self.assertIn("On: yes → no — it does not run until enabled", lines)
        self.run_tool("edit_backup_job", host="demo-pve", id=jid, all=True, exclude=[200], keep={"daily": 5}, reason="r")
        self.assertEqual({k: c.jobs[jid].get(k) for k in ("all", "exclude", "vmid", "prune-backups")},
                         {"all": "1", "exclude": "200", "vmid": None, "prune-backups": "keep-daily=5"})
        self.run_tool("edit_backup_job", host="demo-pve", id=jid, notes="{{guestname}} weekly", reason="r")
        self.assertEqual((c.jobs[jid]["notes-template"], c.jobs[jid]["storage"]), ("{{guestname}} weekly", "local"))
        self.run_tool("edit_backup_job", host="demo-pve", id=jid, keep={}, vmids=[100, 101], reason="r")
        self.assertEqual({k: c.jobs[jid].get(k) for k in ("all", "exclude", "vmid", "prune-backups")},
                         {"all": None, "exclude": None, "vmid": "100,101", "prune-backups": None})
        # the user's job: seen, run, never changed or deleted by Claude
        for name, more in (("edit_backup_job", {"enabled": False}), ("delete_backup_job", {})):
            with self.assertRaises(T.ToolError) as e:
                self.run_tool(name, host="demo-pve", id="backup-nightly", reason="r", **more)
            self.assertIn("is the user's", str(e.exception))
        self.assertEqual(c.jobs["backup-nightly"]["enabled"], 1)
        before = len(c.backups)
        with mock.patch.object(self.pve, "run_job_now", wraps=self.pve.run_job_now) as run:
            out = self.run_tool("run_backup_job", host="demo-pve", id="backup-nightly", reason="r")
        self.assertNotIn("prune-backups", run.call_args.args[1])  # (the user's job keeps 7 daily: pruned at its time)
        self.assertEqual((out["status"], len(c.backups)), ("done", before + 2))
        what, lines = self.words("run_backup_job", host="demo-pve", id="backup-nightly", reason="r")
        self.assertEqual(what, "Run the user's backup job backup-nightly now")
        self.assertIn("Its 'keeps' is not applied now: Proxmox applies it at the job's next scheduled run.", lines)
        # checked before anything is asked
        for args, problem in (({"schedule": "03:00", "vmids": [201], "storage": "local-lvm"}, "takes backups"),
                              ({"schedule": "03:00", "storage": "local"}, "Which guests"),
                              ({"schedule": " ", "vmids": [201], "storage": "local"}, "schedule is empty"),
                              ({"schedule": "03:00", "vmids": [999], "storage": "local"}, "999"),
                              ({"schedule": "03:00", "vmids": [201], "storage": "local", "keep": {"hourly": 2}},
                               "not 'hourly'")):
            with self.assertRaises(T.ToolError) as e:
                self.words("create_backup_job", host="demo-pve", reason="r", **args)
            self.assertIn(problem, str(e.exception))
        self.assertEqual(self.run_tool("delete_backup_job", host="demo-pve", id=jid, reason="r"),
                         {"deleted": jid, "backups": "kept"})
        self.assertNotIn(jid, c.jobs)
        # what each request borrows besides its kind: Sys.Modify, and Allocate on the job's storage (both, when moved)
        on = lambda st: claude_access.scoped("Datastore.Allocate", f"/storage/{st}")  # noqa: E731
        self.assertEqual(T.TOOLS["create_backup_job"].lends(self.ctx(), {"storage": "nas"}), ["Sys.Modify", on("nas")])
        mine = self.run_tool("create_backup_job", host="demo-pve", schedule="03:00", vmids=[201], storage="local",
                             reason="r")["created"]
        self.assertEqual(T.TOOLS["edit_backup_job"].lends(self.ctx(), {"id": mine, "storage": "nas"}),
                         ["Sys.Modify", on("local"), on("nas")])
        self.assertEqual(T.TOOLS["delete_backup_job"].lends(self.ctx(), {"id": mine}), ["Sys.Modify"])

    def test_switch_table_is_the_code_and_the_docs_follow_it(self):
        """Which switch opens what, for anyone who downloads the app (the user's wish, 17/10): made from the tools
        themselves — every tool under its switch — and docs/claude-access.md is that table, word for word."""
        table = connector_tools.access_table()
        self.assertEqual([r["key"] for r in table], list(claude_policy.KEYS))
        self.assertEqual({t["name"] for r in table for t in r["tools"]}, set(connector_tools.TOOLS))
        where = lambda name: [r["key"] for r in table if any(t["name"] == name for t in r["tools"])]  # noqa: E731
        self.assertEqual(where("restore_backup"), ["change", "destroy"])
        self.assertEqual(where("host_command"), ["host_commands"])
        self.assertEqual(where("set_container_root_password"), ["host_commands"])  # it goes over SSH, as root
        notes = {t["name"]: t["notes"] for r in table for t in r["tools"]}
        self.assertIn("starting it also needs Power not Off", notes["create_vm"])
        self.assertIn("asks you for a password", notes["console_type_password"])
        self.assertIn("asks you for a password", notes["set_container_root_password"])
        self.assertIn("This app only", table[-1]["enforced"])
        doc = Path(__file__).resolve().parent.parent / "docs" / "claude-access.md"
        self.assertEqual(doc.read_text(encoding="utf-8"), connector_tools.access_markdown(),
                         "docs/claude-access.md is behind the code: run tools/claude_access_doc.py")

    def test_delete_takes_its_backups_but_not_the_protected(self):
        c = self.cluster
        for hours, protected in ((3, False), (2, True), (1, False)):
            c.backups.append(c._backup_entry(c.guests[102], "local", time.time() - hours * 3600, "test-box", protected))
        _, lines = self.words("delete_guest", host="demo-pve", vmid=102, reason="r")
        self.assertIn("With all its disks and snapshots, for good.", lines)
        self.assertTrue(any(ln.startswith("And its 2 backup(s), ") for ln in lines))
        self.assertIn("Its 1 protected backup(s) stay.", lines)
        out = self.run_tool("delete_guest", host="demo-pve", vmid=102, reason="r")
        self.assertNotIn(102, c.guests)
        left = self.pve.backups("pve", 102)
        self.assertEqual((out["backups_deleted"], out["backups_kept_protected"]), (2, [left[0]["volid"]]))
        self.assertNotIn("backups_failed", out)
        self.assertEqual(len(self.pve.backups("pve", 101)), 2)  # another guest's stay

    def test_delete_can_keep_the_backups(self):
        c = self.cluster
        c.backups.append(c._backup_entry(c.guests[102], "local", time.time() - 3600, "test-box", False))
        _, lines = self.words("delete_guest", host="demo-pve", vmid=102, keep_backups=True, reason="r")
        self.assertIn("Its backups are kept.", lines)
        out = self.run_tool("delete_guest", host="demo-pve", vmid=102, keep_backups=True, reason="r")
        self.assertEqual((out["status"], out["backups"]), ("done", "kept, as asked"))
        self.assertEqual(len(self.pve.backups("pve", 102)), 1)
        self.assertEqual(len(self.run_tool("list_backups", host="demo-pve", vmid=102)), 1)  # the guest is gone
        self.assertEqual(self.run_tool("list_backups", host="demo-pve", vmid=999), [])
        _, lines = self.words("delete_guest", host="demo-pve", vmid=200, reason="r")
        self.assertIn("It has no backups.", lines)

    def test_a_deleted_guest_comes_back_from_its_backup(self):
        c = self.cluster
        c.backups.append(c._backup_entry(c.guests[200], "local", time.time() - 60, "windows-11", False))
        volid = c.backups[-1]["volid"]
        self.run_tool("delete_guest", host="demo-pve", vmid=200, keep_backups=True, reason="r")
        self.assertNotIn(200, c.guests)
        self.assertEqual(connector_tools.TOOLS["restore_backup"].kind_of({}), "change")
        what, lines = self.words("restore_backup", host="demo-pve", vmid=200, volid=volid, reason="r")[:2]
        self.assertEqual(what, "Bring back VM 200 (windows-11), deleted since, from its backup")
        self.assertIn("As 200, with its old network addresses", lines[1])
        with self.assertRaises(connector_tools.ToolError):  # nothing to restore over
            self.run_tool("restore_backup", host="demo-pve", vmid=200, volid=volid, replace=True, reason="r")
        with self.assertRaises(connector_tools.ToolError):  # another guest's backup under this ID
            self.run_tool("restore_backup", host="demo-pve", vmid=200, volid=self.pve.backups("pve", 101)[0]["volid"],
                          reason="r")
        out = self.run_tool("restore_backup", host="demo-pve", vmid=200, volid=volid, reason="r")
        self.assertEqual((out["vmid"], out["status"], out["network_addresses"]), (200, "done", "its old ones (MAC)"))
        self.assertEqual(c.guests[200]["name"], "windows-11")
        self.assertNotIn("unique", c.restored_with)  # old MAC addresses
        self.assertEqual(c.restored_with["vmid"], "200")
        # its old ID taken meanwhile: the next free one
        self.run_tool("delete_guest", host="demo-pve", vmid=200, keep_backups=True, reason="r")
        c.guests[200] = {**c.guests[201], "vmid": 200, "name": "someone-else", "status": "stopped"}
        out = self.run_tool("restore_backup", host="demo-pve", vmid=200, volid=volid, reason="r")
        self.assertNotEqual(out["vmid"], 200)
        self.assertEqual(c.guests[out["vmid"]]["name"], "windows-11")

    def test_destroying(self):
        with self.assertRaises(connector_tools.ToolError):
            self.run_tool("delete_guest", host="demo-pve", vmid=100, reason="r")  # running
        self.run_tool("delete_guest", host="demo-pve", vmid=102, reason="r")
        self.assertNotIn(102, self.cluster.guests)
        self.run_tool("rollback_snapshot", host="demo-pve", vmid=101, snapshot="before-upgrade", reason="r")
        self.run_tool("delete_snapshot", host="demo-pve", vmid=101, snapshot="before-upgrade", reason="r")
        self.assertEqual(self.pve.snapshots("pve", "lxc", 101), [])
        protected = next(b for b in self.pve.backups("pve", 101) if b["protected"])
        with self.assertRaises(connector_tools.ToolError):
            self.run_tool("delete_backup", host="demo-pve", volid=protected["volid"], reason="r")
        other = next(b for b in self.pve.backups("pve", 101) if not b["protected"])
        self.run_tool("delete_backup", host="demo-pve", volid=other["volid"], reason="r")
        self.assertEqual(len(self.pve.backups("pve", 101)), 1)
        upid = self.cluster.long_task("vzdump", 101, ["INFO: starting"])
        self.run_tool("stop_task", host="demo-pve", upid=upid, reason="r")
        self.assertEqual(self.cluster.tasks[upid], "interrupted by signal")
        self.assertEqual(self.run_tool("host_power", host="demo-pve", action="reboot", reason="r")["sent"], "reboot")

    def test_cloud_image_releases(self):
        """The LTS releases offered (core/ubuntu_releases): those Ubuntu's index names, still supported — 22.04 is
        older than the app's ready-made VMs, an interim release is not an LTS."""
        self.assertEqual(list(self.run_tool("list_install_media", host="demo-pve")["cloud_images_offered"]),
                         ["24.04", "26.04"])  # (no network: the list built in)
        with self.assertRaisesRegex(connector_tools.ToolError, "Ubuntu 22.04 is not offered: .*24.04, 26.04"):
            self.words("get_cloud_image", host="demo-pve", release="22.04", reason="r")
        index = {"index": {ubuntu_releases.IMAGES: {"products": [f"com.ubuntu.cloud:server:{v}:amd64" for v in
                                                                ("22.04", "24.04", "26.04", "26.10", "28.04")]}}}
        with mock.patch.object(ubuntu_releases, "fetch_index", return_value=index), \
                mock.patch.object(ubuntu_releases, "fetch_size_mb", return_value=912):
            offered = self.run_tool("list_install_media", host="demo-pve")["cloud_images_offered"]
        self.assertEqual(list(offered), ["24.04", "26.04", "28.04"])  # a new LTS, by itself
        self.assertEqual(offered["28.04"], "https://cloud-images.ubuntu.com/releases/28.04/release/"
                                           "ubuntu-28.04-server-cloudimg-amd64.img")
        what, _ = self.words("get_cloud_image", host="demo-pve", release="28.04", reason="r")
        self.assertEqual(what, "Download Ubuntu 28.04 Server (cloud image, 912 MB) onto Home server (demo)")

    def test_cloud_images_and_passwords(self):
        what, _ = self.words("get_cloud_image", host="demo-pve", release="26.04", reason="r")
        self.assertEqual(what, "Download Ubuntu 26.04 Server (cloud image, 865 MB) onto Home server (demo)")
        got = self.run_tool("get_cloud_image", host="demo-pve", release="26.04", reason="r")
        image = "local:import/ubuntu-26.04-server-cloudimg-amd64.qcow2"
        self.assertEqual(got["image"], image)
        self.assertEqual(self.run_tool("get_cloud_image", host="demo-pve", release="26.04", reason="r")["status"],
                         "already on the host")  # downloaded once
        self.assertIn(image, self.run_tool("list_install_media", host="demo-pve")["cloud_images"])
        tool = connector_tools.TOOLS["create_cloud_vm"]
        self.assertEqual(tool.secret_prompt({"name": "web", "username": "nikos"}),
                         "Password for the user 'nikos' in the new VM web")
        made = self.run_tool("create_cloud_vm", secret="my pass", host="demo-pve", name="web", image=image,
                             ssh_public_key="ssh-ed25519 AAAA me@pc", reason="r")
        vmid = made["vmid"]
        self.assertNotIn("my pass", json.dumps(made))  # never handed back to Claude
        self.assertNotIn(vmid, self.cluster.secrets)  # not through Proxmox's cloud-init drive any more
        cfg = self.pve.guest_config("pve", "qemu", vmid)
        self.assertNotIn("ciuser", cfg)
        disc = cfg["ide2"].split(",")[0]
        self.assertRegex(disc, r"^local:iso/pvc-setup-\d+-[0-9a-f]{6}\.iso$")  # the app's setup disc, a server too
        _, files = read_iso(self.cluster.files[disc.split("/")[1]], joliet=True)
        self.assertNotIn(b"my pass", files["user-data"])
        data = json.loads(files["user-data"].decode().split("\n", 1)[1])
        self.assertEqual(data["password"], cloudseed.sha512_crypt("my pass", data["password"].split("$")[2]))
        self.assertEqual((data["ssh_authorized_keys"], data["packages"]), (["ssh-ed25519 AAAA me@pc"],
                                                                          ["qemu-guest-agent"]))
        self.assertNotIn("rdp-password", files)
        self.assertEqual((data["user"]["sudo"], made["sudo"]), ("ALL=(ALL) ALL", "asks for the user's password"))
        self.assertIn("sudo asks for that password", self.words("create_cloud_vm", host="demo-pve", name="w3",
                                                                image=image, reason="r")[1][1])
        self.assertIn("sudo without a password", self.words("create_cloud_vm", host="demo-pve", name="w3",
                                                            image=image, sudo_asks_password=False, reason="r")[1][1])
        self.assertIn("installs the updates and the QEMU guest agent", " ".join(made["next_steps"]))
        self.assertIn(f"import-from={image}", cfg["scsi0"])
        self.assertEqual((self.cluster.guests[vmid]["disk_gb"], self.status(vmid)), (20, "running"))
        self.assertNotIn("tablet", cfg)  # the server edition: the default display, which keeps Proxmox's tablet
        self.assertEqual(cfg["cpu"], "x86-64-v2-AES")  # not the API's kvm64
        desk = self.run_tool("create_cloud_vm", secret="x", host="demo-pve", name="desk", image=image,
                             edition="desktop", start=False, sudo_asks_password=False, reason="r")
        dcfg = self.pve.guest_config("pve", "qemu", desk["vmid"])
        _, dfiles = read_iso(self.cluster.files[dcfg["ide2"].split(",")[0].split("/")[1]], joliet=True)
        self.assertNotIn("sudo", json.loads(dfiles["user-data"].decode().split("\n", 1)[1])["user"])
        self.assertEqual(desk["sudo"], "no password")
        self.assertEqual((dcfg["vga"], dcfg["memory"], dcfg["cores"], dcfg["cpu"], self.status(desk["vmid"])),
                         ("qxl", 8192, 4, "host", "stopped"))
        self.assertEqual(str(dcfg["tablet"]), "1")  # SPICE would leave it out
        self.assertIn("installs Ubuntu Desktop", " ".join(desk["next_steps"]))  # by itself, from the setup disc
        self.assertNotIn("ciuser", dcfg)  # the app's own cloud-init disc instead of Proxmox's drive
        self.assertRegex(dcfg["ide2"], r"^local:iso/pvc-setup-\d+-[0-9a-f]{6}\.iso,media=cdrom$")
        for bad in ({"image": "local:import/nope.qcow2"}, {"image": image, "username": "Root!"}):
            with self.assertRaises(connector_tools.ToolError):
                self.run_tool("create_cloud_vm", secret="x", host="demo-pve", name="w2", reason="r", **bad)
        template = self.pve.templates("pve")[0]["volid"]
        ct = self.run_tool("create_container", secret="rootpw1", host="demo-pve", hostname="db", template=template,
                           reason="r")
        self.assertEqual(self.cluster.secrets[ct["vmid"]], "rootpw1")
        self.assertNotIn("rootpw1", json.dumps(ct))
        self.assertEqual(connector_tools.TOOLS["create_container"].secret_min, 5)  # Proxmox's own rule
        with self.assertRaises(PveError):
            self.run_tool("create_container", secret="abc", host="demo-pve", hostname="db2", template=template,
                          reason="r")

    def run_with(self, tool_name, /, secret="", kinds=None, **args):
        """run_tool, with the discs the app would keep (ctx.remember) and chosen switches not Off."""
        tool = connector_tools.TOOLS[tool_name]
        ctx = self.ctx()
        ctx.secret, kept = secret, []
        ctx.remember = kept.append
        if kinds is not None:
            ctx.kinds = frozenset(kinds)
        return tool.run(ctx, connector_tools.check(tool, args)), kept

    def test_ubuntu_server_iso_that_installs_itself(self):
        iso = "local:iso/ubuntu-24.04.1-live-server-amd64.iso"  # (the pretend host's)
        args = dict(host="demo-pve", name="srv-ai", iso=iso, profile="linux", linux_user="nikos",
                    ssh_public_key="ssh-ed25519 AAAA me@pc", static_ip="192.168.1.60", start=True, reason="r")
        tool = connector_tools.TOOLS["create_vm"]
        self.assertEqual(tool.secret_prompt(args), "Password for the user 'nikos' in the new VM srv-ai")
        _, lines = self.words("create_vm", **args)
        said = " ".join(lines)
        self.assertIn("Ubuntu Server installs itself: user 'nikos'", said)
        self.assertIn("address 192.168.1.60/24, gateway 192.168.1.1, DNS 192.168.1.1", said)  # the host's network
        self.assertIn("types yes at the installer's 'Continue with autoinstall?'", said)
        watched = []
        with mock.patch.object(autoinstall, "answer_question", lambda pve, node, vmid: watched.append((pve, vmid))):
            out, kept = self.run_with("create_vm", secret="Srv-Pass-5", **args)
            for t in [t for t in threading.enumerate() if t.name.startswith("autoinstall-")]:
                t.join(5)
        vmid = out["vmid"]
        self.assertNotIn("Srv-Pass-5", json.dumps(out))
        cfg = self.pve.guest_config("pve", "qemu", vmid)
        disc = cfg["ide3"].split(",")[0]
        self.assertEqual((cfg["ide2"].split(",")[0], str(cfg["agent"])), (iso, "1"))  # the ISO stays; the agent on
        self.assertEqual(kept, [{**kept[0], "vmid": vmid, "volid": disc, "drive": "ide3", "agent": True}])
        label, files = read_iso(self.cluster.files[disc.split("/")[1]], joliet=True)
        self.assertEqual((label, sorted(files)), ("cidata", ["meta-data", "user-data"]))
        self.assertNotIn(b"Srv-Pass-5", files["user-data"])
        ai = json.loads(files["user-data"].decode().split("\n", 1)[1])["autoinstall"]
        self.assertEqual((ai["identity"]["username"], ai["identity"]["hostname"], ai["timezone"]),
                         ("nikos", "srv-ai", "Europe/Athens"))
        self.assertEqual(ai["identity"]["password"],
                         cloudseed.sha512_crypt("Srv-Pass-5", ai["identity"]["password"].split("$")[2]))
        self.assertEqual(ai["network"]["ethernets"]["ens18"]["addresses"], ["192.168.1.60/24"])
        self.assertEqual([v for _p, v in watched], [vmid])  # the question watched for, with the app's token
        self.assertIs(watched[0][0].pve, self.pve)  # (through OnlyIfHeld: its console only while it holds the disc)
        self.assertIn("types yes", out["question"])
        for bad, words in (({"profile": "win11"}, "only with the linux profile"),
                           ({"iso": "local:iso/ubuntu-22.04.5-live-server-amd64.iso"}, "from 24.04 on"),
                           ({"linux_user": "Root!"}, "linux_user: small letters"),
                           ({"linux_user": None}, "give linux_user too"),
                           ({"static_ip": "10.0.0.5"}, "not in the host's network"),
                           ({"static_ip": "192.168.1.10"}, "the Proxmox host's own address")):
            a = {k: v for k, v in {**args, "name": "srv-2", **bad}.items() if v is not None}
            self.cluster.isos.append("local:iso/ubuntu-22.04.5-live-server-amd64.iso")
            with self.assertRaises(connector_tools.ToolError) as caught:
                self.run_with("create_vm", secret="pw", **a)
            self.assertIn(words, str(caught.exception))

    def test_ready_made_ubuntu_with_a_static_address(self):
        image = self.run_tool("get_cloud_image", host="demo-pve", release="24.04", reason="r")["image"]
        args = dict(host="demo-pve", name="srv", image=image, static_ip="192.168.1.61", start=False, reason="r")
        _, lines = self.words("create_cloud_vm", **args)
        self.assertIn("address 192.168.1.61/24, gateway 192.168.1.1", lines[0])
        out, kept = self.run_with("create_cloud_vm", secret="pw", **args)
        _, files = read_iso(self.cluster.files[kept[0]["volid"].split("/")[1]], joliet=True)
        card = json.loads(files["network-config"])["ethernets"]["ens18"]
        self.assertEqual((card["dhcp4"], card["addresses"], card["routes"], card["nameservers"]),
                         (False, ["192.168.1.61/24"], [{"to": "default", "via": "192.168.1.1"}],
                          {"addresses": ["192.168.1.1"], "search": ["lan"]}))
        with self.assertRaises(connector_tools.ToolError):
            self.run_with("create_cloud_vm", secret="pw", **{**args, "name": "srv2", "static_ip": "192.168.1.1"})

    def test_windows_10_by_hand_is_a_vm_like_any_other(self):
        """Windows 10 cannot install itself (refused in test_windows_that_installs_itself); without windows_user its
        ISO makes a VM like any other, for a hand install (second eye #25: no test said so)."""
        iso = "local:iso/Win10_22H2_English_x64v1.iso"
        self.cluster.isos += [iso]
        out = self.run_tool("create_vm", host="demo-pve", name="win-10-by-hand", iso=iso, profile="win11",
                            start=False, reason="r")
        cfg = self.pve.guest_config("pve", "qemu", out["vmid"])
        self.assertEqual(cfg["ide2"], f"{iso},media=cdrom")
        self.assertNotIn("ide3", cfg)  # no answer disc
        self.assertNotIn("windows", out)

    def test_windows_that_installs_itself(self):
        iso, virtio = "local:iso/Win11_25H2_Greek_x64.iso", "local:iso/virtio-win.iso"
        self.cluster.isos += [iso, virtio]
        args = dict(host="demo-pve", name="win-desk", iso=iso, profile="win11", virtio_iso=virtio,
                    windows_user="nikos", remote_desktop=True, dark_theme=True, start=True, reason="r")
        tool = connector_tools.TOOLS["create_vm"]
        self.assertEqual(tool.secret_prompt(args), "Password for the Windows user 'nikos' in the new VM win-desk")
        self.assertEqual(tool.secret_prompt({"name": "x"}), "")  # no Windows setup: no password asked
        self.assertEqual(tool.also_of(args), ("power",))  # the start (Enter at the boot question: the app's own)
        what, lines = self.words("create_vm", **args)
        self.assertIn("Windows installs itself: Windows 11 Pro, el-GR, user 'nikos'", " ".join(lines))
        self.assertIn("Remote Desktop on, dark theme", " ".join(lines))
        self.assertIn("no second approval", " ".join(lines))
        watched = []
        with mock.patch.object(setupdisc, "answer_boot_prompt", lambda pve, node, vmid: watched.append((pve, vmid))):
            out, kept = self.run_with("create_vm", secret="Win-Pass-77", **args)
            for t in [t for t in threading.enumerate() if t.name.startswith("boot-prompt-")]:
                t.join(5)
        vmid = out["vmid"]
        self.assertNotIn("Win-Pass-77", json.dumps(out))
        cfg = self.pve.guest_config("pve", "qemu", vmid)
        disc = cfg["ide3"].split(",")[0]
        self.assertTrue(setupdisc.is_setup_disc(disc))
        self.assertEqual(kept, [{**kept[0], "host": "demo-pve", "vmid": vmid, "volid": disc, "drive": "ide3",
                                 "agent": True}])
        _, files = read_iso(self.cluster.files[disc.split("/")[1]], joliet=True)
        xml = files["autounattend.xml"].decode()
        self.assertIn("<Name>nikos</Name>", xml)
        self.assertIn(winsetup.hidden("Win-Pass-77", "Password"), xml)
        self.assertIn("<UILanguage>el-GR</UILanguage>", xml)
        self.assertNotIn("Win-Pass-77", xml)
        self.assertIn("<TimeZone>GTB Standard Time</TimeZone>", xml)  # the Proxmox host's (Europe/Athens here)
        self.assertIn("<InputLocale>en-US;el-GR</InputLocale>", xml)
        self.assertEqual(self.status(vmid), "running")
        self.assertEqual([v for _p, v in watched], [vmid])  # its screen watched (in the background) …
        self.assertIs(watched[0][0].pve, self.pve)  # … with the app's own token (ctx.admin; the same client here)
        self.assertIn("watches its screen", out["boot_key"])
        # Console Off: the app answers it all the same (the user's exception: it waits only seconds)
        with mock.patch.object(setupdisc, "answer_boot_prompt", lambda pve, node, vmid: watched.append((pve, vmid))):
            out, _ = self.run_with("create_vm", secret="pw", kinds=("read", "change", "power"),
                                   **{**args, "name": "win-2"})
            for t in [t for t in threading.enumerate() if t.name.startswith("boot-prompt-")]:
                t.join(5)
        self.assertIn("watches its screen", out["boot_key"])
        self.assertEqual(len(watched), 2)
        out = self.run_tool("list_install_media", host="demo-pve")
        self.assertFalse([i for i in out["isos"] if "pvc-setup" in i])  # the answer disc is not one to install from
        for bad, words in (({"iso": virtio}, "VirtIO drivers disc"),
                           ({"profile": "linux"}, "only with the win11 profile"),
                           ({"profile": "win10"}, "must be one of: linux, win11, other"),  # (no longer offered)
                           ({"iso": "local:iso/Win10_22H2_English_x64v1.iso"}, "Windows 10 cannot install itself"),
                           ({"edition": "Windows 10 Pro"}, "Windows 10 cannot install itself"),
                           ({"windows_user": None, "remote_desktop": True}, "give windows_user too"),
                           ({"edition": "Windows 11 Home"}, "Home"),
                           ({"windows_user": "Guest"}, "Windows' own")):
            a = {k: v for k, v in {**args, "name": "win-3", **bad}.items() if v is not None}
            with self.assertRaises(connector_tools.ToolError) as caught:
                self.run_with("create_vm", secret="pw", **a)
            self.assertIn(words, str(caught.exception))

    def test_windows_server_from_microsofts_evaluation_iso(self):
        """01/12, VM 337: Microsoft's free Windows Server 2022 ISO names its images "… Standard Evaluation (Desktop
        Experience)", and with the list's "Windows Server 2022 Standard (Desktop Experience)" Setup stopped at its list
        of images. The app adds "Evaluation" on an evaluation ISO; on a Server ISO a Windows 11 edition is refused."""
        iso, virtio = "local:iso/SERVER_EVAL_x64FRE_en-us.iso", "local:iso/virtio-win.iso"
        self.cluster.isos += [iso, virtio]
        args = dict(host="demo-pve", name="srv", iso=iso, profile="win11", virtio_iso=virtio, windows_user="nikos",
                    start=False, reason="r")
        with self.assertRaises(connector_tools.ToolError) as caught:  # the default edition, Windows 11 Pro
            self.run_with("create_vm", secret="Srv-Pass-77", **args)
        self.assertEqual(str(caught.exception), winsetup.SERVER_ISO_EDITION + ".")
        out, _ = self.run_with("create_vm", secret="Srv-Pass-77",
                               **{**args, "edition": "Windows Server 2022 Standard (Desktop Experience)"})
        self.assertEqual(out["windows"]["edition"], "Windows Server 2022 Standard Evaluation (Desktop Experience)")
        disc = self.pve.guest_config("pve", "qemu", out["vmid"])["ide3"].split(",")[0]
        _, files = read_iso(self.cluster.files[disc.split("/")[1]], joliet=True)
        xml = files["autounattend.xml"].decode()
        self.assertIn("<Key>/IMAGE/NAME</Key><Value>Windows Server 2022 Standard Evaluation (Desktop Experience)"
                      "</Value>", xml)
        self.assertIn("\\vioscsi\\2k22\\amd64</Path>", xml)  # Server 2022's drivers on the VirtIO disc
        self.assertIn("<AdministratorPassword>", xml)  # (Server's Administrator gets the same password)
        self.assertNotIn("Srv-Pass-77", xml)

    def first_start_ctx(self, discs):
        """A context whose app keeps `discs` (the settings' setup_discs) — the first starts the connector asks it."""
        ctx = self.ctx()
        ctx.awaiting = lambda v: [dict(e) for e in setupdisc.awaiting_starts(discs, "demo-pve", v)]
        ctx.booted = lambda v, on, volid=None: setupdisc.mark_booted(discs, "demo-pve", v, on, volid)
        return ctx

    def test_question_answered_at_the_first_start_of_a_vm_made_without_it(self):
        """01/12, VM 332: made with start false and started later, nobody pressed a key at Windows' "Press any key to
        boot from CD or DVD" — it went on to the network boot. Now the app answers it at the first start, whoever
        starts it (here Claude; the app's own page: SetupDiscViewTest)."""
        iso, virtio = "local:iso/Win11_25H2_English_x64.iso", "local:iso/virtio-win.iso"
        self.cluster.isos += [iso, virtio]
        out, kept = self.run_with("create_vm", secret="pw-later", host="demo-pve", name="win-later", iso=iso,
                                  profile="win11", virtio_iso=virtio, windows_user="nikos", start=False, reason="r")
        vmid = out["vmid"]
        self.assertEqual((kept[0]["kind"], kept[0]["booted"]), ("windows", False))
        self.assertIn("when it is started", out["boot_key"])
        self.assertEqual(self.status(vmid), "stopped")
        tool = connector_tools.TOOLS["guest_power"]
        start = connector_tools.check(tool, dict(host="demo-pve", vmid=vmid, action="start", reason="r"))
        _, lines = tool.words(self.first_start_ctx(kept), start)
        self.assertIn("starts for the first time: the app itself presses Enter at the installer's 'Press any key",
                      " ".join(lines))
        watched = []
        with mock.patch.object(setupdisc, "answer_boot_prompt", lambda pve, node, v: watched.append(v)):
            out = tool.run(self.first_start_ctx(kept), start)
            for t in [t for t in threading.enumerate() if t.name.startswith("boot-prompt-")]:
                t.join(5)
        self.assertEqual((watched, self.status(vmid), kept[0]["booted"]), ([vmid], "running", True))
        self.assertIn("watches its screen and presses Enter", out["installer_question"])
        # the next start is an ordinary one (Windows is on its disk by then)
        self.run_tool("guest_power", host="demo-pve", vmid=vmid, action="stop", reason="r")
        # … and a VM that got the number of one deleted before its first start is another VM: no key for it
        # (second eye, 01/12) — it does not hold the disc
        kept[0]["booted"] = False
        cfg = self.cluster.guests[vmid]["cfg"]
        disc_drive = kept[0]["drive"]
        held, cfg[disc_drive] = cfg[disc_drive], "none,media=cdrom"
        _, lines = tool.words(self.first_start_ctx(kept), start)
        self.assertNotIn("first time", " ".join(lines))
        out = tool.run(self.first_start_ctx(kept), start)
        self.assertNotIn("installer_question", out)
        self.assertEqual(watched, [vmid])
        self.assertFalse(kept[0]["booted"])  # (its own entry, left to the tidying)
        self.run_tool("guest_power", host="demo-pve", vmid=vmid, action="stop", reason="r")
        cfg[disc_drive], kept[0]["booted"] = held, True
        _, lines = tool.words(self.first_start_ctx(kept), start)
        self.assertNotIn("first time", " ".join(lines))
        out = tool.run(self.first_start_ctx(kept), start)
        self.assertNotIn("installer_question", out)
        self.assertEqual(watched, [vmid])

    def test_two_discs_of_one_number_only_the_held_one_is_answered(self):
        """Second eye #3, 01/12: a VM made without starting, deleted and made again with the same number before the
        tidying — two entries. Only the disc the VM holds is its own: its start is answered and marked; the deleted
        VM's entry is left alone (the tidying deletes its disc)."""
        iso, virtio = "local:iso/Win11_25H2_English_x64.iso", "local:iso/virtio-win.iso"
        self.cluster.isos += [iso, virtio]
        out, kept = self.run_with("create_vm", secret="pw", host="demo-pve", name="win-again", iso=iso,
                                  profile="win11", virtio_iso=virtio, windows_user="nikos", start=False, reason="r")
        vmid = out["vmid"]
        old = setupdisc.entry("demo-pve", "pve", vmid, f"local:iso/pvc-setup-{vmid}-0ld0ld.iso", "ide3", True,
                              kind="windows", booted=False)
        discs = [old, kept[0]]
        tool = connector_tools.TOOLS["guest_power"]
        start = connector_tools.check(tool, dict(host="demo-pve", vmid=vmid, action="start", reason="r"))
        watched = []
        with mock.patch.object(setupdisc, "answer_boot_prompt", lambda pve, node, v: watched.append(v)):
            out = tool.run(self.first_start_ctx(discs), start)
            for t in [t for t in threading.enumerate() if t.name.startswith("boot-prompt-")]:
                t.join(5)
        self.assertEqual(watched, [vmid])
        self.assertIn("installer_question", out)
        self.assertEqual((old["booted"], kept[0]["booted"]), (False, True))
        # a watch whose VM no longer holds the disc sends nothing: its console does not open
        guard = setupdisc.OnlyIfHeld(self.pve, "pve", vmid, old)
        with self.assertRaises(setupdisc.NotHeld):
            guard.open_vnc("pve", "qemu", vmid)
        self.assertTrue(setupdisc.OnlyIfHeld(self.pve, "pve", vmid, kept[0]).holds())
        # bulk_power the same: the held disc answered, the other entry left alone
        self.run_tool("guest_power", host="demo-pve", vmid=vmid, action="stop", reason="r")
        kept[0]["booted"] = False
        bulk = connector_tools.TOOLS["bulk_power"]
        args = connector_tools.check(bulk, dict(host="demo-pve", vmids=[vmid], action="start", reason="r"))
        clients = []
        with mock.patch.object(setupdisc, "answer_boot_prompt",
                               lambda pve, node, v: (clients.append(pve), watched.append(v))):
            out = bulk.run(self.first_start_ctx(discs), args)
            for t in [t for t in threading.enumerate() if t.name.startswith("boot-prompt-")]:
                t.join(5)
        self.assertEqual(watched, [vmid, vmid])
        self.assertEqual([c.disc["volid"] for c in clients], [kept[0]["volid"]])  # guarded by the held disc
        self.assertIn(str(vmid), out[0]["installer_questions"])
        self.assertEqual((old["booted"], kept[0]["booted"]), (False, True))
        # and when the VM's config cannot be read, nothing is sent (the host's page looks again later)
        kept[0]["booted"] = False
        self.run_tool("guest_power", host="demo-pve", vmid=vmid, action="stop", reason="r")
        with mock.patch.object(DemoPve, "guest_config", side_effect=PveError("timed out")):
            out = tool.run(self.first_start_ctx(discs), start)
        self.assertNotIn("installer_question", out)
        self.assertFalse(kept[0]["booted"])

    def test_a_first_start_that_fails_in_proxmox_stays_the_first(self):
        """Second eye, 01/12: the mark was taken back only when Proxmox refused the start at once; a start whose task
        failed (no memory, the ISO's storage away…), or a VM that never ran, kept it — and the next start went
        unwatched, the network boot of VM 332 again."""
        iso, virtio = "local:iso/Win11_25H2_English_x64.iso", "local:iso/virtio-win.iso"
        self.cluster.isos += [iso, virtio]
        out, kept = self.run_with("create_vm", secret="pw", host="demo-pve", name="win-fail", iso=iso,
                                  profile="win11", virtio_iso=virtio, windows_user="nikos", start=False, reason="r")
        vmid = out["vmid"]
        tool = connector_tools.TOOLS["guest_power"]
        start = connector_tools.check(tool, dict(host="demo-pve", vmid=vmid, action="start", reason="r"))
        failed = connector_tools.ToolError("The task failed: start failed: cannot allocate memory.")
        with mock.patch.object(connector_tools, "finish", side_effect=failed), self.assertRaises(ToolError_):
            tool.run(self.first_start_ctx(kept), start)
        self.assertFalse(kept[0]["booted"])  # the task failed: still the first start
        with mock.patch.object(setupdisc, "answer_first_question", lambda *a, **k: None):  # started, but never ran
            out = tool.run(self.first_start_ctx(kept), start)
            for t in [t for t in threading.enumerate() if t.name.startswith("boot-prompt-")]:
                t.join(5)
        self.assertIn("installer_question", out)
        self.assertFalse(kept[0]["booted"])
        # create_vm with start: its own start failing takes its mark back too
        ctx = self.first_start_ctx(kept)
        ctx.secret, ctx.remember = "pw", kept.append
        tool = connector_tools.TOOLS["create_vm"]
        args = connector_tools.check(tool, dict(host="demo-pve", name="win-fail-2", iso=iso, profile="win11",
                                                virtio_iso=virtio, windows_user="nikos", start=True, reason="r"))
        real_finish = connector_tools.finish

        def start_fails(ctx_, node, upid, wait=connector_tools.WAIT_S):
            if "qmstart" in str(upid):
                raise failed
            return real_finish(ctx_, node, upid, wait)

        with mock.patch.object(connector_tools, "finish", start_fails), self.assertRaises(ToolError_):
            tool.run(ctx, args)
        self.assertEqual((kept[-1]["kind"], kept[-1]["booted"]), ("windows", False))

    def test_a_failed_first_start_stays_the_first_and_bulk_start_answers_it(self):
        iso = "local:iso/ubuntu-24.04.1-live-server-amd64.iso"
        out, kept = self.run_with("create_vm", secret="Srv-Pass-5", host="demo-pve", name="srv-later", iso=iso,
                                  profile="linux", linux_user="nikos", start=False, reason="r")
        vmid = out["vmid"]
        self.assertEqual((kept[0]["kind"], kept[0]["booted"]), ("ubuntu", False))
        self.assertIn("types yes", out["question"])
        ctx = self.first_start_ctx(kept)
        tool = connector_tools.TOOLS["guest_power"]
        with mock.patch.object(ctx.pve, "guest_action", side_effect=PveError("VM is locked (create)")):
            with self.assertRaises(PveError):
                tool.run(ctx, connector_tools.check(tool, dict(host="demo-pve", vmid=vmid, action="start",
                                                               reason="r")))
        self.assertFalse(kept[0]["booted"])  # taken back: the next start is still the first
        bulk = connector_tools.TOOLS["bulk_power"]
        args = connector_tools.check(bulk, dict(host="demo-pve", vmids=[vmid], action="start", reason="r"))
        _, lines = bulk.words(self.first_start_ctx(kept), args)
        self.assertIn(f"VM {vmid} was made to install itself", " ".join(lines))
        watched = []
        with mock.patch.object(autoinstall, "answer_question", lambda pve, node, v: watched.append(v)):
            out = bulk.run(self.first_start_ctx(kept), args)
            for t in [t for t in threading.enumerate() if t.name.startswith("autoinstall-")]:
                t.join(5)
        self.assertEqual((watched, kept[0]["booted"]), ([vmid], True))
        self.assertIn("types yes", out[0]["installer_questions"][str(vmid)])
        kept[0]["booted"] = False  # a Bulk Start that fails takes the mark back as well
        with mock.patch.object(DemoPve, "start_all", side_effect=PveError("start failed")), \
                self.assertRaises(PveError):
            bulk.run(self.first_start_ctx(kept), args)
        self.assertFalse(kept[0]["booted"])

    def test_desktop_with_remote_desktop(self):
        image = self.run_tool("get_cloud_image", host="demo-pve", release="24.04", reason="r")["image"]
        args = dict(host="demo-pve", name="desk", image=image, edition="desktop", remote_desktop=True,
                    dark_theme=True, username="nikos", start=False, reason="r")
        _, lines = self.words("create_cloud_vm", **args)
        self.assertIn("Ubuntu's own Remote Desktop", " ".join(lines))
        self.assertIn("for Remote Desktop the password itself too", " ".join(lines))
        out, kept = self.run_with("create_cloud_vm", secret="Lnx-Pass-9", **args)
        self.assertNotIn("Lnx-Pass-9", json.dumps(out))
        cfg = self.pve.guest_config("pve", "qemu", out["vmid"])
        disc = cfg["ide2"].split(",")[0]
        self.assertEqual((kept[0]["volid"], kept[0]["drive"], kept[0]["agent"]), (disc, "ide2", True))
        label, files = read_iso(self.cluster.files[disc.split("/")[1]], joliet=True)
        self.assertEqual(label, "cidata")
        data = json.loads(files["user-data"].decode().split("\n", 1)[1])
        self.assertIn("gnome-remote-desktop", data["packages"])
        self.assertEqual(files["rdp-password"], b"Lnx-Pass-9\n")  # for grdctl, beside user-data (not in it)
        self.assertNotIn(b"Lnx-Pass-9", files["user-data"])
        self.assertIn(["dconf", "update"], data["runcmd"])
        self.assertEqual((data["timezone"], data["keyboard"]["layout"]), ("Europe/Athens", "us,gr"))  # the host's
        self.assertEqual(data["password"], cloudseed.sha512_crypt("Lnx-Pass-9", data["password"].split("$")[2]))
        self.assertNotIn(out["vmid"], self.cluster.secrets)  # not through Proxmox's cloud-init this time
        self.assertIn("connect to its address, port 3389", " ".join(out["next_steps"]))
        self.assertIn("self-signed certificate", " ".join(out["next_steps"]))
        for bad in ({"dark_theme": False}, {"remote_desktop": False}):
            with self.assertRaises(connector_tools.ToolError):  # a server has no desktop for either
                self.run_with("create_cloud_vm", secret="x", **{**args, "name": "srv", "edition": "server", **bad})

    def test_typing_a_password(self):
        what, lines, picture = self.words("console_type_password", host="demo-pve", vmid=201, reason="login")
        self.assertEqual(what, "Type a password into the console of VM 201 (ubuntu-desktop)")
        self.assertTrue(picture.startswith(b"\x89PNG"))  # the screen, for the user to see where it goes
        with self.assertRaises(connector_tools.ToolError):
            self.run_tool("console_type_password", host="demo-pve", vmid=201, reason="r")  # nothing typed by the user
        out = self.run_tool("console_type_password", secret="Ab1", host="demo-pve", vmid=201, reason="r")
        self.assertNotIn("Ab1", json.dumps(out))
        server = self.cluster.consoles[-1]
        self.assertTrue(wait_for(lambda: [k[2] for k in server.keys if k[1]][-1:] == [0xFF0D]))
        self.assertEqual([k[2] for k in server.keys if k[1]],
                         [0xFFE1, ord("A"), ord("b"), ord("1"), 0xFF0D])  # (presses) Shift+A, b, 1, then Enter
        tool = connector_tools.TOOLS["console_type_password"]
        self.assertEqual((tool.repeat_secret({}), tool.repeat_secret({"confirm": True})), (False, True))
        self.assertIn("both fields", tool.secret_prompt({"confirm": True}))
        _, lines, _ = self.words("console_type_password", host="demo-pve", vmid=201, confirm=True, reason="r")
        self.assertIn("presses Tab, and types it again", lines[0])
        out = self.run_tool("console_type_password", secret="x9", host="demo-pve", vmid=201, confirm=True,
                            enter=False, reason="r")
        self.assertIn("Tab, and again", out["typed"])
        server = self.cluster.consoles[-1]
        self.assertTrue(wait_for(lambda: len([k for k in server.keys if k[1]]) >= 5))
        self.assertEqual([k[2] for k in server.keys if k[1]], [ord("x"), ord("9"), 0xFF09, ord("x"), ord("9")])
        before = len(self.cluster.consoles)
        with self.assertRaises(connector_tools.ToolError) as caught:
            self.run_tool("console_type_password", secret="καλημέρα1", host="demo-pve", vmid=201, reason="r")
        self.assertNotIn("καλημέρα", str(caught.exception))  # the password is never repeated back
        self.assertEqual(len(self.cluster.consoles), before)  # nothing was typed: no console was even opened

    def test_password_and_a_click_on_its_confirmation(self):
        tool = connector_tools.TOOLS["console_type_password"]
        self.assertTrue(tool.repeat_secret({"confirm_at": [5, 6]}))
        self.assertIn("both fields", tool.secret_prompt({"confirm_at": [5, 6]}))
        _, lines, picture = self.words("console_type_password", host="demo-pve", vmid=201, confirm_at=[300, 200],
                                       enter=False, reason="r")
        self.assertIn("clicks the second field — the red mark", lines[0])
        self.assertTrue(picture.startswith(b"\x89PNG"))
        out = self.run_tool("console_type_password", secret="k7", host="demo-pve", vmid=201, confirm_at=[300, 200],
                            enter=False, reason="r")
        self.assertIn("a click on the second field", out["typed"])
        typed, clicked, again = self.cluster.consoles[-3:]  # three short visits: type, click, type
        self.assertTrue(wait_for(lambda: len([k for k in again.keys if k[1]]) >= 2))
        self.assertEqual([k[2] for k in typed.keys if k[1]], [ord("k"), ord("7")])
        self.assertIn((1, 300, 200), clicked.pointer)
        self.assertEqual([k[2] for k in again.keys if k[1]], [ord("k"), ord("7")])
        before = len(self.cluster.consoles)
        for bad in ([5000, 10], [1], [1, -1], ["1", 2]):
            with self.assertRaises(connector_tools.ToolError):  # refused before anything is typed
                self.words("console_type_password", host="demo-pve", vmid=201, confirm_at=bad, reason="r")
        self.assertEqual([c.keys for c in self.cluster.consoles[before:]], [[]] * (len(self.cluster.consoles) - before))
        with self.assertRaises(connector_tools.ToolError):
            self.words("console_type_password", host="demo-pve", vmid=201, confirm=True, confirm_at=[1, 1],
                       reason="r")

    def test_console_click(self):
        out = self.run_tool("console_click", host="demo-pve", vmid=201, x=5, y=6, reason="r")
        self.assertEqual((out["done"], out["at_screen_pixel"]), ("clicked", [5, 6]))
        server = self.cluster.consoles[-1]
        self.assertTrue(wait_for(lambda: len(server.pointer) >= 3))
        before = len(self.cluster.consoles)
        what, lines, picture = self.words("console_click", host="demo-pve", vmid=201, x=5, y=6, double=True,
                                          reason="r")
        self.assertEqual((what, picture), ("Double-click on the screen of VM 201 (ubuntu-desktop)", None))
        self.assertEqual(len(self.cluster.consoles), before)  # no window to show it: no picture taken
        tool = connector_tools.TOOLS["console_click"]
        ctx = self.ctx()
        ctx.showing = True
        what, lines, picture = tool.words(ctx, connector_tools.check(
            tool, {"host": "demo-pve", "vmid": 201, "x": 5, "y": 6, "scroll": 3, "reason": "r"}))
        self.assertEqual(what, "Scroll up 3 on the screen of VM 201 (ubuntu-desktop)")
        self.assertTrue(picture.startswith(b"\x89PNG"))
        self.assertIn("red mark", lines[0])
        with self.assertRaises(connector_tools.ToolError):
            self.run_tool("console_click", host="demo-pve", vmid=201, x=5000, y=6, reason="r")  # off the screen
        with self.assertRaises(connector_tools.ToolError):
            self.run_tool("console_click", host="demo-pve", vmid=102, x=5, y=6, reason="r")  # not running
        with self.assertRaises(connector_tools.ToolError):
            self.run_tool("console_click", host="demo-pve", vmid=201, x=5, y=6, button="thumb", reason="r")

    def test_clicks_need_an_absolute_pointer(self):
        """23/10, VM 103 (Windows 11, SPICE display): console_click said "clicked" and nothing happened — Proxmox
        leaves the USB tablet out with SPICE, Windows then has only the relative PS/2 mouse, and a click sent to a
        point lands wherever the pointer already is. Now: the tablet comes with every VM the app makes, edit_guest
        adds it to one that lacks it, and a click that cannot land is refused, saying why, before anything is done."""
        iso = self.pve.isos("pve")[0]["volid"]
        made = self.run_tool("create_vm", host="demo-pve", name="win", iso=iso, profile="win11", start=True,
                             reason="r")
        vmid = made["vmid"]
        cfg = self.pve.guest_config("pve", "qemu", vmid)
        self.assertEqual((cfg["vga"], str(cfg["tablet"])), ("qxl", "1"))  # SPICE, and the tablet said outright
        self.assertEqual(connector_tools.pointer_state(self.pve.monitor("pve", vmid, "info mice")),
                         ("absolute", "QEMU HID Tablet (absolute)"))
        self.assertEqual(self.run_tool("console_click", host="demo-pve", vmid=vmid, x=5, y=6, reason="r")["done"],
                         "clicked")
        self.assertNotIn("note", self.run_tool("console_click", host="demo-pve", vmid=vmid, x=5, y=6, reason="r"))

        self.cluster.guests[vmid]["cfg"].pop("tablet")  # as VM 103, made before: SPICE and no tablet
        before = len(self.cluster.consoles)
        for refused in (lambda: self.words("console_click", host="demo-pve", vmid=vmid, x=5, y=6, reason="r"),
                        lambda: self.run_tool("console_click", host="demo-pve", vmid=vmid, x=5, y=6, reason="r")):
            with self.assertRaises(connector_tools.ToolError) as caught:
                refused()
            for words in ("no absolute pointer", "QEMU PS/2 Mouse", "Nothing was clicked", '"tablet": true'):
                self.assertIn(words, str(caught.exception))
        for refused in (lambda: self.words("console_type_password", host="demo-pve", vmid=vmid, confirm_at=[9, 9],
                                           reason="r"),
                        lambda: self.run_tool("console_type_password", secret="k7", host="demo-pve", vmid=vmid,
                                              confirm_at=[9, 9], reason="r")):
            with self.assertRaises(connector_tools.ToolError) as caught:
                refused()
            self.assertIn("Nothing was typed", str(caught.exception))
        self.assertEqual(len(self.cluster.consoles), before)  # refused before a console was even opened
        self.run_tool("console_type_password", secret="k7", host="demo-pve", vmid=vmid, reason="r")  # keys: fine

        what, lines = self.words("edit_guest", host="demo-pve", vmid=vmid, changes={"tablet": True}, reason="r")
        self.assertIn("USB tablet: off → on", lines)
        self.assertTrue(any("plugged in at once where USB hotplug is on" in line for line in lines))
        out = self.run_tool("edit_guest", host="demo-pve", vmid=vmid, changes={"tablet": True}, reason="r")
        self.assertEqual((out["changed"], out["tablet"]), (["tablet"], "plugged in now"))
        self.assertEqual(self.run_tool("console_click", host="demo-pve", vmid=vmid, x=5, y=6, reason="r")["done"],
                         "clicked")
        self.assertEqual(self.run_tool("edit_guest", host="demo-pve", vmid=vmid, changes={"tablet": True},
                                       reason="r")["changed"], [])  # it has it: nothing to change

        self.pve.update_config("pve", "qemu", vmid, {"hotplug": "network,disk", "tablet": 0})  # no USB hotplug
        self.pve.guest_action("pve", "qemu", vmid, "reboot")
        out = self.run_tool("edit_guest", host="demo-pve", vmid=vmid, changes={"tablet": True}, reason="r")
        self.assertIn("waits for the VM's next start", out["tablet"])
        with self.assertRaises(connector_tools.ToolError):
            self.run_tool("console_click", host="demo-pve", vmid=vmid, x=5, y=6, reason="r")  # not in until then
        self.pve.guest_action("pve", "qemu", vmid, "reboot")
        self.assertEqual(self.run_tool("console_click", host="demo-pve", vmid=vmid, x=5, y=6, reason="r")["done"],
                         "clicked")

        self.assertNotIn("tablet", self.pve.guest_config("pve", "qemu", 201))  # Linux, SPICE, no tablet …
        self.assertEqual(connector_tools.pointer_state(self.pve.monitor("pve", 201, "info mice")),
                         ("absolute", "vmmouse (absolute)"))  # (as measured on Ubuntu VMs, 23/10)
        self.assertEqual(connector_tools.pointer_state("* Mouse #2: QEMU PS/2 Mouse"),
                         ("relative", "QEMU PS/2 Mouse"))  # VM 103's answer, word for word
        self.run_tool("console_click", host="demo-pve", vmid=201, x=5, y=6, reason="r")  # … QEMU's vmmouse: fine
        out = self.run_tool("console_click", host="demo-pve", vmid=100, x=5, y=6, reason="r")  # a container's console
        self.assertEqual((out["done"], "note" in out), ("clicked", False))  # (a terminal: no pointer to check)
        with self.assertRaises(connector_tools.ToolError):
            self.run_tool("edit_guest", host="demo-pve", vmid=100, changes={"tablet": True}, reason="r")  # container

        def no_monitor(*_a):
            raise PveError("Permission check failed (/vms/201, Sys.Audit)", 403)
        self.pve.monitor = no_monitor  # (an older Proxmox, or no right to read it): clicked, and said so
        out = self.run_tool("console_click", host="demo-pve", vmid=201, x=5, y=6, reason="r")
        self.assertEqual(out["done"], "clicked")
        self.assertIn("could not be checked (Permission check failed", out["note"])

    def test_file_tools(self):
        """Claude's Files: list a guest's folder, send the user's files into it, receive its files — each path shown
        whole in the approval window, nothing replaced unless asked, nothing done without an agent that answers."""
        made = []

        class FakeFiles:
            os_name = "linux"

            def __init__(self, pve, node, vmid, os_name, address):
                made.append(("open", vmid, os_name, address))

            def home(self):
                return "/home"

            def list(self, folder):
                return folder, [guestfiles.Entry("docs", True, 0, 0), guestfiles.Entry("a.txt", False, 3, 1700000000)]

            def send(self, paths, dest, progress, cancel, owner=""):
                made.append(("send", [p.name for p in paths], dest) + ((owner,) if owner else ()))
                return "network"

            def receive(self, folder, names, dest, progress, cancel, total=None):
                progress(42, None, "proxmox")  # the archive's bytes, headers and padding with them
                for n in names:
                    (dest / n).write_bytes(b"y" * 29)
                made.append(("receive", folder, names, str(dest)))
                return "proxmox"

        local = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, local, True)
        (local / "a.txt").write_text("abc")
        (local / "b.bin").write_bytes(b"x" * 2048)
        self.assertEqual({connector_tools.TOOLS[t].kind for t in ("list_guest_files", "send_files", "receive_files")},
                         {"files"})
        self.assertEqual((claude_policy.DEFAULTS["files"], claude_policy.PRIVILEGES["files"]),
                         ("off", ("VM.GuestAgent.Unrestricted",)))
        with mock.patch.object(connector_tools.guestfiles, "VmFiles", FakeFiles), \
                mock.patch.object(connector_tools.guestfiles, "address_towards", lambda host, port: "192.0.2.5"):
            out = self.run_tool("list_guest_files", host="demo-pve", vmid=201, reason="r")
            self.assertEqual((out["folder"], [e["name"] for e in out["entries"]]), ("/home", ["docs", "a.txt"]))
            self.assertEqual(out["entries"][1]["size"], 3)
            self.assertNotIn("size", out["entries"][0])
            self.assertEqual(made[0], ("open", 201, "linux", "192.0.2.5"))
            what, lines = self.words("send_files", host="demo-pve", vmid=201, paths=[str(local / "b.bin")],
                                     folder="/home/user", reason="r")
            self.assertEqual(what, "Copy 1 item from this computer into VM 201 (ubuntu-desktop)")
            self.assertEqual(lines, [str(local / "b.bin"), "Into: /home/user  (2.0 KiB)", "Nothing there is replaced."])
            with self.assertRaises(connector_tools.ToolError) as caught:
                self.run_tool("send_files", host="demo-pve", vmid=201, paths=[str(local / "a.txt")], folder="/home",
                              reason="r")
            self.assertIn("Already in /home: a.txt", str(caught.exception))
            out = self.run_tool("send_files", host="demo-pve", vmid=201, paths=[str(local / "a.txt")], folder="/home",
                                replace=True, reason="r")
            self.assertEqual((out["way"], made[-1]), ("network", ("send", ["a.txt"], "/home")))
            # given to a user (in /tmp they would be root's): user alone means that user's own group
            what, lines = self.words("send_files", host="demo-pve", vmid=201, paths=[str(local / "b.bin")],
                                     folder="/tmp", owner="user", reason="r")
            self.assertIn("Given to: user", lines)
            self.run_tool("send_files", host="demo-pve", vmid=201, paths=[str(local / "b.bin")], folder="/tmp",
                          owner="user", reason="r")
            self.assertEqual(made[-1], ("send", ["b.bin"], "/tmp", "user:"))
            for bad in ("two words", "user:", ":grp", "a;rm"):
                with self.assertRaises(connector_tools.ToolError):
                    self.run_tool("send_files", host="demo-pve", vmid=201, paths=[str(local / "b.bin")],
                                  folder="/tmp", owner=bad, reason="r")
            for bad in (["relative/a.txt"], [str(local / "nope")], []):
                with self.assertRaises(connector_tools.ToolError):
                    self.words("send_files", host="demo-pve", vmid=201, paths=bad, folder="/home", reason="r")
            with self.assertRaises(connector_tools.ToolError) as caught:  # refused before the user is asked
                self.words("receive_files", host="demo-pve", vmid=201, folder="/home", names=["a.txt"], to=str(local),
                           reason="r")
            self.assertIn("replace: true", str(caught.exception))
            what, lines = self.words("receive_files", host="demo-pve", vmid=201, folder="/home", names=["c.txt"],
                                     to=str(local), reason="r")
            self.assertEqual(lines, ["From: /home", "• c.txt", f"Into: {local}", "Nothing there is replaced."])
            out = self.run_tool("receive_files", host="demo-pve", vmid=201, folder="/home", names=["c.txt"],
                                to=str(local), reason="r")
            self.assertEqual((out["bytes"], out["way"], made[-1]), (29, "proxmox", ("receive", "/home", ["c.txt"],
                                                                                    str(local))))  # what arrived
            for names in (["../etc"], ["a/b"], [""]):
                with self.assertRaises(connector_tools.ToolError):
                    self.words("receive_files", host="demo-pve", vmid=201, folder="/home", names=names, to=str(local),
                               reason="r")
            with self.assertRaises(connector_tools.ToolError):
                self.words("receive_files", host="demo-pve", vmid=201, folder="/home", names=["x"], to="relative",
                           reason="r")
            self.cluster.guests[201]["agent_down"] = True
            with self.assertRaises(connector_tools.ToolError) as caught:
                self.run_tool("list_guest_files", host="demo-pve", vmid=201, reason="r")
            self.assertIn("Install Guest Agent", str(caught.exception))
            with self.assertRaises(connector_tools.ToolError) as caught:  # a container: over the host's SSH key
                self.run_tool("list_guest_files", host="demo-pve", vmid=100, reason="r")
            self.assertIn("SSH with this app's key is not set up", str(caught.exception))

    def test_screenshot_region(self):
        def decoded(image):  # (width, height, rows of red-green-blue bytes)
            w, h = struct.unpack(">II", image[16:24])
            raw = zlib.decompress(image[image.index(b"IDAT") + 4:image.index(b"IEND") - 8])
            return w, h, [raw[y * (1 + w * 3) + 1:(y + 1) * (1 + w * 3)] for y in range(h)]

        # 720×400 is shown whole: a region is the same pixels, cut out
        part = self.run_tool("console_screenshot", host="demo-pve", vmid=201, region=[10, 20, 110, 70], reason="r")
        self.assertEqual(decoded(part.png)[:2], (100, 50))
        self.assertIn("the screen's own pixels", part.text)
        self.assertIn("10 + px, 20 + py of the whole picture", part.text)
        self.assertEqual(self.words("console_screenshot", host="demo-pve", vmid=201, region=[10, 20, 110, 70],
                                    reason="r")[1], ["Only the part from 10, 20 to 110, 70, at full size."])
        for bad in ([5, 5, 5, 10], [0, 0, 10], [0, 0, 10, True], [-1, 0, 10, 10], [10, 10, 5, 20]):
            with self.assertRaises(connector_tools.ToolError):
                self.words("console_screenshot", host="demo-pve", vmid=201, region=bad, reason="r")
        with self.assertRaises(connector_tools.ToolError):
            self.run_tool("console_screenshot", host="demo-pve", vmid=201, region=[720, 0, 800, 10], reason="r")
        # 2600 wide is shown a third as wide: the region comes back at the screen's own pixels
        w, h = 2600, 300
        pixels = b"".join(bytes((x % 256, x // 256, y % 256, 0)) for y in range(h) for x in range(w))
        with mock.patch.object(connector_tools.screen, "capture", return_value=(w, h, pixels)):
            part = self.run_tool("console_screenshot", host="demo-pve", vmid=201, region=[100, 10, 140, 30],
                                 reason="r")
            pw, ph, rows = decoded(part.png)
            self.assertEqual((pw, ph), (120, 60))  # 40×20 of the picture = 120×60 of the screen
            self.assertEqual(tuple(rows[0][:3]), (30, 300 // 256, 300 % 256))  # its first pixel: x 300, y 30
            self.assertEqual(tuple(rows[-1][-3:]), (89, 419 // 256, 419 % 256))  # its last: x 419, y 89
            self.assertIn("100 + px × 1/3, 10 + py × 1/3", part.text)
            edge = self.run_tool("console_screenshot", host="demo-pve", vmid=201, region=[800, 0, 900, 50],
                                 reason="r")
            self.assertEqual(decoded(edge.png)[:2], (200, 150))  # kept inside the screen: x 2400–2599
            whole = self.run_tool("console_screenshot", host="demo-pve", vmid=201, region=[0, 0, 866, 100],
                                  reason="r")
            self.assertEqual(decoded(whole.png)[:2], (866, 100))  # as wide as the whole: shrunk as the whole
            self.assertIn("0 + px, 0 + py of the whole picture", whole.text)
            with self.assertRaises(connector_tools.ToolError):
                self.run_tool("console_screenshot", host="demo-pve", vmid=201, region=[867, 0, 900, 10], reason="r")

    def test_console_and_commands(self):
        picture = self.run_tool("console_screenshot", host="demo-pve", vmid=201, reason="r")
        self.assertTrue(isinstance(picture, connector_tools.Image) and picture.png.startswith(b"\x89PNG"))
        self.assertIn("720×400", picture.text)
        self.assertEqual(self.run_tool("console_send", host="demo-pve", vmid=201, text="ls", keys=["enter"],
                                       reason="r")["keys_pressed"], 3)
        for vmid in (102, 200):  # stopped
            with self.assertRaises(connector_tools.ToolError):
                self.run_tool("console_screenshot", host="demo-pve", vmid=vmid, reason="r")
        with self.assertRaises(connector_tools.ToolError):
            self.run_tool("console_send", host="demo-pve", vmid=201, keys=["warp"], reason="r")
        # steps: keys first where the order matters (ctrl+l, then the address), shown so in the approval window
        steps = [{"keys": ["ctrl+l"]}, {"text": "ab"}, {"keys": ["enter"]}]
        self.assertEqual(self.words("console_send", host="demo-pve", vmid=201, steps=steps, reason="r")[1],
                         ["Press: ctrl+l", "Type: 'ab'", "Press: enter"])
        self.assertEqual(self.run_tool("console_send", host="demo-pve", vmid=201, steps=steps,
                                       reason="r")["keys_pressed"], 4)
        for bad in ({"steps": steps, "text": "x"}, {"steps": [{"text": "a", "keys": ["enter"]}]},
                    {"steps": [{"click": 1}]}, {}):
            with self.assertRaises(connector_tools.ToolError):
                self.run_tool("console_send", host="demo-pve", vmid=201, reason="r", **bad)
        out = self.run_tool("run_command", host="demo-pve", vmid=201, command=["uname", "-a"], reason="r")
        self.assertEqual(out["exit_code"], 0)
        self.assertIn("ubuntu-desktop", out["stdout"])
        self.assertEqual(self.run_tool("run_command", host="demo-pve", vmid=201, command=["cat"], input="hello",
                                       reason="r")["stdout"], "hello")
        self.assertEqual(self.run_tool("run_command", host="demo-pve", vmid=201, command=["false"],
                                       reason="r")["exit_code"], 1)
        with self.assertRaises(connector_tools.ToolError):
            self.run_tool("run_command", host="demo-pve", vmid=100, command=["ls"], reason="r")  # a container
        # as a user of the VM (the agent runs everything as root): wrapped in RUN_AS, shown in the approval window
        self.assertIn("As root", self.words("run_command", host="demo-pve", vmid=201, command=["ls"], reason="r")[1])
        self.assertIn("As the user user", self.words("run_command", host="demo-pve", vmid=201, command=["ls"],
                                                     user="user", reason="r")[1])
        sent = []
        real = DemoPve.agent_exec
        with mock.patch.object(DemoPve, "agent_exec",
                               lambda me, node, vmid, argv, input_data="": sent.append(argv) or real(me, node, vmid,
                                                                                                    ["true"])):
            self.run_tool("run_command", host="demo-pve", vmid=201, command=["git", "log"], user="user", reason="r")
        self.assertEqual(sent[-1], ["sh", "-c", connector_tools.RUN_AS, "sh", "user", "git", "log"])
        for bad in ("two words", "-u", "root;id"):
            with self.assertRaises(connector_tools.ToolError):
                self.run_tool("run_command", host="demo-pve", vmid=201, command=["ls"], user=bad, reason="r")
        with mock.patch.object(connector_tools.guestfiles, "os_of", lambda cfg: "windows"), \
                self.assertRaises(connector_tools.ToolError) as caught:
            self.run_tool("run_command", host="demo-pve", vmid=201, command=["whoami"], user="user", reason="r")
        self.assertIn("Linux guests", str(caught.exception))
        # the wrapper itself, here: a user the VM does not have is said so (running as one needs root: not here) —
        # where there is a POSIX shell (Windows without Git has none: 30/11, a clean Windows 11)
        if shutil.which("sh"):
            done = subprocess.run(["sh", "-c", connector_tools.RUN_AS, "sh", "no-such-user-pc", "true"],
                                  capture_output=True, text=True)
            self.assertEqual((done.returncode, done.stderr.strip()),
                             (125, "There is no user no-such-user-pc in this VM."))

    def sent_to_agent(self, **args):
        """run_command's argv and input as the guest agent was given them."""
        sent = []
        real = DemoPve.agent_exec
        with mock.patch.object(DemoPve, "agent_exec", lambda me, node, vmid, argv, input_data="": sent.append(
                (argv, input_data)) or real(me, node, vmid, ["true"])):
            self.run_tool("run_command", host="demo-pve", vmid=201, reason="r", **args)
        return sent[-1]

    @unittest.skipIf(sys.platform.startswith("win"), "the Linux guest's side runs here")
    def test_words_outside_ascii_reach_a_linux_guest(self):
        # they stalled the guest agent (21/10, 05/11, 27/11): it is given ASCII only, and the guest's shell makes the
        # words again — measured on Ubuntu 26.04 on 30/11, and run here the same way
        argv, text = self.sent_to_agent(command=["printf", "%s|%s", "καλημέρα κόσμε", "line\n"])
        self.assertTrue(all(w.isascii() for w in argv) and text == "")
        done = subprocess.run(argv, capture_output=True)
        self.assertEqual(done.stdout.decode("utf-8"), "καλημέρα κόσμε|line\n")
        argv, text = self.sent_to_agent(command=["cat"], input="γεια σου\nαλάτι")
        self.assertTrue(all(w.isascii() for w in argv) and text.isascii())
        done = subprocess.run(argv, input=text.encode(), capture_output=True)
        self.assertEqual((done.returncode, done.stdout.decode("utf-8")), (0, "γεια σου\nαλάτι"))
        argv, _ = self.sent_to_agent(command=["echo", "ένα"], user="user")  # the user's wrapper travels inside
        self.assertEqual([base64.b64decode(w).decode("utf-8") for w in argv[4:]],
                         ["sh", "-c", connector_tools.RUN_AS, "sh", "user", "echo", "ένα"])
        self.assertEqual(self.sent_to_agent(command=["ls", "-l"], input="x"), (["ls", "-l"], "x"))  # ASCII: as given
        # Windows has no sh: said so, and nothing reaches the agent
        with mock.patch.object(connector_tools.guestfiles, "os_of", lambda cfg: "windows"), \
                mock.patch.object(DemoPve, "agent_exec") as agent, \
                self.assertRaises(connector_tools.ToolError) as caught:
            self.run_tool("run_command", host="demo-pve", vmid=201, command=["echo", "γεια"], reason="r")
        self.assertIn("outside ASCII (α γ ε ι)", str(caught.exception))
        agent.assert_not_called()

    def test_what_a_guest_printed_is_read_as_utf8(self):
        # Proxmox gives the agent's bytes one character a byte: 'καλημέρα' came as 'ÎºÎ±Î»Î·Î¼Î­Ï\x81Î±' (30/11)
        came = "καλημέρα ok\n".encode("utf-8").decode("latin-1")
        self.assertEqual(T_pve.agent_text(came), "καλημέρα ok\n")
        for same in ("", "plain\n", "already καλημέρα", "Windows: " + "Γεια".encode("cp1253").decode("latin-1")):
            self.assertEqual(T_pve.agent_text(same), same)
        with mock.patch.object(DemoPve, "get", return_value={"exited": 1, "exitcode": 0, "out-data": came,
                                                             "err-data": "é".encode().decode("latin-1")}):
            st = self.pve.agent_exec_status("pve", 201, 1)
        self.assertEqual((st["out-data"], st["err-data"]), ("καλημέρα ok\n", "é"))

    def test_what_a_windows_guest_printed_is_read_in_its_code_page(self):
        # 01/12, a Windows 11 in el-GR (console code page 737): 'Τρίτη 1 Δεκεμβρίου' came as '\x92¨å«\x9e 1 …'
        came = "Τρίτη 1 Δεκεμβρίου\r\n".encode("cp737").decode("latin-1")
        asked = []

        def page():
            asked.append(1)
            return 737

        self.assertEqual(T_pve.agent_text(came, page), "Τρίτη 1 Δεκεμβρίου\r\n")
        self.assertEqual(T_pve.agent_text("καλημέρα".encode().decode("latin-1"), page), "καλημέρα")  # UTF-8 first
        self.assertEqual(T_pve.agent_text("ok\r\n", page), "ok\r\n")
        self.assertEqual(len(asked), 1)  # asked only for text that is neither
        self.assertEqual(T_pve.agent_text(came, lambda: None), came)  # not told: as it came
        self.assertEqual(T_pve.agent_text(came, lambda: 99999), came)  # (no such code page)
        # the code page itself: chcp's last number, whatever the words around it (they follow Windows' language)
        for said, page_ in (("Active code page: 737\r\n", 737),
                            ("Ενεργή κωδικοσελίδα: 737\r\n".encode("cp737").decode("latin-1"), 737), ("", None)):
            self.cluster.exec_runs[4241] = {"exited": 1, "exitcode": 0, "out-data": said}
            with mock.patch.object(DemoPve, "agent_exec", return_value=4241):
                self.assertEqual(self.pve.agent_codepage("pve", 201), page_)
        # run_command in a Windows guest: its code page asked once for the VM, and only when such output comes
        connector_tools.CODEPAGES.clear()
        self.addCleanup(connector_tools.CODEPAGES.clear)
        with mock.patch.object(connector_tools.guestfiles, "os_of", lambda cfg: "windows"), \
                mock.patch.object(DemoPve, "agent_exec", return_value=4242), \
                mock.patch.object(DemoPve, "agent_codepage", return_value=737) as chcp:
            for out_data, read in ((came, "Τρίτη 1 Δεκεμβρίου\r\n"), ("plain\r\n", "plain\r\n"),
                                   (came, "Τρίτη 1 Δεκεμβρίου\r\n")):
                self.cluster.exec_runs[4242] = {"exited": 1, "exitcode": 0, "out-data": out_data}
                out = self.run_tool("run_command", host="demo-pve", vmid=201, command=["powershell", "Get-Date"],
                                    reason="r")
                self.assertEqual(out["stdout"], read)
        self.assertEqual(chcp.call_count, 1)
        connector_tools.CODEPAGES.clear()  # a Linux guest is never asked: its text stays as it came
        self.cluster.exec_runs[4242] = {"exited": 1, "exitcode": 0, "out-data": came}
        with mock.patch.object(DemoPve, "agent_exec", return_value=4242), \
                mock.patch.object(DemoPve, "agent_codepage") as chcp:
            out = self.run_tool("run_command", host="demo-pve", vmid=201, command=["cat", "x"], reason="r")
        chcp.assert_not_called()
        self.assertEqual(out["stdout"], came)
        # the guest files of a Windows VM read their errors the same way; a Linux VM's are never asked
        agent = mock.Mock()
        agent.agent_codepage.return_value = 737
        win = guestfiles.VmFiles(agent, "pve", 201, "windows", "")
        self.assertEqual((win.codepage(), win.codepage(), agent.agent_codepage.call_count), (737, 737, 1))
        self.assertIsNone(guestfiles.VmFiles(agent, "pve", 202, "linux", "").codepage())
        self.assertEqual(agent.agent_codepage.call_count, 1)

    def test_a_busy_guest_agent_is_asked_again(self):
        # 27/11, VMs 100 and 300 under heavy tests: one 'got timeout' stopped the wait while the program went on
        busy = T_pve.PveError("qga command 'guest-exec-status' failed - got timeout", status=500)
        done = {"exited": 1, "exitcode": 0, "out-data": "ok\n"}
        with mock.patch.object(DemoPve, "get", side_effect=[busy, busy, done]) as get, \
                mock.patch.object(T_pve, "AGENT_STATUS_WAIT_S", 0):
            self.assertEqual(self.pve.agent_exec_status("pve", 201, 7)["out-data"], "ok\n")
        self.assertEqual(get.call_count, 3)
        with mock.patch.object(DemoPve, "get", side_effect=[busy] * T_pve.AGENT_STATUS_TRIES), \
                mock.patch.object(T_pve, "AGENT_STATUS_WAIT_S", 0), self.assertRaises(T_pve.PveError):
            self.pve.agent_exec_status("pve", 201, 7)  # always busy: said, after a few tries
        other = T_pve.PveError("Agent error: PID ld does not exist", status=500)
        with mock.patch.object(DemoPve, "get", side_effect=[other]) as get, self.assertRaises(T_pve.PveError):
            self.pve.agent_exec_status("pve", 201, 7)
        self.assertEqual(get.call_count, 1)  # anything else is no reason to ask again

    def test_console_send_says_what_it_cannot_type(self):
        # the console types as a US keyboard: Greek letters were lost without a word (05/11)
        with mock.patch.object(connector_tools.screen, "send") as send, \
                self.assertRaises(connector_tools.ToolError) as caught:
            self.run_tool("console_send", host="demo-pve", vmid=201, steps=[{"text": "ls"}, {"text": "γεια é"}],
                          reason="r")
        self.assertIn("'é' 'α' 'γ' 'ε' 'ι'", str(caught.exception))
        send.assert_not_called()  # nothing typed at all, not half of it

    def test_a_guest_state_is_read_from_the_guest(self):
        # right after guest_power answered "done", the guest list still had the old state for ~10 s (09/11, 27/11)
        real = DemoPve.guests
        stale = lambda me: [dict(g, status="stopped") if g["vmid"] == 201 else g for g in real(me)]  # noqa: E731
        with mock.patch.object(DemoPve, "guests", stale):
            out = self.run_tool("run_command", host="demo-pve", vmid=201, command=["hostname"], reason="r")
            self.assertEqual(out["exit_code"], 0)
            self.assertEqual(self.ctx().guest(201)["status"], "running")
            self.assertEqual(self.ctx().guest(100)["status"], self.status(100))  # a container too

    def test_a_shutdown_that_times_out_says_what_can_be_done(self):
        timed_out = connector_tools.ToolError("The task failed: VM quit/powerdown failed - got timeout.")
        with mock.patch.object(connector_tools, "finish", side_effect=timed_out), \
                self.assertRaises(connector_tools.ToolError) as caught:
            self.run_tool("guest_power", host="demo-pve", vmid=201, action="shutdown", reason="r")
        self.assertIn("got timeout", str(caught.exception))
        self.assertIn("action stop", str(caught.exception))
        other = connector_tools.ToolError("The task failed: something else.")
        with mock.patch.object(connector_tools, "finish", side_effect=other), \
                self.assertRaises(connector_tools.ToolError) as caught:
            self.run_tool("guest_power", host="demo-pve", vmid=201, action="shutdown", reason="r")
        self.assertEqual(str(caught.exception), "The task failed: something else.")


class FakeRegistry:
    """Enough of winreg for autostart: keys of HKEY_CURRENT_USER as dicts of values."""
    HKEY_CURRENT_USER, KEY_SET_VALUE, REG_SZ = "HKCU", 2, 1

    class Key:
        def __init__(self, values):
            self.values = values

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def __init__(self):
        self.keys: dict[str, dict] = {}

    def OpenKey(self, root, path, reserved=0, access=0):
        if path not in self.keys:
            raise FileNotFoundError(path)
        return self.Key(self.keys[path])

    def CreateKey(self, root, path):
        return self.Key(self.keys.setdefault(path, {}))

    def QueryValueEx(self, key, name):
        if name not in key.values:
            raise FileNotFoundError(name)
        return key.values[name], self.REG_SZ

    def SetValueEx(self, key, name, reserved, kind, value):
        key.values[name] = value

    def DeleteValue(self, key, name):
        if name not in key.values:
            raise FileNotFoundError(name)
        del key.values[name]


class WindowsAutostartTest(unittest.TestCase):
    """Windows: a value under HKCU\\…\\Run, what Settings → Apps → Startup lists — and Windows' own switch there
    (StartupApproved) is part of the answer."""

    def test_run_value_and_windows_own_switch(self):
        fake = FakeRegistry()
        off, on = b"\x03" + bytes(11), b"\x02" + bytes(11)
        with mock.patch.multiple(autostart, WINDOWS=True, registry=fake):
            self.assertFalse(autostart.is_enabled())
            autostart.set_enabled(True)
            self.assertTrue(autostart.is_enabled())
            command = fake.keys[autostart.RUN_KEY]["Proxmox Controller"]
            self.assertTrue(command.endswith(f' -I "{autostart.ROOT / "bin" / "launch.py"}"'))  # the source tree
            fake.keys.setdefault(autostart.APPROVED_KEY, {})["Proxmox Controller"] = off  # off in Windows' list
            self.assertFalse(autostart.is_enabled())
            fake.keys[autostart.APPROVED_KEY]["Proxmox Controller"] = on
            self.assertTrue(autostart.is_enabled())
            fake.keys[autostart.APPROVED_KEY]["Proxmox Controller"] = off
            autostart.set_enabled(True)  # turned on here: on there too
            self.assertNotIn("Proxmox Controller", fake.keys[autostart.APPROVED_KEY])
            self.assertTrue(autostart.is_enabled())
            autostart.set_enabled(False)
            self.assertFalse(autostart.is_enabled())
            self.assertNotIn("Proxmox Controller", fake.keys[autostart.RUN_KEY])
            autostart.set_enabled(False)  # nothing left to remove: no error
            exe = "C:\\Program Files\\Proxmox Controller\\Proxmox Controller.exe"
            with mock.patch.object(autostart.sys, "frozen", True, create=True), \
                    mock.patch.object(autostart.sys, "executable", exe):
                autostart.set_enabled(True)
            self.assertEqual(fake.keys[autostart.RUN_KEY]["Proxmox Controller"], f'"{exe}"')  # the installed app

    @unittest.skipUnless(autostart.WINDOWS, "the real registry")
    def test_real_registry(self):
        import winreg
        name = "Proxmox Controller test " + os.urandom(4).hex()  # never the real entry
        with mock.patch.object(autostart, "VALUE", name):
            try:
                autostart.set_enabled(True)
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, autostart.RUN_KEY) as key:
                    self.assertEqual(winreg.QueryValueEx(key, name)[0], autostart.windows_command())
                self.assertTrue(autostart.is_enabled())
            finally:
                autostart.set_enabled(False)
            self.assertFalse(autostart.is_enabled())


class WindowsPackagingTest(unittest.TestCase):
    """packaging/windows: the build's own helpers, and its names agreeing with the code that uses them."""

    def setUp(self):
        import importlib.util
        here = Path(__file__).resolve().parent.parent / "packaging" / "windows"
        spec = importlib.util.spec_from_file_location("windows_build", here / "build.py")
        self.build = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.build)
        self.iss_bytes = (here / "installer.iss").read_bytes()
        # (as Inno reads it: a checkout on Windows may have CRLF line ends — git's autocrlf, as on GitHub's runners)
        self.iss = self.iss_bytes.decode("utf-8-sig").replace("\r\n", "\n")
        self.spec = (here / "proxmox-controller.spec").read_text(encoding="utf-8")

    def test_icon_file(self):
        data = self.build.ico_bytes([(16, b"P16"), (256, b"P256xx")])
        self.assertEqual(struct.unpack("<HHH", data[:6]), (0, 1, 2))  # an icon file of two images
        first, second = (struct.unpack("<BBBBHHII", data[6 + 16 * i:22 + 16 * i]) for i in range(2))
        self.assertEqual((first[0], first[6], first[7]), (16, 3, 38))  # 16×16, its PNG's length and place
        self.assertEqual((second[0], second[6], second[7]), (0, 6, 41))  # 0 stands for 256
        self.assertEqual(data[38:41] + data[41:], b"P16P256xx")

    def test_version_resource(self):
        self.assertEqual(self.build.version_tuple("0.1.0"), (0, 1, 0, 0))
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        path = Path(tmp) / "v.txt"
        self.build.version_file(path)
        text = path.read_text(encoding="utf-8")
        self.assertIn("StringStruct('ProductName', 'Proxmox Controller')", text)
        self.assertIn(f"StringStruct('ProductVersion', '{self.build.VERSION}')", text)
        compile(text, "version_info.txt", "eval")  # PyInstaller reads it as a Python expression

    def test_windows_11_only(self):
        """The setup installs on Windows 11 (build 22000) or later, as the README says: Windows 10 is not supported (the
        user, 01/12) — and so not tested before a release either."""
        self.assertIn("\nMinVersion=10.0.22000\n", self.iss)
        readme = (Path(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8")
        self.assertIn("- **Windows 11** — download the setup", readme)
        self.assertNotIn("Windows 10", readme)

    def test_names_agree(self):
        from proxmox_controller import APP_ID, APP_NAME
        from proxmox_controller.core import claude_connect
        self.assertIn(f'#define BridgeExe "{claude_connect.MCP_EXE}"', self.iss)  # what Claude is told to start
        self.assertIn(f'name="{claude_connect.MCP_EXE[:-4]}", console=True', self.spec)  # what PyInstaller makes
        self.assertIn(f'#define AppExe "{APP_NAME}.exe"', self.iss)
        self.assertIn(f'name="{APP_NAME}", console=False', self.spec)
        self.assertIn(f'#define AppIdName "{APP_ID}"', self.iss)  # the shortcut's ID is the app's own
        self.assertIn('AppUserModelID: "{#AppIdName}"', self.iss)
        self.assertIn("AppId={{CD154B40-5EEA-477B-B826-A0F95650C4E8}", self.iss)  # never changes: upgrades replace

    def test_viewer_not_approved_is_said(self):
        # the administrator's approval declined, or its window closed by itself while nobody was there (26/10):
        # the setup says so and asks again on Retry, instead of finishing as if virt-viewer were installed
        self.assertIn("ShellExec('runas', 'msiexec.exe'", self.iss)
        self.assertIn("Code = 1223", self.iss)
        self.assertIn("MB_RETRYCANCEL, IDCANCEL) = IDRETRY", self.iss)

    def test_the_plugins_command_on_path(self):
        # the Claude plugin starts `proxmox-controller-mcp`, as on Linux (30/11): the bridge alone, without Qt, in a
        # folder of its own — the only one the setup puts on PATH, and the uninstaller takes it off again
        self.assertIn('[os.path.join(ROOT, "bin", "mcp_bridge.py")]', self.spec)
        self.assertIn('excludes=["tkinter", "PySide6", "shiboken6"]', self.spec)
        self.assertIn('COLLECT(plugin_bridge, b.binaries, b.datas, name="mcp"', self.spec)
        self.assertIn('Source: "..\\..\\dist\\pyinstaller\\mcp\\*"; DestDir: "{app}\\mcp"', self.iss)
        self.assertIn("ChangesEnvironment=yes", self.iss)
        self.assertIn("Dir := ExpandConstant('{app}\\mcp');", self.iss)
        self.assertIn("if CurStep = ssPostInstall then\n    SetBridgeOnPath(True);", self.iss)
        self.assertIn("if CurUninstallStep = usPostUninstall then\n    SetBridgeOnPath(False);", self.iss)
        self.assertNotIn("{ PATH: {app}", self.iss)  # a brace inside a { } comment ends it: Pascal would break
        bridge = (Path(__file__).resolve().parents[1] / "bin" / "mcp_bridge.py").read_text(encoding="utf-8")
        self.assertNotIn("PySide6", bridge.split('"""')[-1])  # (the folder on PATH has no Qt)

    def test_signature_in_the_wizard(self):
        self.assertIn("BeveledLabel=HOME LAB · by the mechanic", self.iss)  # the user's signature, on every page
        self.assertTrue(self.iss_bytes.startswith(b"\xef\xbb\xbf"))  # UTF-8 with a BOM, or Inno reads the · wrong


class UninstallTest(unittest.TestCase):
    """What the Windows uninstaller has the app tidy before its files go."""

    def test_tidies_what_points_at_the_program(self):
        from proxmox_controller.core import claude_connect, uninstall
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home, True)
        config, data = os.path.join(home, "config"), os.path.join(home, "data")
        env = {"XDG_CONFIG_HOME": config, "APPDATA": config, "XDG_DATA_HOME": data, "LOCALAPPDATA": data,
               "CLAUDE_CONFIG_DIR": home}
        code = Path(home) / ".claude.json"
        code.write_text(json.dumps({"mcpServers": {"proxmox-controller": {"command": "x"}}, "keep": 1}))
        removed = []

        def claude(args):  # Claude Code's own `claude mcp remove`, which edits its file
            removed.append(args[1:])
            code.write_text(json.dumps({"mcpServers": {}, "keep": 1}))
            return ""

        with mock.patch.dict(os.environ, env), mock.patch.multiple(autostart, WINDOWS=True, registry=FakeRegistry()), \
                mock.patch.object(claude_connect, "claude_cli", lambda: "claude"), \
                mock.patch.object(claude_connect, "_run", claude):
            store.save_settings(dict(store.SETTINGS_DEFAULTS))
            autostart.set_enabled(True)
            claude_connect.connect_desktop()
            desktop = claude_connect.desktop_config()
            desktop.write_text(json.dumps({**json.loads(desktop.read_text()), "preferences": {"keep": True}}))
            self.assertEqual(uninstall.cleanup(), ["start with the computer", "Claude Desktop's connector",
                                                   "Claude Code's connector"])
            self.assertFalse(autostart.is_enabled() or claude_connect.desktop_connected())
            self.assertEqual(removed, [["mcp", "remove", "--scope", "user", "proxmox-controller"]])
            self.assertEqual(json.loads(desktop.read_text())["preferences"], {"keep": True})  # the rest stays
            self.assertTrue(store.config_dir().exists())  # the hosts and settings are the user's: kept
            self.assertEqual(uninstall.cleanup(), [])  # nothing left to tidy
            self.assertEqual(uninstall.cleanup(remove_data=True), ["hosts, token secrets and settings"])
            self.assertFalse(store.config_dir().exists())


@unittest.skipIf(autostart.WINDOWS, "Linux: ~/.config/autostart")
class AutostartTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()  # never the real ~/.config/autostart
        self.env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.tmp.name, "APPDATA": self.tmp.name})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_entry_on_and_off(self):
        path = autostart.entry_path()
        self.assertEqual(path, Path(self.tmp.name) / "autostart" / "store.themechanic.ProxmoxController.desktop")
        self.assertFalse(autostart.is_enabled())
        autostart.set_enabled(True)
        self.assertTrue(autostart.is_enabled())
        text = path.read_text()
        launcher = autostart.ROOT / "bin" / "proxmox-controller"
        self.assertIn(f'Exec="{launcher}"\n', text)  # quoted: the folder's name has a space
        self.assertTrue(os.access(launcher, os.X_OK))
        self.assertFalse(path.with_suffix(".tmp").exists())
        validator = shutil.which("desktop-file-validate")
        if validator:
            done = subprocess.run([validator, str(path)], capture_output=True, text=True)
            self.assertEqual((done.returncode, done.stdout.strip()), (0, ""))
        path.write_text(text + "Hidden=true\n")  # turned off in GNOME's Startup Applications
        self.assertFalse(autostart.is_enabled())
        autostart.set_enabled(False)
        autostart.set_enabled(False)  # already gone: no error
        self.assertFalse(path.exists())


class ConsoleProtocolTest(unittest.TestCase):
    def test_des_and_vnc_password(self):
        self.assertEqual(encrypt_block(bytes.fromhex("133457799BBCDFF1"), bytes.fromhex("0123456789ABCDEF")).hex(),
                         "85e813540f0ab405")  # the FIPS 46 example
        # checked against OpenSSL: des-ecb with the bit-reversed key of "secret12"
        self.assertEqual(vnc_response("secret12", bytes(range(16))).hex(), "adcd997f8e16fee575e973f93c2b62b4")

    def pair(self, server_password, client_password, ext_keys=True):
        a, b = socket.socketpair()
        srv = FakeVncServer(WebSocket(b, client=False), server_password, 64, 48, "t", ext_keys=ext_keys).start()
        client = RfbClient(WebSocket(a), client_password)
        self.addCleanup(client.ws.close)  # also when an assertion fails half-way
        return client, srv

    @staticmethod
    def wait_keys(srv, n):
        end = time.monotonic() + 5
        while len(srv.keys) < n and time.monotonic() < end:
            time.sleep(0.02)

    def test_session(self):
        client, srv = self.pair("pw123456", "pw123456")
        self.assertEqual(client.handshake(), (64, 48, "t"))
        first = client.next_update()
        self.assertEqual([op[0] for op in first], ["raw", "raw", "cursor"])
        self.assertEqual(len(first[0][5]), 64 * 48 * 4)
        self.assertEqual(set(first[0][5][3::4]), {255})  # the server sent 0 there, like QEMU: made opaque
        cursor = [op for op in first if op[0] == "cursor"]
        self.assertEqual(cursor[0][1:5], (0, 0, 8, 8))  # the guest's pointer: hot spot, size
        argb = cursor[0][5]
        self.assertEqual((argb[3], argb[7], argb[8 * 4 + 3], argb[8 * 4 + 7]), (255, 0, 255, 255))  # mask → alpha
        self.assertEqual(argb[4:8], b"\0\0\0\0")  # outside the mask: fully transparent
        client.pointer(1, 10, 20)
        client.ctrl_alt_del()  # changes nothing on the pretend screen: wait for the keys to arrive instead
        self.wait_keys(srv, 6)
        self.assertEqual(srv.pointer, [(1, 10, 20)])
        self.assertEqual([k[3] for k in srv.keys], [0x1D, 0x38, 0xD3, 0xD3, 0x38, 0x1D])
        self.assertEqual([k[1] for k in srv.keys], [True, True, True, False, False, False])

    def test_wrong_password_and_key_symbols(self):
        client, _ = self.pair("pw123456", "nope")
        with self.assertRaises(RfbError):
            client.handshake()
        client, srv = self.pair("pw123456", "pw123456", ext_keys=False)
        client.handshake()
        client.next_update()
        client.key(True, 0x41, 0x1E)  # no physical codes offered: the symbol goes
        client.key(False, 0x41, 0x1E)
        self.wait_keys(srv, 2)  # the screen changes on the press; the release follows a moment later
        self.assertEqual(srv.keys[:2], [("sym", True, 0x41), ("sym", False, 0x41)])

    def test_key_codes(self):
        self.assertEqual([qnum_from_evdev(c) for c in (1, 30, 88, 103, 111, 125, 200)], [1, 30, 88, 0xC8, 0xD3, 0xDB, 0])
        self.assertEqual([qnum_from_windows(c) for c in (0x1E, 0x148, 0xE053)], [0x1E, 0xC8, 0xD3])


class BackupJobWordsTest(unittest.TestCase):
    def test_schedules(self):
        for text, preset, words in (("03:00", "daily", "Every day at 03:00"),
                                    ("mon..fri 21:30", "weekdays", "Monday to Friday at 21:30"),
                                    ("sat,sun 02:00", "weekend", "Saturday and Sunday at 02:00"),
                                    ("sun 4:05", "weekly", "Sundays at 04:05"),
                                    ("mon,wed,fri 22:00", "custom", "mon,wed,fri 22:00")):
            self.assertEqual(jobs.parse_schedule(text)["preset"], preset, text)
            self.assertEqual(jobs.describe_schedule(text), words)
        self.assertEqual(jobs.schedule_value("weekly", 4, 5, "sun"), "sun 04:05")
        self.assertEqual(jobs.schedule_value("custom", 0, 0, custom=" */6:00 "), "*/6:00")

    def test_keep_and_guests(self):
        self.assertEqual(jobs.parse_keep("keep-daily=7,keep-weekly=4"), {"keep-daily": 7, "keep-weekly": 4})
        self.assertEqual(jobs.parse_keep({"keep-last": "3"}), {"keep-last": 3})
        self.assertEqual(jobs.keep_value({"keep-monthly": 6, "keep-last": 2, "keep-daily": 0}),
                         "keep-last=2,keep-monthly=6")
        self.assertEqual(jobs.describe_keep("keep-daily=7,keep-weekly=4"), "7 daily, 4 weekly")
        self.assertEqual(jobs.describe_keep(""), "storage's rule")
        listed, everyone = {"vmid": "100,101"}, {"all": 1, "exclude": "102"}
        self.assertEqual([jobs.covers(listed, v) for v in (100, 102)], [True, False])
        self.assertEqual([jobs.covers(everyone, v) for v in (100, 102)], [True, False])
        names = {100: "pihole", 101: "nextcloud", 102: "test-box"}
        self.assertEqual(jobs.describe_guests(listed, names), "pihole, nextcloud")
        self.assertEqual(jobs.describe_guests(everyone, names), "All except test-box")


class TaskWordsTest(unittest.TestCase):
    GUESTS = {113: {"vmid": 113, "type": "qemu", "name": "TestVm"}, 100: {"vmid": 100, "type": "lxc", "name": "pihole"}}

    def test_what_a_task_did(self):
        self.assertEqual(tasks.describe({"type": "qmstart", "id": "113"}, self.GUESTS), "VM 113 (TestVm) — Start")
        self.assertEqual(tasks.describe({"type": "vzshutdown", "id": "100"}, self.GUESTS),
                         "Container 100 (pihole) — Shut down")
        self.assertEqual(tasks.describe({"type": "qmdestroy", "id": "120"}, self.GUESTS), "VM 120 — Destroy")  # gone
        self.assertEqual(tasks.describe({"type": "vzdump", "id": "120"}, self.GUESTS), "Guest 120 — Backup")
        self.assertEqual(tasks.describe({"type": "startall", "id": ""}, self.GUESTS), "Bulk start")
        self.assertEqual(tasks.describe({"type": "newkind", "id": ""}, self.GUESTS), "newkind")

    def test_state_and_times(self):
        now = time.mktime((2026, 10, 14, 12, 0, 0, 0, 0, -1))
        ended = {"starttime": int(now) - 380, "endtime": int(now) - 0, "status": "OK"}
        self.assertEqual((tasks.running(ended), tasks.ok(ended), tasks.outcome(ended)), (False, True, "OK"))
        self.assertEqual(tasks.took(ended, now), "6 min 20 s")
        self.assertEqual(tasks.started(ended, now), "11:53:40")  # today: the time alone
        running = {"starttime": int(now) - 3725, "status": "RUNNING"}  # as Proxmox lists one that has not ended
        self.assertEqual((tasks.running(running), tasks.outcome(running)), (True, "Running"))
        self.assertEqual(tasks.took(running, now), "1 h 02 min")
        failed = {"starttime": int(now) - 86400 * 2, "endtime": int(now) - 86400 * 2 + 4,
                  "status": "command 'apt-get update' failed: exit code 100"}
        self.assertFalse(tasks.ok(failed))
        self.assertEqual(tasks.outcome(failed), failed["status"])
        self.assertEqual((tasks.failed(failed), tasks.warned(failed)), (True, False))
        warned = dict(ended, status="WARNINGS: 2")  # done, with warnings: Proxmox's own words for it
        self.assertEqual((tasks.ok(warned), tasks.warned(warned), tasks.failed(warned)), (False, True, False))
        self.assertEqual((tasks.failed(ended), tasks.failed(running), tasks.warned(running)), (False, False, False))
        self.assertEqual([tasks.done(s) for s in ("OK", "WARNINGS: 2", "WARNINGS: 12", "WARNINGS:", "", "TASK ERROR",
                                                  "unexpected status")], [True, True, True, False, False, False, False])
        self.assertEqual(tasks.started(failed, now), "Oct 12 12:00")  # another day: English month, whatever the locale


class StartupOrderTest(unittest.TestCase):
    def test_reading_and_writing(self):
        self.assertEqual(startup.parse("order=2,up=30,down=120"), {"order": 2, "up": 30, "down": 120})
        self.assertEqual(startup.parse("3"), {"order": 3, "up": None, "down": None})  # the short form
        self.assertEqual(startup.parse(""), {"order": None, "up": None, "down": None})
        self.assertEqual(startup.value(2, 30, 0), "order=2,up=30")
        self.assertEqual(startup.value(0, 0, 0), "")
        self.assertEqual(startup.describe("order=2,up=30"), "order 2, then waits 30 s")

    def test_changes(self):
        cfg = {"startup": "up=30,order=2"}
        self.assertEqual(startup.change(cfg, 2, 30, 0), {})  # same, written differently: nothing to send
        self.assertEqual(startup.change(cfg, 1, 30, 0), {"startup": "order=1,up=30"})
        self.assertEqual(startup.change(cfg, 0, 0, 0), {"delete": "startup"})
        self.assertEqual(startup.change({}, 0, 0, 0), {})


class VmHardwareTest(unittest.TestCase):
    cfg = {"usb0": "host=0781:5581,usb3=1", "usb1": "spice", "usb3": "host=046d:c52b", "vga": "qxl,memory=32",
           "audio0": "device=AC97,driver=none", "name": "x"}

    def test_reading(self):
        self.assertEqual(vmhw.display_of(self.cfg), "qxl")
        self.assertEqual(vmhw.display_of({}), "std")
        self.assertEqual(vmhw.sound_of(self.cfg), ("AC97", "none"))
        self.assertIsNone(vmhw.sound_of({}))
        self.assertEqual(vmhw.usb_slots(self.cfg), {0: "host=0781:5581,usb3=1", 1: "spice", 3: "host=046d:c52b"})
        self.assertEqual([vmhw.usb_host(v) for v in ("host=0781:5581,usb3=1", "spice", "host=1-2")],
                         ["0781:5581", "spice", "1-2"])

    def test_usb_changes_keep_slots(self):
        wanted = vmhw.wanted_usb(["0781:5581"], 2, {"0781:5581"})  # keep SanDisk, two SPICE ports, drop Logitech
        self.assertEqual(vmhw.usb_changes(self.cfg, wanted), {"usb2": "spice", "delete": "usb3"})
        self.assertEqual(vmhw.usb_changes(self.cfg, []), {"delete": "usb0,usb1,usb3"})
        self.assertEqual(vmhw.usb_changes({}, ["host=046d:c52b"]), {"usb0": "host=046d:c52b"})
        self.assertEqual(vmhw.usb_changes(self.cfg, ["host=0781:5581,usb3=1", "spice", "host=046d:c52b"]), {})
        with self.assertRaises(ValueError):
            vmhw.usb_changes({}, ["spice"] * 6, limit=5)

    def test_devices_and_merging(self):
        hub = {"class": 9, "vendid": "05e3", "prodid": "0610"}
        root = {"class": 0, "vendid": "1d6b", "prodid": "0003"}
        stick = {"class": 0, "vendid": "0781", "prodid": "5581", "manufacturer": "SanDisk", "product": "Ultra",
                 "speed": "5000"}
        self.assertEqual([vmhw.is_hub(d) for d in (hub, root, stick)], [True, True, False])
        self.assertEqual(vmhw.usb_label(stick), "SanDisk Ultra  (0781:5581)")
        self.assertTrue(vmhw.is_fast(stick))
        self.assertFalse(vmhw.is_fast({"speed": "480"}))
        self.assertEqual(vmhw.merge({"delete": "description", "name": "a"}, {"usb5": "spice", "delete": "usb3"}),
                         {"name": "a", "usb5": "spice", "delete": "description,usb3"})


class GuestConfigTest(unittest.TestCase):
    def test_macs_from_vm_and_container_configs(self):
        vm = {"net0": "virtio=BC:24:11:AA:BB:CC,bridge=vmbr0,firewall=1", "net1": "e1000=bc:24:11:00:00:01,bridge=vmbr1",
              "name": "box", "scsi0": "local-lvm:vm-106-disk-0,size=100G"}
        self.assertEqual(guest_macs(vm), ["bc:24:11:aa:bb:cc", "bc:24:11:00:00:01"])
        ct = {"net0": "name=eth0,bridge=vmbr0,hwaddr=BC:24:11:12:34:56,ip=dhcp,type=veth"}
        self.assertEqual(guest_macs(ct), ["bc:24:11:12:34:56"])
        self.assertEqual(guest_macs({"net0": "name=eth0,bridge=vmbr0,ip=dhcp"}), [])

    def test_agent_switch(self):
        for value, on in (("1", True), ("0", False), ("enabled=1,fstrim_cloned_disks=1", True),
                          ("0,fstrim_cloned_disks=1", False), (1, True)):
            self.assertIs(agent_enabled({"agent": value}), on, value)
        self.assertFalse(agent_enabled({}))


class NetinfoTest(unittest.TestCase):
    def test_ips_for_macs_in_every_table_format(self):
        tables = {
            "ip neigh": ["192.168.1.106 dev enp5s0 lladdr bc:24:11:aa:bb:cc STALE",
                         "fe80::1 dev enp5s0 lladdr bc:24:11:aa:bb:cc router REACHABLE",
                         "192.168.1.9 dev enp5s0 FAILED"],
            "arp -an": ["?  192.168.1.106  at bc:24:11:aa:bb:cc [ether] on enp5s0"],
            "/proc/net/arp": ["192.168.1.106    0x1         0x2         bc:24:11:aa:bb:cc     *        enp5s0"],
            "windows": ["  192.168.1.106         bc-24-11-aa-bb-cc     dynamic"],
        }
        for name, lines in tables.items():
            self.assertEqual(netinfo.ips_for_macs(["BC:24:11:AA:BB:CC"], lines), ["192.168.1.106"], name)
        self.assertEqual(netinfo.ips_for_macs(["bc:24:11:00:00:00"], tables["ip neigh"]), [])
        self.assertEqual(netinfo.ips_for_macs([], tables["ip neigh"]), [])

    def test_linux_and_windows_tables(self):
        linux = ["192.168.1.10 dev enp5s0 lladdr a0:b1:c2:d3:e4:f5 REACHABLE",
                 "192.168.1.8 dev enp5s0 lladdr aa:bb:cc:dd:ee:ff STALE"]
        windows = ["  192.168.1.10          a0-b1-c2-d3-e4-f5     dynamic"]
        for lines in (linux, windows):
            with mock.patch.object(netinfo, "_neighbour_lines", return_value=lines), \
                    mock.patch.object(netinfo, "resolve", return_value="192.168.1.10"):
                self.assertEqual(netinfo.mac_for("pve"), "a0:b1:c2:d3:e4:f5")
        with mock.patch.object(netinfo, "_neighbour_lines", return_value=linux), \
                mock.patch.object(netinfo, "resolve", return_value="192.168.1.99"):
            self.assertIsNone(netinfo.mac_for("other"))


if __name__ == "__main__":
    unittest.main()


class SshTest(unittest.TestCase):
    """The host's shell and upgrade over ssh: the app's own key and known hosts, the key added and removed through
    Proxmox's link, the password given once to ssh — all here without a network or a window."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        config = os.path.join(self.tmp, "config")
        patch = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": config, "APPDATA": config})  # (Windows: APPDATA)
        patch.start()
        self.addCleanup(patch.stop)

    def test_key_and_fingerprint(self):
        line = sshmod.ensure_key()
        self.assertTrue(line.startswith("ssh-ed25519 ") and "proxmox-controller@" in line)
        if os.name == "posix":  # (Windows: ssh-keygen gives the file to the user, Administrators and SYSTEM alone)
            self.assertEqual(stat.S_IMODE(os.stat(sshmod.key_path()).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(sshmod.ssh_dir()).st_mode), 0o700)
        self.assertEqual(sshmod.ensure_key(), line)  # made once
        shown = subprocess.run(["ssh-keygen", "-lf", str(sshmod.key_path()) + ".pub"], capture_output=True,
                               text=True).stdout.split()[1]
        self.assertEqual(sshmod.fingerprint(line), shown)  # as ssh-keygen and ssh show it

    def test_known_hosts(self):
        self.assertEqual(sshmod.trusted_host_key("192.0.2.80"), "")
        sshmod.trust_host_key("192.0.2.80", 22, "ssh-ed25519 AAAAone")
        sshmod.trust_host_key("192.0.2.80", 2222, "ssh-ed25519 AAAAtwo")
        sshmod.trust_host_key("192.0.2.80", 22, "ssh-ed25519 AAAAnew")  # replaces the first
        self.assertEqual(sshmod.trusted_host_key("192.0.2.80"), "ssh-ed25519 AAAAnew")
        self.assertEqual(sshmod.trusted_host_key("192.0.2.80", 2222), "ssh-ed25519 AAAAtwo")
        self.assertEqual(sshmod.known_hosts_path().read_text().count("192.0.2.80 "), 1)

    def test_scan_prefers_ed25519(self):
        out = ("# 192.0.2.80:22 SSH-2.0-OpenSSH_10.0\n192.0.2.80 ssh-rsa AAAArsa\n"
               "192.0.2.80 ssh-ed25519 AAAAed\n192.0.2.80 ecdsa-sha2-nistp256 AAAAec\n")
        with mock.patch.object(sshmod.subprocess, "run", return_value=mock.Mock(stdout=out, stderr="")):
            self.assertEqual(sshmod.scan_host_key("192.0.2.80"), "ssh-ed25519 AAAAed")
        with mock.patch.object(sshmod.subprocess, "run", return_value=mock.Mock(stdout="", stderr="timeout")):
            with self.assertRaises(sshmod.SshError):
                sshmod.scan_host_key("192.0.2.81")

    def test_ssh_command(self):
        argv = sshmod.ssh_argv("192.0.2.80", 22, "root", True, ["pveupgrade", "--shell"])
        self.assertEqual(argv[:2], ["ssh", "-t"])
        self.assertIn("StrictHostKeyChecking=yes", argv)
        self.assertIn(f'UserKnownHostsFile="{sshmod.known_hosts_path()}"', argv)  # its own, never ~/.ssh
        self.assertEqual(argv[argv.index("-i") + 1], str(sshmod.key_path()))
        self.assertEqual(argv[-3:], ["root@192.0.2.80", "pveupgrade", "--shell"])
        bare = sshmod.ssh_argv("192.0.2.80", 2222, "root", False)
        self.assertNotIn("-i", bare)  # no key: ssh asks for the password in the terminal
        self.assertEqual(bare[bare.index("-p") + 1], "2222")

    @unittest.skipUnless(os.name == "posix", "a POSIX shell script")
    def test_key_added_and_removed_through_proxmox_link(self):
        home, priv = os.path.join(self.tmp, "root"), os.path.join(self.tmp, "etc-pve-priv")
        os.makedirs(os.path.join(home, ".ssh"))
        os.makedirs(priv)
        target = os.path.join(priv, "authorized_keys")
        with open(target, "w") as f:
            f.write("ssh-rsa AAAAclusternode root@pve\n")
        link = os.path.join(home, ".ssh", "authorized_keys")
        os.symlink(target, link)  # as Proxmox has it
        line = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOurKeyBody proxmox-controller@box"

        def run(script):
            subprocess.run(["sh", "-c", script], env={**os.environ, "HOME": home}, check=True)

        run(sshmod.install_key_script(line))
        run(sshmod.install_key_script(line))  # twice: still once
        with open(target) as f:
            self.assertEqual(f.read().splitlines(), ["ssh-rsa AAAAclusternode root@pve", line])
        self.assertTrue(os.path.islink(link))
        run(sshmod.remove_key_script(line))
        self.assertTrue(os.path.islink(link))  # still the link: not replaced by a plain file
        with open(target) as f:
            self.assertEqual(f.read().splitlines(), ["ssh-rsa AAAAclusternode root@pve"])  # the cluster's key stays
        os.remove(link)
        run(sshmod.remove_key_script(line))  # nothing there: nothing done

    @unittest.skipUnless(os.name == "posix", "a POSIX shell script")
    def test_command_with_the_key_any_exit_code(self):
        """host_command's way in: the command's own exit code and output come back as they are; only ssh itself
        failing (it exits 255) raises, and a command that runs too long is cut off here."""
        path = os.path.join(self.tmp, "fake-ssh-cmd")
        with open(path, "w") as f:
            f.write("#!/bin/sh\n"
                    "for last; do :; done\n"  # (the last argument: the command line)
                    'case "$last" in\n'
                    '  fail) echo "not found" >&2; exit 1;;\n'
                    '  down) echo "ssh: connect to host 192.0.2.80 port 22: Connection refused" >&2; exit 255;;\n'
                    "  slow) sleep 5;;\n"
                    '  *) echo "args: $*";;\n'
                    "esac\n")
        os.chmod(path, 0o700)
        code, out, err = sshmod.run_command("192.0.2.80", 2222, "root", "systemctl is-active cloudflared", ssh=path)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("BatchMode=yes", out)  # never a password prompt
        self.assertIn(f"-i {sshmod.key_path()} -o IdentitiesOnly=yes", out)  # the app's key, alone
        self.assertIn("-p 2222", out)
        self.assertTrue(out.strip().endswith("root@192.0.2.80 systemctl is-active cloudflared"))
        self.assertEqual(sshmod.run_command("192.0.2.80", 22, "root", "fail", ssh=path), (1, "", "not found\n"))
        with self.assertRaises(sshmod.SshError) as caught:
            sshmod.run_command("192.0.2.80", 22, "root", "down", ssh=path)
        self.assertIn("Connection refused", str(caught.exception))
        with self.assertRaises(sshmod.SshError) as caught:
            sshmod.run_command("192.0.2.80", 22, "root", "slow", ssh=path, timeout=1)
        self.assertIn("did not finish within 1 s", str(caught.exception))

    @unittest.skipUnless(os.name == "posix", "a POSIX shell script")
    def test_command_input_goes_to_its_standard_input(self):
        """A password for a command (a container's new root password) goes on ssh's standard input — not among its
        arguments, where ps would show it; without input, standard input is empty (no ssh waiting on the terminal)."""
        path = os.path.join(self.tmp, "fake-ssh-stdin")
        with open(path, "w") as f:
            f.write('#!/bin/sh\nprintf "args: %s\\n" "$*"; printf "in: "; cat\n')
        os.chmod(path, 0o700)
        code, out, _ = sshmod.run_command("192.0.2.80", 22, "root", "pct exec 100 -- chpasswd", ssh=path,
                                          input="root:n3w pa$$\n")
        self.assertEqual(code, 0)
        args, given = out.split("\nin: ")
        self.assertEqual(given, "root:n3w pa$$\n")
        self.assertNotIn("n3w", args)
        self.assertTrue(sshmod.run_command("192.0.2.80", 22, "root", "true", ssh=path)[1].endswith("in: "))

    def fake_ssh(self, expected_password):
        """An 'ssh' that asks SSH_ASKPASS for the password, as the real one does, and says what it was given. (The
        expected one comes through the environment: written into the script, the shell would expand its '$'.)"""
        path = os.path.join(self.tmp, "fake-ssh")
        with open(path, "w") as f:
            f.write("#!/bin/sh\n"
                    'got=$("$SSH_ASKPASS")\n'
                    'if [ "$got" != "$FAKE_EXPECTED" ]; then echo "Permission denied (password)." >&2; exit 255; fi\n'
                    'echo "args: $*"\n')
        os.chmod(path, 0o700)
        patch = mock.patch.dict(os.environ, {"FAKE_EXPECTED": expected_password})
        patch.start()
        self.addCleanup(patch.stop)
        return path

    @unittest.skipUnless(os.name == "posix", "a POSIX shell script")
    def test_password_given_once_to_ssh(self):
        fake = self.fake_ssh("s3cr$t 'x")
        out = sshmod.run_with_password("192.0.2.80", 22, "root", "s3cr$t 'x", "echo hi", ssh=fake)
        self.assertIn("PubkeyAuthentication=no", out)  # only the password is tried: one failed login at most
        self.assertIn("NumberOfPasswordPrompts=1", out)
        self.assertTrue(out.strip().endswith("root@192.0.2.80 echo hi"))
        self.assertNotIn("s3cr", sshmod._askpass_helper().read_text())  # never written down
        with self.assertRaises(sshmod.SshError) as caught:
            sshmod.run_with_password("192.0.2.80", 22, "root", "wrong", "true", ssh=fake)
        self.assertIn("did not accept the password", str(caught.exception))

    @unittest.skipUnless(os.name == "posix", "a POSIX shell script")
    def test_terminal(self):
        inner = ["ssh", "-t", "root@192.0.2.80"]
        argv = sshmod.terminal_argv(inner, "Proxmox Console — Home", which=lambda p: p == "ptyxis")
        self.assertEqual(argv[:6], ["ptyxis", "-T", "Proxmox Console — Home", "--", "sh", "-c"])  # not «sh» on top
        self.assertEqual(argv[-4:], ["Proxmox Console — Home", *inner])
        self.assertIn(sshmod.CLOSE_PROMPT, argv[6])  # what ssh said stays on the screen
        konsole = sshmod.terminal_argv(inner, "T", which=lambda p: p == "konsole")
        self.assertEqual(konsole[:2], ["konsole", "-e"])  # no title option: the escape sequence titles it
        # the wrapper itself, run here without a window: the title first, then the command, then the wait for Enter
        out = subprocess.run(argv[argv.index("--") + 1:-3] + ["echo", "connected"], input=b"\n",
                             capture_output=True).stdout
        self.assertTrue(out.startswith("\x1b]0;Proxmox Console — Home\x07connected\n".encode()))
        with self.assertRaises(sshmod.SshError):
            sshmod.terminal_argv(inner, which=lambda p: None)


class WindowsSshTest(unittest.TestCase):
    """Windows: cmd.exe runs the .cmd files the app writes (ssh's askpass, the console window) — each argument quoted
    for it — and Windows' OpenSSH runs askpass.cmd for the password (measured with 9.5p2)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        config = os.path.join(self.tmp, "config")
        patch = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": config, "APPDATA": config})
        patch.start()
        self.addCleanup(patch.stop)

    def test_cmd_line(self):
        self.assertEqual(sshmod.cmd_line(["ssh", "-o", 'UserKnownHostsFile="C:\\Users\\Jo Doe\\kh"', "a&b", "50%",
                                          "C:\\dir\\"]),
                         '"ssh" "-o" "UserKnownHostsFile=\\"C:\\Users\\Jo Doe\\kh\\"" "a&b" "50%%" "C:\\dir\\\\"')

    def test_console_script_and_window(self):
        script = sshmod.windows_console_script(["ssh", "-t", "root@192.0.2.80"], "Proxmox Console — Σπίτι & co")
        self.assertEqual(script.splitlines(), ["@echo off", "chcp 65001 >nul", "title Proxmox Console — Σπίτι   co",
                                               '"ssh" "-t" "root@192.0.2.80"', "echo.",
                                               f'set /p "_={sshmod.CLOSE_PROMPT}"'])
        self.assertTrue(script.endswith("\r\n"))
        with mock.patch.object(sshmod, "WINDOWS", True), \
                mock.patch.object(sshmod.subprocess, "CREATE_NEW_CONSOLE", 16, create=True), \
                mock.patch.object(sshmod.subprocess, "Popen") as popen:
            sshmod.open_terminal(["ssh", "-t", "root@192.0.2.80"], "Proxmox Console — Home")
        path = sshmod.ssh_dir() / "console.cmd"
        self.assertEqual(popen.call_args.args[0], ["cmd.exe", "/c", str(path)])
        self.assertEqual(popen.call_args.kwargs["creationflags"], 16)  # a console window of its own
        self.assertEqual(path.read_bytes().decode("utf-8"),  # (the bytes: \r\n once, never \r\r\n)
                         sshmod.windows_console_script(["ssh", "-t", "root@192.0.2.80"], "Proxmox Console — Home"))

    def test_askpass_cmd(self):
        from proxmox_controller.core import claude_connect
        with mock.patch.object(sshmod, "WINDOWS", True):
            path = sshmod._askpass_helper()
        self.assertEqual(path.name, "askpass.cmd")
        text = path.read_bytes().decode("utf-8")
        self.assertEqual(text, "@" + sshmod.cmd_line([*claude_connect.bridge_command(), "--askpass"]) + "\r\n")
        self.assertEqual(sshmod.askpass_answer({"PROXMOX_CONTROLLER_SSH_SECRET": "s3cr$t & ^%"}), "s3cr$t & ^%\n")

    def test_console_programs_get_no_window(self):
        """Started from an app that has windows only, a console program gets a console window of its own on Windows:
        ssh, ssh-keyscan, ssh-keygen, arp and claude are all asked to start without one."""
        from proxmox_controller.core import claude_connect, netinfo, procs
        flags = []

        def run(argv, **kw):
            flags.append((os.path.basename(argv[0]), kw.get("creationflags")))
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.object(procs, "WINDOWS", True), \
                mock.patch.object(procs.subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True), \
                mock.patch.object(subprocess, "run", run):
            sshmod.run_command("192.0.2.80", 22, "root", "true")
            sshmod.run_with_key("192.0.2.80", 22, "root", "true")
            sshmod.run_with_password("192.0.2.80", 22, "root", "pw", "true")
            with self.assertRaises(sshmod.SshError):
                sshmod.scan_host_key("192.0.2.80")  # (nothing found: said so)
            with self.assertRaises(sshmod.SshError):
                sshmod.ensure_key()  # (no key file made by the pretend ssh-keygen)
            netinfo._neighbour_lines()
            claude_connect._run(["claude", "mcp", "list"])
        names = {name for name, _ in flags}
        self.assertLessEqual({"ssh", "ssh-keyscan", "ssh-keygen", "claude"}, names)
        self.assertTrue(names & {"arp", "ip"})  # (the neighbour table: arp on Windows, ip first on Linux)
        self.assertTrue(all(f == 0x08000000 for _, f in flags), flags)
        with mock.patch.object(procs, "WINDOWS", False):
            self.assertEqual(procs.hidden(), {})  # nothing on Linux

    @unittest.skipUnless(os.name == "nt", "Windows' cmd.exe")
    def test_password_through_askpass_cmd(self):
        """A pretend ssh that asks SSH_ASKPASS for the password as Windows' OpenSSH does — through askpass.cmd and the
        app's own --askpass — with every character cmd would read as its own."""
        fake_py = os.path.join(self.tmp, "fake_ssh.py")
        with open(fake_py, "w", encoding="utf-8") as fh:
            fh.write("import os, subprocess, sys\n"
                     "got = subprocess.run([os.environ['SSH_ASKPASS'], \"user@h's password: \"], capture_output=True,"
                     " text=True).stdout.rstrip('\\r\\n')\n"
                     "if got != os.environ['FAKE_EXPECTED']:\n"
                     "    sys.stderr.write('Permission denied (password).\\n'); sys.exit(255)\n"
                     "print('args: ' + ' '.join(sys.argv[1:]))\n")
        fake = os.path.join(self.tmp, "ssh.cmd")
        with open(fake, "w") as fh:
            fh.write(f'@"{sys.executable}" -I "{fake_py}" %*\r\n')
        password = "s3cr$t 'x & ^% \"q\" | <>"
        with mock.patch.dict(os.environ, {"FAKE_EXPECTED": password}):
            out = sshmod.run_with_password("192.0.2.80", 22, "root", password, "echo hi", ssh=fake, timeout=60)
            self.assertIn("PubkeyAuthentication=no", out)
            self.assertTrue(out.strip().endswith("root@192.0.2.80 echo hi"))
            with self.assertRaises(sshmod.SshError) as caught:
                sshmod.run_with_password("192.0.2.80", 22, "root", "wrong", "true", ssh=fake, timeout=60)
        self.assertIn("did not accept the password", str(caught.exception))
        self.assertNotIn("s3cr", (sshmod.ssh_dir() / "askpass.cmd").read_text(encoding="utf-8"))  # never written


class AptTest(unittest.TestCase):
    """The host's package sources: what refused a check, and the switch to the free No-Subscription repositories."""

    REAL_LOG = [  # the user's host, 15/10/2026 (Proxmox VE 9.1.1, no subscription)
        "starting apt-get update", "Hit:1 http://deb.debian.org/debian trixie InRelease",
        "Get:5 https://pkgs.tailscale.com/stable/debian trixie InRelease",
        "Err:8 https://enterprise.proxmox.com/debian/ceph-squid trixie InRelease",
        "  401  Unauthorized [IP: 45.144.208.36 443]",
        "Err:9 https://enterprise.proxmox.com/debian/pve trixie InRelease",
        "  401  Unauthorized [IP: 45.144.208.36 443]", "Reading package lists...",
        "E: Failed to fetch https://enterprise.proxmox.com/debian/pve/dists/trixie/InRelease  401  Unauthorized",
        "TASK ERROR: command 'apt-get update' failed: exit code 100"]

    def test_what_refused(self):
        got = apt.refused(self.REAL_LOG)
        self.assertEqual([(f["host"], f["reason"]) for f in got], [("enterprise.proxmox.com", "401 Unauthorized")] * 2)
        self.assertTrue(apt.only_enterprise(got))
        self.assertEqual(apt.explain(got), "enterprise.proxmox.com (401 Unauthorized — it needs a Proxmox subscription)")
        other = apt.refused(["Err:3 http://deb.example.org/debian trixie InRelease", "  Could not resolve 'deb.example.org'"])
        self.assertFalse(apt.only_enterprise(other))
        self.assertEqual(apt.explain(other), "deb.example.org (Could not resolve 'deb.example.org')")
        self.assertEqual(apt.refused(["Hit:1 http://deb.debian.org/debian trixie InRelease"]), [])

    def test_switch_to_no_subscription(self):
        DemoPve._clusters.clear()
        pve = DemoPve(DEMO_HOSTS[0])
        info = pve.apt_repositories("pve")
        self.assertEqual(apt.describe(info), ["Proxmox: Enterprise on", "Ceph: Enterprise on"])
        self.assertEqual([s[:2] for s in apt.plan_no_subscription(info)],
                         [("add", "no-subscription"), ("disable", "/etc/apt/sources.list.d/pve-enterprise.sources"),
                          ("add", "ceph-squid-no-subscription"), ("disable", "/etc/apt/sources.list.d/ceph.sources")])
        self.assertEqual(len(pve.apt_updates("pve")), 1)  # Proxmox's own updates never show
        done = apt.switch_to_no_subscription(pve, "pve")
        self.assertEqual(len(done), 4)
        after = pve.apt_repositories("pve")
        self.assertEqual(apt.describe(after), ["Proxmox: Enterprise off, No-Subscription on",
                                               "Ceph: Enterprise off, No-Subscription on"])
        # Ceph's free one went first in its file: the enterprise one moved to index 1, and that is the one switched off
        ceph = next(f for f in after["files"] if f["path"].endswith("ceph.sources"))["repositories"]
        self.assertEqual([(r["URIs"][0].split("/")[2], r["Enabled"]) for r in ceph],
                         [("download.proxmox.com", 1), ("enterprise.proxmox.com", 0)])
        self.assertEqual(apt.plan_no_subscription(after), [])  # done: nothing more to change
        self.assertEqual(apt.switch_to_no_subscription(pve, "pve"), [])
        self.assertEqual(len(pve.apt_updates("pve")), 3)
        pve.wait_task("pve", pve.apt_refresh("pve"), timeout=5)  # the check now passes

    def test_never_leaves_a_product_without_a_source(self):
        info = {"files": [{"path": "/etc/apt/sources.list.d/ceph.sources", "repositories": [
                    {"URIs": ["https://enterprise.proxmox.com/debian/ceph-squid"], "Enabled": 1}]}],
                "standard-repos": [{"handle": "ceph-squid-enterprise", "status": 1}]}  # no free one offered
        self.assertEqual(apt.plan_no_subscription(info), [])


class SoundsTest(unittest.TestCase):
    """The sound when Claude asks: plain tones made here, played by the system — never by these tests."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        patch = mock.patch.object(store, "data_dir", lambda: self.tmp)
        patch.start()
        self.addCleanup(patch.stop)

    def test_the_sounds(self):
        import wave
        for name, seconds in (("double-beep", 0.31), ("beep", 0.22), ("bell", 1.6)):
            w = wave.open(io.BytesIO(sounds.wav_bytes(name)))
            self.assertEqual((w.getnchannels(), w.getsampwidth(), w.getframerate()), (1, 2, 44100))
            self.assertAlmostEqual(w.getnframes() / 44100, seconds, places=2)
            frames = struct.unpack(f"<{w.getnframes()}h", w.readframes(w.getnframes()))
            self.assertLessEqual(max(abs(f) for f in frames), 16384)  # half the scale: firm, not harsh
            self.assertGreater(max(abs(f) for f in frames), 16000)
            self.assertLess(max(abs(f) for f in frames[:10] + frames[-10:]), 2500)  # soft start and end: no click
        self.assertEqual([n for n, _ in sounds.SOUNDS], ["double-beep", "beep", "bell"])
        with self.assertRaises(ValueError):
            sounds.samples("siren")

    def test_written_once_and_played_by_the_system(self):
        found = {"aplay", "paplay"}
        self.assertEqual(sounds.player(lambda c: c in found), ["paplay"])  # in this order: PipeWire, Pulse, ALSA
        self.assertEqual(sounds.player(lambda c: c == "aplay"), ["aplay", "-q"])
        self.assertIsNone(sounds.player(lambda c: False))
        started = []

        class Proc:
            def __init__(self, cmd, **kw):
                started.append((cmd, kw))

            def wait(self):
                return 0
        with mock.patch.object(sounds.sys, "platform", "linux"), \
                mock.patch.object(sounds, "player", lambda: ["pw-play"]), \
                mock.patch.object(sounds.subprocess, "Popen", Proc):
            self.assertTrue(sounds.play("bell"))
        path = self.tmp / "sounds" / "bell.wav"
        self.assertEqual(started[0][0], ["pw-play", str(path)])
        self.assertEqual(started[0][1]["stdout"], subprocess.DEVNULL)
        self.assertEqual(path.read_bytes(), sounds.wav_bytes("bell"))
        path.write_bytes(b"kept")  # written once: not again on each play
        self.assertEqual(sounds.path_of("bell").read_bytes(), b"kept")
        with mock.patch.object(sounds.sys, "platform", "linux"), mock.patch.object(sounds, "player", lambda: None), \
                mock.patch.object(sounds.subprocess, "Popen", Proc):
            self.assertFalse(sounds.play("beep"))  # nothing here can play it: said, not hidden
        self.assertEqual(len(started), 1)

    def test_windows_plays_it_with_winsound(self):
        played = []
        fake = type(sys)("winsound")
        fake.SND_FILENAME, fake.SND_ASYNC, fake.SND_NODEFAULT = 0x20000, 0x1, 0x2
        fake.PlaySound = lambda path, flags: played.append((path, flags))
        with mock.patch.object(sounds.sys, "platform", "win32"), mock.patch.dict(sys.modules, {"winsound": fake}):
            self.assertTrue(sounds.play("double-beep"))
        self.assertEqual(played, [(str(self.tmp / "sounds" / "double-beep.wav"), 0x20003)])  # without waiting

    def test_the_choice(self):
        self.assertIsNone(sounds.chosen({}))
        self.assertIsNone(sounds.chosen({"claude": {"sound": "bell"}}))  # off unless the box is ticked
        self.assertEqual(sounds.chosen({"claude": {"sound_on": True}}), "double-beep")
        self.assertEqual(sounds.chosen({"claude": {"sound_on": True, "sound": "bell"}}), "bell")
        self.assertEqual(sounds.chosen({"claude": {"sound_on": True, "sound": "siren"}}), "double-beep")


class LocalAgent:
    """Stands in for Proxmox's guest-agent calls: the guest's commands run on this computer (for the Linux side —
    sh, tar, curl, base64 — on temporary folders), its file calls on the local disk. `unreachable`: the guest cannot
    reach this computer (its curl goes to a closed port). As QEMU's agent, an ended process is told once and then
    forgotten. `slow`: its status is told only once the process has ended (a small file copied whole meanwhile)."""

    def __init__(self, unreachable=False, slow=False):
        import itertools
        self.procs, self.ids, self.unreachable, self.started = {}, itertools.count(100), unreachable, []
        self.slow = slow
        self.all: list[subprocess.Popen] = []

    def close(self):
        """What the app left running (a guest's curl it gave up on, as the real agent would let it run) ended, and
        every pipe closed: no ResourceWarning."""
        for p in self.all:
            if p.poll() is None:
                p.kill()
            if not (p.stdout is None or p.stdout.closed):  # (one the app was told the end of: closed already)
                p.communicate()

    def agent_exec(self, node, vmid, argv, input_data=""):
        if self.unreachable:
            argv = ["http://127.0.0.1:9/x" if a.startswith("http://") else a for a in argv]
        self.started.append(argv)
        pid = next(self.ids)
        self.procs[pid] = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.all.append(self.procs[pid])
        return pid

    def agent_exec_status(self, node, vmid, pid, codepage=None):
        p = self.procs.get(pid)
        if p is None:
            raise PveError("Agent error: PID ld does not exist")
        if self.slow:
            p.wait()
        if p.poll() is None:
            return {"exited": 0}
        out, err = p.communicate()
        del self.procs[pid]
        return {"exited": 1, "exitcode": p.returncode, "out-data": out, "err-data": err}

    def agent_file_write(self, node, vmid, path, content_b64):
        Path(path).write_bytes(base64.b64decode(content_b64))

    def agent_file_read(self, node, vmid, path, offset=0, count=16 << 20):
        with open(path, "rb") as f:
            f.seek(offset)
            return f.read(count)


@unittest.skipIf(sys.platform.startswith("win") or not all(shutil.which(c) for c in ("sh", "tar", "curl", "base64")),
                 "the Linux guest's side runs here")
class GuestFilesLinuxTest(unittest.TestCase):
    """Files to and from a Linux VM, its side run for real: over the network (this computer's channel, the guest's
    curl) and through Proxmox (the agent's file calls) — names in Greek, folders whole, contents byte for byte."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        self.pc, self.vm = self.root / "pc", self.root / "vm"
        (self.pc / "φάκελος" / "μέσα").mkdir(parents=True)
        (self.pc / "φάκελος" / "μέσα" / "σημειώσεις.txt").write_text("γεια σου κόσμε\n", encoding="utf-8")
        (self.pc / "setup.bin").write_bytes(os.urandom(2 * 1024 * 1024 + 7))
        self.vm.mkdir()
        (self.vm / "υπάρχον.md").write_text("ήδη εδώ", encoding="utf-8")
        self.progress = []

    def files(self, unreachable=False):
        self.agent = LocalAgent(unreachable)
        self.addCleanup(self.agent.close)
        return guestfiles.VmFiles(self.agent, "pve", 112, "linux", "127.0.0.1")

    def note(self, done, total, how):
        self.progress.append((done, total, how))

    def test_round_trip_both_ways(self):
        for unreachable, way in ((False, "network"), (True, "proxmox")):
            for p in list(self.vm.iterdir()):
                if p.name != "υπάρχον.md":
                    shutil.rmtree(p) if p.is_dir() else p.unlink()
            files = self.files(unreachable)
            self.progress.clear()
            self.assertEqual(files.send([self.pc / "φάκελος", self.pc / "setup.bin"], str(self.vm), self.note,
                                        threading.Event()), way)
            self.assertEqual((self.vm / "φάκελος" / "μέσα" / "σημειώσεις.txt").read_text(encoding="utf-8"),
                             "γεια σου κόσμε\n")
            self.assertEqual((self.vm / "setup.bin").read_bytes(), (self.pc / "setup.bin").read_bytes())
            self.assertEqual({h for _d, _t, h in self.progress}, {way})
            self.assertEqual(self.progress[-1][0], self.progress[-1][1] if way == "proxmox" else self.progress[-1][0])
            folder, entries = files.list(str(self.vm))
            self.assertEqual(folder, str(self.vm))
            self.assertEqual([(e.name, e.is_dir) for e in entries],
                             [("φάκελος", True), ("setup.bin", False), ("υπάρχον.md", False)])  # folders first
            self.assertEqual(entries[1].size, 2 * 1024 * 1024 + 7)
            back = self.root / f"back-{way}"
            back.mkdir()
            self.assertEqual(files.receive(str(self.vm), ["φάκελος", "setup.bin", "υπάρχον.md"], back, self.note,
                                           threading.Event()), way)
            self.assertEqual((back / "setup.bin").read_bytes(), (self.pc / "setup.bin").read_bytes())
            self.assertEqual((back / "υπάρχον.md").read_text(encoding="utf-8"), "ήδη εδώ")
            self.assertTrue((back / "φάκελος" / "μέσα" / "σημειώσεις.txt").exists())
        self.assertEqual([p for p in os.listdir("/tmp") if p.startswith("pcx-")], [])  # Proxmox's way cleans up
        for argv in self.agent.started:  # the agent is never given anything but ASCII (it stalls on other text)
            self.assertTrue(all(ord(c) < 128 for a in argv for c in a), argv)

    def test_given_to_an_owner_or_said_so(self):
        """send_files' owner (27/10: a file sent into /tmp was root's, and the user could not remove it): both ways
        give the items to the owner asked for, and say so when they could not."""
        import getpass
        me = guestfiles.owner_spec(getpass.getuser())
        for unreachable in (False, True):
            files = self.files(unreachable)
            dest = self.vm / f"to-{unreachable}"
            dest.mkdir()
            files.send([self.pc / "setup.bin"], str(dest), self.note, threading.Event(), me)
            self.assertEqual((dest / "setup.bin").stat().st_uid, os.getuid())
            with self.assertRaises(guestfiles.GuestError) as caught:
                files.send([self.pc / "φάκελος"], str(dest), self.note, threading.Event(), "no-such-user-pc:")
            self.assertIn("not given to no-such-user-pc", str(caught.exception))
            self.assertTrue((dest / "φάκελος" / "μέσα" / "σημειώσεις.txt").exists())  # copied all the same

    def test_a_small_file_ends_while_the_app_looks(self):
        """26/10: a small PDF went over whole while the app was still waiting for the guest's curl to come; the agent
        told the end then, and forgot it — asked again: "PID ld does not exist", though all had gone well."""
        small = self.pc / "Καταγραφή Βάρδιας.pdf"
        small.write_bytes(os.urandom(230 * 1024))
        self.agent = LocalAgent(slow=True)
        self.addCleanup(self.agent.close)
        files = guestfiles.VmFiles(self.agent, "pve", 112, "linux", "127.0.0.1")
        self.assertEqual(files.send([small], str(self.vm), self.note, threading.Event()), "network")
        self.assertEqual((self.vm / small.name).read_bytes(), small.read_bytes())
        back = self.root / "back"
        back.mkdir()
        self.assertEqual(files.receive(str(self.vm), [small.name], back, self.note, threading.Event()), "network")
        self.assertEqual((back / small.name).read_bytes(), small.read_bytes())

    def test_falls_back_at_once_when_the_guest_cannot_reach_this_computer(self):
        t0 = time.monotonic()
        self.assertEqual(self.files(True).send([self.pc / "setup.bin"], str(self.vm), self.note, threading.Event()),
                         "proxmox")
        self.assertLess(time.monotonic() - t0, guestfiles.CONNECT_WAIT_S)  # as soon as curl gave up

    def test_a_folder_that_is_not_there(self):
        files = self.files()
        with self.assertRaises(guestfiles.GuestError):
            files.list(str(self.root / "nope"))
        with self.assertRaises(guestfiles.GuestError):
            files.send([self.pc / "setup.bin"], str(self.root / "nope"), self.note, threading.Event())

    def test_cancel(self):
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(guestfiles.Cancelled):
            self.files(True).send([self.pc / "setup.bin"], str(self.vm), self.note, cancel)
        self.assertEqual([p for p in os.listdir("/tmp") if p.startswith("pcx-")], [])

    def test_container_over_a_pipe(self):
        ct = guestfiles.ContainerFiles("pve", 22, "root", 105)
        ct._argv = lambda inner: inner  # (what `pct exec` would run inside, run here)
        self.assertEqual(ct.send([self.pc / "φάκελος"], str(self.vm), self.note, threading.Event()), "ssh")
        self.assertTrue((self.vm / "φάκελος" / "μέσα" / "σημειώσεις.txt").exists())
        self.assertEqual([e.name for e in ct.list(str(self.vm))[1]], ["φάκελος", "υπάρχον.md"])
        back = self.root / "back"
        back.mkdir()
        self.assertEqual(ct.receive(str(self.vm), ["φάκελος"], back, self.note, threading.Event()), "ssh")
        self.assertEqual((back / "φάκελος" / "μέσα" / "σημειώσεις.txt").read_text(encoding="utf-8"),
                         "γεια σου κόσμε\n")
        argv = guestfiles.ContainerFiles("pve", 2222, "root", 105)._argv(["sh", "-c", "it's"])
        self.assertEqual(argv[-1], "pct exec 105 -- 'sh' '-c' 'it'\\''s'")  # one line for the host's shell
        self.assertIn("BatchMode=yes", argv)

    def test_rename_delete_and_new_folder(self):
        """The right-click menu's changes, the guest's script run for real: in a VM through the agent, in a
        container through pct exec — Greek names, a name already taken, a folder that is not there."""
        ct = guestfiles.ContainerFiles("pve", 22, "root", 105)
        ct._argv = lambda inner: inner  # (what `pct exec` would run inside, run here)
        for side in (self.files(), ct):
            vm = str(self.vm)
            side.mkdir(vm, "νέος φάκελος")
            self.assertTrue((self.vm / "νέος φάκελος").is_dir())
            with self.assertRaisesRegex(guestfiles.GuestError, "That name is taken"):
                side.mkdir(vm, "νέος φάκελος")
            side.rename(vm, "υπάρχον.md", "μετονομασία.md")
            self.assertEqual((self.vm / "μετονομασία.md").read_text(encoding="utf-8"), "ήδη εδώ")
            with self.assertRaisesRegex(guestfiles.GuestError, "That name is taken"):
                side.rename(vm, "μετονομασία.md", "νέος φάκελος")
            with self.assertRaisesRegex(guestfiles.GuestError, "^Renaming failed: mv: .*λείπει"):
                side.rename(vm, "λείπει", "κάτι")  # what mv said, Greek name and all
            (self.vm / "νέος φάκελος" / "μέσα.txt").write_text("x")
            side.delete(vm, ["νέος φάκελος", "μετονομασία.md"])  # a folder goes whole
            self.assertEqual(os.listdir(self.vm), [])
            with self.assertRaisesRegex(guestfiles.GuestError, "No such folder"):
                side.mkdir(str(self.root / "nope"), "x")
            (self.vm / "υπάρχον.md").write_text("ήδη εδώ", encoding="utf-8")
        for argv in self.agent.started:  # (the agent is given ASCII only)
            self.assertTrue(all(ord(c) < 128 for a in argv for c in a), argv)

    def test_properties(self):
        """Properties…, the guest's script run for real (a VM through the agent, a container through pct exec) and
        this computer's own: the same answers — a folder's whole size and what it holds, a link, the folder itself."""
        import pwd
        note = "γεια σου κόσμε\n".encode()
        (self.vm / "φάκελος" / "μέσα").mkdir(parents=True)
        (self.vm / "φάκελος" / "μέσα" / "σημειώσεις.txt").write_bytes(note)
        (self.vm / "φάκελος" / "a.bin").write_bytes(b"x" * 5000)
        (self.vm / "δεσμός").symlink_to("φάκελος")
        os.chmod(self.vm / "υπάρχον.md", 0o640)
        ct = guestfiles.ContainerFiles("pve", 22, "root", 105)
        ct._argv = lambda inner: inner  # (what `pct exec` would run inside, run here)
        names = ["φάκελος", "δεσμός", "υπάρχον.md", "."]
        here = guestfiles.local_props(self.vm, names)
        for side in (self.files(), ct):
            got = side.properties(str(self.vm), names)
            self.assertEqual([(p.name, p.kind) for p in got],
                             [("φάκελος", "folder"), ("δεσμός", "link"), ("υπάρχον.md", "file"), (".", "folder")])
            self.assertEqual((got[0].size, got[0].files, got[0].folders), (len(note) + 5000, 2, 1))
            self.assertEqual(got[1].link, "φάκελος")
            self.assertEqual((got[2].size, got[2].mode, got[2].uid, got[2].owner),
                             (len("ήδη εδώ".encode()), 0o640, os.getuid(), pwd.getpwuid(os.getuid()).pw_name))
            self.assertEqual((got[3].files, got[3].folders), (3, 2))  # (the link neither counted nor followed)
            for a, b in zip(got, here):  # this computer's side tells the same (bar the times it reads itself)
                a.atime = b.atime = a.btime = b.btime = 0
                self.assertEqual(a, b)
        with self.assertRaisesRegex(guestfiles.GuestError, "^λείπει: not there"):
            self.files().properties(str(self.vm), ["λείπει"])

    def test_put_back(self):
        """Edit's way back, run for real: the edited contents over the guest's file — the same file still (its
        rights, its links), over the network, through Proxmox and in a container; nothing left behind."""
        target = self.vm / "ρυθμίσεις.sh"
        target.write_text("old\n")
        os.chmod(target, 0o750)
        (self.vm / "δεσμός.sh").symlink_to("ρυθμίσεις.sh")
        inode = target.stat().st_ino
        edited = self.pc / "ρυθμίσεις.sh"
        ct = guestfiles.ContainerFiles("pve", 22, "root", 105)
        ct._argv = lambda inner: inner  # (what `pct exec` would run inside, run here)
        for side, way in ((self.files(), "network"), (self.files(True), "proxmox"), (ct, "ssh")):
            edited.write_text(f"νέο, {way}\n", encoding="utf-8")
            os.chmod(edited, 0o644)
            self.assertEqual(side.put_back(edited, str(self.vm), self.note, threading.Event()), way)
            self.assertEqual((self.vm / "δεσμός.sh").read_text(encoding="utf-8"), f"νέο, {way}\n")
            self.assertEqual((stat.S_IMODE(target.stat().st_mode), target.stat().st_ino), (0o750, inode))
        self.assertEqual(sorted(os.listdir(self.vm)), ["δεσμός.sh", "ρυθμίσεις.sh", "υπάρχον.md"])
        with self.assertRaisesRegex(guestfiles.GuestError, "^Sending it back failed: No such folder"):
            ct.put_back(edited, str(self.root / "nope"), self.note, threading.Event())
        self.assertEqual([p for p in os.listdir("/tmp") if p.startswith("pcx-edit-")], [])

    def test_permissions(self):
        """Permissions…, the guest's script run for real: only the bits asked for change, as far as asked; links
        are neither followed nor changed; chown's own words come back."""
        (self.vm / "φάκελος" / "μέσα").mkdir(parents=True)
        (self.vm / "φάκελος" / "ένα.txt").write_text("1")
        (self.vm / "φάκελος" / "μέσα" / "δύο.sh").write_text("2")
        outside = self.root / "outside.txt"
        outside.write_text("x")
        os.chmod(outside, 0o600)
        (self.vm / "φάκελος" / "δεσμός").symlink_to(outside)
        for p in ("φάκελος", "φάκελος/μέσα"):
            os.chmod(self.vm / p, 0o755)
        for p in ("φάκελος/ένα.txt", "φάκελος/μέσα/δύο.sh"):
            os.chmod(self.vm / p, 0o4644)  # (setuid: never touched)

        def modes():
            return [stat.S_IMODE(os.lstat(self.vm / p).st_mode) for p in
                    ("φάκελος", "φάκελος/μέσα", "φάκελος/ένα.txt", "φάκελος/μέσα/δύο.sh")]
        ct = guestfiles.ContainerFiles("pve", 22, "root", 105)
        ct._argv = lambda inner: inner  # (what `pct exec` would run inside, run here)
        vm, files = str(self.vm), self.files()
        files.set_permissions(vm, ["φάκελος"], "g+w", "")
        self.assertEqual(modes(), [0o775, 0o755, 0o4644, 0o4644])  # only what is chosen
        ct.set_permissions(vm, ["φάκελος"], "o-r", "", "files")
        self.assertEqual(modes(), [0o775, 0o755, 0o4640, 0o4640])  # only the files inside
        files.set_permissions(vm, ["φάκελος"], "o-x", "", "folders")
        self.assertEqual(modes(), [0o774, 0o754, 0o4640, 0o4640])  # only the folders, it among them
        ct.set_permissions(vm, ["φάκελος"], "u+x,o+x", "", "all")
        self.assertEqual(modes(), [0o775, 0o755, 0o4741, 0o4741])
        self.assertEqual(stat.S_IMODE(os.stat(outside).st_mode), 0o600)  # what a link points to: untouched
        files.set_permissions(vm, ["φάκελος"], "", f"{os.getuid()}:{os.getgid()}", "all")  # (to whom it is already)
        with self.assertRaisesRegex(guestfiles.GuestError, "^Setting the permissions failed: chown: .*nosuchuser"):
            files.set_permissions(vm, ["φάκελος"], "", "nosuchuser")
        with self.assertRaisesRegex(guestfiles.GuestError, "^Setting the permissions failed: λείπει: not there"):
            ct.set_permissions(vm, ["λείπει"], "u+r", "")
        users, groups = files.accounts()
        self.assertEqual(users[0], ("root", 0))
        self.assertEqual(groups[0], ("root", 0))
        self.assertEqual(ct.accounts(), (users, groups))
        for argv in self.agent.started:  # (the agent is given ASCII only)
            self.assertTrue(all(ord(c) < 128 for a in argv for c in a), argv)
        with self.assertRaisesRegex(guestfiles.GuestError, "No such folder"):
            ct.properties(str(self.root / "nope"), ["x"])


class PackagingTest(unittest.TestCase):
    """The Linux package's parts that do not need a build: its control file, its menu entry, and the bridge Claude
    starts from the frozen program."""

    def test_deb_control_and_menu_entry(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("build_deb", Path(__file__).resolve().parents[1] / "packaging"
                                                      / "linux" / "build_deb.py")
        build_deb = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(build_deb)
        control = build_deb.control_text(123456, "1.0.0")
        self.assertIn("Package: proxmox-controller\nVersion: 1.0.0\n", control)
        self.assertIn("Installed-Size: 123456", control)
        self.assertIn("Depends: virt-viewer, ", control)  # (the SPICE console comes with the app)
        depends = control.split("Depends: ")[1].split("\n")[0].split(", ")
        for lib in ("libxcb-icccm4", "libxcb-keysyms1", "libxcb-shape0", "libxcb-xkb1", "libxkbcommon-x11-0",
                    "libxkbcommon0", "libx11-6", "libxcb-cursor0", "libxcb-render-util0"):
            self.assertIn(lib, depends)  # Qt's X11 side: from the system, one version (26/10, 27/10)
        spec = (Path(__file__).resolve().parents[1] / "packaging" / "linux" / "proxmox-controller.spec").read_text(
            encoding="utf-8")
        for lib in ('"libxkbcommon"', '"libxcb"', '"libX11."'):
            self.assertIn(lib, spec)  # never carried: 24.04's libxkbcommon with 26.04's libxkbcommon-x11 crashed
        self.assertTrue(control.endswith("\n") and all(line.startswith(" ") for line in
                                                         control.split("Description:")[1].splitlines()[1:]))
        self.assertEqual(build_deb.PACKAGE, updates.PACKAGE)  # (what the app's updates look for in dpkg)
        desktop = build_deb.desktop_text()
        self.assertIn("Exec=/usr/bin/proxmox-controller\n", desktop)
        self.assertNotIn("@ROOT@", desktop)

    def test_the_claude_plugin_agrees_with_the_app(self):
        # the plugin for Anthropic's directory (30/11): its version is the app's, it starts the command the packages
        # install, and the marketplace file points at it
        from proxmox_controller import VERSION
        root = Path(__file__).resolve().parents[1]
        plugin = json.loads((root / "claude-plugin" / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual((plugin["name"], plugin["version"]), ("proxmox-controller", VERSION))
        self.assertEqual(plugin["author"]["name"], "the mechanic")
        server = json.loads((root / "claude-plugin" / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]
        self.assertEqual(server, {"proxmox-controller": {"command": "proxmox-controller-mcp", "args": ["--mcp"]}})
        market = json.loads((root / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
        self.assertEqual([(p["name"], p["source"]) for p in market["plugins"]], [("proxmox-controller", "./claude-plugin")])
        for name in ("README.md", "LICENSE", "skills/proxmox-controller/SKILL.md", ".claude-plugin/icon.png"):
            self.assertTrue((root / "claude-plugin" / name).is_file(), name)
        readme = (root / "claude-plugin" / "README.md").read_text(encoding="utf-8")
        self.assertGreaterEqual(len(re.sub(r"```.*?```", "", readme, flags=re.S).split()), 40)  # the directory's least
        for field in (plugin["name"], plugin["displayName"], plugin["author"]["name"]):
            self.assertNotIn("claude", field.lower())  # what it works with, never its author or name

    @unittest.skipIf(sys.platform.startswith("win"), "a POSIX shell script")
    def test_the_plugins_command_in_the_deb(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("build_deb", Path(__file__).resolve().parents[1] / "packaging"
                                                      / "linux" / "build_deb.py")
        build_deb = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(build_deb)
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        frozen = tmp / "frozen"
        frozen.mkdir()
        (frozen / build_deb.PACKAGE).write_text("x")
        with mock.patch.object(build_deb, "icons", lambda target: None):
            build_deb.tree(frozen, tmp / "stage")
        bridge = tmp / "stage" / "usr" / "bin" / "proxmox-controller-mcp"  # the Claude plugin's command
        self.assertEqual(bridge.read_text(), "#!/bin/sh\n# The connector's bridge, as Claude starts it.\n"
                                             "exec /usr/bin/proxmox-controller --mcp\n")
        self.assertEqual(bridge.stat().st_mode & 0o777, 0o755)
        self.assertEqual(subprocess.run(["sh", "-n", str(bridge)]).returncode, 0)

    def test_the_frozen_bridge(self):
        with mock.patch.object(claude_connect.sys, "frozen", True, create=True), \
                mock.patch.object(claude_connect, "WINDOWS", False):
            self.assertEqual(claude_connect.bridge_command(), [sys.executable])  # Linux: the same program, --mcp
        with mock.patch.object(claude_connect.sys, "frozen", True, create=True), \
                mock.patch.object(claude_connect, "WINDOWS", True):
            self.assertEqual(Path(claude_connect.bridge_command()[0]).name, claude_connect.MCP_EXE)


class UpdatesTest(unittest.TestCase):
    """A newer Proxmox Controller: the feed read and checked, the file downloaded and its SHA-256 checked — never the
    network or the app's own files here."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        patch = mock.patch.object(updates, "_cache_path", lambda: self.dir / "update.json")
        patch.start()
        self.addCleanup(patch.stop)

    def feed(self, **more):
        good = {"url": "https://themechanic.store/d/pc-9.1.0.deb", "sha256": "a" * 64, "size": 1000}
        return {"version": "9.1.0", "notes": ["One", "Two"], "linux": dict(good), "windows": dict(good), **more}

    def test_versions_and_the_feed(self):
        self.assertEqual(updates.version_key("1.10.2"), (1, 10, 2))
        self.assertGreater(updates.version_key("1.10.0"), updates.version_key("1.9.9"))  # (not as text)
        self.assertTrue(updates.newer({"version": "0.2.0"}, "0.1.0"))
        self.assertFalse(updates.newer({"version": "0.1.0"}, "0.1.0") or updates.newer(None, "0.1.0"))
        bad = self.feed(windows={"url": "https://elsewhere.example/x.exe", "sha256": "a" * 64},
                        linux={"url": "https://themechanic.store/x.deb"}, notes="just one line")
        feed = updates.parse(json.dumps(bad))
        self.assertNotIn("windows", feed)  # a file from elsewhere is not offered
        self.assertNotIn("linux", feed)  # nor one without its checksum
        self.assertEqual(feed["notes"], ["just one line"])
        for text in ('{"notes": []}', '[1]', 'not json'):
            with self.assertRaises(ValueError):
                updates.parse(text)
        self.assertFalse(updates.allowed("http://themechanic.store/x"))  # HTTPS only

    def test_check_keeps_what_it_read(self):
        with mock.patch.object(updates, "fetch_feed", return_value=json.dumps(self.feed())):
            self.assertEqual(updates.check()["version"], "9.1.0")
        with mock.patch.object(updates, "fetch_feed", side_effect=OSError("offline")):
            self.assertEqual(updates.check()["version"], "9.1.0")  # what was read last
        self.assertEqual(updates.kept()["notes"], ["One", "Two"])
        (self.dir / "update.json").write_text("garbage")
        with mock.patch.object(updates, "fetch_feed", side_effect=OSError("offline")):
            self.assertIsNone(updates.check())

    def test_download_checks_the_file(self):
        import http.server
        body, hits = os.urandom(300_000), []

        class Serve(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Serve)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/pc-9.1.0.deb"
        sha = hashlib.sha256(body).hexdigest()
        feed = {"version": "9.1.0", updates.platform_key(): {"url": url, "sha256": sha, "size": len(body)}}
        seen = []
        with mock.patch.object(updates, "allowed", lambda u: True):  # (the test's own server, not the website)
            path = updates.download(feed, lambda d, t: seen.append((d, t)), threading.Event(), self.dir)
            self.assertEqual((path.read_bytes(), seen[-1]), (body, (len(body), len(body))))
            updates.download(feed, lambda d, t: None, threading.Event(), self.dir)
            self.assertEqual(len(hits), 1)  # whole already: not fetched again
            path.unlink()
            feed[updates.platform_key()]["sha256"] = "0" * 64
            with self.assertRaisesRegex(updates.UpdateError, "SHA-256 differs"):
                updates.download(feed, lambda d, t: None, threading.Event(), self.dir)
            stop = threading.Event()
            stop.set()
            with self.assertRaisesRegex(updates.UpdateError, "Cancelled"):
                updates.download(feed, lambda d, t: None, stop, self.dir)
        self.assertEqual(os.listdir(self.dir), [])  # nothing cut or altered left behind
        with self.assertRaisesRegex(updates.UpdateError, "no file for this system"):
            updates.download({"version": "9.1.0"}, lambda d, t: None, threading.Event(), self.dir)
        with self.assertRaisesRegex(updates.UpdateError, "not on the app's website"):
            updates.download(feed, lambda d, t: None, threading.Event(), self.dir)

    def test_the_app_says_who_it_is(self):
        # The app's website is behind Cloudflare, which refuses Python's own User-Agent (403, «error code: 1010»,
        # measured 27/10): 1.0.0 could read neither the feed nor an update's file.
        body, asked = b'{"version": "9.1.0"}', []

        class Answer(io.BytesIO):
            headers = {"Content-Length": str(len(body))}

        def urlopen(req, timeout=None, context=None):
            asked.append((req, context))
            return Answer(body)
        feed = {"version": "9.1.0", updates.platform_key(): {"url": "https://themechanic.store/d/pc-9.1.0.deb",
                                                            "sha256": hashlib.sha256(body).hexdigest()}}
        with mock.patch.object(web.urllib.request, "urlopen", urlopen):
            updates.fetch_feed()
            updates.download(feed, lambda d, t: None, threading.Event(), self.dir)
        self.assertEqual(len(asked), 2)
        for req, context in asked:
            self.assertRegex(req.get_header("User-agent"), r"^ProxmoxController/\d+\.\d+\.\d+ \((Windows|Linux)\)$")
            self.assertIs(context, web.context())  # Mozilla's roots too (WebTest)


class WebTest(unittest.TestCase):
    """HTTPS to the internet: Mozilla's roots besides the system's."""

    def test_the_sites_root_without_the_systems(self):
        # A fresh Windows 11 has about twenty roots, not the one themechanic.store chains to (GTS Root R4), and Python
        # does not fetch it as Windows' own programs do: 1.0.1 saw no update there (VM 103, 27/10).
        web.context.cache_clear()
        self.addCleanup(web.context.cache_clear)
        with mock.patch.object(ssl.SSLContext, "load_default_certs", lambda self, purpose=None: None):
            names = [str(c.get("subject")) for c in web.context().get_ca_certs()]
        self.assertTrue(any("GTS Root R4" in n for n in names))  # Cloudflare's certificate for the site, today
        self.assertTrue(any("ISRG Root X1" in n for n in names))  # Let's Encrypt, Cloudflare's other issuer
        self.assertGreater(len(names), 100)
        self.assertRegex(web.user_agent(), r"^ProxmoxController/[\d.]+ \((Windows|Linux)\)$")


class UbuntuReleasesTest(unittest.TestCase):
    """Which Ubuntu releases a ready-made VM can be: read from Ubuntu's image index at most once a day, kept, and
    offered without the network too (the user's choice, 26/10)."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        patch = mock.patch.object(ubuntu_releases, "_cache_path", lambda: self.dir / "ubuntu-releases.json")
        patch.start()
        self.addCleanup(patch.stop)
        self.reads = []

    def index(self, *versions):
        return {"index": {ubuntu_releases.IMAGES: {"products": [f"com.ubuntu.cloud:server:{v}:{arch}" for v in versions
                                                               for arch in ("amd64", "arm64")]},
                          "com.ubuntu.cloud:released:aws": {"products": ["com.ubuntu.cloud:server:30.04:amd64"]}}}

    def fetch(self, *versions):
        def read():
            self.reads.append(versions)
            if not versions:
                raise OSError("no network")
            return self.index(*versions)
        return read

    def test_which_are_offered(self):
        from datetime import date
        R = ubuntu_releases
        self.assertEqual(R.versions_in(self.index("20.04", "24.04", "26.10")), ["20.04", "24.04", "26.10"])
        every = ["20.04", "22.04", "23.10", "24.04", "24.10", "26.04", "26.10", "28.04"]
        self.assertEqual(R.offered(every, date(2026, 10, 26)), ["24.04", "26.04", "28.04"])
        self.assertEqual(R.offered(every, date(2029, 4, 30)), ["24.04", "26.04", "28.04"])  # its last month
        self.assertEqual(R.offered(every, date(2029, 5, 1)), ["26.04", "28.04"])  # five years on: gone
        self.assertFalse(R.is_lts("25.04") or R.is_lts("26.10") or R.is_lts("x"))

    def test_the_demo_reaches_no_network(self):
        # 01/12 (second eye): the demo says nothing reaches a network, but its New VM window and list_install_media
        # read Ubuntu's index from cloud-images.ubuntu.com. With web.OFFLINE (set by `--demo`) nothing is asked.
        from datetime import date
        with mock.patch.object(web, "OFFLINE", True), \
                mock.patch("urllib.request.urlopen", side_effect=AssertionError("the network was reached")):
            with self.assertRaises(OSError):
                web.open_url("https://themechanic.store/")
            self.assertEqual(ubuntu_releases.refresh(now=1000, today=date(2028, 5, 1)), ["24.04", "26.04"])
        self.assertFalse((self.dir / "ubuntu-releases.json").exists())  # (nothing read, nothing kept)
        self.assertFalse(web.OFFLINE)  # the app itself: as before

    def test_read_once_a_day_and_kept(self):
        from datetime import date
        R, today = ubuntu_releases, date(2028, 5, 1)
        self.assertEqual(R.releases(today), ["24.04", "26.04"])  # never read: the list built in
        with mock.patch.object(R, "fetch_index", self.fetch("24.04", "26.04", "28.04")), \
                mock.patch.object(R, "fetch_size_mb", return_value=905) as size:
            self.assertEqual(R.refresh(now=1000, today=today), ["24.04", "26.04", "28.04"])
            self.assertEqual(R.refresh(now=1000 + 3600, today=today), ["24.04", "26.04", "28.04"])
        self.assertEqual(len(self.reads), 1)  # not again within a day
        size.assert_called_once_with("https://cloud-images.ubuntu.com/releases/28.04/release/"
                                     "ubuntu-28.04-server-cloudimg-amd64.img")  # (only what the app does not know)
        self.assertEqual((R.size_mb("28.04"), R.size_mb("24.04")), (905, 626))
        with mock.patch.object(R, "fetch_index", self.fetch()):  # a day on, no network: what was known
            self.assertEqual(R.refresh(now=1000 + 86400, today=today), ["24.04", "26.04", "28.04"])
        self.assertEqual(len(self.reads), 2)
        self.assertEqual(R.releases(today), ["24.04", "26.04", "28.04"])  # (kept: no network needed)


class TypingTest(unittest.TestCase):
    def test_what_the_console_can_type(self):
        from proxmox_controller.core import screen
        self.assertEqual(screen.typable("ls -la\r\necho ok\rcd ~\t"), ("ls -la\necho ok\ncd ~\t", []))
        self.assertEqual(screen.typable("καλή ώρα é 😀")[1], [" ", "é", "ή", "α", "κ", "λ", "ρ", "ώ", "😀"][1:])
        keys, stop = [], threading.Event()
        with mock.patch.object(screen, "KEY_GAP_S", 0.0):
            self.assertEqual(screen.type_keys(lambda d, s: keys.append((d, s)), "a:\n"), 3)
            self.assertEqual(keys, [(False, screen.SHIFT),  # (a Shift left down by an earlier typing: let go)
                                    (True, ord("a")), (False, ord("a")), (True, screen.SHIFT), (True, ord(":")),
                                    (False, ord(":")), (False, screen.SHIFT), (True, 0xFF0D), (False, 0xFF0D),
                                    (False, screen.SHIFT)])
            stop.set()
            self.assertEqual(screen.type_keys(lambda d, s: None, "abc", stop), 0)  # stopped: nothing more
        self.assertAlmostEqual(screen.seconds_to_type(60), 60 * 0.03 + 3 * 0.22)  # (a breath every 20)


class GuestFilesTest(unittest.TestCase):
    def test_paths_and_listing(self):
        self.assertEqual(guestfiles.os_of({"ostype": "win11"}), "windows")
        self.assertEqual(guestfiles.os_of({"ostype": "l26"}), "linux")
        self.assertEqual(guestfiles.join("windows", "C:\\Users", "user"), "C:\\Users\\user")
        self.assertEqual(guestfiles.parent("windows", "C:\\Users\\user"), "C:\\Users")
        self.assertEqual(guestfiles.parent("windows", "C:\\"), "")  # above a drive: the drives
        self.assertEqual(guestfiles.parent("linux", "/home/user/"), "/home")
        self.assertEqual(guestfiles.parent("linux", "/"), "/")
        b = guestfiles.b64
        out = "PWD " + b("C:\\Users\\user") + "\r\n" + f"F 12 1700000000 {b('σημειώσεις.txt')}\r\n" + \
              f"D 0 1700000000 {b('Desktop')}\r\n"
        folder, entries = guestfiles.parse_listing(out, "windows")
        self.assertEqual(folder, "C:\\Users\\user")
        self.assertEqual([(e.name, e.is_dir, e.size) for e in entries], [("Desktop", True, 0),
                                                                        ("σημειώσεις.txt", False, 12)])
        drives = guestfiles.parse_listing("PWD \r\n" + f"D 0 0 {b('C:' + chr(92))}\r\n", "windows")
        self.assertEqual((drives[0], [e.name for e in drives[1]]), ("", ["C:\\"]))
        with self.assertRaises(guestfiles.GuestError):
            guestfiles.parse_listing("ERR No such folder\n", "linux")

    def test_names_and_changes(self):
        check = guestfiles.check_name
        self.assertEqual(check("linux", "Σημειώσεις: 2026?.txt"), "")  # Linux takes all but /
        self.assertEqual(check("linux", "a/b"), "A name cannot hold '/'.")
        self.assertEqual(check("windows", "a:b?"), "A name cannot hold ':' '?'.")
        self.assertIn("ending in a space or a dot", check("windows", "name."))
        self.assertEqual(check("linux", " "), "Give it a name.")
        self.assertEqual(check("linux", ".."), "Give it a name.")
        argv = guestfiles.ops_argv("windows", "rename", "C:\\Χρήστης", "ένα.txt", "δύο.txt")
        script = argv[-1]
        self.assertEqual(argv[:2], ["powershell", "-NoProfile"])
        for part in ("C:\\Χρήστης", "ένα.txt", "δύο.txt"):
            self.assertIn(guestfiles.b64(part), script)  # names only as base64
        self.assertFalse(any(m in script for m in ("{folder}", "{op}", "{a}", "{b}")))
        self.assertTrue(all(ord(c) < 128 for c in script))
        with self.assertRaisesRegex(guestfiles.GuestError, "^Deleting failed: Δεν επιτρέπεται$"):
            guestfiles.ops_result(5, "ERRB " + guestfiles.b64("Δεν επιτρέπεται") + "\r\n", "", "Deleting failed")
        with self.assertRaisesRegex(guestfiles.GuestError, "^Deleting failed: No such folder$"):
            guestfiles.ops_result(4, "ERR No such folder\n", "", "Deleting failed")
        with self.assertRaisesRegex(guestfiles.GuestError, "exit code 9"):
            guestfiles.ops_result(9, "", "", "Deleting failed")
        guestfiles.ops_result(0, "", "", "Deleting failed")

    def test_permission_words(self):
        spec = guestfiles.mode_spec
        self.assertEqual(spec({"ur": True, "uw": True, "ux": False, "gr": True, "gw": False, "gx": None,
                               "or": None, "ow": False, "ox": False}), "u+rw,u-x,g+r,g-w,o-wx")
        self.assertEqual(spec({}), "")
        argv = guestfiles.perms_argv("/home/user", ["Έγγραφα"], "u+rwx", "user:www-data", "all")
        self.assertEqual(argv[4:8], [guestfiles.b64("/home/user"), "u+rwx", guestfiles.b64("user:www-data"), "all"])
        self.assertEqual(argv[8:], [guestfiles.b64("Έγγραφα")])
        for bad in ({"mode": "777; reboot"}, {"mode": "a=rwx"}, {"scope": "everything"}):
            with self.assertRaises(ValueError):
                guestfiles.perms_argv("/", ["x"], bad.get("mode", ""), "", bad.get("scope", "self"))
        b = guestfiles.b64
        users, groups = guestfiles.parse_accounts(
            f"PASSWD {b('daemon:x:1:1::/:/bin/sh' + chr(10) + 'user:x:1000:1000::/home/user:/bin/bash' + chr(10) + 'root:x:0:0::/root:/bin/bash' + chr(10) + 'nobody:x:65534:65534::/:/bin/false')}\n"
            f"GROUP {b('adm:x:4:' + chr(10) + 'root:x:0:')}\n")
        self.assertEqual(users, [("root", 0), ("user", 1000), ("daemon", 1), ("nobody", 65534)])  # root, people, the rest
        self.assertEqual(groups, [("root", 0), ("adm", 4)])
        win = guestfiles.VmFiles(mock.Mock(), "pve", 103, "windows", "192.0.2.5")
        with self.assertRaisesRegex(guestfiles.GuestError, "for Linux guests"):
            win.set_permissions("C:\\", ["x"], "u+r", "")

    def test_properties_from_windows(self):
        b = guestfiles.b64
        out = (f"P {b('Έγγραφα')} folder 12345 10 2 1700000000 1700000100 1600000000 - - - {b('PC' + chr(92) + 'Χρήστης')}"
               f" - - {b('Directory, ReadOnly')}\r\nMISS {b('λείπει')}\r\n")
        self.assertEqual(guestfiles.parse_props(0, out, ""), [guestfiles.Props(
            "Έγγραφα", "folder", 12345, 10, 2, 1700000000, 1700000100, 1600000000, None, None, None,
            "PC\\Χρήστης", "", "", "Directory, ReadOnly")])
        argv = guestfiles.props_argv("windows", "C:\\Χρήστης", ["ένα", "δύο"])
        self.assertIn(guestfiles.b64("C:\\Χρήστης"), argv[-1])
        self.assertIn(guestfiles._names_b64(["ένα", "δύο"]), argv[-1])
        self.assertNotIn("{names}", argv[-1])
        self.assertTrue(all(ord(c) < 128 for c in argv[-1]))
        with self.assertRaisesRegex(guestfiles.GuestError, "^Reading the properties failed: No such folder$"):
            guestfiles.parse_props(4, "ERR No such folder\r\n", "")
        script = guestfiles.putback_argv("windows", "C:\\Windows\\Temp\\pcx-edit-1", "C:\\Χρήστης", "σημείωση.txt")[-1]
        for part in ("C:\\Windows\\Temp\\pcx-edit-1", "C:\\Χρήστης", "σημείωση.txt"):
            self.assertIn(guestfiles.b64(part), script)
        self.assertFalse(any(m in script for m in ("{tmp}", "{folder}", "{name}")))
        self.assertTrue(all(ord(c) < 128 for c in script))

    def test_a_copy_into_a_drive_root_makes_no_folder(self):
        # 29/11 and 30/11 (send_files into W:\\): New-Item on the root's parent failed with "The path is not
        # of a legal form"; measured again 01/12 on Windows 11 with the old and the new script (C:\\)
        self.assertIn("if ($up -and -not (Test-Path -LiteralPath $up -PathType Container))", guestfiles._WIN_HEAD)
        self.assertNotIn("New-Item -ItemType Directory -Force -Path ([IO.Path]::GetDirectoryName($t))",
                         guestfiles._WIN_HEAD)

    def test_scripts_stay_ascii_and_are_filled(self):
        for name in ("LINUX_LIST", "LINUX_SEND_NET", "LINUX_RECV_NET", "LINUX_JOIN", "LINUX_PACK", "WINDOWS_LIST",
                     "WINDOWS_SEND_NET", "WINDOWS_RECV_NET", "WINDOWS_JOIN", "WINDOWS_PACK", "LINUX_OPS",
                     "WINDOWS_OPS", "LINUX_PROPS", "WINDOWS_PROPS", "LINUX_PERMS", "LINUX_ACCOUNTS",
                     "LINUX_PUTBACK", "WINDOWS_PUTBACK"):
            self.assertTrue(all(ord(c) < 128 for c in getattr(guestfiles, name)), name)
        sent = []
        agent = mock.Mock()
        agent.agent_exec.side_effect = lambda node, vmid, argv, input_data="": sent.append(argv) or 7
        agent.agent_exec_status.return_value = {"exited": 1, "exitcode": 0,
                                                "out-data": "PWD " + guestfiles.b64("C:\\Χρήστης") + "\n"}
        win = guestfiles.VmFiles(agent, "pve", 103, "windows", "192.0.2.5")
        self.assertEqual(win.list("C:\\Χρήστης")[0], "C:\\Χρήστης")
        script = sent[-1][-1]
        self.assertEqual(sent[-1][:2], ["powershell", "-NoProfile"])
        self.assertIn(guestfiles.b64("C:\\Χρήστης"), script)  # the folder only as base64
        self.assertNotIn("{path}", script)
        self.assertTrue(all(ord(c) < 128 for c in script))

    def test_channel(self):
        import http.client
        got = []
        channel = guestfiles.Channel("127.0.0.1", source=lambda out: out.write(b"x" * 100000),
                                     sink=lambda body: got.append(body.read()))
        self.addCleanup(channel.close)
        conn = http.client.HTTPConnection("127.0.0.1", channel.port, timeout=10)
        conn.request("GET", "/wrong/get")
        self.assertEqual(conn.getresponse().status, 404)  # only the secret path
        conn = http.client.HTTPConnection("127.0.0.1", channel.port, timeout=10)
        conn.request("GET", f"/{channel.secret}/get")
        self.assertEqual(len(conn.getresponse().read()), 100000)
        conn = http.client.HTTPConnection("127.0.0.1", channel.port, timeout=10)
        conn.putrequest("PUT", f"/{channel.secret}/put")
        conn.putheader("Transfer-Encoding", "chunked")  # as curl -T - sends it
        conn.endheaders()
        for part in (b"hello ", b"chunked ", b"world"):
            conn.send(b"%x\r\n%s\r\n" % (len(part), part))
        conn.send(b"0\r\n\r\n")
        self.assertEqual(conn.getresponse().status, 200)
        self.assertEqual(got, [b"hello chunked world"])
        self.assertTrue(channel.reached.is_set() and channel.done.is_set())

    def test_zip_keeps_greek_names_and_nothing_lands_outside(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        (root / "src" / "φάκελος").mkdir(parents=True)
        (root / "src" / "φάκελος" / "αρχείο.txt").write_text("ναι", encoding="utf-8")
        with open(root / "a.zip", "wb") as f:
            guestfiles.write_zip([root / "src" / "φάκελος"], f)
        (root / "out").mkdir()
        guestfiles.extract_zip(root / "a.zip", root / "out")
        self.assertEqual((root / "out" / "φάκελος" / "αρχείο.txt").read_text(encoding="utf-8"), "ναι")
        import zipfile
        with zipfile.ZipFile(root / "evil.zip", "w") as z:
            z.writestr("../outside.txt", "no")
        guestfiles.extract_zip(root / "evil.zip", root / "out")
        self.assertFalse((root / "outside.txt").exists())
        import tarfile
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as t:
            info = tarfile.TarInfo("../outside.txt")
            info.size = 2
            t.addfile(info, io.BytesIO(b"no"))
        buf.seek(0)
        with self.assertRaises(tarfile.TarError):  # a guest's archive cannot write outside the chosen folder
            guestfiles.extract_tar(buf, root / "out")
        self.assertFalse((root / "outside.txt").exists())



DATA = Path(__file__).resolve().parent / "data"


def screen_of(name: str) -> tuple[int, int, bytes]:
    """A saved console picture (the app's own PNG: RGB, no filters) as the console sends it: width, height, BGRA."""
    png = (DATA / name).read_bytes()
    w, h = struct.unpack(">II", png[16:24])
    data, pos = b"", 8
    while pos < len(png):
        n = struct.unpack(">I", png[pos:pos + 4])[0]
        if png[pos + 4:pos + 8] == b"IDAT":
            data += png[pos + 8:pos + 8 + n]
        pos += 12 + n
    raw, stride, out = zlib.decompress(data), w * 3 + 1, bytearray(w * h * 4)
    for y in range(h):
        row = raw[y * stride + 1:(y + 1) * stride]
        out[y * w * 4:(y + 1) * w * 4:4], out[y * w * 4 + 1:(y + 1) * w * 4:4] = row[2::3], row[1::3]
        out[y * w * 4 + 2:(y + 1) * w * 4:4] = row[0::3]
    return w, h, bytes(out)


class ScreenVnc(FakeVncServer):
    """The pretend console showing a given screen, and another one whenever show() is called."""

    def __init__(self, ws, password, screen_, after_enter=None, on_key=None):
        w, h, self.image = screen_
        self.after_enter = after_enter  # what the guest shows once Enter reaches it
        self.on_key = on_key            # or a whole flow: on_key(server, keysym) for each key pressed
        super().__init__(ws, password, width=w, height=h)

    def show(self, screen_):
        _, _, self.image = screen_
        with self.lock:
            self.dirty = [None]
        self._flush()

    def _full_screen(self):
        rects = [struct.pack(">HHHHi", 0, 0, self.width, self.height, 0) + self.image]
        if self.offer_ext_keys and self.client_ext_keys:  # as QEMU: scan codes welcome
            rects.append(struct.pack(">HHHHi", 0, 0, 0, 0, -258))
        self._send(struct.pack(">BxH", 0, len(rects)) + b"".join(rects))

    def _typed(self, down, keysym):
        if down and self.on_key is not None:
            self.on_key(self, keysym)
        elif down and keysym == 0xFF0D and self.after_enter is not None:
            self.show(self.after_enter)

    def _flush(self):
        with self.lock:
            if not (self.wants_update and self.dirty):
                return
            self.dirty, self.wants_update = [], False
        self._full_screen()


def read_iso(image: bytes, joliet: bool) -> tuple[str, dict[str, bytes]]:
    """The volume name and the root folder's files of an ISO image, read as a CD reader would (the primary tree's
    names or the Joliet tree's)."""
    sector = isofs.SECTOR
    desc = image[(17 if joliet else 16) * sector:][:sector]
    assert desc[1:6] == b"CD001" and desc[0] == (2 if joliet else 1)
    if joliet:
        assert desc[88:91] == b"%/E"
    label = desc[40:72].decode("utf-16-be" if joliet else "ascii").strip()
    root = desc[156:190]
    at, size = struct.unpack("<I", root[2:6])[0], struct.unpack("<I", root[10:14])[0]
    folder, files, pos = image[at * sector:at * sector + size], {}, 0
    while pos < len(folder):
        length = folder[pos]
        if length == 0:  # the rest of this sector is empty: records never cross into the next one
            pos = (pos // sector + 1) * sector
            continue
        rec = folder[pos:pos + length]
        ident = rec[33:33 + rec[32]]
        if ident not in (b"\x00", b"\x01"):
            extent, data_len = struct.unpack("<I", rec[2:6])[0], struct.unpack("<I", rec[10:14])[0]
            name = ident.decode("utf-16-be") if joliet else ident.decode("ascii")
            files[name] = image[extent * sector:extent * sector + data_len]
        pos += length
    return label, files


class IsoFsTest(unittest.TestCase):
    """The setup disc's ISO image: both trees readable, the real names in the Joliet one."""

    FILES = {"autounattend.xml": b"<unattend/>", "user-data": b"#cloud-config\n{}", "meta-data": b"",
             "big.bin": bytes(range(256)) * 41}

    def test_both_trees(self):
        image = isofs.make_iso(self.FILES, "cidata", when=0)
        self.assertEqual(len(image) % isofs.SECTOR, 0)
        label, files = read_iso(image, joliet=True)
        self.assertEqual((label, files), ("cidata", self.FILES))  # the real names (what Windows and Linux read)
        label, files = read_iso(image, joliet=False)
        self.assertEqual(label, "CIDATA")
        self.assertEqual(sorted(files), ["AUTOUNAT.XML;1", "BIG.BIN;1", "META_DAT.;1", "USER_DAT.;1"])
        self.assertEqual(files["BIG.BIN;1"], self.FILES["big.bin"])

    def test_a_folder_longer_than_a_sector(self):
        many = {f"file-number-{n:03d}-with-a-long-name.txt": str(n).encode() for n in range(60)}
        _, files = read_iso(isofs.make_iso(many, "many"), joliet=True)
        self.assertEqual(files, many)
        _, short = read_iso(isofs.make_iso(many, "many"), joliet=False)
        self.assertEqual(len(set(short)), 60)  # 8.3 names, each one different

    def test_names_are_checked(self):
        for files, label in (({"a b.txt": b""}, "x"), ({"ok.txt": b""}, "bad label"), ({"δ.txt": b""}, "x")):
            with self.assertRaises(ValueError):
                isofs.make_iso(files, label)
        self.assertEqual(isofs.short_names(["user-data", "user-data.x", "USER_DAT"]),
                         ["USER_DAT.", "USER_DAT.X", "USER_D_2."])

    @unittest.skipUnless(shutil.which("xorriso"), "xorriso is not installed")
    def test_xorriso_reads_it(self):
        """Another program's reader (libisofs), as a check on the format itself."""
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "seed.iso")
            Path(path).write_bytes(isofs.make_iso(self.FILES, "cidata"))
            listing = subprocess.run(["xorriso", "-indev", path, "-ls", "/"], capture_output=True, text=True).stdout
            self.assertEqual(sorted(re.findall(r"'([^']+)'", listing)), sorted(self.FILES))
            out = os.path.join(d, "out")
            subprocess.run(["xorriso", "-osirrox", "on", "-indev", path, "-extract", "/", out],
                           capture_output=True, check=True)
            for name, data in self.FILES.items():
                self.assertEqual(Path(out, name).read_bytes(), data)
            if shutil.which("blkid"):  # how cloud-init finds its disc
                found = subprocess.run(["blkid", "-p", "-o", "export", path], capture_output=True, text=True).stdout
                self.assertIn("LABEL=cidata", found)


class WinSetupTest(unittest.TestCase):
    NS = {"u": "urn:schemas-microsoft-com:unattend"}

    def xml(self, **kw):
        import xml.etree.ElementTree as ET
        args = {"user": "nikos", "password": "S3cret-Pässword", "computer": "win-1", "edition": "Windows 11 Pro",
                **kw}
        text = winsetup.answer_file(**args)
        return text, ET.fromstring(text)

    def component(self, root, setting, name):
        for s in root.findall("u:settings", self.NS):
            if s.get("pass") == setting:
                for c in s.findall("u:component", self.NS):
                    if c.get("name") == name:
                        return c
        return None

    def test_no_key_in_the_answer_file(self):
        # The user wants no key in it (24/10), not even Microsoft's generic one: Setup's product key page comes, and
        # is answered on screen. Windows 11 (and Server) take the setting without a <Key>.
        for edition in ("Windows 11 Pro", "Windows 11 Home", "Windows Server 2025 Standard (Desktop Experience)"):
            text, root = self.xml(edition=edition)
            setup = self.component(root, "windowsPE", "Microsoft-Windows-Setup")
            self.assertIsNone(setup.find("u:UserData/u:ProductKey/u:Key", self.NS), edition)
            self.assertEqual(setup.find("u:UserData/u:ProductKey/u:WillShowUI", self.NS).text, "OnError", edition)
            self.assertEqual(setup.find("u:UserData/u:AcceptEula", self.NS).text, "true")
            self.assertNotRegex(text, r"[0-9A-Z]{5}-[0-9A-Z]{5}-[0-9A-Z]{5}-[0-9A-Z]{5}-[0-9A-Z]{5}")

    def test_answer_file(self):
        text, root = self.xml(remote_desktop=True, dark=True)
        self.assertNotIn("S3cret", text)  # only Windows' hidden form
        shell = self.component(root, "oobeSystem", "Microsoft-Windows-Shell-Setup")
        account = shell.find("u:UserAccounts/u:LocalAccounts/u:LocalAccount", self.NS)
        self.assertEqual(account.find("u:Name", self.NS).text, "nikos")
        self.assertEqual(account.find("u:Group", self.NS).text, "Administrators")
        hidden = account.find("u:Password/u:Value", self.NS).text
        self.assertEqual(base64.b64decode(hidden).decode("utf-16-le"), "S3cret-PässwordPassword")
        self.assertEqual(shell.find("u:AutoLogon/u:LogonCount", self.NS).text, "1")
        self.assertEqual(shell.find("u:OOBE/u:ProtectYourPC", self.NS).text, "3")
        self.assertIsNone(shell.find("u:UserAccounts/u:AdministratorPassword", self.NS))  # not a server
        setup = self.component(root, "windowsPE", "Microsoft-Windows-Setup")
        self.assertEqual(setup.find(".//u:MetaData/u:Value", self.NS).text, "Windows 11 Pro")
        self.assertEqual(setup.find(".//u:InstallTo/u:PartitionID", self.NS).text, "3")  # EFI, MSR, Windows
        kinds = [p.find("u:Type", self.NS).text for p in setup.findall(".//u:CreatePartition", self.NS)]
        self.assertEqual(kinds, ["EFI", "MSR", "Primary"])
        paths = [p.text for p in self.component(root, "windowsPE", "Microsoft-Windows-PnpCustomizationsWinPE")
                 .findall(".//u:Path", self.NS)]
        self.assertIn("E:\\vioscsi\\w11\\amd64", paths)
        self.assertIn("D:\\NetKVM\\w11\\amd64", paths)
        self.assertEqual(self.component(root, "specialize", "Microsoft-Windows-Shell-Setup")
                         .find("u:ComputerName", self.NS).text, "win-1")
        commands = [c.find("u:CommandLine", self.NS).text for c in shell.findall(".//u:SynchronousCommand", self.NS)]
        self.assertIn("fDenyTSConnections -Value 0", commands[0])
        self.assertIn(winsetup.RDP_FIREWALL_GROUP, commands[0])  # the firewall group in any language
        self.assertTrue(any("AppsUseLightTheme" in c for c in commands))
        self.assertIn("virtio-win-guest-tools.exe", commands[-1])  # last: the agent answering means ready
        orders = [int(c.find("u:Order", self.NS).text) for c in shell.findall(".//u:SynchronousCommand", self.NS)]
        self.assertEqual(orders, list(range(1, len(orders) + 1)))

    def test_time_zone(self):
        text, root = self.xml(time_zone="GTB Standard Time")
        shell = self.component(root, "oobeSystem", "Microsoft-Windows-Shell-Setup")
        self.assertEqual(shell.find("u:TimeZone", self.NS).text, "GTB Standard Time")
        _, root = self.xml()
        self.assertIsNone(self.component(root, "oobeSystem", "Microsoft-Windows-Shell-Setup").find("u:TimeZone", self.NS))
        # this computer's zone by Windows' name (CLDR's table): the user's Athens, renamed zones, the unknown
        self.assertEqual(timezones.windows_zone("Europe/Athens"), "GTB Standard Time")
        self.assertEqual(timezones.windows_zone("Europe/Kyiv"), "FLE Standard Time")
        self.assertEqual(timezones.windows_zone("America/Los_Angeles"), "Pacific Standard Time")
        self.assertEqual(timezones.windows_zone("Mars/Base"), "")
        if not sys.platform.startswith("win"):
            with mock.patch.dict(os.environ, {"TZ": "Asia/Manila"}):
                self.assertEqual(timezones.windows_zone_here(), "Singapore Standard Time")
        self.assertEqual(len({n for v in timezones.WINDOWS_ZONES.values() for n in v.split()}), 445)  # all of CLDR's
        # the place: the Proxmox host's zone → formats and a second keyboard (the user's choice, 24/10)
        _, root = self.xml(region="el-GR")
        intl = self.component(root, "oobeSystem", "Microsoft-Windows-International-Core")
        self.assertEqual([intl.find(f"u:{k}", self.NS).text for k in ("InputLocale", "SystemLocale", "UILanguage",
                                                                       "UserLocale")],
                         ["en-US;el-GR", "el-GR", "en-US", "el-GR"])  # US keyboard first; Windows' language: the ISO's
        _, root = self.xml(region="en-US")
        self.assertEqual(self.component(root, "oobeSystem", "Microsoft-Windows-International-Core")
                         .find("u:InputLocale", self.NS).text, "en-US")
        self.assertEqual(timezones.region("Europe/Athens"), {"iana": "Europe/Athens", "windows": "GTB Standard Time",
                                                              "locale": "el-GR", "keyboard": "gr"})
        self.assertEqual(timezones.locale("Europe/London"), "en-GB")  # (CLDR leaves English countries out)
        self.assertEqual(timezones.locale("America/Sao_Paulo"), "pt-BR")

        class Silent:
            def node_time(self, node):
                raise PveError("403")
        self.assertEqual(timezones.host_zone(Silent(), "pve"), "")  # then this computer's

    def test_server_and_no_virtio(self):
        text, root = self.xml(virtio=False, edition="Windows Server 2022 Standard (Desktop Experience)")
        setup = self.component(root, "windowsPE", "Microsoft-Windows-Setup")
        self.assertIsNone(setup.find(".//u:ModifyPartition/u:Active", self.NS))  # GPT: no active partition (MBR's)
        self.assertEqual(setup.find(".//u:InstallTo/u:PartitionID", self.NS).text, "3")
        self.assertIsNone(self.component(root, "windowsPE", "Microsoft-Windows-PnpCustomizationsWinPE"))
        shell = self.component(root, "oobeSystem", "Microsoft-Windows-Shell-Setup")
        admin = shell.find("u:UserAccounts/u:AdministratorPassword/u:Value", self.NS).text
        self.assertEqual(base64.b64decode(admin).decode("utf-16-le"), "S3cret-PässwordAdministratorPassword")
        self.assertIsNone(shell.find("u:FirstLogonCommands", self.NS))  # no tools without the VirtIO disc
        self.assertIn("2k22", winsetup.driver_folder("Windows Server 2022 Standard (Desktop Experience)"))
        self.assertEqual(winsetup.driver_folder("Windows 11 Pro"), "w11")

    def test_checks(self):
        ok = ("user", "pw", False, "Windows 11 Pro")
        self.assertEqual(winsetup.check_user(*ok), "")
        self.assertEqual(winsetup.check_user("user", "", False, "Windows 11 Pro"), "")  # no password: allowed
        for args, words in ((("user", "", True, "Windows 11 Pro"), "Remote Desktop needs a password"),
                            (("user", "pw", True, "Windows 11 Home"), "Home"),
                            (("Administrator", "pw", False, "Windows 11 Pro"), "Windows' own"),
                            (("bad/name", "pw", False, "Windows 11 Pro"), "user name"),
                            (("user", "", False, "Windows Server 2025 Standard"), "Administrator")):
            self.assertIn(words, winsetup.check_user(*args))
        with self.assertRaises(ValueError):
            winsetup.answer_file(user="user", password="", computer="x", edition="Windows 11 Pro",
                                 remote_desktop=True)

    def test_microsofts_evaluation_isos(self):
        """Microsoft's evaluation ISOs (the free Windows Server ones; Windows 11 Enterprise's) name each image with
        "Evaluation" after the edition, and Setup stops at its list of images when the answer file names none of them
        (live test 01/12, VM 337): image_name adds it there, and only there. Microsoft's own ISO names count as Windows
        ones (the free Server 2022's has no "win" in it), and a Server one is known from Ubuntu's live-server."""
        s22 = "local:iso/SERVER_EVAL_x64FRE_en-us.iso"
        s25 = "local:iso/26100.1742.240906-0331.ge_release_svc_refresh_SERVER_EVAL_x64FRE_en-us.iso"
        ent = ("local:iso/22631.2428.231001-0608.23H2_NI_RELEASE_SVC_REFRESH_CLIENTENTERPRISEEVAL_OEMRET_"
               "x64FRE_en-us.iso")
        retail = "local:iso/en-us_windows_server_2022_updated_x64_dvd_4a1c2f2c.iso"
        for edition, iso, name in (
                ("Windows Server 2022 Standard (Desktop Experience)", s22,
                 "Windows Server 2022 Standard Evaluation (Desktop Experience)"),
                ("Windows Server 2025 Standard (Desktop Experience)", s25,
                 "Windows Server 2025 Standard Evaluation (Desktop Experience)"),
                ("Windows Server 2022 Datacenter", s22, "Windows Server 2022 Datacenter Evaluation"),
                ("Windows Server 2022 Standard Evaluation (Desktop Experience)", s22,
                 "Windows Server 2022 Standard Evaluation (Desktop Experience)"),  # (typed already: kept)
                ("Windows 11 Enterprise", ent, "Windows 11 Enterprise Evaluation"),
                ("Windows 11 Pro", "local:iso/Win11_25H2_English_x64.iso", "Windows 11 Pro"),
                ("Windows Server 2022 Standard (Desktop Experience)", retail,
                 "Windows Server 2022 Standard (Desktop Experience)")):
            self.assertEqual(winsetup.image_name(edition, iso), name, iso)
        for volid, windows, server in ((s22, True, True), (s25, True, True), (retail, True, True), (ent, True, False),
                                       ("local:iso/Win11_25H2_English_x64.iso", True, False),
                                       ("local:iso/ubuntu-24.04.1-live-server-amd64.iso", False, False),
                                       ("local:iso/virtio-win-0.1.285.iso", False, False)):
            self.assertEqual((vmspec.looks_like_windows(volid), vmspec.is_server_iso(volid)), (windows, server), volid)

    def test_names(self):
        for volid, lang in (("local:iso/Win11_25H2_English_x64.iso", "en-US"),
                            ("local:iso/Win11_25H2_EnglishInternational_x64.iso", "en-GB"),
                            ("nas:iso/Win11_24H2_Greek_x64v2.iso", "el-GR"),
                            ("local:iso/26100.1742_CLIENTENTERPRISEEVAL_OEMRET_x64FRE_de-de.iso", "de-DE"),
                            ("local:iso/windows.iso", "en-US")):
            self.assertEqual(winsetup.language_of_iso(volid), lang, volid)
        self.assertEqual(winsetup.computer_name("my-windows-vm-number-one.lan"), "my-windows-vm-n")
        self.assertEqual(winsetup.computer_name("1234"), "*")
        self.assertEqual(winsetup.DEFAULT_EDITION, "Windows 11 Pro")
        # Windows 10 is not offered (Microsoft ended it in October 2025; the user, 01/12): not an edition, not a
        # profile — and an ISO or edition that says it is known, for the clear "cannot install itself"
        self.assertFalse([e for e in winsetup.EDITIONS if "10" in e])
        self.assertEqual(list(vmspec.PROFILES), ["linux", "win11", "other"])
        self.assertEqual(vmspec.WINDOWS, ("win11",))
        for text, ten in (("local:iso/Win10_22H2_English_x64v1.iso", True), ("Windows 10 Pro", True),
                          ("nas:iso/windows-10-ltsc.iso", True), ("local:iso/Win11_25H2_English_x64.iso", False),
                          ("Windows 11 Pro", False), ("Windows Server 2016 Standard", False),
                          ("local:iso/win100.iso", False), ("local:iso/virtio-win-0.1.285.iso", False),
                          # volume licence and Microsoft's build-numbered names (second eye #27)
                          ("local:iso/SW_DVD9_Win_Pro_10_22H2.15_64BIT_English_Pro_Ent_EDU_N_MLF_X23-67223.ISO", True),
                          ("local:iso/SW_DVD9_Win_Pro_11_23H2.8_64BIT_English_Pro_Ent_EDU_N_MLF_X23-67218.ISO", False),
                          ("local:iso/19045.2006.220908-0225.22h2_release_svc_refresh_CLIENTENTERPRISEEVAL_OEMRET_"
                           "x64FRE_en-us.iso", True),
                          ("local:iso/22631.2428.231001-0608.23H2_NI_RELEASE_SVC_REFRESH_CLIENTENTERPRISEEVAL_OEMRET_"
                           "x64FRE_en-us.iso", False),
                          ("local:iso/20348.169.210806-2348.fe_release_svc_refresh_SERVER_EVAL_x64FRE_en-us.iso",
                           False),
                          ("local:iso/en-us_windows_10_consumer_editions_version_22h2_x64_dvd_8da72ab3.iso", True),
                          ("Windows 10 Enterprise LTSC 2021", True), ("local:iso/darwin10.iso", False),
                          ("local:iso/Win11_24H2_English_x64_10.iso", False)):
            self.assertEqual(vmspec.is_windows_10(text), ten, text)


class CloudSeedTest(unittest.TestCase):
    def test_sha512_crypt(self):
        # Ulrich Drepper's own examples (the SHA-crypt specification)
        self.assertEqual(cloudseed.sha512_crypt("Hello world!", "saltstring"),
                         "$6$saltstring$svn8UoSVapNtMuq1ukKS4tPQd8iKwSMHWjl/O817G3uBnIFNjnQJuesI68u4OTLiBFdcbYEd"
                         "FCoEOfaS35inz1")
        self.assertEqual(cloudseed.sha512_crypt("Hello world!", "saltstringsaltstring", rounds=10000),
                         "$6$rounds=10000$saltstringsaltst$OW1/O6BYHV6BcXZu8QVeXbDWra3Oeqh0sbHbbMCVNSnCM/UrjmM0Dp8vOuZe"
                         "HBy/YTBmSK6H9qs/y3RnOaw5v.")
        made = cloudseed.sha512_crypt("pw")
        salt = made.split("$")[2]
        self.assertEqual((len(salt), cloudseed.sha512_crypt("pw", salt)), (16, made))

    @unittest.skipUnless(shutil.which("openssl"), "openssl is not installed")
    def test_sha512_crypt_as_openssl(self):
        for pw in ("a", "Καλημέρα κόσμε!", "x" * 65, "x" * 200, "p@ss w0rd$\\"):
            theirs = subprocess.run(["openssl", "passwd", "-6", "-salt", "AbC.def/123", "-stdin"], input=pw.encode(),
                                    capture_output=True).stdout.decode().strip()
            self.assertEqual(cloudseed.sha512_crypt(pw, "AbC.def/123"), theirs)

    def config(self, **kw):
        text = cloudseed.user_data(**{"vm_name": "desk.lan", "user": "nikos", "password": "Pw-1234",
                                      "ssh_keys": ["ssh-ed25519 AAAA me@pc", ""], **kw})
        self.assertTrue(text.startswith("#cloud-config\n"))
        self.assertNotIn("Pw-1234", text)
        return json.loads(text.split("\n", 1)[1])  # (JSON: YAML too, for cloud-init)

    def test_desktop_with_remote_desktop(self):
        cfg = self.config(remote_desktop=True)
        self.assertEqual((cfg["user"], cfg["users"], cfg["hostname"], cfg["fqdn"]),
                         ({"name": "nikos", "gecos": "nikos", "sudo": "ALL=(ALL) ALL"}, ["default"], "desk",
                          "desk.lan"))
        salt = cfg["password"].split("$")[2]
        self.assertEqual(cfg["password"], cloudseed.sha512_crypt("Pw-1234", salt))
        self.assertEqual(cfg["ssh_authorized_keys"], ["ssh-ed25519 AAAA me@pc"])
        for pkg in ("qemu-guest-agent", "ubuntu-desktop-minimal", "gnome-remote-desktop", "openssl"):
            self.assertIn(pkg, cfg["packages"])
        self.assertNotIn("xrdp", cfg["packages"])
        # the agent waits for the restart (its package starts it minutes before the desktop is in), once per VM
        self.assertEqual(cfg["bootcmd"][0], ["cloud-init-per", "instance", "pvc-agent-later", "systemctl", "mask",
                                             "--runtime", "qemu-guest-agent.service"])
        # the password: from the disc into memory on the first boot only
        fetch = cfg["bootcmd"][1]
        for part in ("mount -o ro -L cidata", "/rdp-password /run/pvc-rdp-password", "[ ! -e " + cloudseed.RDP_DONE):
            self.assertIn(part, fetch)
        self.assertTrue(fetch.endswith("; true"))  # no disc any more: not an error
        run = cfg["runcmd"]
        grd = ["grdctl", "--system", "rdp"]
        self.assertEqual(run[0][:5], ["runuser", "-u", "gnome-remote-desktop", "--", "openssl"])
        self.assertIn("/CN=desk", run[0])
        credentials = ["sh", "-c", "grdctl --system rdp set-credentials nikos < /run/pvc-rdp-password; "
                       "rm -f /run/pvc-rdp-password"]
        order = [run.index(c) for c in (grd + ["set-tls-key", cloudseed.GRD_HOME + "/rdp-tls.key"],
                                        grd + ["set-tls-cert", cloudseed.GRD_HOME + "/rdp-tls.crt"], credentials,
                                        grd + ["enable"], ["systemctl", "enable", "gnome-remote-desktop.service"])]
        self.assertEqual(order, sorted(order))  # measured: the credentials before enable, which starts the service
        self.assertIn(["sh", "-c", f"mkdir -p /var/lib/proxmox-controller && touch {cloudseed.RDP_DONE}"], run)
        # no "Welcome" asking for the password: neither the new user's nor (26.04) the upgraded user's
        welcome = next(c[-1] for c in run if "gnome-initial-setup-done" in c[-1])
        self.assertIn("/home/nikos/.config/gnome-initial-setup/upgrade-$VERSION_ID-done", welcome)
        self.assertTrue(welcome.startswith(". /etc/os-release && "))
        self.assertNotIn(["systemctl", "start", "qemu-guest-agent"], run)  # (masked until the restart)
        self.assertEqual(cfg["power_state"]["mode"], "reboot")
        self.assertTrue(cfg["package_upgrade"])  # the image on the host ages: the VM starts up to date
        # the SSH keys made without printing over the text login (26/10)
        self.assertEqual((cfg["ssh_quiet_keygen"], cfg["ssh"], cfg["no_ssh_fingerprints"]),
                         (True, {"emit_keys_to_console": False}, True))
        # the text login says the work goes on behind it, until the end
        self.assertEqual([f["path"] for f in cfg["write_files"]], [cloudseed.SETUP_ISSUE])
        self.assertIn("in the background", cfg["write_files"][0]["content"])
        self.assertNotIn("\\", cfg["write_files"][0]["content"])  # (agetty reads backslashes as escapes)
        self.assertTrue(cloudseed.SETUP_ISSUE.startswith("/etc/issue.d/") and cloudseed.SETUP_ISSUE.endswith(".issue"))
        self.assertEqual(run[-1], ["rm", "-f", cloudseed.SETUP_ISSUE])
        # the network to NetworkManager after the restart, as on a normal desktop — only where netplan names it
        handover = ["sh", "-c", cloudseed.NETWORK_HANDOVER]
        self.assertIn(handover, run)
        self.assertTrue(cloudseed.NETWORK_HANDOVER.startswith("grep -rqs 'renderer: NetworkManager' "))
        self.assertIn("systemctl disable systemd-networkd.service systemd-networkd.socket "
                      "systemd-networkd-wait-online.service", cloudseed.NETWORK_HANDOVER)
        self.assertNotIn(handover, self.config(desktop=False)["runcmd"])

    def test_dark_theme(self):
        cfg = self.config(dark=True)
        files = {f["path"]: f["content"] for f in cfg["write_files"]}
        self.assertEqual(files["/etc/dconf/profile/user"], "user-db:user\nsystem-db:local\n")
        self.assertIn("color-scheme='prefer-dark'", files["/etc/dconf/db/local.d/00-proxmox-controller"])
        self.assertIn("gtk-theme='Yaru-dark'", files["/etc/dconf/db/local.d/00-proxmox-controller"])
        self.assertIn("dconf-cli", cfg["packages"])
        self.assertLess(cfg["runcmd"].index(["dconf", "update"]), len(cfg["runcmd"]) - 1)

    def test_seed_files(self):
        files = cloudseed.seed_files(vm_name="desk.lan", vmid=120, user="nikos", password="Pw 1234 ΑΒ", ssh_keys=[],
                                     remote_desktop=True)
        self.assertEqual(files["rdp-password"], "Pw 1234 ΑΒ\n".encode())
        self.assertNotIn("Pw 1234".encode(), files["user-data"])
        self.assertEqual(json.loads(files["meta-data"])["local-hostname"], "desk")
        label, back = read_iso(isofs.make_iso(files, cloudseed.SEED_LABEL), joliet=True)
        self.assertEqual((label, sorted(back)), ("cidata", ["meta-data", "network-config", "rdp-password",
                                                            "user-data"]))
        # DHCP with the MAC from the first boot: the address stays when the desktop brings the network up itself
        self.assertEqual(json.loads(back["network-config"])["ethernets"]["ens18"]["dhcp-identifier"], "mac")
        self.assertNotIn("rdp-password", cloudseed.seed_files(vm_name="d", vmid=1, user="u", password="p",
                                                              ssh_keys=[]))

    def test_place(self):
        cfg = self.config(time_zone="Europe/Athens", keyboard="gr")
        self.assertEqual(cfg["timezone"], "Europe/Athens")
        self.assertEqual(cfg["keyboard"], {"layout": "us,gr", "options": "grp:alt_shift_toggle"})
        cfg = self.config(keyboard="us")
        self.assertNotIn("keyboard", cfg)  # nothing to add to US English
        self.assertNotIn("timezone", cfg)

    def test_without_remote_desktop(self):
        cfg = self.config()
        self.assertNotIn("gnome-remote-desktop", cfg["packages"])
        self.assertEqual(len(cfg["bootcmd"]), 1)  # the agent's mask alone
        self.assertEqual([f["path"] for f in cfg["write_files"]], [cloudseed.SETUP_ISSUE])
        self.assertEqual(cfg["runcmd"][-1], ["rm", "-f", cloudseed.SETUP_ISSUE])
        with self.assertRaises(ValueError):
            cloudseed.user_data(vm_name="d", user="u", password="", ssh_keys=[], remote_desktop=True)

    def test_server(self):
        """A server sets itself up too (25/10): the updates and the guest agent, nothing of the desktop's."""
        server = self.config(desktop=False)
        self.assertEqual(server["packages"], ["qemu-guest-agent"])
        self.assertTrue(server["package_upgrade"])
        self.assertEqual(len(server["bootcmd"]), 1)  # the agent waits for the end here too
        self.assertIn("installing the updates and the QEMU guest agent", server["write_files"][0]["content"])
        self.assertEqual(len(server["write_files"]), 1)  # no dark theme
        run = server["runcmd"]
        self.assertEqual(run[0], ["rm", "-f", cloudseed.SETUP_ISSUE])
        # the agent now, unless an update needs a restart — then it comes with the restart
        self.assertEqual(run[-1], ["sh", "-c", "[ -e /var/run/reboot-required ] || { systemctl unmask --runtime "
                                   "qemu-guest-agent.service; systemctl start qemu-guest-agent.service; }"])
        self.assertEqual(server["power_state"]["condition"], ["test", "-e", "/var/run/reboot-required"])
        dumped = json.dumps(server)
        for desktop_only in ("gnome-initial-setup", "NetworkManager", "dconf", "grdctl"):
            self.assertNotIn(desktop_only, dumped)
        files = cloudseed.seed_files(vm_name="srv", vmid=7, user="u", password="", ssh_keys=["ssh-ed25519 K"],
                                     desktop=False, sudo_password=False)
        self.assertIn("network-config", files)  # the same address after a restart, a server too
        self.assertNotIn(b'"password"', files["user-data"])  # an SSH key alone: no password at all

    def test_sudo_asks_for_the_password(self):
        self.assertEqual(self.config()["user"]["sudo"], "ALL=(ALL) ALL")  # as a normal Ubuntu (27/10)
        self.assertEqual(self.config(desktop=False)["user"]["sudo"], "ALL=(ALL) ALL")  # a server too
        self.assertNotIn("NOPASSWD", json.dumps(self.config()))
        self.assertNotIn("sudo", self.config(sudo_password=False)["user"])  # the image's own: no password asked
        with self.assertRaises(ValueError):  # an SSH key alone: sudo would ask for a password there is not
            cloudseed.user_data(vm_name="d", user="u", password="", ssh_keys=["ssh-ed25519 K"], desktop=False)
        self.assertNotIn('"password"', cloudseed.user_data(vm_name="d", user="u", password="", ssh_keys=["k"],
                                                           desktop=False, sudo_password=False))

    def test_meta_data(self):
        one, two = (json.loads(cloudseed.meta_data("desk.lan", 120)) for _ in range(2))
        self.assertNotEqual(one["instance-id"], two["instance-id"])
        self.assertEqual(one["local-hostname"], "desk")


class AutoinstallTest(unittest.TestCase):
    """An Ubuntu Server ISO that installs itself (measured on 26.04, 25/10)."""

    def test_server_isos(self):
        for volid, ok in (("local:iso/ubuntu-26.04-live-server-amd64.iso", True),
                          ("local:iso/ubuntu-24.04.3-live-server-amd64.iso", True),
                          ("nas:iso/ubuntu-24.04.1-live-server-amd64_1_.iso", True),
                          ("local:iso/ubuntu-22.04.5-live-server-amd64_1_.iso", False),  # (it does not ask)
                          ("local:iso/ubuntu-26.04-desktop-amd64.iso", False),
                          ("local:iso/Win11_25H2_English_x64.iso", False), ("", False)):
            self.assertEqual(autoinstall.is_server_iso(volid), ok, volid)

    def test_the_question_is_recognised(self):
        """Only the installer's "Continue with autoinstall? (yes|no)" — among every real screen the tests keep: GRUB,
        the installer starting, its log scrolling, its error ("An error occurred. Press enter to start a shell": no
        key there), the installed system's login, and Windows' screens."""
        for name in sorted(p.name for p in DATA.glob("*.png")):
            self.assertEqual(autoinstall.question_on(*screen_of(name)), name == "ubuntu-autoinstall-question.png",
                             name)
        self.assertFalse(autoinstall.question_on(1024, 768, bytes(1024 * 768 * 4)))  # black
        # the network log goes on under it while it waits, and pushes it up (the live test of 26/10: missed, as only
        # the last line was looked at); "…-scrolled.png" is that screen once it has left the top: not seen
        w, h, question = screen_of("ubuntu-autoinstall-question.png")
        log_lines = screen_of("ubuntu-installer-disk.png")[2]
        for lines in (1, 10, 30):
            cut = lines * 16 * w * 4
            self.assertTrue(autoinstall.question_on(w, h, question[cut:] + log_lines[-cut:]), lines)

    def test_yes_typed_when_the_question_shows(self):
        """The log first, then the question: y, e, s and Enter — with their scan codes — once it shows, then done."""
        log_screen, question = screen_of("ubuntu-installer-starting.png"), screen_of("ubuntu-autoinstall-question.png")
        after = screen_of("ubuntu-installer-disk.png")
        servers, typed = [], []

        def flow(srv, keysym):
            typed.append(keysym)
            if keysym == 0xFF0D and srv.image == question[2]:
                srv.show(after)

        def open_console():
            mine, theirs = socket.socketpair()
            srv = ScreenVnc(WebSocket(theirs, client=False), "pw", log_screen, on_key=flow).start()
            servers.append(srv)
            threading.Timer(0.4, lambda: srv.show(question)).start()
            return WebSocket(mine), "pw"

        self.assertTrue(screen.answer_prompt(open_console, autoinstall.question_on, autoinstall.ANSWER, timeout=10,
                                             refresh=0.1, first_after=0.2, again_after=5.0, settle=1))
        self.assertEqual(typed, [ord("y"), ord("e"), ord("s"), 0xFF0D])  # once: not again while it scrolls on
        downs = [k for k in servers[0].keys if k[1]]
        self.assertEqual([k[3] for k in downs], [0x15, 0x12, 0x1F, 0x1C])  # as a keyboard sends them
        self.assertEqual(servers[0].image, after[2])

    def test_answer_question_watches_the_whole_screen(self):
        seen = {}

        def fake(open_console, is_prompt, keys, timeout, **kw):
            seen.update(is_prompt=is_prompt, keys=keys, timeout=timeout, **kw)
            kw["log"]("question SEEN")
            return True

        with tempfile.TemporaryDirectory() as tmp:  # (not the app's own data folder: its log is the user's)
            with mock.patch.object(screen, "answer_prompt", fake), \
                    mock.patch.object(store, "data_dir", lambda: Path(tmp)):
                self.assertTrue(autoinstall.answer_question(DemoPve(DEMO_HOSTS[0]), "pve", 150))
            self.assertIn("VM 150: question SEEN", (Path(tmp) / "boot-prompt.log").read_text())
        self.assertIs(seen["is_prompt"], autoinstall.question_on)
        self.assertEqual((seen["keys"], seen["timeout"], seen.get("top")), (("y", "e", "s", "enter"), 900, None))
        # yes half a second after it shows, the whole screen every second, again only after two minutes
        self.assertEqual((seen["first_after"], seen["refresh"], seen["again_after"]), (0.5, 1.0, 120.0))

    def config(self, **kw):
        text = autoinstall.user_data(**{"vm_name": "srv.lan", "user": "nikos", "password": "Pw-1234",
                                        "ssh_keys": [], **kw})
        self.assertTrue(text.startswith("#cloud-config\n"))
        self.assertNotIn("Pw-1234", text)
        return json.loads(text.split("\n", 1)[1])["autoinstall"]

    def test_answers(self):
        ai = self.config(time_zone="Europe/Athens", keyboard="gr")
        self.assertEqual((ai["version"], ai["locale"], ai["timezone"]), (1, "en_US.UTF-8", "Europe/Athens"))
        self.assertEqual(ai["keyboard"], {"layout": "us,gr", "variant": ",", "toggle": "alt_shift_toggle"})
        kb = ai["keyboard"]  # one variant per layout: else "inconsistent multi-layout" stops the installer (26/10)
        self.assertEqual(len(kb["layout"].split(",")), len(kb["variant"].split(",")))
        idn = ai["identity"]
        self.assertEqual((idn["hostname"], idn["username"], idn["realname"]), ("srv", "nikos", "nikos"))
        self.assertEqual(idn["password"], cloudseed.sha512_crypt("Pw-1234", idn["password"].split("$")[2]))
        self.assertEqual(ai["ssh"], {"install-server": True, "authorized-keys": [], "allow-pw": True})
        self.assertEqual(ai["packages"], ["qemu-guest-agent"])
        self.assertEqual(ai["storage"], {"layout": {"name": "lvm", "sizing-policy": "all"}})  # the whole disk
        self.assertEqual(ai["network"]["ethernets"]["ens18"]["dhcp-identifier"], "mac")
        self.assertEqual(ai["user-data"], cloudseed.QUIET_KEYS)  # a clean login on the installed system too
        keyed = self.config(ssh_keys=["ssh-ed25519 AAAA me@pc", " "], keyboard="us")
        self.assertEqual(keyed["ssh"]["authorized-keys"], ["ssh-ed25519 AAAA me@pc"])
        self.assertFalse(keyed["ssh"]["allow-pw"])  # a key: no password over SSH, as the installer does
        self.assertEqual(keyed["keyboard"], {"layout": "us", "variant": ""})
        self.assertNotIn("timezone", keyed)
        static = self.config(static={"address": "192.168.1.50/24", "gateway": "192.168.1.1", "dns": ["1.1.1.1"],
                                     "search": []})
        self.assertEqual(static["network"]["ethernets"]["ens18"]["addresses"], ["192.168.1.50/24"])
        with self.assertRaises(ValueError):
            self.config(password="")
        files = autoinstall.seed_files(vm_name="srv", vmid=9, user="u", password="p", ssh_keys=[])
        self.assertEqual(sorted(files), ["meta-data", "user-data"])


class StaticNetTest(unittest.TestCase):
    """A fixed address: only the address typed, the rest from the host's own network."""

    def setUp(self):
        DemoPve._clusters.clear()
        self.net = staticnet.host_network(DemoPve(DEMO_HOSTS[0]), "pve")

    def test_from_the_host(self):
        self.assertEqual(self.net, {"bridges": {"vmbr0": {"cidr": "192.168.1.10/24", "gateway": "192.168.1.1"}},
                                    "dns": ["192.168.1.1"], "search": ["lan"]})
        info = staticnet.for_bridge(self.net, "vmbr0")
        self.assertEqual(staticnet.describe(info), "/24 · gateway 192.168.1.1 · DNS 192.168.1.1 (from the Proxmox host)")
        self.assertEqual(staticnet.settings(" 192.168.1.50 ", info),
                         {"address": "192.168.1.50/24", "gateway": "192.168.1.1", "dns": ["192.168.1.1"],
                          "search": ["lan"]})
        self.assertIsNone(staticnet.for_bridge(self.net, "vmbr9"))  # no such bridge (or no address of its own)
        self.assertIn("no IPv4 network", staticnet.describe(None))
        # a gateway on another of the host's interfaces, in the bridge's network; no DNS: the gateway serves
        other = {"bridges": {"vmbr1": {"cidr": "10.0.0.2/16", "gateway": ""}}, "dns": [], "search": []}
        self.assertIsNone(staticnet.for_bridge(other, "vmbr1"))
        other["bridges"]["vmbr1"]["gateway"] = "10.0.0.1"
        self.assertEqual(staticnet.for_bridge(other, "vmbr1")["dns"], ["10.0.0.1"])

    def test_check(self):
        info = staticnet.for_bridge(self.net, "vmbr0")
        self.assertEqual(staticnet.check("192.168.1.50", info), "")
        for address, words in (("192.168.1", "an address such as"), ("hello", "an address such as"),
                               ("10.1.2.3", "not in the host's network"), ("192.168.1.0", "network's own address"),
                               ("192.168.1.255", "broadcast"), ("192.168.1.10", "host's own"),
                               ("192.168.1.1", "gateway")):
            self.assertIn(words, staticnet.check(address, info), address)
        self.assertIn("in use", staticnet.check("192.168.1.26", info, frozenset({"192.168.1.26"})))
        self.assertIn("no IPv4 network", staticnet.check("192.168.1.50", None))

    def test_network_config(self):
        self.assertEqual(cloudseed.network_config(None)["ethernets"]["ens18"],
                         {"dhcp4": True, "dhcp6": True, "dhcp-identifier": "mac"})
        card = cloudseed.network_config({"address": "192.168.1.50/24", "gateway": "192.168.1.1",
                                         "dns": ["192.168.1.1"], "search": []})["ethernets"]["ens18"]
        self.assertEqual(card, {"dhcp4": False, "dhcp6": True, "addresses": ["192.168.1.50/24"],
                                "routes": [{"to": "default", "via": "192.168.1.1"}],
                                "nameservers": {"addresses": ["192.168.1.1"]}})


class SetupDiscTest(unittest.TestCase):
    def test_first_start_entries(self):
        new = setupdisc.entry("h", "pve", 170, "local:iso/pvc-setup-170-aaaaaa.iso", "ide3", True, kind="windows",
                              booted=False)
        old = {k: v for k, v in setupdisc.entry("h", "pve", 171, "local:iso/pvc-setup-171-bbbbbb.iso", "ide3",
                                                True).items() if k not in ("kind", "booted")}  # kept by 1.2.0
        cloud = setupdisc.entry("h", "pve", 172, "local:iso/pvc-setup-172-cccccc.iso", "ide2", True)  # no question
        discs = [new, old, cloud]
        self.assertIs(setupdisc.awaiting_start(discs, "h", 170), new)
        for host, vmid in (("other", 170), ("h", 171), ("h", 172), ("h", 173)):
            self.assertIsNone(setupdisc.awaiting_start(discs, host, vmid))
        setupdisc.mark_booted(discs, "h", 170)
        self.assertIsNone(setupdisc.awaiting_start(discs, "h", 170))
        setupdisc.mark_booted(discs, "h", 170, False)  # (its start failed)
        self.assertIs(setupdisc.awaiting_start(discs, "h", 170), new)
        self.assertEqual((old.get("booted"), cloud["booted"]), (None, True))

    def test_held_disc_and_older_entries(self):
        a = setupdisc.entry("h", "pve", 180, "local:iso/pvc-setup-180-aaaaaa.iso", "ide3", True, kind="windows",
                            booted=False)
        b = setupdisc.entry("h", "pve", 180, "local:iso/pvc-setup-180-bbbbbb.iso", "ide3", True, kind="windows",
                            booted=False)
        other = setupdisc.entry("h", "pve", 181, "local:iso/pvc-setup-181-cccccc.iso", "ide3", True, kind="ubuntu",
                                booted=False)
        discs = [a, b, other]
        self.assertEqual(setupdisc.awaiting_starts(discs, "h", 180), [a, b])
        cfg = {"ide3": "local:iso/pvc-setup-180-bbbbbb.iso,media=cdrom", "scsi0": "local-lvm:vm-180-disk-0"}
        self.assertIs(setupdisc.held_entry(cfg, discs), b)
        self.assertIsNone(setupdisc.held_entry({"ide3": "none,media=cdrom"}, discs))
        setupdisc.mark_booted(discs, "h", 180, True, b["volid"])  # only that disc
        self.assertEqual((a["booted"], b["booted"]), (False, True))
        setupdisc.retire_older(discs, b)  # b remembered last: a is a deleted VM's
        self.assertEqual((a["booted"], other["booted"]), (True, False))

    def test_a_watch_sends_nothing_to_a_vm_without_its_disc(self):
        """Second eye #4, 01/12: the watch ends when the VM does not hold its disc (or is gone) — end to end, through
        answer_boot_prompt — and a config the host did not read in time is read again, not given up."""
        disc = setupdisc.entry("h", "pve", 190, "local:iso/pvc-setup-190-aaaaaa.iso", "ide3", True, kind="windows",
                               booted=False)
        held = {"ide3": "local:iso/pvc-setup-190-aaaaaa.iso,media=cdrom"}

        class Host:
            def __init__(self, configs):
                self.configs, self.opened = list(configs), 0

            def guest_status(self, node, kind, vmid):
                return "running"

            def guest_config(self, node, kind, vmid):
                c = self.configs.pop(0) if len(self.configs) > 1 else self.configs[0]
                if isinstance(c, Exception):
                    raise c
                return c

            def open_vnc(self, *a):
                self.opened += 1
                if self.console is not None:
                    raise self.console
                raise OSError("no console in this test")

            console = None

        slow = PveError("got timeout", status=500)
        gone = PveError("Configuration file 'nodes/pve/qemu-server/190.conf' does not exist", status=500)
        # the guard alone: not held / gone end the watch, a slow host is a console to open again
        for configs, err in (([{"ide3": "none,media=cdrom"}], setupdisc.NotHeld), ([gone], setupdisc.NotHeld),
                             ([slow], OSError)):
            host = Host(configs)
            with self.assertRaises(err):
                setupdisc.OnlyIfHeld(host, "pve", 190, disc).open_vnc("pve", "qemu", 190)
            self.assertEqual(host.opened, 0)
        # the console's own request: a slow host → opened again; a refusal (no right, another certificate) → ends
        refused = PveError("Permission check failed (/vms/190, VM.Console)", status=403)
        for console, err in ((T_pve.ConnectionFailed("no answer"), OSError), (refused, PveError)):
            host = Host([held])
            host.console = console
            with self.assertRaises(err) as caught:
                setupdisc.OnlyIfHeld(host, "pve", 190, disc).open_vnc("pve", "qemu", 190)
            self.assertNotIsInstance(caught.exception, setupdisc.NotHeld)
        with self.assertRaises(PveError) as caught:  # (a refused config read is not "slow": it ends the watch)
            setupdisc.OnlyIfHeld(Host([refused]), "pve", 190, disc).open_vnc("pve", "qemu", 190)
        self.assertNotIsInstance(caught.exception, OSError)
        # end to end: answer_boot_prompt with a VM that does not hold the disc stops at once, nothing opened
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        host = Host([{"ide3": "none,media=cdrom"}])
        with mock.patch.object(store, "data_dir", lambda: tmp), self.assertRaises(setupdisc.NotHeld):
            setupdisc.answer_boot_prompt(setupdisc.OnlyIfHeld(host, "pve", 190, disc), "pve", 190, timeout=5)
        self.assertEqual(host.opened, 0)
        # … and through answer_prompt's reconnect: the console dropped, its number given to another VM meanwhile —
        # the guard checks again before opening it again, and nothing more is opened
        host = Host([held, {"ide3": "none,media=cdrom"}])
        with mock.patch.object(store, "data_dir", lambda: tmp), self.assertRaises(setupdisc.NotHeld):
            setupdisc.answer_boot_prompt(setupdisc.OnlyIfHeld(host, "pve", 190, disc), "pve", 190, timeout=5)
        self.assertEqual(host.opened, 1)
        # answer_first_question: not held → False, nothing asked of the screen; a slow config read once → read again
        seen = []
        with mock.patch.object(setupdisc, "answer_boot_prompt", lambda p, node, vmid: seen.append(p) or True):
            self.assertFalse(setupdisc.answer_first_question(Host([{"ide3": "none,media=cdrom"}]), "pve", 190,
                                                             "windows", poll=0, disc=disc))
            self.assertEqual(seen, [])
            self.assertTrue(setupdisc.answer_first_question(Host([slow, held]), "pve", 190, "windows", poll=0,
                                                            disc=disc))
        self.assertIsInstance(seen[0], setupdisc.OnlyIfHeld)

    def test_first_question_waits_for_the_vm_to_run(self):
        states = iter(["stopped", "stopped", "running"])  # (a Bulk Start: its turn comes a little later)

        class Pve_:
            def guest_status(self, node, kind, vmid):
                return next(states)

        seen = []
        with mock.patch.object(setupdisc, "answer_boot_prompt", lambda p, node, vmid: seen.append(vmid) or True):
            self.assertTrue(setupdisc.answer_first_question(Pve_(), "pve", 170, "windows", poll=0))
        self.assertEqual(seen, [170])

        class Stopped:
            def guest_status(self, node, kind, vmid):
                return "stopped"

        with mock.patch.object(setupdisc, "RUNNING_WAIT_S", 0), \
                mock.patch.object(setupdisc, "answer_boot_prompt", lambda *a: self.fail("it never ran")):
            self.assertIsNone(setupdisc.answer_first_question(Stopped(), "pve", 170, "windows", poll=0))  # never ran

        class Gone:
            def guest_status(self, node, kind, vmid):
                raise PveError("Configuration file 'nodes/pve/qemu-server/170.conf' does not exist", status=500)

        with mock.patch.object(setupdisc, "answer_boot_prompt", lambda *a: self.fail("it is gone")):
            self.assertIs(setupdisc.answer_first_question(Gone(), "pve", 170, "windows", poll=0), False)  # at once

    def setUp(self):
        DemoPve._clusters.clear()
        self.pve = DemoPve(DEMO_HOSTS[0])
        self.cluster = self.pve.cluster

    def vm_with_disc(self, vmid=150, agent=True, status="running", uptime=600):
        volid = setupdisc.upload(self.pve, "pve", "local", vmid, {"autounattend.xml": b"<x/>"}, "autounattend")
        self.pve.create_vm("pve", {"vmid": vmid, "name": f"vm{vmid}", "scsi0": "local-lvm:8", "boot": "order=scsi0;ide2",
                                   "ide3": f"{volid},media=cdrom", "agent": "1" if agent else "0"})
        g = self.cluster.guests[vmid]
        g.update(status=status, uptime=uptime)
        return setupdisc.entry("demo-pve", "pve", vmid, volid, "ide3", agent)

    def test_upload(self):
        volid = setupdisc.upload(self.pve, "pve", "local", 150, {"user-data": b"x", "meta-data": b""}, "cidata")
        self.assertRegex(volid, r"^local:iso/pvc-setup-150-[0-9a-f]{6}\.iso$")
        self.assertTrue(setupdisc.is_setup_disc(volid))
        self.assertFalse(setupdisc.is_setup_disc("local:iso/virtio-win.iso"))
        label, files = read_iso(self.cluster.files[volid.split("/")[1]], joliet=True)
        self.assertEqual((label, files), ("cidata", {"user-data": b"x", "meta-data": b""}))
        self.assertEqual(setupdisc.free_slot({"ide2": "x", "ide3": "y"}), "ide1")

    def test_tidy(self):
        ready = self.vm_with_disc(150)                                  # the agent answers: set up
        stopped = self.vm_with_disc(151, status="stopped")              # not started yet: it still needs the disc
        silent = self.vm_with_disc(152)                                 # the agent does not answer yet
        self.cluster.guests[152]["agent_down"] = True
        young = self.vm_with_disc(153, agent=False, uptime=60)          # no agent will tell; started a minute ago
        old = self.vm_with_disc(154, agent=False, uptime=setupdisc.READY_UPTIME_S)
        given_up = self.vm_with_disc(155, uptime=setupdisc.AGENT_GIVE_UP_S)
        self.cluster.guests[155]["agent_down"] = True
        gone = self.vm_with_disc(156)
        del self.cluster.guests[156]
        entries = [ready, stopped, silent, young, old, given_up, gone]
        taken, said = setupdisc.tidy(self.pve, entries, self.pve.guests())
        self.assertEqual(taken, {ready["volid"], old["volid"], given_up["volid"], gone["volid"]})
        for e in (ready, old, given_up, gone):
            self.assertNotIn(e["volid"], self.cluster.isos)  # the file is deleted
        for e in (stopped, silent, young):
            self.assertIn(e["volid"], self.cluster.isos)
        cfg = self.pve.guest_config("pve", "qemu", 150)
        self.assertEqual(cfg["ide3"], "none,media=cdrom")  # the drive emptied …
        self.assertEqual(cfg["boot"], "order=scsi0;ide2")  # … and not left in the boot order, where Proxmox puts it
        self.assertIn("VM 150 (vm150): setup finished", said[0])
        self.assertTrue(any("VM 156 is gone" in t for t in said))
        self.assertEqual(setupdisc.tidy(self.pve, [ready], self.pve.guests())[0], {ready["volid"]})  # gone already

    def test_the_boot_question_is_recognised(self):
        """On the real screens of the user's first test (VM 102, 24/10): only the question itself — and the missed
        one only by the firmware's grey lines under it."""
        self.assertTrue(setupdisc.boot_prompt_on(*screen_of("boot-prompt.png")))
        for name in ("boot-logo.png", "boot-menu.png", "boot-too-late.png"):  # the firmware's logo, menu, messages
            self.assertFalse(setupdisc.boot_prompt_on(*screen_of(name)), name)
        self.assertTrue(setupdisc.boot_prompt_missed(*screen_of("boot-too-late.png")))
        for name in ("boot-prompt.png", "boot-logo.png", "boot-menu.png"):
            self.assertFalse(setupdisc.boot_prompt_missed(*screen_of(name)), name)
        w, h, prompt = screen_of("boot-prompt.png")
        _, _, logo = screen_of("boot-logo.png")
        top = w * int(h * setupdisc.BELOW_BAND) * 4  # only the watched top counts: the rest of the picture may be old
        self.assertTrue(setupdisc.boot_prompt_on(w, h, prompt[:top] + logo[top:]))
        self.assertFalse(setupdisc.boot_prompt_on(1280, 800, bytes(1280 * 800 * 4)))  # black
        # QEMU's "Guest has not initialized the display (yet).": white words at the top, from the left edge — the
        # first live test answered it and stopped watching (24/10)
        w, h = 640, 480
        qemu = bytearray(w * h * 4)
        for y in range(8, 24):
            for x in range(0, 360):
                if (x // 3 + y) % 3 == 0:  # strokes of letters
                    qemu[(y * w + x) * 4:(y * w + x) * 4 + 3] = b"\xff\xff\xff"
        self.assertFalse(setupdisc.boot_prompt_on(w, h, bytes(qemu)))
        moved = bytearray(w * h * 4)  # the same words set in, as Windows writes its question: recognised
        for y in range(8, 24):
            for x in range(80, 440):
                if (x // 3 + y) % 3 == 0:
                    moved[(y * w + x) * 4:(y * w + x) * 4 + 3] = b"\xff\xff\xff"
        self.assertTrue(setupdisc.boot_prompt_on(w, h, bytes(moved)))
        self.assertFalse(setupdisc.boot_prompt_on(0, 0, b""))

    def test_setup_product_key_page(self):
        """Windows Setup's product key page (25H2, the user's test of 24/10): known by its key field, in any language;
        Tab while the field has the focus, then Enter on "I don't have a product key" — looked at each time."""
        for name in ("setup-product-key.png", "setup-product-key-pointer.png", "setup-product-key-link.png"):
            self.assertTrue(setupdisc.product_key_page(*screen_of(name)), name)
        for name in ("setup-getting-ready.png", "setup-license.png", "setup-installing.png", "boot-prompt.png",
                     "boot-logo.png", "boot-menu.png", "boot-too-late.png"):
            self.assertFalse(setupdisc.product_key_page(*screen_of(name)), name)
        self.assertEqual(setupdisc.product_key_keys(*screen_of("setup-product-key.png")), ("tab",))
        self.assertEqual(setupdisc.product_key_keys(*screen_of("setup-product-key-link.png")), ("enter",))
        field, link, ready = (screen_of(n) for n in ("setup-product-key.png", "setup-product-key-link.png",
                                                      "setup-getting-ready.png"))
        pressed, lost = [], [True]  # the first Tab is lost: the page must look again, not press on blind

        def setup(srv, keysym):
            name = {0xFF09: "tab", 0xFF0D: "enter"}.get(keysym)
            pressed.append(name)
            if name == "tab" and srv.image == field[2]:
                if lost[0]:
                    lost[0] = False
                    return
                srv.show(link)
            elif name == "enter" and srv.image == link[2]:
                srv.show(ready)

        servers = []

        def open_console():
            mine, theirs = socket.socketpair()
            srv = ScreenVnc(WebSocket(theirs, client=False), "pw", field, on_key=setup).start()
            servers.append(srv)
            return WebSocket(mine), "pw"

        self.assertTrue(screen.answer_prompt(open_console, setupdisc.product_key_page, setupdisc.product_key_keys,
                                             timeout=10, refresh=0.1, top=setupdisc.KEY_PAGE_ROWS, first_after=0.2,
                                             again_after=0.3, settle=1))
        self.assertEqual(pressed, ["tab", "tab", "enter"])  # never a blind second Tab after the focus moved
        self.assertEqual(servers[0].image, ready[2])

    def _boot_then_key_page(self, key_page_comes: bool, wait: float):
        """A UEFI VM's (Windows 11) whole first start through answer_boot_prompt: the boot question, Enter, Setup's
        logo, then (key_page_comes) its product key page — each console opened since sees the screen as it is now."""
        prompt, logo = screen_of("boot-prompt.png"), screen_of("boot-logo.png")
        field, link, ready = (screen_of(n) for n in ("setup-product-key.png", "setup-product-key-link.png",
                                                      "setup-getting-ready.png"))
        now, pressed, servers = [prompt], [], []

        def show(srv, screen_):
            now[0] = screen_
            srv.show(screen_)

        def flow(srv, keysym):
            name = {0xFF09: "tab", 0xFF0D: "enter"}.get(keysym)
            pressed.append(name)
            if name == "enter" and srv.image == prompt[2]:
                show(srv, logo)
                if key_page_comes:  # Setup's key page a little later
                    threading.Timer(2.0, lambda: show(srv, field)).start()
            elif name == "tab" and srv.image == field[2]:
                show(srv, link)
            elif name == "enter" and srv.image == link[2]:
                show(srv, ready)

        class Pve:
            def open_vnc(self, node, kind, vmid):
                mine, theirs = socket.socketpair()
                servers.append(ScreenVnc(WebSocket(theirs, client=False), "pw", now[0], on_key=flow).start())
                return WebSocket(mine), "pw"

        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        with mock.patch.object(store, "data_dir", lambda: tmp), \
                mock.patch.object(setupdisc, "BOOT_PROMPT_WAIT_S", 20), \
                mock.patch.object(setupdisc, "KEY_PAGE_WAIT_S", wait):
            answered = setupdisc.answer_boot_prompt(Pve(), "pve", 200)
        return answered, [p for p in pressed if p], now[0][2], ready[2]

    def test_the_question_answered_then_the_key_page(self):
        """Windows 11 (UEFI): after Enter at the boot question its Setup's key page comes — watched and answered
        (Tab, Enter) through answer_boot_prompt as a whole (second eye #24: no test went through it)."""
        answered, pressed, screen_now, ready = self._boot_then_key_page(True, 25)
        self.assertTrue(answered)
        self.assertEqual(screen_now, ready)  # Setup went on past the key page
        self.assertEqual(pressed[-2:], ["tab", "enter"])

    def test_the_question_answered_and_no_key_page_is_answered_all_the_same(self):
        """The boot question answered, no key page within its wait (an answer file with a key, a slow Setup): the
        start was answered — True, not "the installer's question was not seen"."""
        answered, pressed, screen_now, ready = self._boot_then_key_page(False, 3)
        self.assertTrue(answered)
        self.assertNotIn("tab", pressed)

    def test_enter_when_the_question_shows(self):
        """One console kept open: Enter only while the question is on the screen, then done."""
        logo, prompt = screen_of("boot-logo.png"), screen_of("boot-prompt.png")
        servers = []

        def open_console():
            mine, theirs = socket.socketpair()
            srv = ScreenVnc(WebSocket(theirs, client=False), "pw", logo, after_enter=logo).start()
            servers.append(srv)
            return WebSocket(mine), "pw"

        threading.Timer(0.4, lambda: servers[0].show(prompt)).start()  # the logo first, then the question
        self.assertTrue(screen.answer_prompt(open_console, setupdisc.boot_prompt_on, timeout=10, settle=1,
                                             first_after=0.1))
        downs = [k for k in servers[0].keys if k[1]]
        self.assertTrue(downs and all(k[2] == 0xFF0D for k in downs))  # Enter, and nothing else …
        self.assertEqual(downs[0], ("qnum", True, 0xFF0D, 0x1C))  # … with its scan code, as the built-in console
        # missed: through the Boot Manager — Enter (the menu), Down (the DVD), Enter; then the question again, answered
        too_late, menu = screen_of("boot-too-late.png"), screen_of("boot-menu.png")
        servers.clear()

        def flow(srv, keysym):
            name = {0xFF0D: "enter", 0xFF54: "down"}.get(keysym)
            pressed.append(name)
            if srv.image == too_late[2] and name == "enter":
                srv.show(menu)
            elif srv.image == menu[2] and pressed[-2:] == ["down", "enter"]:
                threading.Timer(0.3, lambda: srv.show(prompt)).start()  # the question ~2 s after the DVD is chosen
            elif srv.image == prompt[2] and name == "enter":
                srv.show(logo)

        pressed = []

        def open_missed():
            mine, theirs = socket.socketpair()
            srv = ScreenVnc(WebSocket(theirs, client=False), "pw", too_late, on_key=flow).start()
            servers.append(srv)
            return WebSocket(mine), "pw"

        steps = (("enter", 0.0), ("down", 0.2), ("enter", 0.2))
        self.assertTrue(screen.answer_prompt(open_missed, setupdisc.boot_prompt_on, timeout=10, top=0.16,
                                             missed=setupdisc.boot_prompt_missed, recovery=steps, settle=1,
                                             first_after=0.1))
        self.assertEqual(pressed[:3], ["enter", "down", "enter"])
        self.assertEqual(servers[0].image, logo[2])  # it booted
        # Windows throws away keys pressed just after it writes the question, and may ask twice in a row (the fifth
        # live test, 24/10): the first question ignores everything and times out, the second takes keys only after
        # half a second
        servers.clear()
        log, shown = [], {}

        def picky(srv, keysym):
            if keysym != 0xFF0D or srv.image != prompt[2]:
                return
            if shown.get("round") == 1 or time.monotonic() - shown["at"] < 0.5:
                log.append(("thrown away", round(time.monotonic() - shown["at"], 2)))
                return
            log.append(("taken", round(time.monotonic() - shown["at"], 2)))
            srv.show(logo)

        def ask(srv, round_):
            shown.update(round=round_, at=time.monotonic())
            srv.show(prompt)

        def open_picky():
            mine, theirs = socket.socketpair()
            srv = ScreenVnc(WebSocket(theirs, client=False), "pw", logo, on_key=picky).start()
            servers.append(srv)
            threading.Timer(0.3, lambda: ask(srv, 1)).start()        # the first question …
            threading.Timer(1.5, lambda: srv.show(logo)).start()      # … times out
            threading.Timer(2.0, lambda: ask(srv, 2)).start()         # … and it asks again
            return WebSocket(mine), "pw"

        self.assertTrue(screen.answer_prompt(open_picky, setupdisc.boot_prompt_on, timeout=10, refresh=0.1,
                                             settle=1.5, first_after=0.6, again_after=0.3))
        self.assertEqual(servers[0].image, logo[2])
        self.assertEqual(len(servers), 1)  # one watch for both questions
        self.assertEqual(log[-1][0], "taken")  # the second question answered
        self.assertTrue(all(t >= 0.5 for what, t in log if what == "taken"))
        # it never comes: no key at all, and False when the time is up
        servers.clear()
        self.assertFalse(screen.answer_prompt(open_console, setupdisc.boot_prompt_on, timeout=1.0, quiet=0.3))
        self.assertTrue(servers and not any(s.keys for s in servers))


class TightTest(unittest.TestCase):
    """The picture of a recording: Tight rectangles as QEMU sends them, into the client's 32-bit pixels."""

    @staticmethod
    def stream(data: bytes):
        buf = io.BytesIO(data)

        def read(n):
            out = buf.read(n)
            assert len(out) == n, (len(out), n)
            return out
        return read

    @staticmethod
    def compact(n: int) -> bytes:
        out = bytearray([n & 0x7F])
        if n > 0x7F:
            out[0] |= 0x80
            out.append((n >> 7) & 0x7F)
            if n > 0x3FFF:
                out[1] |= 0x80
                out.append((n >> 14) & 0xFF)
        return bytes(out)

    def test_every_kind_of_rectangle(self):
        from proxmox_controller.core.tight import TightDecoder, bgrx_from_rgb
        d = TightDecoder(None)
        self.assertEqual(d.rect(self.stream(bytes([0x80, 10, 20, 30])), 4, 2), bytes((30, 20, 10, 255)) * 8)  # fill
        rgb = b"".join(bytes((x * 10, y * 20, x + y)) for y in range(3) for x in range(5))
        z = zlib.compressobj()
        data = z.compress(rgb) + z.flush(zlib.Z_SYNC_FLUSH)
        self.assertEqual(d.rect(self.stream(bytes([0x00]) + self.compact(len(data)) + data), 5, 3), bgrx_from_rgb(rgb))
        more = bytes(range(45))  # the same zlib stream goes on in the next rectangle
        data = z.compress(more) + z.flush(zlib.Z_SYNC_FLUSH)
        self.assertEqual(d.rect(self.stream(bytes([0x00]) + self.compact(len(data)) + data), 5, 3), bgrx_from_rgb(more))
        # two colours, a bit a pixel, rows padded to whole bytes (4 bytes in all: under 12, not compressed)
        pal = bytes((255, 0, 0, 0, 0, 255))
        px = d.rect(self.stream(bytes([0x50, 1, 1]) + pal + bytes([0b10101010, 0b11000000, 0, 0b01000000])), 10, 2)
        red, blue = bytes((0, 0, 255, 255)), bytes((255, 0, 0, 255))
        self.assertEqual(px, b"".join([blue if b else red for b in (1, 0, 1, 0, 1, 0, 1, 0, 1, 1)] +
                                      [blue if b else red for b in (0,) * 9 + (1,)]))
        # three colours, a byte a pixel, compressed on stream 2
        pal3, idx = bytes(range(1, 10)), bytes(i % 3 for i in range(16))
        z2 = zlib.compressobj()
        data = z2.compress(idx) + z2.flush(zlib.Z_SYNC_FLUSH)
        px = d.rect(self.stream(bytes([0x60, 1, 2]) + pal3 + self.compact(len(data)) + data), 4, 4)
        self.assertEqual(px, b"".join(bytes((pal3[i * 3 + 2], pal3[i * 3 + 1], pal3[i * 3], 255)) for i in idx))
        # a reset of stream 0 before the rectangle: a fresh zlib stream
        z3 = zlib.compressobj()
        data = z3.compress(rgb) + z3.flush(zlib.Z_SYNC_FLUSH)
        self.assertEqual(d.rect(self.stream(bytes([0x01]) + self.compact(len(data)) + data), 5, 3), bgrx_from_rgb(rgb))
        # the gradient filter: each value the difference from left + above - above-left
        out = d.rect(self.stream(bytes([0x40, 2]) + bytes([5] * 9)), 3, 1)  # 3×1 (9 bytes: as is), each +5
        self.assertEqual(out, bgrx_from_rgb(bytes([5, 5, 5, 10, 10, 10, 15, 15, 15])))
        two_rows = bytes([5, 5, 5] * 4)  # 2×2 is 12 bytes: compressed, on stream 0
        z4 = zlib.compressobj()
        data = z4.compress(two_rows) + z4.flush(zlib.Z_SYNC_FLUSH)
        out = d.rect(self.stream(bytes([0x41, 2]) + self.compact(len(data)) + data), 2, 2)
        self.assertEqual(out, bgrx_from_rgb(bytes([5, 5, 5, 10, 10, 10, 10, 10, 10, 20, 20, 20])))
        self.assertEqual(d.counts, {"fill": 1, "copy": 3, "palette2": 1, "palette": 1, "gradient": 2})
        for n in (5, 300, 70000):
            self.assertEqual(TightDecoder._length(self.stream(self.compact(n))), n)

    def test_jpeg(self):
        from PySide6.QtCore import QBuffer, QByteArray
        from PySide6.QtGui import QColor, QImage
        from proxmox_controller.core import recorder
        from proxmox_controller.core.tight import TightDecoder
        img = QImage(16, 8, QImage.Format.Format_RGB32)
        img.fill(QColor(200, 100, 50))
        ba = QByteArray()
        buf = QBuffer(ba)
        buf.open(QBuffer.OpenModeFlag.WriteOnly)
        img.save(buf, "JPEG", 95)
        jpeg = bytes(ba)
        px = TightDecoder(recorder._decode_jpeg).rect(self.stream(bytes([0x90]) + self.compact(len(jpeg)) + jpeg), 16, 8)
        b, g, r, a = px[:4]
        self.assertTrue(abs(r - 200) < 6 and abs(g - 100) < 6 and abs(b - 50) < 6 and a == 255, (r, g, b, a))
        with self.assertRaises(Exception):
            TightDecoder(None).rect(self.stream(bytes([0xA0])), 1, 1)  # PNG: never asked for


class FakeSpice:
    """A pretend SPICE server over plain sockets: the link with its RSA key and the ticket, the main channel's
    session, the playback channel's 16-bit PCM — as QEMU does after spiceproxy's TLS (which is the real host's)."""

    _key = None

    def __init__(self, password="ticket", pcm=b"", end_main=False):
        from cryptography.hazmat.primitives.asymmetric import rsa
        if FakeSpice._key is None:
            FakeSpice._key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
        self.password, self.pcm, self.end_main = password, pcm, end_main
        self.tickets, self.links, self.client_said = [], [], []
        self.session = 0x1234

    def opener(self, cfg, timeout):
        mine, theirs = socket.socketpair()
        threading.Thread(target=self.serve, args=(theirs,), daemon=True).start()
        mine.settimeout(timeout)
        return mine

    @staticmethod
    def exact(sock, n):
        data = b""
        while len(data) < n:
            chunk = sock.recv(n - len(data))
            if not chunk:
                raise ConnectionError
            data += chunk
        return data

    def message(self, sock):
        """The client's next message, its ACKs aside (sent every window, as SET_ACK asked)."""
        while True:
            kind, size = struct.unpack("<HI", self.exact(sock, 6))
            payload = self.exact(sock, size) if size else b""
            self.client_said.append(kind)
            if kind != 2:
                return kind, payload

    @staticmethod
    def send(sock, kind, payload=b""):
        sock.sendall(struct.pack("<HI", kind, len(payload)) + payload)

    def serve(self, sock):
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding
        try:
            magic, major, minor, size = struct.unpack("<4sIII", self.exact(sock, 16))
            conn_id, channel = struct.unpack_from("<IB", self.exact(sock, size))
            self.links.append((conn_id, channel))
            der = self._key.public_key().public_bytes(serialization.Encoding.DER,
                                                      serialization.PublicFormat.SubjectPublicKeyInfo)
            assert len(der) == 162
            reply = struct.pack("<I", 0) + der + struct.pack("<IIII", 1, 0, 178, 1 << 3)
            sock.sendall(struct.pack("<4sIII", b"REDQ", 2, 2, len(reply)) + reply)
            ticket = self._key.decrypt(self.exact(sock, 128), padding.OAEP(
                mgf=padding.MGF1(algorithm=hashes.SHA1()), algorithm=hashes.SHA1(), label=None))
            self.tickets.append(ticket)
            sock.sendall(struct.pack("<I", 0 if ticket == self.password.encode() + b"\0" else 7))
            if channel == 1:  # main
                self.send(sock, 3, struct.pack("<II", 9, 2))  # SET_ACK: the client must answer ACK_SYNC
                assert self.message(sock) == (1, struct.pack("<I", 9))
                self.send(sock, 103, struct.pack("<I", self.session) + bytes(28))  # MAIN_INIT
                assert self.message(sock)[0] == 104  # ATTACH_CHANNELS
                self.send(sock, 4, struct.pack("<IQ", 5, 77) + b"pad")  # PING: the client must answer PONG
                assert self.message(sock) == (3, struct.pack("<IQ", 5, 77))
                if self.end_main:
                    time.sleep(0.3)
                    self.send(sock, 6)  # DISCONNECTING: another viewer took over
                while True:
                    self.message(sock)
            elif channel == 5:  # playback
                assert conn_id == self.session
                self.send(sock, 103, struct.pack("<IHII", 2, 1, 48000, 0))  # START: stereo S16 48 kHz
                for i in range(0, len(self.pcm), 1920):
                    self.send(sock, 101, struct.pack("<I", i) + self.pcm[i:i + 1920])  # DATA
                    time.sleep(0.005)
                while True:
                    self.message(sock)
        except (ConnectionError, OSError, AssertionError):
            pass
        finally:
            sock.close()


class SpiceAudioTest(unittest.TestCase):
    def test_connect_carries_the_ticket_in_host(self):
        from proxmox_controller.core import spice_audio
        line = spice_audio.connect_request({"host": "pvespiceproxy:abc::def:301:pve", "tls-port": 61000})
        self.assertTrue(line.startswith(b"CONNECT pvespiceproxy:abc::def:301:pve:61000 HTTP/1.0\r\n"))
        self.assertIn(b"\r\nHost: pvespiceproxy:abc::def:301:pve:61000\r\n\r\n", line)

    def test_link_session_and_sound(self):
        from proxmox_controller.core.spice_audio import SpiceAudio
        pcm = bytes(range(256)) * 60
        fake = FakeSpice(pcm=pcm)
        got, fmt = bytearray(), []
        audio = SpiceAudio({"password": "ticket"}, lambda c, r: fmt.append((c, r)), got.extend, opener=fake.opener)
        audio.start()
        self.assertTrue(wait_for(lambda: len(got) == len(pcm)))
        audio.stop()
        self.assertEqual((bytes(got), fmt), (pcm, [(2, 48000)]))
        self.assertEqual(fake.links, [(0, 1), (0x1234, 5)])  # main first, then playback in its session
        self.assertEqual(fake.tickets, [b"ticket\0"] * 2)  # RSA-OAEP, as spice-server decrypts it
        self.assertEqual(audio.ended, "")

    def test_refused_ticket_and_taken_over(self):
        from proxmox_controller.core.spice_audio import SpiceAudio, SpiceError
        opened, fake = [], FakeSpice()
        audio = SpiceAudio({"password": "wrong"}, lambda c, r: None, lambda d: None,
                           opener=lambda cfg, t: opened.append(fake.opener(cfg, t)) or opened[-1])
        with self.assertRaises(SpiceError):
            audio.start()
        # closed again at once: the recorder goes on without sound and never calls stop() (01/12: a ResourceWarning
        # in the strict run)
        self.assertEqual([s.fileno() for s in opened], [-1])
        self.assertIsNone(audio.main)
        audio = SpiceAudio({"password": "ticket"}, lambda c, r: None, lambda d: None,
                           opener=FakeSpice(end_main=True).opener)
        audio.start()
        self.assertTrue(wait_for(lambda: audio.ended))
        self.assertIn("another viewer", audio.ended)
        audio.stop()


class RecorderTest(unittest.TestCase):
    """A console into a video: steady frames, the sound in step, the ends — with a pretend console and encoder."""

    class Encoder:
        made: list = []

        def __init__(self, path, w, h, fps, audio):
            self.path, self.size, self.fps, self.audio_on = path, (w, h), fps, audio
            self.frames, self.chunks, self.closed = [], [], False
            RecorderTest.Encoder.made.append(self)

        def video(self, frame):
            self.frames.append(frame)

        def audio(self, pcm):
            self.chunks.append(pcm)

        def close(self):
            self.closed = True
            self.path.write_bytes(b"mp4")

    def setUp(self):
        from proxmox_controller.core import recorder
        self.recorder = recorder
        self.folder = Path(tempfile.mkdtemp(prefix="pvc-rec-"))
        self.addCleanup(lambda: shutil.rmtree(self.folder, True))
        RecorderTest.Encoder.made = []
        self.servers = []
        self.addCleanup(recorder.stop_all)
        self.seen, _ = recorder.news()  # (what earlier tests left)

    def open_console(self, w=64, h=48):
        def opener():
            a, b = socket.socketpair()
            self.servers.append(FakeVncServer(WebSocket(b, client=False), "pw", w, h, "t").start())
            return WebSocket(a), "pw"
        return opener

    def record(self, key="h/301", **kw):
        rec = self.recorder.Recording(key, "VM 301 (t)", self.recorder.file_for("t v", 301, self.folder),
                                      kw.pop("opener", self.open_console()), encoder=RecorderTest.Encoder, **kw)
        return self.recorder.start(rec)

    def test_steady_frames_and_the_typing(self):
        rec = self.record()
        self.assertEqual((rec.w, rec.h, rec.fps, rec.sound), (64, 48, 30, False))
        self.assertRegex(rec.path.name, r"^301-t-v-\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d\.mp4$")
        with self.assertRaises(self.recorder.RecordError):
            self.record()  # one recording a guest
        time.sleep(0.4)
        for ch in "ab":
            self.servers[0]._typed(True, ord(ch))
        time.sleep(0.6)
        rec.cursor = (0, 0, 2, 2, b"\x00\x00\xff\xff" * 4)  # the pointer's shape, as QEMU sends it...
        self.recorder.pointer_moved("h/301", 10, 5)  # ...and where the app's own click put it
        time.sleep(0.2)
        result = self.recorder.stop("h/301")
        enc = RecorderTest.Encoder.made[0]
        self.assertEqual(enc.frames[-1][(5 * 64 + 10) * 4:(5 * 64 + 10) * 4 + 3], b"\x00\x00\xff")  # drawn in
        self.assertTrue(enc.closed)
        self.assertTrue(30 <= len(enc.frames) <= 42, len(enc.frames))  # 30 a second for its 1.2 s, whatever the screen did
        self.assertTrue(all(len(f) == 64 * 48 * 4 for f in enc.frames))
        self.assertNotEqual(enc.frames[0], enc.frames[-1])  # the typing is in the video
        self.assertEqual((result["ended"], result["sound"], result["bytes"]), ("stopped", False, 3))
        self.assertIsNone(self.recorder.get("h/301"))
        self.assertEqual(self.recorder.stop("h/301")["file"], str(rec.path))  # asked again: the last result
        last, ended = self.recorder.news(self.seen)
        self.assertEqual([k for k, _ in ended], ["h/301"])
        self.assertEqual(self.recorder.news(self.seen), (last, ended))  # each reader keeps its own place:
        self.assertEqual(self.recorder.news(last), (last, []))  # read again, it is still there; after it, nothing

    def test_sound_in_step_with_silence_first(self):
        from proxmox_controller.core import spice_audio
        second = 48000 * 4
        pcm = bytes((i * 7) % 251 + 1 for i in range(second // 2))  # half a second of non-silence
        fake = FakeSpice(pcm=pcm)
        real = spice_audio.SpiceAudio
        with mock.patch.object(spice_audio, "SpiceAudio",
                               lambda cfg, on_start, on_data: real(cfg, on_start, on_data, opener=fake.opener)):
            self.record(spice_config=lambda: {"password": "ticket"})
            time.sleep(1.2)
            result = self.recorder.stop("h/301")
        enc = RecorderTest.Encoder.made[0]
        self.assertTrue(result["sound"] and enc.audio_on)
        self.assertTrue(all(len(c) == second // 30 for c in enc.chunks))  # one frame's sound with each frame
        self.assertEqual(len(enc.chunks), len(enc.frames))
        self.assertEqual(enc.chunks[0], bytes(second // 30))  # silence until the cushion fills
        self.assertIn(pcm[:second // 30], b"".join(enc.chunks))  # then the guest's own sound, in order

    def test_ends_by_itself(self):
        rec = self.record(max_seconds=1)
        self.assertTrue(rec.done.wait(5))
        self.assertIn("time limit", rec.result["ended"])
        self.assertEqual(len(RecorderTest.Encoder.made[0].frames), 30)
        rec = self.record(key="h/302")
        time.sleep(0.3)
        self.servers[-1].ws.close()  # the guest stopped: its console closes
        self.assertTrue(rec.done.wait(5))
        self.assertIn("console closed", rec.result["ended"])

    def test_a_new_resolution_fits_the_first(self):
        rec = self.recorder.Recording("x", "t", self.folder / "x.mp4", None)
        rec.w, rec.h = 80, 40
        rec.client = mock.Mock()
        rec.fb, rec.fb_w, rec.fb_h = bytearray(b"\x10\x20\x30\xff" * 80 * 40), 80, 40
        self.assertEqual(len(rec._frame()), 80 * 40 * 4)
        rec._apply(("size", 40, 40))  # the guest changed resolution
        rec.fb = bytearray(b"\xff\xff\xff\xff" * 40 * 40)
        frame = rec._frame()
        self.assertEqual(len(frame), 80 * 40 * 4)  # still the first size: the new picture fitted in, black sides
        self.assertEqual(frame[:4], bytes((0, 0, 0, 255)))
        self.assertEqual(frame[(20 * 80 + 40) * 4:(20 * 80 + 40) * 4 + 3], b"\xff\xff\xff")
        rec.cursor, rec.pointer = (0, 0, 2, 2, b"\x00\x00\xff\xff" * 4), (20, 20)  # a red pointer, drawn in
        at = (20 * 80 + 20 + 20) * 4  # (the picture sits 20 pixels in: it is 40 wide in 80)
        self.assertEqual(rec._frame()[at:at + 3], b"\x00\x00\xff")

    @unittest.skipIf(sys.platform.startswith("win"), "GStreamer is the Linux encoder")
    def test_gstreamer_makes_a_playable_mp4(self):
        from proxmox_controller.core.recorder import GstEncoder, RecordError
        if not shutil.which("gst-launch-1.0"):
            self.skipTest("no GStreamer here")
        path = self.folder / "with space" / "v.mp4"
        path.parent.mkdir()
        try:
            enc = GstEncoder(path, 64, 48, 30, True)
        except RecordError as e:
            self.skipTest(str(e))
        for i in range(30):
            if enc.audio_on:
                enc.audio(bytes(6400))
            enc.video(bytes([i * 8 % 256, 0, 0, 255]) * (64 * 48))
        enc.close()
        self.assertGreater(path.stat().st_size, 1000)
        if shutil.which("gst-discoverer-1.0"):
            info = subprocess.run(["gst-discoverer-1.0", str(path)], capture_output=True, text=True, timeout=60).stdout
            self.assertIn("H.264", info)
            self.assertIn("Duration: 0:00:01.0", info)
            if enc.audio_on:
                self.assertIn("AAC", info)

    @unittest.skipUnless(sys.platform.startswith("win"), "Media Foundation is the Windows encoder")
    def test_media_foundation_makes_an_mp4(self):
        from proxmox_controller.core.recorder import MfEncoder, RecordError
        path = self.folder / "v.mp4"
        try:
            enc = MfEncoder(path, 64, 48, 30, True)
        except RecordError as e:
            self.skipTest(f"no Media Foundation H.264 here: {e}")  # (Windows Server, Windows N)
        for i in range(30):
            enc.audio(bytes(6400))
            enc.video(bytes([i * 8 % 256, 0, 0, 255]) * (64 * 48))
        enc.close()
        self.assertGreater(path.stat().st_size, 1000)
        self.assertEqual(path.read_bytes()[4:8], b"ftyp")

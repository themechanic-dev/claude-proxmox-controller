"""Wake-on-LAN: the "magic packet" that wakes a computer whose network card listens while it is off.

The packet is 6 bytes of 0xFF followed by the target's MAC address 16 times, sent as a UDP broadcast.
It works on the local network only (routers do not forward broadcasts), and the computer must have
Wake-on-LAN turned on in its BIOS/UEFI and on its network card.
"""

from __future__ import annotations

import re
import socket

PORTS = (9, 7)  # the two customary ports; sending to both costs nothing
# A MAC address as people paste it, alone or inside a longer copied line ("MAC: 0C-C4-7A-…", "link/ether 0c:c4:… brd
# ff:ff:…"). Never a piece of a longer hex run or of a 7-part address.
_EDGE_L, _EDGE_R = r"(?<![0-9a-f])(?<![0-9a-f][:.\-])", r"(?![0-9a-f])(?![:.\-][0-9a-f])"
_MAC_FORMS = [re.compile(_EDGE_L + body + _EDGE_R, re.IGNORECASE) for body in (
    r"[0-9a-f]{1,2}(?P<sep>[:-])(?:[0-9a-f]{1,2}(?P=sep)){4}[0-9a-f]{1,2}",  # a0:b1:… / A0-B1-… (macOS: 0:c:29:…)
    r"[0-9a-f]{4}\.[0-9a-f]{4}\.[0-9a-f]{4}",  # a0b1.c2d3.e4f5 (switches, routers)
    r"[0-9a-f]{2}(?: [0-9a-f]{2}){5}",  # a0 b1 c2 d3 e4 f5
    r"[0-9a-f]{12}",  # a0b1c2d3e4f5
)]
# Pasted from web pages and chats: zero-width spaces, word joiners, soft hyphens, byte-order marks and no-break spaces
# are invisible, and a MAC with one of them inside was refused (30/11: a MAC pasted in Edit… was not taken).
_INVISIBLE = {ord(ch): None for ch in "​‌‍⁠﻿­"}
_NO_BREAK = {ord(ch): " " for ch in "   "}


def normalize_mac(mac: str) -> str:
    """The first MAC address in `mac`, as 'a0:b1:c2:d3:e4:f5'. Takes 'A0-B1-C2-D3-E4-F5', 'a0b1c2d3e4f5',
    'a0b1.c2d3.e4f5', 'a0 b1 c2 d3 e4 f5', '0:c:29:1:2:3', and a copied line around one; skips ff:ff:ff:ff:ff:ff and
    00:00:00:00:00:00 (a broadcast or empty field beside it). ValueError if there is none."""
    text = mac.translate(_INVISIBLE).translate(_NO_BREAK)
    for form in _MAC_FORMS:
        for found in form.finditer(text):
            if form is _MAC_FORMS[0]:  # parts of one or two digits: 0:c:29:… is 00:0c:29:…
                hexdigits = "".join(part.zfill(2) for part in re.split(r"[:-]", found.group(0)))
            else:
                hexdigits = re.sub(r"[. ]", "", found.group(0))
            hexdigits = hexdigits.lower()
            if hexdigits in ("ffffffffffff", "000000000000"):
                continue
            return ":".join(hexdigits[i:i + 2] for i in range(0, 12, 2))
    raise ValueError(f"not a MAC address: {mac!r}")


def magic_packet(mac: str) -> bytes:
    raw = bytes.fromhex(normalize_mac(mac).replace(":", ""))
    return b"\xff" * 6 + raw * 16


def send(mac: str, broadcast: str = "255.255.255.255", ports: tuple[int, ...] = PORTS, repeat: int = 3) -> int:
    """Send the magic packet `repeat` times to each port. Returns the number of datagrams sent."""
    packet = magic_packet(mac)
    sent = 0
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for _ in range(repeat):
            for port in ports:
                sock.sendto(packet, (broadcast, port))
                sent += 1
    return sent

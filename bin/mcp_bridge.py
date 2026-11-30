"""The connector's bridge alone — the program Claude starts as `proxmox-controller-mcp` (the plugin's command, the same
name on Windows and Linux). The Windows build makes it its own small folder with no Qt, {app}\\mcp, which is the only
folder the setup puts on PATH: no other program or library of the app is reachable by name from elsewhere."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))

from proxmox_controller.core import mcp  # noqa: E402

sys.exit(mcp.main())

# Proxmox Controller for Claude

Manage your Proxmox VE servers with Claude: see the state of your hosts, start and shut down virtual machines and
containers, create new ones, edit their settings, take snapshots, back up and restore, schedule backup jobs, look at
and type into a guest's console, copy files in and out, and run commands inside a VM.

Claude does this through **Proxmox Controller**, a desktop app for Windows and Linux that you install and run on your
computer. The app holds your servers' API tokens and checks every request Claude makes against its switches: each kind
of request (read, power, change, destroy, host, console, commands, files, host commands) is **Off**, **Ask** or **On**
per server. With **Ask**, the app shows you a window with what Claude wants to do and its reason, and nothing happens
until you approve it. Every request is written to the app's log.

## What you need

1. **Proxmox Controller 1.3.0 or later**, from [themechanic.store/controller](https://themechanic.store/controller) or
   the [GitHub releases](https://github.com/themechanic-dev/claude-proxmox-controller/releases): the Windows setup, the
   `.deb` package or the apt repository for Ubuntu and Debian. It installs the command this plugin starts,
   `proxmox-controller-mcp`.
2. In the app: add your Proxmox host, then open **Claude Access**, turn on **Let Claude use Proxmox Controller**, press
   **Set Up** for the host and choose the switches.
3. Install this plugin, and start a new conversation. In Claude Code, straight from GitHub:

   ```
   /plugin install proxmox-controller --marketplace themechanic-dev/claude-proxmox-controller
   ```

No Proxmox server? Open the app and press **Try the Demo** (or start it with `proxmox-controller --demo`): two pretend
hosts with VMs, containers, backups and tasks, already set up for Claude. Claude is told they are pretend, and nothing it does there reaches a network or a server.

If you connected Claude Code with the app's own **Connect** button before, press **Disconnect** there for Claude Code:
the plugin does the same, and both together would show every tool twice.

## What it runs and sends

- The plugin starts `proxmox-controller-mcp` on your computer: a small bridge that passes Claude's requests to the
  running Proxmox Controller app over a local socket (Linux) or named pipe (Windows), and its answers back. It holds no
  key and opens no network connection.
- The app sends requests only to the Proxmox hosts you added, with the tokens you gave it, and, for the commands and
  files switches, to the guests on them. Besides, it reads two public files: its update feed on themechanic.store (at
  start and every 6 hours, for a newer version of itself; the update is downloaded only when you press Install) and
  Ubuntu's list of releases on cloud-images.ubuntu.com (when you make a new VM from a cloud image).
- Nothing is sent to the plugin's author or to anyone else. Privacy: [themechanic.store/privacy](https://themechanic.store/privacy/).
- Passwords (a new VM's user, a container's root, a console prompt) are typed by you in the app's window; Claude never
  sees them.

## Examples

- "Which of my VMs are running, and how busy is the server?"
- "Take a snapshot of VM 105 before I update it, then start the update in its console."
- "Back up the Nextcloud container now and tell me when it is done."

## Help

The app's **Help** explains every switch and tool. Questions and problems:
[themechanic.store/help](https://themechanic.store/help) or the
[GitHub issues](https://github.com/themechanic-dev/claude-proxmox-controller/issues).

by the mechanic

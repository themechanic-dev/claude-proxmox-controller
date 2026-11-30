---
name: proxmox-controller
description: Use when the user asks to look at or manage their Proxmox VE servers, virtual machines or containers — state, start, shut down, create, edit, snapshot, back up, restore, open a console, copy files, or run a command in a VM — through the Proxmox Controller app's tools.
---

# Working with Proxmox Controller

The `proxmox-controller` tools reach the user's Proxmox VE hosts through the Proxmox Controller app on their computer.
The app holds the API tokens and checks every request against its switches; nothing here goes past it.

## Before anything

- Call `list_hosts` first. It gives each host's id and, per kind of request (read, power, change, destroy, host,
  console, commands, files, host_commands), whether it is **off**, **ask** or **on**.
- **off**: the request is refused. Tell the user which switch it is (Proxmox Controller → Claude Access); do not look
  for another way to do the same thing.
- **ask**: the user approves each request in a window of the app. It may take a while, and they may deny it.
- When `list_hosts` says `demo: true`, the hosts are the app's pretend demo hosts: say so when you report results.
- If the app does not answer, ask the user to open Proxmox Controller (and unlock it, if it asks for its password).

## Making requests

- Every request other than reading takes a short `reason`, shown to the user in the approval window and the log:
  write it for them, in plain words.
- A request not done within about 45 seconds comes back with status `waiting` and an id. Call `wait_for_request`
  with that id until the answer comes. Never send the same request again: it would be asked, or done, twice.
- Long Proxmox tasks (backups, restores, new VMs) come back as `running`: follow them with `task_log` or `list_tasks`.
- If a request fails with a timeout on your side, it may still have been approved and done: check with
  `list_guests` or `list_tasks` before asking again.

## Passwords, consoles and commands

- You never give or see a password. Where one is needed (a new VM's user, a container's root, a console prompt),
  the user types it in the app's window.
- Take a `console_screenshot` before you type or click, and another after, to see what happened.
- `console_send` types as a US keyboard: text with other characters goes in a file (`send_files`) or a command
  (`run_command`) instead. A guest set to another keyboard layout may get other characters for some keys: check the
  screen after typing.
- `run_command` needs the VM's QEMU guest agent. In Linux guests any text works; in Windows guests keep the command
  in ASCII, or send a script with `send_files` and run that.

## Examples

- "Which of my VMs are running, and how busy is the server?"
- "Take a snapshot of VM 105 before I update it, then start the update in its console."
- "Back up the Nextcloud container now and tell me when it is done."

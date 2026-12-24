# ChaserTTY v0.3.0

Console server release. Set PuTTY local echo to Force off and local
line editing to Force off before you connect. The bridge echoes what
you type, like a real console.

## New

- Multi session: one PuTTY window per device, all at the same time.
  Menu on port 2323, plus one device port per topology index
  (2331, 2332, ...), shown in the menu. Save a PuTTY session per
  device with its name and port.
- Device lock and status: the menu shows free or in use. A second
  window cannot take over a device that is in use. Ctrl+],
  reconnect, and queued commands work per window.
- PC and laptop command prompts: black background, light grey text,
  `C:\>` prompt, simulated `ipconfig`, `ping`, and `tracert`. Never
  your Windows CMD. Colors reset at the menu, `exit` leaves the PC.
- Transcript logs in `logs/`, one file per device per day,
  timestamped. Passwords never echo, never enter history, and never
  reach the log. Sent config lines do appear, treat logs as
  sensitive.
- `!send <config file>` sends a file line by line, waiting for the
  prompt, and stops at the first device error. Ctrl+C stops it.
- `!broadcast <command>` asks first with the target list, type
  `yes` to send. Free routers and switches only, never PCs, never a
  device at a `Password:` prompt. Sent and skipped are reported.

Everything from v0.2.1 stays: dynamic menu, exit twice, automatic
reconnect, clean --More-- pager, arrow history, Tab and ? from
Packet Tracer, Ctrl+Shift+6 then x, password never echoed.

## Tested

- PC0 command prompt proven live on Packet Tracer 9.0.1,
  2026-12-24: `ipconfig` and `ping 127.0.0.1` answered from the
  simulated PC over IPC.
- Headless PuTTY scenarios: two windows on two devices at once,
  lock refuses a second window, menu status, PC prompt and exit,
  transcript without the password, config file stops on error,
  broadcast cancel and confirm. All v0.2.1 scenarios still pass.

## Not tested yet

- This release in a real PuTTY window. It waits for a user retest
  before merge and publish.
- Other Packet Tracer versions.

## Quick start

1. Upgrading in the same folder: unzip over it, do not run setup
   again, your config and registered ExApp stay valid.
2. Fresh folder: double-click setup.bat, register
   extensions/chasertty.pta under Extensions, IPC, Configure Apps.
3. Open your topology, run start_chasertty.bat, connect PuTTY Raw
   127.0.0.1 port 2323 with local echo and line editing Force off,
   pick a device by number. Open more PuTTY windows for more
   devices, or use the device ports shown in the menu.

See README.md for full steps.

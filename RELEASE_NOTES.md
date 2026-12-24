# ChaserTTY v0.2.0

Device picker release. PuTTY no longer opens Router0 only.

Set PuTTY local echo to Force off and local line editing to Force off
before you connect. The bridge echoes what you type, like a real console.

## New

- Device menu on connect. The bridge lists the devices in your
  topology that have a CLI, with name and model, read from Packet
  Tracer over IPC. Type the number and press Enter.
- Ctrl+] inside a session returns to the device menu. Pick another
  device without restarting the bridge or closing PuTTY. Command
  history is kept per device. Exiting twice does the same: the first
  `exit` from `Router#` logs the console out like a real console,
  Press RETURN lands back at `Router>`, and `exit` from there returns
  to the device menu.
- Devices without an IOS CLI are not listed, for example a power
  distribution device. PC command prompts are skipped for now.
- Fallback if listing fails: `--device-index 1` skips the menu, or set
  `"device_index": 1` in `config.local.json`.

Everything from v0.1.3 stays: automatic reconnect with queued
commands, clean --More-- pager, arrow-key history, Tab completion and
? help from Packet Tracer itself, line editing, exit logout with Press
RETURN, and fatal errors that stay on screen until Enter.

Fixes from real switch testing: at --More-- on a 2960 switch, Enter
repeatedly never advanced and only Ctrl+C worked. Raw chunks were
captured live on that switch: output lines arrive one chunk each,
the marker is its own chunk " --More-- ", and Enter answers one
line chunk then the marker chunk again. A repeated marker chunk
while the marker was already on screen cleared the bridge pager
state, so the next Enter was swallowed. The pager state now holds
until a prompt returns, CRLF counts as one Enter, junk typed while
paging is ignored, Ctrl+C quits the pager clean, and Ctrl+Shift+6
then x aborts a domain lookup.

## Tested

- 76 tests pass without Packet Tracer. The headless PuTTY harness runs
  a fake topology with a power device, Router0, and Switch0: the menu
  lists only CLI devices, an invalid choice shows the menu again,
  Switch0 paging leaves no --More-- behind, Tab, ? help, and arrow
  history work on the switch, Ctrl+] switches devices with history
  kept per device, exit twice returns to the menu, junk typed at
  --More-- does not leak, a repeated marker chunk keeps the pager,
  CRLF advances exactly one line, Ctrl+C quits paging clean, and
  Ctrl+Shift+6 then x aborts a domain lookup. All v0.1.3 scenarios
  still pass.
- Device listing was probed live on Packet Tracer 9.0.1: device count,
  name, and model read over IPC, Router0 prompt answered, the power
  distribution device has no command line and is skipped. The device
  menu was tested by the user on three devices.
- The pager fix was tested live on a 2960-24TT switch through a test
  bridge port: show interfaces, Enter one line at a time, Space for
  the next page, q back to a clean prompt.

## Not tested yet

- The pager fix in a real PuTTY window on the switch. Live testing so
  far used a socket client on a test port, plus the harness.
- PC command prompts. They need a different path and are planned for
  a later release.
- Other Packet Tracer versions, and multiple simultaneous PuTTY
  sessions on one device.

## Quick start

1. Double-click setup.bat, or run python tools/setup.py. Upgrading from
   v0.1.3 in the same folder: unzip over it, do not run setup again,
   your config and registered ExApp stay valid.
2. Register extensions/chasertty.pta under Extensions, IPC, Configure
   Apps if this is a fresh folder. Remove an older ExApp first.
3. Open your topology in Packet Tracer.
4. Run start_chasertty.bat.
5. Open PuTTY, Raw, host 127.0.0.1, port 2323, local echo Force off,
   local line editing Force off. Pick a device by number.

See README.md for full steps.

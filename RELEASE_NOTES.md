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

Fixes from real switch testing: the switch pager marker chunk ends
with CRLF instead of a trailing space, which the bridge missed, so
input at --More-- leaked back as invalid commands. The pager now
owns the keyboard on both shapes, junk typed while paging or while
output runs is ignored, Ctrl+C quits the pager clean, and
Ctrl+Shift+6 then x aborts a domain lookup. A marker followed by
blank lines also missed, so Enter at --More-- on show ip int br
never advanced; any whitespace after the marker now counts, the
pager keeps the keyboard while its marker is on screen, and Enter
shows one more line on router and switch.

## Tested

- 74 tests pass without Packet Tracer. The headless PuTTY harness now
  runs a fake topology with a power device, Router0, and Switch0:
  the menu lists only CLI devices, an invalid choice shows the menu
  again, Switch0 paging leaves no --More-- behind, Tab, ? help, and
  arrow history work on the switch, Ctrl+] switches devices with
  history kept per device, and exit twice returns to the menu. The
  switch harness now uses the CRLF marker chunk from the real lab:
  junk typed at --More-- does not leak, Ctrl+C quits paging clean,
  and Ctrl+Shift+6 then x aborts a domain lookup. All v0.1.3
  scenarios still pass.
- Device listing was probed live on Packet Tracer 9.0.1: device count,
  name, and model read over IPC, Router0 prompt answered, the power
  distribution device has no command line and is skipped. The device
  menu was tested by the user on Router0, Switch0, and Router1.

## Not tested yet

- The pager and domain lookup fixes above in a real PuTTY window on
  the switch. They are harness-tested so far.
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

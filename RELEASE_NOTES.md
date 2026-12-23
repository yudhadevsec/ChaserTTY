# ChaserTTY v0.1.1

Fix release for the v0.1.0 MVP. No new features, only the rough edges found
in first use.

## Fixed

- Typed commands no longer echo twice in PuTTY. The bridge drops the command
  echo that Packet Tracer writes back, since PuTTY already echoes locally.
- The prompt no longer appears twice after --More-- paging.
- Ctrl+C aborts the current line and Ctrl+Z leaves config mode, forwarded to
  the device with enterChar. Before, control bytes were glued onto the next
  command and could corrupt the session.
- Backspace edits the line before it is sent.

## Setup

- One script: python tools/setup.py, or double-click setup.bat. It generates
  the local key, finds Packet Tracer's meta.exe, builds the ExApp package,
  and prints the exact registration steps.
- Fixed the meta.exe path and command format in the docs. The tool lives in
  the bin folder and takes the output file first, with no -o flag.

## Tested

Verified on Windows with Cisco Packet Tracer 9.0.1 and Router0, on a test
port so the running session was not disturbed:

- show clock returns the clock and a single Router# prompt, with no doubled
  command echo.
- A partial line followed by Ctrl+C returns a clean prompt, and the next
  show clock works.
- conf t, hostname Router, then Ctrl+Z returns to Router# with the config
  log message.
- show version pages through --More-- and ends with one Router# prompt.
- tools/setup.py builds extensions/chasertty.pta with the real meta.exe.
- 17 unit tests pass without Packet Tracer, including new tests for the
  output filter and input parsing.

## Not tested yet

- Registering the new ExApp in the Packet Tracer GUI during this release.
  The bridge logic was tested through the already registered ExApp.
- Switches, PC command prompts, and other Packet Tracer versions.
- Tab completion, arrow-key history, multiple simultaneous PuTTY sessions,
  and automatic reconnect.

## Quick start

1. python tools/setup.py
2. Register extensions/chasertty.pta under Extensions, IPC, Configure Apps.
3. Open your topology in Packet Tracer.
4. Run start_chasertty.bat.
5. Open PuTTY with connection type Raw, host 127.0.0.1, port 2323.

See README.md for full steps.

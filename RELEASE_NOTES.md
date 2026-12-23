# ChaserTTY v0.1.3

Stability and console behavior release. No device picker yet, that is
v0.2.0 work. This release makes the CLI feel like a real console and
fixes reconnect and pager handling.

## Fixed

- Automatic reconnect. If Packet Tracer closes mid-session, the PuTTY
  session stays open, the bridge says it is waiting, and it reconnects on
  its own when Packet Tracer is back. Commands typed while disconnected
  are queued and sent after reconnect, in order. A command that was being
  sent when the connection dropped is not resent.
- Connecting PuTTY before Packet Tracer is open no longer hangs. PuTTY
  shows a waiting message and connects once Packet Tracer and the topology
  are open.
- A wrong APP_KEY is reported in PuTTY and stays on screen until Enter
  is pressed, instead of retrying forever or closing before the message
  can be read. Every session end is logged in the bridge window with
  its reason.
- The --More-- pager leaves no marker behind. The real marker chunk is
  " --More-- " and the next chunk after Space is a lone newline, which
  the old cleanup missed. The marker line is now erased when the next
  page prints. Space pages, Enter shows one more line, q quits.
- Arrow up and down recall earlier commands. Ctrl+P and Ctrl+N do the
  same. The line being typed is kept when you browse history and come
  back down.
- Tab completes the command. The bridge asks Packet Tracer itself, so
  completion matches the device and the current mode. Ambiguous or
  invalid text stays as typed and the terminal bell rings.
- ? shows IOS help for the typed text, then restores the line.
- Left, right, Home, End, Backspace and Delete edit the line in place.
  Ctrl+A, Ctrl+E, Ctrl+U, Ctrl+K and Ctrl+W work as in IOS.
- Ctrl+C interrupts and Ctrl+Z leaves configuration mode. A syslog line
  after the prompt, for example after Ctrl+Z, redraws the prompt.
- Exit logs the console out like IOS. At Press RETURN to get started,
  Enter wakes the console back to the user prompt, and a command typed
  at the logout screen runs once the prompt is back.
- Clear error messages when the config file is unreadable or the port is
  already in use, instead of a traceback. The bridge also answers
  --version, and the setup script writes the matching version.

Set PuTTY local echo to Force off and local line editing to Force off.
The bridge echoes what you type, like a real console.

## Tested

- 61 tests pass without Packet Tracer. Thirteen of them drive the bridge
  through a headless PuTTY harness: a fake IOS plus a terminal emulator
  with scrollback, asserting on the final screen for paging with no
  --More-- left, enable, exit logout with Press RETURN, configure terminal and
  Ctrl+Z, arrow history, Tab completion, ? help, backspace and
  mid-line insert, Ctrl+C, and disconnect with queued commands.
- The pager marker can be split over output chunks at any point,
  including " --" plus "More-- ". The partial marker is held until the
  next chunk decides it, so Space always pages.
- The bridge echoes typed characters itself. PuTTY local echo raced
  the bridge corrections, so mid-line edits showed the wrong line.
- Live on Windows with Cisco Packet Tracer 9.0.1 and Router0, on a test
  port so the running session was not disturbed: Tab completed "sh" to
  "show ", arrow up recalled "show clock" and Enter ran it again, ?
  showed help and restored the line, Backspace and mid-line insert
  edited correctly, enable, configure terminal, Ctrl+Z and disable
  tracked the prompt, and show version paged in two Space presses with
  no --More-- left on screen and a clean prompt at the end.
- Closing and reopening the real Packet Tracer mid-session was tested
  by the user: the PuTTY session stayed open and reconnected on its own.
- The release zip contains setup.bat and start_chasertty.bat, no config
  and no secret. Setup writes the uppercase KEY tag and version 0.1.3,
  covered by unit tests.

## Not tested yet

- The bridge-echo build in a real PuTTY window. The headless harness
  covers the screen, a GUI check with local echo Force off is still
  owed before publishing.
- Switches, PC command prompts, and other Packet Tracer versions.
- Multiple simultaneous PuTTY sessions on one device.

## Quick start

1. Double-click setup.bat, or run python tools/setup.py.
2. Register extensions/chasertty.pta under Extensions, IPC, Configure Apps.
   If you registered an older ExApp before, remove it first, then add the
   new one. Do not run setup again after registering, each setup run makes
   a new key.
3. Open your topology in Packet Tracer.
4. Run start_chasertty.bat.
5. Open PuTTY with connection type Raw, host 127.0.0.1, port 2323.

See README.md for full steps.

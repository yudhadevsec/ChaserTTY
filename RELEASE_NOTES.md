# ChaserTTY v0.1.3

Stability release. No new features and no device behavior change, only
reconnect and pager fixes before the v0.2.0 device picker work.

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
- The --More-- pager works from PuTTY. Space on an empty line is forwarded
  at once, before it was held until Enter and the page never advanced.
- Pager cleanup is stronger. A marker split over two output chunks, a
  marker glued to the first word of the next page, and the marker left on
  screen from the previous page are all cleaned up. The trailing marker
  still shows, it tells you to press Space.
- Clear error messages when the config file is unreadable or the port is
  already in use, instead of a traceback. The bridge also answers
  --version, and the setup script writes the matching version.

## Tested

- 35 unit tests pass without Packet Tracer, including reconnect tests
  against a fake PTMP server: Packet Tracer closes and returns, PuTTY
  connects before Packet Tracer, a wrong key stays on screen until
  Enter, and the session end reason is logged.
- Live on Windows with Cisco Packet Tracer 9.0.1 and Router0, on a test
  port so the running session was not disturbed: show version paged with
  two Space presses and the help listing with one, no pager leftovers, and
  both ended on a clean Router# prompt.
- The release zip was unpacked fresh, setup generated the uppercase KEY
  tag and version 0.1.3, and the bridge from the zip ran and showed the
  waiting message with Packet Tracer closed.

## Not tested yet

- Closing and reopening the real Packet Tracer mid-session. Reconnect is
  proven against the fake PTMP server, the live close test is left for the
  user so an unsaved topology is never at risk.
- Switches, PC command prompts, and other Packet Tracer versions.
- Tab completion, arrow-key history, and multiple simultaneous PuTTY
  sessions.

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

# ChaserTTY v0.1.2

Fix release for bugs found while testing v0.1.1 on a real machine.
If you downloaded v0.1.1, use this version instead. The v0.1.1 tag is
left as published, so the fix ships as v0.1.2.

## Fixed

- Authentication failed for every v0.1.1 download. The setup script wrote
  the ExApp key with a lowercase XML tag, and Packet Tracer only reads
  the uppercase tag. Setup now writes the correct tag. This was verified
  on the test machine: after the fix and one ExApp re-registration, PuTTY
  connected to Router0 and commands worked.
- setup.bat was missing from the v0.1.1 release zip. The release workflow
  now includes it, so the zip matches the setup steps in the README.
- Pager leftovers are cleaned up. After --More-- paging, the next page no
  longer starts with a stray marker glued to the first line. A trailing
  marker is kept, since it tells you to press Space.

## Tested

- 23 unit tests pass without Packet Tracer, including new tests that guard
  the uppercase key tag, the release zip contents, and pager cleanup.
- The key tag fix was proven live on Windows with Cisco Packet Tracer
  9.0.1 and Router0: show clock, show ip interface brief, and the help
  listing with --More-- paging all worked from PuTTY.
- The pager cleanup itself is covered by unit tests. It has not been
  re-verified live in PuTTY yet.

## Not tested yet

- Switches, PC command prompts, and other Packet Tracer versions.
- Tab completion, arrow-key history, multiple simultaneous PuTTY sessions,
  and automatic reconnect.

## Quick start

1. Double-click setup.bat, or run python tools/setup.py.
2. Register extensions/chasertty.pta under Extensions, IPC, Configure Apps.
   If you registered the v0.1.1 ExApp before, remove it first, then add the
   new one. Do not run setup again after registering, each setup run makes
   a new key.
3. Open your topology in Packet Tracer.
4. Run start_chasertty.bat.
5. Open PuTTY with connection type Raw, host 127.0.0.1, port 2323.

See README.md for full steps.

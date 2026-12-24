# ChaserTTY v0.2.1

Patch release from real console testing. Set PuTTY local echo to
Force off and local line editing to Force off before you connect.
The bridge echoes what you type, like a real console.

## Fixed

- Interactive prompts accept typing. `conf` asks
  `Configuring from terminal, memory, or network [terminal]?` and
  Enter now picks terminal, like a real console. The same applies
  to other questions with a bracket default.
- Passwords are never echoed. At a banner `Password:` prompt the
  typed characters stay off screen and out of command history.
- Ctrl+] returns to the device menu from any state: pager, running
  command, question prompt, and `Password:` prompt. Typing `exit`
  at `Password:` is just a wrong password and loops Bad passwords;
  Ctrl+] is the way out, and the connect banner says so. Coming
  back to a device still at `Password:` restores that prompt with
  echo still off.

Everything from v0.2.0 stays: device menu, exit twice to the menu,
automatic reconnect, clean --More-- pager, arrow-key history, Tab
completion and ? help from Packet Tracer, Ctrl+Shift+6 then x.

## Tested

- 84 tests pass without Packet Tracer. New headless PuTTY scenarios:
  conf question prompt with Enter, banner password with no echo and
  no history, Bad passwords loop escaped with Ctrl+], return to a
  device still at Password:, and Ctrl+] from pager and from a
  domain lookup. All v0.2.0 scenarios still pass.

## Not tested yet

- This patch in a real PuTTY window. The three bugs came from real
  testing; the fix is proven in the harness and waits for a retest.
- PC command prompts, other Packet Tracer versions, and multiple
  simultaneous PuTTY sessions.

## Quick start

1. Upgrading from v0.2.0 in the same folder: unzip over it, do not
   run setup again, your config and registered ExApp stay valid.
2. Fresh folder: double-click setup.bat, register
   extensions/chasertty.pta under Extensions, IPC, Configure Apps.
3. Open your topology, run start_chasertty.bat, connect PuTTY Raw
   127.0.0.1 port 2323 with local echo and line editing Force off,
   pick a device by number.

See README.md for full steps.

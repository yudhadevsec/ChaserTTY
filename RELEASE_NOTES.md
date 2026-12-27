# ChaserTTY v0.3.3

Python 3.13 shutdown fix. Set PuTTY local echo to Force off and
local line editing to Force off before you connect.

## Fixed

- The bridge no longer risks a fatal stdout-lock crash while the
  interpreter shuts down on Python 3.13. Session and reader
  threads are joined when a session ends instead of being left
  as abandoned daemons, and log lines are dropped once
  interpreter finalization has started. CI on Python 3.13 had
  all tests passing, then crashed during shutdown; the test
  harness now also closes and joins every session it opens.

# ChaserTTY v0.3.2

Tab completion fix. Set PuTTY local echo to Force off and local
line editing to Force off before you connect.

## Fixed

- Tab and ? in config mode no longer exit config mode. The
  completion query cleared the device line with Ctrl+C, and in
  Packet Tracer one Ctrl+C in config mode exits to privileged
  EXEC. The editor kept showing `(config)#` while the device sat
  at `#`, so the next Tab on a config-only command such as
  `security passwords min-length` did nothing and the mode looked
  like it jumped. The line is now cleared with Ctrl+U, a leftover
  help pager is quit with q, and the editor prompt follows the
  device prompt if it changed anyway. Captured live 2026-12-26.
- Tab waits for the prompt redraw instead of a fixed quiet gap,
  so a slow completion redraw under load is not cut off and
  reported as no completion.

# ChaserTTY v0.3.1

Physical console cable release. Set PuTTY local echo to Force off
and local line editing to Force off before you connect. The bridge
echoes what you type, like a real console.

## New

- Physical workspace detection: in Physical mode, a router or
  switch without a console cable from a PC shows
  `needs console cable` in the menu, next to `free` and `in use`.
  The check reads the workspace, the console port link, and
  power over IPC (`appWindow.isPhysicalMode`, `getConsole`,
  `getPort("Console")`, `getRemotePortName`, `getLink`,
  `getPower`).
- Default deny: configuration in Physical mode requires a
  console cable. A session opens only on positive proof of a
  console cable (the blue console cable, connection type 8108
  or rollover 8102) from a PC RS232 port to the device Console
  port, read over IPC with `getConnectionType`, `getPort1`,
  and `getPort2`. Straight-through, crossover, and every other
  cable type, a cable to Aux, FastEthernet, GigabitEthernet,
  Serial, or another Console port, no cable, and unknown IPC
  answers with no positive console proof are all marked
  `needs console cable` and refused. Live .pka QA 2026-12-26
  found the gap this closes: a green straight-through cable
  from PC-A RS232 to R1 Console reported type 8100 with the
  right endpoints and opened a session, because the old owner
  probe proved a PC was at the far end, not which cable.
- Console PC power: when the PC at the far end of the cable is
  powered off, the cabled device shows `console PC off` and
  picking it prints the power-on steps instead of opening a
  session. A device with no cable keeps showing
  `needs console cable`.
- In-session console guard: during a Physical session the cable
  is rechecked about once a second. Pulling it, moving it to
  another port or device, or powering the console PC off closes
  the session back to the menu with a clear message. Switching
  to Logical mid-session never closes anything.
- `--diagnose-console DEVICE` prints the raw IPC probe returns,
  power, and far-end PC for one device and exits, for the case
  where the cable is plugged in but the status still does not
  change.
- Picking a device that needs a console cable opens no session.
  It prints the exact steps instead: connect a console cable from
  a powered PC RS232 port to the device Console port in Physical
  mode, press `r` to refresh, then pick it again once it shows
  `free`. The same check guards the direct device ports.
  Plugging the cable in updates the menu on its own.
- Dialog guard: if a dialog question does not answer after you
  reply, initial configuration or setup, router or switch, the
  bridge prints the likely cause (console cable not connected in
  Physical mode, or the device powered off) and the way out,
  instead of hanging in silence. A Physical session that opens
  with no prompt and then says nothing gets the same message. Setup answers are forwarded
  unchanged, including questions ending in a plain colon, and a
  setup that keeps answering is never cut.
- `!broadcast` in Physical mode only targets devices with a
  proven console cable that are powered on. Devices with no
  cable, a wrong port, or no power are skipped and reported
  with the reason, never claimed as sent.

In the Logical workspace there is normally no console cable and
the CLI works over IPC, so nothing is blocked there. A fixed
`--device-index` is never blocked either.

Default deny limit: when IPC cannot prove a console cable in
Physical mode, for any reason including a generic error shape,
the device stays `needs console cable` until the cable type
and endpoints prove themselves. Logical mode is unaffected.

Everything from v0.3.0 stays: multi session console server, device
ports, lock and status, PC command prompts, transcript logs,
`!send`, `!broadcast`, dynamic menu, exit twice, automatic
reconnect, clean --More-- pager, arrow history, Tab and ? from
Packet Tracer, password never echoed.

## Tested

- Headless PuTTY scenarios: Physical menu marks a device without
  a console cable, picking it is refused with steps and no
  session opens, plugging the cable updates the menu and the
  device opens, broadcast skips it, a stuck initial dialog shows
  the cause and exit, an answered dialog shows no guard, and a
  Logical topology without a cable is not blocked.
- Live QA on Packet Tracer 9.0.1 Physical, 2026-12-26, then
  headless regression tests for every failure found: cable to
  Aux or Ethernet ports, cable pulled or moved mid-session,
  console PC powered off before and during a session, a green
  straight-through cable to the Console port refused, switch
  dialog not answering, and setup dialog answered yes, yes
  through host name, enable secret, and enable password to the
  EXEC prompt. A device left mid-dialog, for example at
  "Enter enable secret:", stays listed in the menu so the
  dialog can be finished through the menu. The console
  cable check also resumes after a Logical detour mid-session,
  so a cable removed there still closes the session back in
  Physical mode.
- Full test suite passes headless, 143 tests.

## Not tested yet

- Pulling a console cable from the Physical rack itself
  mid-session. Pipeline QA on 2026-12-26 proved Logical and
  Physical detection on a blank topology and on a .pka file,
  including wrong port, console PC off, cable removal, and
  mode flip with the menu open. Cable removal was done from
  the Logical view, then detected back in Physical mode.
- Other Packet Tracer versions.

## Quick start

1. Upgrading in the same folder: unzip over it, do not run setup
   again, your config and registered ExApp stay valid.
2. Fresh folder: double-click setup.bat, register
   extensions/chasertty.pta under Extensions, IPC, Configure Apps.
3. Open your topology, run start_chasertty.bat, connect PuTTY Raw
   127.0.0.1 port 2323 with local echo and line editing Force off,
   pick a device by number. In Physical mode, connect the console
   cable first when the menu says `needs console cable`.

See README.md for full steps.

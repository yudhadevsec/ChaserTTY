# ChaserTTY

PuTTY bridge for Cisco Packet Tracer CLI.

ChaserTTY lets you open the CLI of a simulated Packet Tracer device in PuTTY,
like a real console cable. You type IOS commands in PuTTY, they run on the
device inside Packet Tracer, and the output comes back to PuTTY.

Set PuTTY local echo to Force off and local line editing to Force off
before you connect. The bridge echoes what you type, like a real console.

## How it works

```text
PuTTY (Raw TCP 127.0.0.1:2323)
  -> ChaserTTY bridge (Python)
  -> PTMP / IPC (127.0.0.1:39000)
  -> Cisco Packet Tracer
  -> device CLI (ConsoleLine)
```

The bridge speaks Packet Tracer's PTMP text protocol, authenticates as a
registered external application, opens the device command line through the IPC
API, sends each line you type with `enterCommand`, and streams the
`outputWritten` events back to PuTTY. Line editing and history run in the
bridge. Tab completion and `?` help are sent to the device with `enterChar`,
captured, and drawn back into PuTTY, so the answers are Packet Tracer's own.

## Requirements

- Cisco Packet Tracer 9.0.1 (tested version)
- PuTTY
- Python 3.10 or newer

## Setup

1. Run the setup script once, or double-click `setup.bat`:

   ```bat
   python tools\setup.py
   ```

   It generates your local key, writes `config.local.json` and
   `extensions\chasertty.xml`, finds Packet Tracer's `meta.exe`, builds
   `extensions\chasertty.pta`, and prints the registration steps. The
   generated files are gitignored. Never commit them.

2. Register the ExApp in Packet Tracer: Extensions, IPC, Configure Apps, Add,
   then choose `extensions\chasertty.pta`. Keep the privileges it asks for:
   IPC, GET_NETWORK_INFO, MISC_GUI, CHANGE_NETWORK_INFO.

3. Open your topology in Packet Tracer and leave it open.

## Usage

Start the bridge:

```bat
start_chasertty.bat
```

Set PuTTY local echo to Force off and local line editing to Force off
(Terminal settings) before you connect. The bridge echoes what you type
and does the line editing, like a real console. Local echo races the
bridge corrections and the screen ends up showing a different line
than the one edited.

Then open PuTTY, set connection type to Raw, host `127.0.0.1`, port `2323`,
and click Open. The bridge lists the devices in your topology that have
a CLI, with name, model, session status, and device port. Type the
number and press Enter:

```text
Devices with a CLI:
  1. Router0 (2911) [free] port 2331
  2. Switch0 (2960) [free] port 2332
  3. PC0 (PC-PT) [free] port 2333
Select device (number, Enter; r refresh):
```

## Multi session console server

Open one PuTTY window per device and work on them at the same time,
like a real console server. Two ways in:

| Way | Port | Use |
| --- | --- | --- |
| Menu | 2323 | Pick a device by number, Ctrl+] returns here |
| Device port | 2331 + topology index | Opens that device directly |

The menu shows each device port. Direct ports cover topology
indexes 0-19 (ports 2331-2350); a device past that shows `menu
only` and opens from the menu. Save one PuTTY session per device
with its name and port, for example the device at index 0 on 2331.
A device port follows the topology index, so it stays the same
across bridge restarts while the topology order is unchanged.
Renaming a device does not shift its index or port. Adding or
removing devices can shift indexes; the menu always shows the
current port. Lock, history, and transcript identity follow the
device name, so a rename starts a fresh lock, history, and log
file, and the old log stays under the old name. Duplicate names
share one lock, history, and log; rename devices to keep them
apart.

Status in the menu is `free`, `in use`, `needs console cable`,
or `console PC off`.
One device takes one session: a second window is told the device
is in use and cannot take it over. The lock is not a password.
The bridge listens on `127.0.0.1` only, and any local program can
still connect.

In the Physical workspace, configuration requires a console
cable, default deny. A router or switch session opens only on
positive proof of a console cable (the blue console cable)
from a PC RS232 port to the device Console port. Every other
state shows `needs console cable` and picking it opens no
session: straight-through, crossover, and every other cable
type, a cable to Aux, FastEthernet, GigabitEthernet, Serial,
or another Console port, no cable, and unknown IPC answers
with no positive console proof. The bridge reads the workspace,
the cable type, and both link endpoints over IPC
(`appWindow.isPhysicalMode`, `getConsole`, `getPort("Console")`,
`getLink`, `getConnectionType`, `getPort1`, `getPort2`,
`getPower`). Live Packet Tracer 9.0.1 on 2026-12-26 proved why
the cable type matters: a green straight-through cable from
PC-A RS232 to R1 Console reported connection type 8100 with the
right endpoints and still opened a session under an owner-only
check, because the owner probe proves a PC is at the far end,
not which cable it used. Only console cable types 8108 and
rollover 8102 with Console and RS232 endpoints count now.
When the PC at the far end is powered off, the cabled device
shows `console PC off`; a device with no proven console cable
keeps showing `needs console cable`. Picking a marked device
prints the exact steps: connect a console cable from a powered
PC RS232 port to the device Console port in Physical mode,
press `r` to refresh, then pick it again once it shows `free`.
Plugging the cable in updates the menu on its own.

The check also runs during a Physical session, about once a
second. Pulling the cable, swapping it for a straight-through
or crossover cable, moving it to another port or device,
or powering the console PC off closes the session back to the
menu with a clear message, instead of letting the CLI keep
answering over IPC. A cable that stops
proving itself as a console cable closes the session too:
default deny has no unknown grace in Physical mode. In the Logical
workspace there is normally no console cable and the CLI works
over IPC, so nothing is blocked or closed there, including when
you switch from Physical to Logical mid-session.

If a dialog question does not answer after you reply, initial
configuration or setup, router or switch, the bridge says the
likely cause and the way out instead of hanging in silence.
The same guard covers a Physical session that opens with no
prompt at all and then says nothing. It
never cuts a setup that is still answering: every device output
clears the guard, and answers are forwarded unchanged, including
setup questions that end in a plain colon. If the cable is
plugged in but the status still does not change, run
`python src\chasertty_bridge.py --diagnose-console R1` (your
device name) once with Packet Tracer open; it prints the raw IPC
probe returns, power, and far-end PC, and starts no listener.

Known IPC limit: when every console probe fails with a generic
error shape the bridge does not recognise, it cannot tell a
plugged cable from a missing one, so it lets the session open
rather than block a working topology. The in-session guard
still closes it on firm evidence. Run `--diagnose-console` in
that state and the raw returns show exactly which probe shape
your Packet Tracer build gives.

Ctrl+] works per window and returns only that window to the menu.
Reconnect and the queued commands are per session too: closing
Packet Tracer queues each window on its own, and each reconnects to
its own device.

PC and laptop command prompts are listed too. They open with a black
background and light grey text, prompt `C:\>`, and run the simulated
PC commands. `ipconfig` and `ping` are proven live; other PC
commands depend on the simulated PC. This is the
Packet Tracer PC, never your Windows CMD. The black background
covers the whole window: after a resize or maximize it repaints
right away, no keypress needed. The text grid itself
follows your PuTTY Window setting (80x24 in the tested setup), so
long lines still wrap there. Colors reset when you return to the
menu. `exit` or Ctrl+] leaves the PC.

Every device session writes a transcript to `logs/` relative to
the working folder the bridge was started from, one file per
device per day, timestamped. Starting with `start_chasertty.bat`
makes that the bridge folder. Password prompt input is never
echoed, never enters history, and never reaches the log. Secret
values in commands, such as `enable secret ...` or a config file
line with a password, are redacted in the transcript and kept out
of history; the rest of each sent line is recorded. Treat the
logs as sensitive anyway.

Two bridge commands work inside a router or switch session:

- `!send C:\path\config.txt` sends the file line by line, waiting
  for the prompt after each line. It stops when device output
  matches an IOS error pattern (`% Invalid`, `% Incomplete`,
  `% Ambiguous`, `%Error`) and says so; other failures may not stop
  it. Ctrl+C stops it too. Blank lines and lines starting with
  `!` are skipped.
- `!broadcast show clock` asks first, listing the target devices.
  Type `yes` to send, anything else cancels. It only targets free
  routers and switches, never PCs, never a device waiting at a
  `Password:` prompt, and reports sent and skipped per device
  with the reason. In Physical mode a target must also have a
  proven console cable and be powered on; a device with no
  cable or no power is skipped and reported, never claimed as
  sent.
  Broadcast always asks for confirmation; there is no toggle to
  turn that off. The target list is frozen when it asks, so only
  the devices named in the confirmation can receive it.

The menu checks the topology on its own. Add or remove a device in
Packet Tracer while the menu is open and the list updates without
restarting anything. Enter on an empty line, or `r`, refreshes at
once. Fresh devices still at the initial configuration dialog are
listed too, including a device left mid-dialog at a question
such as "Enter enable secret:". Inside a device nothing is disturbed; changes show when
you return to the menu.

Press Ctrl+] inside a session to return to the device menu and pick
another device, without restarting the bridge or closing PuTTY. It
works from any prompt: the pager, a running command, a question such
as `Configuring from terminal, memory, or network [terminal]?`, and
the `Password:` prompt. At `Password:`, Ctrl+C returns to the menu
too, and a short hint says so. Typing `exit` there is a password
attempt, like a real console. Passwords are never echoed on screen
and never enter command history.
Exiting twice does the same: the first `exit` from `Router#` logs the
console out like a real console, Press RETURN lands back at `Router>`,
and `exit` from there returns to the device menu. Command history is
kept per device.

Order does not matter. If Packet Tracer is not open yet, PuTTY shows a
waiting message and connects on its own once Packet Tracer and your
topology are open. If Packet Tracer closes mid-session, the PuTTY session
stays open, commands you type are queued, and the bridge reconnects when
Packet Tracer is back.

Devices without a CLI are not listed, for example a power
distribution device. If listing ever fails on your Packet Tracer version,
`--device-index 1` skips the menu and opens that topology index
directly. The same fallback works with `"device_index": 1` in
`config.local.json`.

The CLI behaves like a real console:

- Arrow up and down, or Ctrl+P and Ctrl+N, recall earlier commands.
- Tab completes the command, answered by Packet Tracer itself.
- `?` shows IOS help for the typed text, then restores the line.
- Left, right, Home, End, Backspace and Delete edit the line.
  Ctrl+A, Ctrl+E, Ctrl+U, Ctrl+K and Ctrl+W work as in IOS.
- Ctrl+C interrupts, Ctrl+Z leaves configuration mode.
  Ctrl+Shift+6 then x aborts a domain lookup, as in IOS.
- The `--More--` pager takes Space for the next page, Enter for one more
  line, and q or Ctrl+C to quit. The marker is erased when the next
  page prints. Keys typed while output is running are ignored, except
  Ctrl+C and Ctrl+Shift+6.

## Limitations

This is an MVP. Known limits:

- One session per device. A second window cannot take over a device
  that is in use.
- Commands are sent line by line when you press Enter. Tab completion and
  `?` help ask Packet Tracer and take a fraction of a second.
- There is no installer yet. Setup is one script plus one ExApp registration
  in Packet Tracer.
- The bridge listens on `127.0.0.1` only, but any local program can connect
  without a password. Use it on your own machine.
- Tested on Packet Tracer 9.0.1 on Windows with routers, a switch,
  and a PC command prompt (ipconfig and ping proven live
  2026-12-24). Other Packet Tracer versions are not verified yet.

## Development

Run the unit tests (no Packet Tracer needed):

```bat
python -m unittest discover -s tests -v
```

`tools\client_test.py` is a manual socket test against a running bridge.

## License

Apache License 2.0. See [LICENSE](LICENSE).

ChaserTTY is an independent project. It is not affiliated with Cisco, NetAcad,
or PuTTY.

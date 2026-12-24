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
a CLI, with name and model. Type the number and press Enter:

```text
Devices with a CLI:
  1. Router0 (2911)
  2. Switch0 (2960)
Select device (number, Enter; r refresh):
```

The menu checks the topology on its own. Add or remove a device in
Packet Tracer while the menu is open and the list updates without
restarting anything. Enter on an empty line, or `r`, refreshes at
once. Fresh devices still at the initial configuration dialog are
listed too. Inside a device nothing is disturbed; changes show when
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

Devices without an IOS CLI are not listed, for example a power
distribution device. PC command prompts are not supported yet and are
skipped too. If listing ever fails on your Packet Tracer version,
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

- One device at a time per PuTTY session. Ctrl+] or exit twice
  switches device.
- Commands are sent line by line when you press Enter. Tab completion and
  `?` help ask Packet Tracer and take a fraction of a second.
- There is no installer yet. Setup is one script plus one ExApp registration
  in Packet Tracer.
- The bridge listens on `127.0.0.1` only, but any local program can connect
  without a password. Use it on your own machine.
- Tested on Packet Tracer 9.0.1 on Windows with routers and a switch.
  PC command prompts and other Packet Tracer versions are not verified
  yet.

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

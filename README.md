# ChaserTTY

PuTTY bridge for Cisco Packet Tracer CLI.

ChaserTTY lets you open the CLI of a simulated Packet Tracer device in PuTTY,
like a real console cable. You type IOS commands in PuTTY, they run on the
device inside Packet Tracer, and the output comes back to PuTTY.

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

or directly:

```bat
python src\chasertty_bridge.py --device-index 1 --port 2323
```

Then open PuTTY, set connection type to Raw, host `127.0.0.1`, port `2323`,
and click Open. You should see the device prompt, for example `Router#`.
Set PuTTY local echo to Force off and local line editing to Force off
(Terminal settings). The bridge echoes what you type and does the line
editing, like a real console. Local echo races the bridge corrections
and the screen ends up showing a different line than the one edited.

Order does not matter. If Packet Tracer is not open yet, PuTTY shows a
waiting message and connects on its own once Packet Tracer and your
topology are open. If Packet Tracer closes mid-session, the PuTTY session
stays open, commands you type are queued, and the bridge reconnects when
Packet Tracer is back.

`--device-index` selects the device by its index in the topology. In the test
lab, index 0 was a power distribution device and index 1 was Router0.

The CLI behaves like a real console:

- Arrow up and down, or Ctrl+P and Ctrl+N, recall earlier commands.
- Tab completes the command, answered by Packet Tracer itself.
- `?` shows IOS help for the typed text, then restores the line.
- Left, right, Home, End, Backspace and Delete edit the line.
  Ctrl+A, Ctrl+E, Ctrl+U, Ctrl+K and Ctrl+W work as in IOS.
- Ctrl+C interrupts, Ctrl+Z leaves configuration mode.
- The `--More--` pager takes Space for the next page, Enter for one more
  line, and q to quit. The marker is erased when the next page prints.

## Limitations

This is an MVP. Known limits:

- One device at a time, chosen by index. There is no device picker yet.
- Commands are sent line by line when you press Enter. Tab completion and
  `?` help ask Packet Tracer and take a fraction of a second.
- There is no installer yet. Setup is one script plus one ExApp registration
  in Packet Tracer.
- The bridge listens on `127.0.0.1` only, but any local program can connect
  without a password. Use it on your own machine.
- Tested on Packet Tracer 9.0.1 on Windows with a router. Switches, PC command
  prompts, and other Packet Tracer versions are not verified yet.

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

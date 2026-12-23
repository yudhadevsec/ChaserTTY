"""ChaserTTY bridge: PuTTY Raw TCP 127.0.0.1:2323 -> PTMP/IPC -> Packet Tracer CLI.

Usage:
    python src/chasertty_bridge.py [--device-index 1] [--port 2323]

Then connect PuTTY with connection type Raw, host 127.0.0.1, port 2323.

APP_ID and APP_KEY are read from a local config file (config.local.json in the
repository root, or the path in CHASERTTY_CONFIG). Run tools/setup.py once to
generate that file. The config file is gitignored and must never be committed.
"""
import argparse
import collections
import json
import queue
import re
import os
import socket
import sys
import threading
import time
import uuid

__version__ = "0.1.3"

PT_HOST, PT_PORT = "127.0.0.1", 39000
ENC = "utf-8"
DEFAULT_APP_ID = "net.chasertty.bridge"


class AuthError(RuntimeError):
    """Packet Tracer rejected the APP_KEY. Retrying cannot fix this."""


def load_config():
    """Return (app_id, app_key) from the local config file or environment."""
    app_id = os.environ.get("CHASERTTY_APP_ID", DEFAULT_APP_ID)
    app_key = os.environ.get("CHASERTTY_APP_KEY", "")
    if app_key:
        return app_id, app_key
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.environ.get("CHASERTTY_CONFIG", ""),
        os.path.join(os.path.dirname(here), "config.local.json"),
        os.path.join(os.getcwd(), "config.local.json"),
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            with open(path, encoding=ENC) as fh:
                data = json.load(fh)
            return data.get("app_id", app_id), data.get("app_key", "")
    return app_id, ""


def _send(sock, fields):
    payload = b"".join(str(f).encode(ENC) + b"\0" for f in fields)
    sock.sendall(str(len(payload)).encode() + b"\0" + payload)


def encode_frame(fields):
    """Encode one PTMP text frame. Split out for unit tests."""
    payload = b"".join(str(f).encode(ENC) + b"\0" for f in fields)
    return str(len(payload)).encode() + b"\0" + payload


def decode_payload(payload):
    """Decode a PTMP payload into its NUL-separated fields."""
    parts = payload.decode(ENC, errors="replace").split("\0")
    if parts and parts[-1] == "":
        parts.pop()
    return parts

PROMPT_RE = re.compile(r"^[A-Za-z0-9_.-]+(?:\([^)]*\))?[#>]$")


class OutputFilter:
    """Clean Packet Tracer output for a PuTTY Raw session.

    PuTTY echoes typed characters locally, and Packet Tracer echoes the
    submitted command again in outputWritten, so commands appeared twice.
    After --More-- paging the prompt can also be written twice. This filter
    drops the echoed command line and a repeated prompt that directly
    follows the same prompt.
    """

    def __init__(self):
        self._echo = None      # command whose echo line should be dropped
        self._pending = ""     # partial text held while matching the echo
        self._last_prompt = "" # last prompt emitted at the end of output
        self._awaiting = False # a command was sent since the last prompt
        self._pager_pending = ""  # partial --More-- marker split over chunks
        self._more_shown = False  # last output ended with the pager marker

    def expect_echo(self, command):
        self._echo = command.strip() or None
        self._pending = ""
        self._awaiting = True

    def feed(self, text):
        if self._echo:
            text = self._pending + text
            self._pending = ""
            stripped = text.lstrip("\r\n")
            # Echo arrives as "command\n", sometimes "promptcommand\n".
            for sep in ("\r\n", "\n", "\r"):
                if sep in stripped:
                    first, rest = stripped.split(sep, 1)
                    if first.strip() == self._echo or first.strip().endswith(self._echo):
                        text = rest
                        self._echo = None
                    break
            else:
                # No full line yet. Hold it if it could still be the echo.
                if self._echo.startswith(stripped.strip()) or stripped.strip().endswith(self._echo[:len(stripped.strip())]):
                    self._pending = text
                    return ""
                self._echo = None
            if self._echo and text:
                # First line was not the echo; keep the text as is.
                self._echo = None
        return self._clean_pager(text)

    def _clean_pager(self, text):
        # Pager leftovers: after Space, Packet Tracer prefixes the next
        # page with the --More-- marker, e.g. "--More-- resume",
        # "--More--\nrmdir", or the marker glued to the first word. Drop
        # the marker when real output follows it. A trailing marker is
        # kept, it tells the user to press Space. Only a marker at the
        # start of a line counts, so banner text is left alone.
        text = self._pager_pending + text
        self._pager_pending = ""
        # The marker can be split over two outputWritten chunks. Hold a
        # trailing partial marker until the next chunk decides it.
        match = re.search(r"(?:^|[\r\n])(--M(?:o(?:r(?:e(?:-(?:-)?)?)?)?)?)$", text)
        if match:
            self._pager_pending = match.group(1)
            text = text[:match.start(1)]
            if not text:
                return ""
        # Erase sequence some consoles send after the marker: backspaces
        # and spaces that wipe it, then a carriage return.
        text = re.sub(r"(^|[\r\n])--More--(?:\x08+[ ]*)+\r?", r"\1", text)
        text = re.sub(r"(^|[\r\n])--More--[ \t]+(?=\S)", r"\1", text)
        text = re.sub(r"(^|[\r\n])--More--[ \t]*\r?\n(?=\S)", r"\1", text)
        text = re.sub(r"(^|[\r\n])--More--(?=\S)", r"\1", text)
        text = self._dedupe_prompt(text)
        if self._more_shown and text.strip():
            # The marker from the previous page is still on screen. Wipe
            # its line before the next page starts.
            text = "\r        \r" + text.lstrip("\r\n")
        self._more_shown = bool(re.search(r"--More--[ \t]*$", text))
        return text

    def _dedupe_prompt(self, text):
        if not text:
            return text
        # Collapse "Router#\n\nRouter#" and "Router#Router#" at line ends.
        text = re.sub(r"([A-Za-z0-9_.-]+(?:\([^)]*\))?[#>])[ \t]*(?:\r?\n[ \t]*){1,3}\1(?=$|\r|\n)",
                      r"\1", text)
        stripped = text.strip()
        if PROMPT_RE.match(stripped):
            if stripped == self._last_prompt and not self._awaiting:
                return ""
            self._last_prompt = stripped
            self._awaiting = False
            return text
        if not stripped:
            return text
        tail = text.rstrip("\r\n").rsplit("\n", 1)[-1].strip()
        if PROMPT_RE.match(tail):
            self._last_prompt = tail
            self._awaiting = False
        return text


def parse_input(buf, data):
    """Split PuTTY input into actions.

    Returns (remaining_buf, actions) where actions are ("command", text),
    ("space", ""), ("ctrl_c", "") or ("ctrl_z", ""). Control bytes are handled at once
    instead of being glued onto the next command line, which used to
    corrupt the session.
    """
    buf += data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    actions = []
    current = bytearray()
    # Rebuild from buf so partial lines from earlier reads are kept.
    for byte in buf:
        if byte == 0x03:  # Ctrl+C: discard the partial line
            current.clear()
            actions.append(("ctrl_c", ""))
        elif byte == 0x1A:  # Ctrl+Z
            current.clear()
            actions.append(("ctrl_z", ""))
        elif byte == 0x0A:
            actions.append(("command", current.decode(ENC, errors="replace").strip("\x00")))
            current.clear()
        elif byte in (0x08, 0x7F):  # Backspace / Delete
            if current:
                current.pop()
        elif byte == 0x20 and not current:
            # Space on an empty line is the pager key. Forward it at once,
            # holding it until Enter meant --More-- never advanced.
            actions.append(("space", ""))
        elif byte == 0x09:  # Tab: keep, IOS may complete on submit
            current.append(byte)
        elif byte >= 0x20:
            current.append(byte)
        # Other control bytes are ignored.
    return bytes(current), actions


class PTMP:
    """Minimal PTMP text-encoding client for Packet Tracer IPC."""

    def __init__(self, app_id, app_key, host=PT_HOST, port=PT_PORT):
        self.app_id = app_id
        self.app_key = app_key
        self.sock = socket.create_connection((host, port), timeout=15)
        self.buf = b""
        self.mid = 1
        self.lock = threading.Lock()
        self.on_output = None  # callback(str) for TerminalLine outputWritten
        self.pending = {}  # msg_id -> [event, result_parts]
        self.reader_started = False
        self.send_lock = threading.Lock()
        self.closed = threading.Event()

    def _send(self, fields):
        # The reader thread answers keep-alives while the session thread
        # sends calls. Lock so two frames never interleave on the wire.
        with self.send_lock:
            self.sock.sendall(encode_frame(fields))

    def close(self):
        self.closed.set()
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass

    def _frame(self):
        while b"\0" not in self.buf:
            data = self.sock.recv(65536)
            if not data:
                raise EOFError("Packet Tracer closed the connection")
            self.buf += data
        head, self.buf = self.buf.split(b"\0", 1)
        length = int(head)
        while len(self.buf) < length:
            data = self.sock.recv(65536)
            if not data:
                raise EOFError("Packet Tracer closed the connection")
            self.buf += data
        payload, self.buf = self.buf[:length], self.buf[length:]
        return decode_payload(payload)

    def _dispatch(self, parts):
        kind = parts[0]
        if kind in ("101", "102"):
            slot = self.pending.pop(int(parts[1]), None)
            if slot:
                slot[1] = parts
                slot[0].set()
        elif kind == "103" and len(parts) > 6 and parts[4] == "outputWritten":
            if self.on_output:
                self.on_output(parts[6])
        elif kind == "6":  # keep-alive
            self._send([6])

    def _reader(self):
        try:
            while True:
                self._dispatch(self._frame())
        except Exception:
            pass
        finally:
            # Wake every waiting call and tell the session loop at once,
            # instead of leaving PuTTY hanging until the next command.
            self.closed.set()
            for slot in list(self.pending.values()):
                slot[0].set()
            self.pending.clear()

    def start_reader(self):
        if not self.reader_started:
            self.reader_started = True
            self.sock.settimeout(None)
            threading.Thread(target=self._reader, daemon=True).start()

    def connect(self):
        self._send([0, "PTMP", "1", "{" + str(uuid.uuid4()) + "}",
                          "1", "1", "1", "1", time.strftime("%Y%m%d%H%M%S"),
                          "60", ":PTVER8.0.0.0000"])
        reply = self._frame()
        if not reply or len(reply) < 2 or reply[1] != "PTMP":
            raise RuntimeError(f"PTMP negotiation failed: {reply!r}")
        self._send([2, self.app_id])
        self._frame()  # auth challenge
        self._send([4, self.app_id, self.app_key, ""])
        status = self._frame()
        if len(status) < 2 or status[1].lower() != "true":
            raise AuthError("PTMP authentication failed. The registered "
                               "ExApp key does not match config.local.json. "
                               "Remove the old ExApp in Packet Tracer "
                               "(Extensions, IPC, Configure Apps), register "
                               "extensions/chasertty.pta from this same "
                               "folder, then reconnect. If you just ran "
                               "setup in a new folder, close any old bridge "
                               "window first, it still holds the port with "
                               "the old key.")

    def call(self, chain):
        """chain: list of (method, [(type_code, value), ...]). Returns value fields."""
        if self.closed.is_set():
            raise EOFError("Packet Tracer closed the connection")
        with self.lock:
            mid = self.mid
            self.mid += 1
            fields = [100, mid]
            for name, args in chain:
                fields.append(name)
                for type_code, value in args:
                    fields += [type_code, value]
                fields.append(0)
            slot = [threading.Event(), None]
            self.pending[mid] = slot
            self._send(fields)
        if not slot[0].wait(30):
            self.pending.pop(mid, None)
            raise TimeoutError("IPC call timed out")
        parts = slot[1]
        if parts is None:
            raise EOFError("Packet Tracer closed the connection")
        if parts[0] == "101":
            raise RuntimeError(f"IPC error: {parts[2:]}")
        return parts[2:]

    def subscribe_output(self, class_name, object_uuid):
        self._send([104, class_name, object_uuid, "outputWritten", "true"])


def device_line(index):
    return [("network", []), ("getDeviceAt", [(4, index)]), ("getCommandLine", [])]


def _open_device(pt, device_index, out_filter):
    """Authenticate, subscribe to output, return (name, prompt, line)."""
    pt.connect()
    pt.start_reader()
    line = device_line(device_index)
    name = pt.call([("network", []), ("getDeviceAt", [(4, device_index)]),
                    ("getName", [])])[-1]
    if not name:
        raise RuntimeError(f"no device at index {device_index} yet")
    prompt = pt.call(line + [("getPrompt", [])])[-1]
    line_uuid = pt.call(line + [("getObjectUuid", [])])[-1]
    pt.subscribe_output("TerminalLine", line_uuid)
    return name, prompt, line


def handle_client(client, device_index, app_id, app_key,
                  pt_host=PT_HOST, pt_port=PT_PORT,
                  reconnect_delay=1.0, max_delay=5.0,
                  error_hold=120.0):
    """Serve one PuTTY session, reconnecting to Packet Tracer as needed.

    Closing Packet Tracer, or connecting PuTTY before it is open, no
    longer kills the session. The bridge keeps the PuTTY connection,
    says what it is waiting for, and reconnects on its own when Packet
    Tracer is back. Commands typed while disconnected are queued and
    sent after reconnect, in order. A command that was being sent when
    the connection dropped is not resent, so a config command can never
    run twice. A wrong APP_KEY is reported and the session ends, since
    retrying cannot fix it. A fatal error stays on screen until Enter
    is pressed, because PuTTY closes its window on a clean exit and
    the message would never be read. Every session end is logged with
    its reason.
    """
    actions = queue.Queue(maxsize=200)
    client_dead = threading.Event()
    send_lock = threading.Lock()
    end_reason = "PuTTY disconnected"

    def log(message):
        print(f"[ChaserTTY] {message}", flush=True)

    def send_client(text):
        with send_lock:
            client.sendall(text.encode(ENC))

    def safe_send(text):
        """Send to PuTTY, log instead of raising when it is already gone."""
        try:
            send_client(text)
            return True
        except OSError as exc:
            log(f"could not send to PuTTY: {exc}")
            client_dead.set()
            return False

    def hold_error(message):
        """Show a fatal error and keep the session open until Enter.

        Closing at once hides the message: PuTTY exits cleanly and its
        window closes before the text can be read.
        """
        log(f"client error: {message}")
        if not safe_send(f"\r\n[ChaserTTY error] {message}\r\n"
                         "Press Enter to close this session.\r\n"):
            return
        deadline = time.monotonic() + error_hold
        while not client_dead.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            try:
                action = actions.get(timeout=min(remaining, 0.25))
            except queue.Empty:
                continue
            if action is None:
                return
            if action[0] == "command":
                return

    def read_client():
        buf = b""
        try:
            while True:
                data = client.recv(4096)
                if not data:
                    break
                buf, parsed = parse_input(buf, data)
                for action in parsed:
                    actions.put(action)
        except OSError:
            pass
        finally:
            client_dead.set()
            actions.put(None)

    threading.Thread(target=read_client, daemon=True).start()
    queued = collections.deque()

    def next_action(timeout):
        if queued:
            return queued.popleft()
        try:
            return actions.get(timeout=timeout)
        except queue.Empty:
            return "timeout"

    def wait_retry(delay):
        """Wait out a reconnect delay. False when PuTTY has gone away."""
        deadline = time.monotonic() + delay
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return not client_dead.is_set()
            try:
                action = actions.get(timeout=min(remaining, 0.25))
            except queue.Empty:
                continue
            if action is None:
                return False
            queued.append(action)

    pt = None
    delay = reconnect_delay
    ever_connected = False
    waiting_announced = False
    last_wait_reason = ""
    try:
        while not client_dead.is_set():
            out_filter = OutputFilter()

            def forward(text, out_filter=out_filter):
                cleaned = out_filter.feed(text)
                if not cleaned:
                    return
                try:
                    send_client(cleaned.replace("\r\n", "\n")
                                .replace("\n", "\r\n"))
                except OSError as exc:
                    log(f"could not send output to PuTTY: {exc}")
                    client_dead.set()

            try:
                pt = PTMP(app_id, app_key, host=pt_host, port=pt_port)
                # Set before subscribing so no output is lost in between.
                pt.on_output = forward
                name, prompt, line = _open_device(pt, device_index, out_filter)
            except AuthError as exc:
                end_reason = f"authentication failed: {exc}"
                hold_error(str(exc))
                return
            except Exception as exc:  # noqa: BLE001
                if pt is not None:
                    pt.close()
                    pt = None
                if str(exc) != last_wait_reason:
                    # Log every new reason, not only the first one, so a
                    # session that never connects still says why.
                    log(f"waiting for Packet Tracer: {exc}")
                    last_wait_reason = str(exc)
                if not waiting_announced:
                    if ever_connected:
                        safe_send("\r\n[ChaserTTY] Packet Tracer disconnected. "
                                  "Waiting to reconnect. Commands you type "
                                  "now are queued.\r\n")
                    else:
                        safe_send("[ChaserTTY] Waiting for Packet Tracer. "
                                  "Open Packet Tracer and your topology, "
                                  "this session connects on its own.\r\n")
                    waiting_announced = True
                if not wait_retry(delay):
                    end_reason = ("PuTTY disconnected while waiting "
                                  "for Packet Tracer")
                    return
                delay = min(delay * 2, max_delay)
                continue

            delay = reconnect_delay
            waiting_announced = False
            last_wait_reason = ""
            verb = "reconnected to" if ever_connected else "connected to"
            if not safe_send(f"ChaserTTY {__version__} {verb} {name} "
                             "(Packet Tracer IPC)\r\n"):
                end_reason = "PuTTY disconnected before the banner"
                return
            if prompt:
                safe_send(prompt)
            ever_connected = True
            log(f"{verb} {name}")

            while not client_dead.is_set() and not pt.closed.is_set():
                action = next_action(0.25)
                if action is None:
                    return
                if action == "timeout":
                    continue
                kind, command = action
                try:
                    if kind == "command":
                        out_filter.expect_echo(command)
                        # Type code 8 (string) is required; 9 is rejected.
                        pt.call(line + [("enterCommand", [(8, command)])])
                    elif kind == "space":
                        try:
                            pt.call(line + [("enterChar", [(1, 32), (4, 0)])])
                        except EOFError:
                            raise
                        except Exception:
                            pt.call(line + [("enterCommand", [(8, " ")])])
                    elif kind in ("ctrl_c", "ctrl_z"):
                        # enterChar(byte, SpecialChar): byte type code 1,
                        # enum type code 4. Verified on Packet Tracer 9.0.1.
                        code = 3 if kind == "ctrl_c" else 26
                        out_filter.expect_echo("")
                        try:
                            pt.call(line + [("enterChar", [(1, code), (4, 0)])])
                        except EOFError:
                            raise
                        except Exception:
                            fallback = "" if kind == "ctrl_c" else "end"
                            pt.call(line + [("enterCommand", [(8, fallback)])])
                except Exception as exc:  # noqa: BLE001
                    log(f"connection lost: {exc}")
                    break
            if pt is not None:
                if pt.closed.is_set() and not client_dead.is_set():
                    log("Packet Tracer closed the IPC connection, "
                        "waiting to reconnect")
                pt.close()
                pt = None
    except Exception as exc:  # noqa: BLE001
        end_reason = f"unexpected error: {exc}"
        hold_error(f"Unexpected bridge error: {exc}")
    finally:
        if pt is not None:
            pt.close()
        # Shutdown before close: a plain close can leave the reader
        # thread blocked in recv and PuTTY never sees the session end.
        try:
            client.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            client.close()
        except OSError:
            pass
        log(f"session ended: {end_reason}")


def main(argv=None):
    parser = argparse.ArgumentParser(description="ChaserTTY Packet Tracer PuTTY bridge")
    parser.add_argument("--device-index", type=int, default=1,
                        help="device index in the topology (Router0 is 1 in the test lab)")
    parser.add_argument("--port", type=int, default=2323)
    parser.add_argument("--version", action="version",
                        version=f"ChaserTTY {__version__}")
    args = parser.parse_args(argv)

    try:
        app_id, app_key = load_config()
    except (OSError, ValueError) as exc:
        sys.exit(f"[ChaserTTY] Could not read the config file: {exc}. "
                 "Run: python tools/setup.py --force")
    if not app_key:
        sys.exit("[ChaserTTY] No APP_KEY found. Run: python tools/setup.py")

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        server.bind(("127.0.0.1", args.port))
    except OSError as exc:
        sys.exit(f"[ChaserTTY] Cannot listen on 127.0.0.1:{args.port}: {exc}. "
                 "An older bridge window is probably still running and "
                 "holds the port with its old key. Close it first, then "
                 "run start_chasertty.bat from the same folder as setup.")
    server.listen(5)
    print(f"[ChaserTTY] listening on 127.0.0.1:{args.port} -> device index {args.device_index}",
          flush=True)
    print("[ChaserTTY] PuTTY: Raw, 127.0.0.1, port "
          f"{args.port}. Ctrl+C to stop.", flush=True)
    try:
        while True:
            client, addr = server.accept()
            print(f"[ChaserTTY] client {addr}", flush=True)
            threading.Thread(target=handle_client,
                             args=(client, args.device_index, app_id, app_key),
                             daemon=True).start()
    except KeyboardInterrupt:
        print("[ChaserTTY] stopped")


if __name__ == "__main__":
    main()

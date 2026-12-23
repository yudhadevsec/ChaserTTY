"""ChaserTTY bridge: PuTTY Raw TCP 127.0.0.1:2323 -> PTMP/IPC -> Packet Tracer CLI.

Usage:
    python src/chasertty_bridge.py [--device-index 1] [--port 2323]

Then connect PuTTY with connection type Raw, host 127.0.0.1, port 2323.

APP_ID and APP_KEY are read from a local config file (config.local.json in the
repository root, or the path in CHASERTTY_CONFIG). Run tools/setup.py once to
generate that file. The config file is gitignored and must never be committed.
"""
import argparse
import json
import re
import os
import socket
import sys
import threading
import time
import uuid

PT_HOST, PT_PORT = "127.0.0.1", 39000
ENC = "utf-8"
DEFAULT_APP_ID = "net.chasertty.bridge"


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
        # Pager leftovers: after Space, Packet Tracer prefixes the next
        # page with the --More-- marker, e.g. "--More-- resume" or
        # "--More--\nrmdir". Drop the marker when real output follows it.
        # A trailing marker is kept, it tells the user to press Space.
        text = re.sub(r"--More--[ \t]+(?=\S)", "", text)
        text = re.sub(r"--More--[ \t]*\r?\n(?=\S)", "", text)
        return self._dedupe_prompt(text)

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
    ("ctrl_c", "") or ("ctrl_z", ""). Control bytes are handled at once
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
            _send(self.sock, [6])

    def _reader(self):
        try:
            while True:
                self._dispatch(self._frame())
        except Exception:
            for slot in self.pending.values():
                slot[0].set()
            self.pending.clear()

    def start_reader(self):
        if not self.reader_started:
            self.reader_started = True
            self.sock.settimeout(None)
            threading.Thread(target=self._reader, daemon=True).start()

    def connect(self):
        _send(self.sock, [0, "PTMP", "1", "{" + str(uuid.uuid4()) + "}",
                          "1", "1", "1", "1", time.strftime("%Y%m%d%H%M%S"),
                          "60", ":PTVER8.0.0.0000"])
        reply = self._frame()
        if not reply or len(reply) < 2 or reply[1] != "PTMP":
            raise RuntimeError(f"PTMP negotiation failed: {reply!r}")
        _send(self.sock, [2, self.app_id])
        self._frame()  # auth challenge
        _send(self.sock, [4, self.app_id, self.app_key, ""])
        status = self._frame()
        if len(status) < 2 or status[1].lower() != "true":
            raise RuntimeError("PTMP authentication failed. Check that the "
                               "APP_KEY in config.local.json matches the key "
                               "in the registered ExApp.")

    def call(self, chain):
        """chain: list of (method, [(type_code, value), ...]). Returns value fields."""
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
            _send(self.sock, fields)
        if not slot[0].wait(30):
            raise TimeoutError("IPC call timed out")
        parts = slot[1]
        if parts is None:
            raise EOFError("Packet Tracer closed the connection")
        if parts[0] == "101":
            raise RuntimeError(f"IPC error: {parts[2:]}")
        return parts[2:]

    def subscribe_output(self, class_name, object_uuid):
        _send(self.sock, [104, class_name, object_uuid, "outputWritten", "true"])


def device_line(index):
    return [("network", []), ("getDeviceAt", [(4, index)]), ("getCommandLine", [])]


def handle_client(client, device_index, app_id, app_key):
    pt = PTMP(app_id, app_key)
    try:
        pt.connect()
        pt.start_reader()
        line = device_line(device_index)
        name = pt.call([("network", []), ("getDeviceAt", [(4, device_index)]),
                        ("getName", [])])[-1]
        prompt = pt.call(line + [("getPrompt", [])])[-1]
        line_uuid = pt.call(line + [("getObjectUuid", [])])[-1]

        out_filter = OutputFilter()

        def forward(text):
            cleaned = out_filter.feed(text)
            if not cleaned:
                return
            try:
                client.sendall(cleaned.replace("\r\n", "\n").replace("\n", "\r\n").encode(ENC))
            except OSError:
                pass

        pt.on_output = forward
        pt.subscribe_output("TerminalLine", line_uuid)

        client.sendall(f"ChaserTTY bridge connected to {name} (Packet Tracer IPC)\r\n".encode())
        if prompt:
            client.sendall(prompt.encode())

        buf = b""
        while True:
            data = client.recv(4096)
            if not data:
                break
            buf, actions = parse_input(buf, data)
            for kind, command in actions:
                if kind == "command":
                    out_filter.expect_echo(command)
                    # Type code 8 (string) is required; 9 (QString) is rejected.
                    pt.call(line + [("enterCommand", [(8, command)])])
                elif kind in ("ctrl_c", "ctrl_z"):
                    # enterChar(byte, SpecialChar): byte type code 1, enum
                    # type code 4. Verified against Packet Tracer 9.0.1.
                    code = 3 if kind == "ctrl_c" else 26
                    out_filter.expect_echo("")
                    try:
                        pt.call(line + [("enterChar", [(1, code), (4, 0)])])
                    except Exception:
                        fallback = "" if kind == "ctrl_c" else "end"
                        pt.call(line + [("enterCommand", [(8, fallback)])])
    except Exception as exc:  # noqa: BLE001
        try:
            client.sendall(f"\r\n[ChaserTTY error] {exc}\r\n".encode())
        except OSError:
            pass
        print(f"[ChaserTTY] client error: {exc}", flush=True)
    finally:
        try:
            client.close()
        except OSError:
            pass
        try:
            pt.sock.close()
        except OSError:
            pass


def main(argv=None):
    parser = argparse.ArgumentParser(description="ChaserTTY Packet Tracer PuTTY bridge")
    parser.add_argument("--device-index", type=int, default=1,
                        help="device index in the topology (Router0 is 1 in the test lab)")
    parser.add_argument("--port", type=int, default=2323)
    args = parser.parse_args(argv)

    app_id, app_key = load_config()
    if not app_key:
        sys.exit("[ChaserTTY] No APP_KEY found. Run: python tools/setup.py")

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", args.port))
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

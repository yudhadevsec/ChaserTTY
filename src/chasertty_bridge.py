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

__version__ = "0.3.3"

_LOG_LOCK = threading.Lock()


def safe_log(message):
    """Write one bridge log line without racing interpreter shutdown.

    Session and reader threads are daemons. On Python 3.13 a daemon
    thread that prints while the interpreter is finalizing can hit a
    fatal stdout-lock error after the work itself has finished, which
    is how CI went red with all 144 tests passing. Drop the line once
    finalization has started, serialize writers so lines cannot
    interleave, and never let a closed stdout kill a session thread.
    """
    if sys.is_finalizing():
        return
    with _LOG_LOCK:
        if sys.is_finalizing():
            return
        try:
            print(f"[ChaserTTY] {message}", flush=True)
        except (OSError, RuntimeError, ValueError):
            pass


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
PC_PROMPT_RE = re.compile(r"^[A-Za-z]:\\[^>]*>$")
DEVICE_PORT_BASE = 2331  # topology index 0 -> port 2331, and so on
DEVICE_PORT_COUNT = 20  # direct ports cover topology indexes 0-19

# PC command prompt CMD look, resize-proof. Probed on real PuTTY
# 0.85, 2026-12-24: with a grey default background and the terminal
# size locked (LockSize=0 in the saved session), maximizing leaves
# the area outside the 80x24 grid grey, a black box in a grey
# window. OSC 4 palette and OSC 11 dynamic colour changes are
# ignored by that PuTTY, rectangle erase is unsupported, and the
# alternate screen loses its text on maximize. What does paint the
# whole window is erase-to-end-of-line starting at column 81 on
# every row: PuTTY fills from there to the window edge with the
# current background, even outside the grid. Erase below the cursor
# fills the area under the prompt the same way. So the re-assert
# below paints both when the PC prompt returns. While idle at the
# prompt the bridge polls the window size with CSI 18t, which real
# PuTTY Raw answers, and repaints as soon as the size changes, so
# a resize turns black in about one short poll interval with no
# keypress needed. A slow timer paint remains as fallback for a
# terminal that never answers. Trade-off, seen
# in the probe: a character sitting in column 80 of a full line is
# erased by the paint, so PC banner lines stay under 80 columns.
PC_BG_ON = ("\x1b]4;258;rgb:0000/0000/0000\x07"
            "\x1b]4;259;rgb:0000/0000/0000\x07"
            "\x1b]11;rgb:0000/0000/0000\x07"
            "\x1b[40m\x1b[37m")
PC_BG_PAINT = ("\x1b7\x1b[40m"
               + "".join(f"\x1b[{row};81H\x1b[K" for row in range(1, 61))
               + "\x1b8" + PC_BG_ON + "\x1b[J")
PC_BG_OFF = ("\x1b]104;258\x07\x1b]104;259\x07"
             "\x1b]111\x07\x1b[0m")
PC_BG_REASSERT_INTERVAL = 2.0  # fallback, idle PC session only
# Real PuTTY Raw answers CSI 18t with CSI 8;rows;cols t, probed
# 2026-12-24. Polling that at the idle PC prompt detects a resize
# in about one interval instead of waiting for the fallback paint.
PC_SIZE_QUERY = "\x1b[18t"
PC_SIZE_POLL_INTERVAL = 0.05  # seconds, idle PC prompt only


class WindowSizeParser:
    """Strip terminal window-size replies from client input.

    PuTTY answers CSI 18t with ESC [ 8 ; rows ; cols t. That reply
    is terminal protocol, not typing: it must never reach the line
    editor, history, or the device. Replies can split across TCP
    packets, so a trailing partial reply is held until the next
    packet decides it. Everything else passes through unchanged.
    """

    _REPLY = re.compile(rb"\x1b\[8;(\d{1,4});(\d{1,4})t")
    _PARTIAL = re.compile(rb"\x1b(?:\[(?:8(?:;\d{0,4}(?:;\d{0,4})?)?)?)?$")

    def __init__(self):
        self._held = b""

    def feed(self, data):
        data = self._held + data
        self._held = b""
        sizes = []

        def take(match):
            sizes.append((int(match.group(1)), int(match.group(2))))
            return b""

        data = self._REPLY.sub(take, data)
        partial = self._PARTIAL.search(data)
        if partial:
            self._held = data[partial.start():]
            data = data[:partial.start()]
        return data, sizes


def device_port(index, count=DEVICE_PORT_COUNT):
    """Direct PuTTY port for a topology index, or None past the cap."""
    count = max(0, min(count, DEVICE_PORT_COUNT))
    if 0 <= index < count:
        return DEVICE_PORT_BASE + index
    return None


_SECRET_PATTERNS = [
    # enable password/secret, line password, username x password/secret,
    # with optional IOS encryption type digit before the value.
    re.compile(r"(?i)\b(password|secret)(\s+(?:0|5|7|8|9)\s+|\s+)(\S+)"),
    # wpa-psk ascii 0 <value>, pre-shared-key ascii/hex <value>.
    re.compile(r"(?i)\b(wpa-psk|pre-shared-key)"
               r"(\s+(?:ascii|hex)(?:\s+(?:0|6|7))?\s+)(\S+)"),
    re.compile(r"(?i)\b(key-string|pre-shared-key|wpa-psk|psk|community)"
               r"(\s+(?:0|6|7)\s+|\s+)(\S+)"),
    # crypto isakmp key [type] <value>, radius/tacacs-server key.
    re.compile(r"(?i)\b(crypto\s+isakmp\s+key|radius-server\s+key|"
               r"tacacs-server\s+key)(\s+(?:0|6|7)\s+|\s+)(\S+)"),
    # ntp authentication-key <id> md5 <value>,
    # ip ospf message-digest-key <id> md5 <value>.
    re.compile(r"(?i)\b((?:ntp\s+)?authentication-key\s+\d+\s+md5|"
               r"message-digest-key\s+\d+\s+md5)(\s+)(\S+)"),
    # vrrp <id> authentication [md5] <value>. The md5 key-string
    # shape is already covered above, this catches the plain form.
    re.compile(r"(?i)\b(vrrp\s+\d+\s+authentication)"
               r"(\s+(?:md5\s+)?(?!key-string\b))(\S+)"),
    re.compile(r"(?i)\b(key)(\s+\d+\s+)(\S+)"),
]


def redact_secrets(text):
    """Hide secret values before text reaches history or transcript.

    Covers the common IOS shapes: password, secret, key-string,
    pre-shared-key and wpa-psk ascii/hex, snmp community,
    crypto isakmp key, radius/tacacs-server key, ntp
    authentication-key and ospf message-digest-key md5, vrrp
    authentication, and key <id> <value>. crypto key generate is
    not a secret and stays readable. The command itself stays
    readable, only the value is replaced.
    """
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(lambda m: m.group(1) + m.group(2)
                           + "<redacted>", text)
    return text


def is_pc_prompt(prompt):
    return bool(PC_PROMPT_RE.match((prompt or "").strip()))


def is_pc_device(device):
    return is_pc_prompt(device.get("prompt", "")) or \
        device.get("model", "") in ("PC-PT", "Laptop-PT")


class SessionRegistry:
    """One active PuTTY session per device, shared by all sessions.

    Multi-session console server: every PuTTY window has its own PTMP
    connection, so two windows on two devices never share output.
    This registry is the lock that stops two windows opening the same
    device and fighting over its console.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._owners = {}  # device name -> session id

    def acquire(self, name, owner):
        with self._lock:
            current = self._owners.get(name)
            if current is not None and current != owner:
                return False
            self._owners[name] = owner
            return True

    def release(self, name, owner):
        with self._lock:
            if self._owners.get(name) == owner:
                del self._owners[name]

    def status(self, name, owner=None):
        with self._lock:
            current = self._owners.get(name)
        if current is None:
            return "free"
        return "yours" if current == owner else "in use"


REGISTRY = SessionRegistry()
_REGISTRIES = {}
_REGISTRIES_LOCK = threading.Lock()


def registry_for(pt_port):
    """Lock registry per Packet Tracer endpoint.

    One bridge process serves one Packet Tracer, so in production
    this is a single registry. Keying by endpoint keeps separate
    fake Packet Tracers in tests from locking each other's devices.
    """
    with _REGISTRIES_LOCK:
        return _REGISTRIES.setdefault(pt_port, SessionRegistry())



class OutputFilter:
    """Clean Packet Tracer output for a PuTTY Raw session.

    The bridge echoes typed characters, and Packet Tracer echoes the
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
        self._more_shown = False  # pager marker is on screen, needs wipe
        self._pager_waiting = False  # device pager owns the keyboard
        self._pager_seen = False  # marker seen since the last prompt
        self.prompt = ""       # current device prompt, e.g. Router#
        self.waiting_input = False  # device asked a question, e.g. Password:
        self.waiting_password = False  # question is a password, no echo
        self.waiting_return = False  # logged out, Press RETURN to start
        self.last_line = ""  # last output line, prompts can split chunks
        # Initial configuration / setup dialog in progress. Setup
        # questions end in a plain colon with no bracket default
        # ("Enter enable secret:"), which the generic question
        # shapes below miss, so the bridge stayed in the busy
        # branch and swallowed every answer. Live QA 2026-12-26:
        # yes, yes into setup stuck exactly there.
        self.dialog_mode = False

    def expect_echo(self, command):
        self._echo = command.strip() or None
        self._pending = ""
        self._awaiting = True
        self.waiting_input = False
        self.waiting_password = False
        self.last_line = ""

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

    @property
    def pager_active(self):
        return self._pager_waiting

    @property
    def more_shown(self):
        # The marker is on screen and no page content or prompt has
        # replaced it yet, so the device pager is still waiting for
        # a key even if a stray chunk cleared _pager_waiting.
        return self._more_shown

    @property
    def pager_seen(self):
        # A marker arrived since the last prompt. The device is in
        # its pager until a prompt comes back, even if a repeated
        # marker or stray chunk cleared the flags above. Without
        # this, Enter fell into the busy branch, was ignored, and
        # the pager never advanced while Ctrl+C still worked.
        return self._pager_seen

    def pager_key_sent(self):
        """A pager key (Space, Enter, q, Ctrl+C) went to the device.

        The keyboard is no longer the pager's until the next marker
        chunk arrives. Without this, keys typed while the next page
        streams in are forwarded into the device line, and keys typed
        after Ctrl+C quit the pager leak the same way. The marker
        itself stays marked shown so its line is still wiped when the
        next content arrives.
        """
        self._pager_waiting = False

    @property
    def busy(self):
        return self._awaiting

    def _clean_pager(self, text):
        # The real marker chunk is " --More-- " with a leading and a
        # trailing space, at the end of a page. After Space the next
        # chunk is often a lone "\n", then the page content. The marker
        # stays on screen until real content arrives, then its line is
        # erased before the content prints, so no --More-- is left in
        # the scrollback. A trailing marker is kept, it tells the user
        # to press Space. Only a marker at the start of a line counts,
        # so banner text is left alone.
        text = self._pager_pending + text
        self._pager_pending = ""
        # The marker can be split over two outputWritten chunks at any
        # point, including " --" + "More-- ". Hold a trailing partial
        # marker at the start of a line until the next chunk decides
        # it. Without this the pager never activates and Space is
        # typed into the line editor instead of paging.
        # A complete marker without its trailing space is shown at
        # once, not held: it may be the final chunk before Space.
        for marker in (" --More--", "--More--"):
            held = False
            for cut in range(min(len(marker) - 1, len(text)), 0, -1):
                suffix = text[-cut:]
                if marker.startswith(suffix) and (
                        len(text) == cut or text[-cut - 1] in "\r\n"):
                    self._pager_pending = suffix
                    text = text[:-cut]
                    held = True
                    break
            if held:
                break
        if not text:
            return ""
        # Erase sequence some consoles send after the marker: backspaces
        # and spaces that wipe it, then a carriage return.
        had_erase = "--More--" in text and "\x08" in text
        text = re.sub(r"(^|[\r\n]) ?--More--(?:\x08+[ ]*)+\r?", r"\1", text)
        text = re.sub(r"(^|[\r\n]) ?--More--[ \t]+(?=\S)", r"\1", text)
        text = re.sub(r"(^|[\r\n]) ?--More--[ \t]*\r?\n(?=\S)", r"\1", text)
        text = re.sub(r"(^|[\r\n]) ?--More--(?=\S)", r"\1", text)
        text = self._dedupe_prompt(text)
        if text.strip() == "--More--":
            # Marker chunk on its own, the shape captured live on a
            # 2960 switch: " --More-- ". If it arrives again while
            # the marker is already on screen, the device pager is
            # still waiting. Wiping and reprinting it used to clear
            # the pager flags, because the wipe prefix broke the
            # trailing-marker match below, so the next Enter was
            # swallowed by the busy branch and never advanced.
            already_shown = self._more_shown
            self._more_shown = True
            self._pager_waiting = True
            self._pager_seen = True
            return "" if already_shown else " --More-- "
        if self._more_shown:
            if not text.strip():
                if had_erase:
                    # The device erased its own marker and nothing
                    # else arrived. Wipe the marker line we showed.
                    self._more_shown = False
                    self._pager_waiting = False
                    return "\r\x1b[K"
                # Lone newline after Space. Swallow it and keep the
                # marker shown until the page content arrives.
                return ""
            # Wipe the marker line, then print the next page on it.
            text = "\r\x1b[K" + text.lstrip("\r\n")
            self._more_shown = False
            self._pager_waiting = False
        # Trailing marker: the device pager is waiting for a key.
        # Chunk shape differs per device. The router sends
        # " --More-- ", a switch can send " --More--\r\n", extra
        # trailing spaces, or blank lines after the marker. Any
        # whitespace after a line-start marker at the end of the
        # chunk counts, and the marker is normalized to end the
        # line so the wipe above erases it instead of a blank line
        # below it. Missing this left the pager inactive in the
        # bridge while the device waited, so Space, Enter, and
        # Ctrl+C were typed into the line editor, queued output
        # leaked back as invalid commands, or Enter was swallowed
        # by the busy branch and the pager never advanced.
        match = re.search(r"(?:^|[\r\n]) ?--More--[ \t\r\n]*$", text)
        if match:
            start = text.rfind("--More--", match.start())
            lead = " " if start > 0 and text[start - 1] == " " else ""
            text = text[:start - len(lead)] + lead + "--More-- "
            self._more_shown = True
            self._pager_waiting = True
            self._pager_seen = True
        else:
            self._pager_waiting = False
        # Interactive prompts after a command: Password:, Username:,
        # [yes/no]:, [confirm], and questions with a bracket default
        # such as Configuring from terminal, memory, or network
        # [terminal]? Missing that last shape left the bridge in the
        # busy branch, so typing at the question did nothing. Track
        # the last line across chunks, a prompt can split anywhere.
        self.last_line = (self.last_line + text).rsplit("\n", 1)[-1][-300:]
        tail = self.last_line.rstrip()
        self.waiting_password = bool(re.search(
            r"(?i)\bpassword\s*:\s*$", tail))
        self.waiting_input = bool(
            self.waiting_password
            or re.search(r"(?i)\busername\s*:\s*$", tail)
            or re.search(r"\[[^\]\n]+\][?:]?\s*$", tail)
            or re.search(r"\?\s*$", tail)
            or (self.dialog_mode
                and re.search(r"[:?]\s*$", tail))) \
            and not self._more_shown \
            and not PROMPT_RE.match(tail.strip()) \
            and not PC_PROMPT_RE.match(tail.strip())
        if self.waiting_input:
            # The question is the current prompt, so redraws and
            # the dialog guard see the real question, not the
            # stale initial-dialog text.
            self.prompt = tail.strip()
        if PROMPT_RE.match(tail.strip()):
            self.dialog_mode = False  # EXEC prompt: setup is over
        if not self.waiting_input:
            self.waiting_password = False
        if "Press RETURN to get started" in text \
                and not self.waiting_input:
            # A banner can print Press RETURN before its Password:
            # prompt in the same chunk. That is not logout, and
            # treating it as one deadlocked the queued password.
            # Console logout. No prompt follows until RETURN is
            # pressed, so the command queue must not wait for one:
            # Enter would sit queued forever and the screen stays
            # blank. flush_pending wakes the console with enterChar.
            self.waiting_return = True
            self._awaiting = False
        return text

    def _dedupe_prompt(self, text):
        if not text:
            return text
        # Collapse "Router#\n\nRouter#" and "Router#Router#" at line ends.
        text = re.sub(r"([A-Za-z0-9_.-]+(?:\([^)]*\))?[#>])[ \t]*(?:\r?\n[ \t]*){1,3}\1(?=$|\r|\n)",
                      r"\1", text)
        # Same for a PC prompt, which carries a trailing space:
        # "C:\> \n\nC:\> " after ipconfig is one prompt, not two.
        text = re.sub(r"([A-Za-z]:\\[^>\n]*>)[ \t]*(?:\r?\n[ \t]*){1,3}\1[ \t]*(?=$|\r|\n)",
                      r"\1 ", text)
        # Prompt followed by a syslog line in the same chunk, e.g.
        # Ctrl+Z: "^Z\nRouter#\n%SYS-5-CONFIG_I: ...\n". The prompt
        # still counts, and it is redrawn after the syslog line like
        # a real console does.
        match = None
        for match in re.finditer(
                r"(?:^|\n)([A-Za-z0-9_.-]+(?:\([^)]*\))?[#>])\n", text):
            pass
        if match is None:
            for match in re.finditer(r"(?:^|\n)([A-Za-z]:\\[^>\n]*>)\n", text):
                pass
        if match and text[match.end():].strip():
            self._last_prompt = match.group(1)
            self.prompt = match.group(1)
            self._awaiting = False
            self._pager_seen = False
            self.waiting_return = False
            if not text.endswith("\n"):
                text += "\n"
            return text + match.group(1)
        stripped = text.strip()
        if PROMPT_RE.match(stripped) or PC_PROMPT_RE.match(stripped):
            if stripped == self._last_prompt and not self._awaiting:
                return ""
            self._last_prompt = stripped
            self.prompt = stripped
            self._awaiting = False
            self._pager_seen = False
            self.waiting_return = False
            return text
        if not stripped:
            return text
        tail = text.rstrip("\r\n").rsplit("\n", 1)[-1].strip()
        if PROMPT_RE.match(tail) or PC_PROMPT_RE.match(tail):
            self._last_prompt = tail
            self.prompt = tail
            self._awaiting = False
            self._pager_seen = False
            self.waiting_return = False
        return text


class LineEditor:
    """IOS-style line editing on the bridge side.

    The bridge echoes typed characters itself, like a real console.
    PuTTY local echo must be Force off: local echo is instant while
    bridge corrections arrive later, so mid-line edits raced and the
    screen showed a different line than the one being edited. Arrow
    keys arrive as escape
    sequences, which Packet Tracer does not understand, so history and
    cursor movement live here. Tab completion and ? help are asked from
    Packet Tracer itself, see parse_completion and parse_help.

    feed() returns ordered items: ("send", text) to write to PuTTY,
    ("command", text) on Enter, ("tab", ""), ("help", ""),
    ("ctrl_c", ""), ("ctrl_z", "") and ("ctrl_shift_6", "").
    """

    def __init__(self):
        self.prompt = ""
        self.line = ""
        self.pos = 0
        self.history = []
        self._hist_index = None
        self._saved = ""
        self._esc = b""        # partial escape sequence
        self._swallow_lf = False
        self.secret = False    # password prompt: never echo typed chars
        self.record_history = True  # answers to questions are not history

    def redraw(self):
        if self.secret:
            return ""
        text = "\r" + self.prompt + self.line + "\x1b[K"
        if self.pos < len(self.line):
            text += "\x1b[D" * (len(self.line) - self.pos)
        return text

    def _set_line(self, line, pos=None):
        self.line = line
        self.pos = len(line) if pos is None else pos
        return [("send", self.redraw())]

    def _history_move(self, step):
        if not self.history:
            return [("send", "\a")]
        if self._hist_index is None:
            if step > 0:
                return [("send", "\a")]
            self._saved = self.line
            self._hist_index = len(self.history) - 1
        else:
            self._hist_index += step
            if self._hist_index < 0:
                self._hist_index = 0
                return [("send", "\a")]
            if self._hist_index >= len(self.history):
                self._hist_index = None
                return self._set_line(self._saved)
        return self._set_line(self.history[self._hist_index])

    def apply_completion(self, completed):
        """Replace the text before the cursor with the completed text."""
        if completed is None:
            return [("send", "\a" + self.redraw())]
        tail = self.line[self.pos:]
        if completed.endswith(" ") and tail.startswith(" "):
            tail = tail[1:]
        return self._set_line(completed + tail, pos=len(completed))

    def feed(self, data):
        items = []
        data = self._esc + data
        self._esc = b""
        i = 0
        while i < len(data):
            byte = data[i]
            i += 1
            if self._swallow_lf:
                self._swallow_lf = False
                if byte == 0x0A:
                    continue
            if byte == 0x1B:  # escape sequence, e.g. arrow keys
                seq, used = self._escape(data[i - 1:])
                if seq is None:
                    self._esc = data[i - 1:]
                    break
                i += used - 1
                items += self._escape_action(seq)
            elif byte in (0x0D, 0x0A):  # Enter
                if byte == 0x0D:
                    self._swallow_lf = True
                command = self.line
                if command.strip() and self.record_history \
                        and not self.secret \
                        and redact_secrets(command) == command:
                    self.history.append(command)
                self.secret = False
                self.line = ""
                self.pos = 0
                self._hist_index = None
                items.append(("send", "\r\n"))
                items.append(("command", command))
            elif byte == 0x03:  # Ctrl+C
                self.secret = False
                self.line = ""
                self.pos = 0
                self._hist_index = None
                items.append(("send", "^C"))
                items.append(("ctrl_c", ""))
            elif byte == 0x1A:  # Ctrl+Z
                self.line = ""
                self.pos = 0
                self._hist_index = None
                items.append(("ctrl_z", ""))
            elif byte == 0x1E:  # Ctrl+Shift+6, IOS escape character
                items.append(("ctrl_shift_6", ""))
            elif byte == 0x09:  # Tab
                if not self.secret:
                    items.append(("tab", ""))
            elif byte in (0x08, 0x7F):  # Backspace
                if self.secret:
                    if self.pos:
                        self.line = self.line[:self.pos - 1] \
                            + self.line[self.pos:]
                        self.pos -= 1
                else:
                    items += self._backspace()
            elif byte == 0x01:  # Ctrl+A, start of line
                items += self._move(0)
            elif byte == 0x05:  # Ctrl+E, end of line
                items += self._move(len(self.line))
            elif byte == 0x02:  # Ctrl+B, cursor left
                items += self._move(self.pos - 1)
            elif byte == 0x06:  # Ctrl+F, cursor right
                items += self._move(self.pos + 1)
            elif byte == 0x10:  # Ctrl+P, previous command
                items += self._history_move(-1)
            elif byte == 0x0E:  # Ctrl+N, next command
                items += self._history_move(1)
            elif byte == 0x15:  # Ctrl+U, clear line
                self._hist_index = None
                if self.secret:
                    self.line = ""
                    self.pos = 0
                else:
                    items += self._set_line("")
            elif byte == 0x0B:  # Ctrl+K, delete to end of line
                self.line = self.line[:self.pos]
                items.append(("send", "\x1b[K"))
            elif byte == 0x17:  # Ctrl+W, delete word before cursor
                head = self.line[:self.pos].rstrip()
                head = head[:head.rfind(" ") + 1] if " " in head else ""
                items += self._set_line(head + self.line[self.pos:],
                                        pos=len(head))
            elif byte == 0x04:  # Ctrl+D, delete character at cursor
                items += self._delete()
            elif byte == 0x12:  # Ctrl+R, redraw line
                items.append(("send", "\r\n" + self.prompt + self.line))
                if self.pos < len(self.line):
                    items.append(("send",
                                  "\x1b[D" * (len(self.line) - self.pos)))
            elif byte == 0x0C:  # Ctrl+L, clear screen, redraw line
                items.append(("send", "\x1b[2J\x1b[H" + self.prompt
                              + self.line))
                if self.pos < len(self.line):
                    items.append(("send",
                                  "\x1b[D" * (len(self.line) - self.pos)))
            elif byte == 0x3F:  # ? asks IOS for help, it is never typed
                if self.secret:
                    self.line = self.line[:self.pos] + "?" \
                        + self.line[self.pos:]
                    self.pos += 1
                else:
                    items.append(("help", ""))
            elif 0x20 <= byte <= 0x7E:
                char = chr(byte)
                tail = self.line[self.pos:]
                self.line = self.line[:self.pos] + char + tail
                self.pos += 1
                self._hist_index = None
                if self.secret:
                    pass  # password characters never reach the screen
                elif tail:
                    items.append(("send", char + tail
                                  + "\x1b[D" * len(tail)))
                else:
                    items.append(("send", char))
            # Other control bytes are ignored.
        return items

    def _move(self, pos):
        pos = max(0, min(pos, len(self.line)))
        if pos == self.pos:
            return [("send", "\a")]
        step = pos - self.pos
        self.pos = pos
        return [("send", ("\x1b[C" if step > 0 else "\x1b[D") * abs(step))]

    def _backspace(self):
        if self.pos == 0:
            return [("send", "\a")]
        tail = self.line[self.pos:]
        self.line = self.line[:self.pos - 1] + tail
        self.pos -= 1
        self._hist_index = None
        return [("send", "\x08" + tail + " "
                 + "\x1b[D" * (len(tail) + 1))]

    def _delete(self):
        if self.pos >= len(self.line):
            return [("send", "\a")]
        tail = self.line[self.pos + 1:]
        self.line = self.line[:self.pos] + tail
        self._hist_index = None
        return [("send", tail + " " + "\x1b[D" * (len(tail) + 1))]

    @staticmethod
    def _escape(data):
        """Parse one escape sequence. Returns (name, bytes used).

        (None, 0) means the sequence is incomplete, wait for more bytes.
        """
        if len(data) < 2:
            return None, 0
        if data[1:2] == b"O":  # SS3: ESC O A/B/C/D/H/F
            if len(data) < 3:
                return None, 0
            names = {0x41: "up", 0x42: "down", 0x43: "right",
                     0x44: "left", 0x48: "home", 0x46: "end"}
            return names.get(data[2], "ignore"), 3
        if data[1:2] != b"[":
            return "ignore", 2
        j = 2
        while j < len(data) and 0x30 <= data[j] <= 0x3F:
            j += 1
        if j >= len(data):
            return None, 0
        params = data[2:j].decode("ascii", errors="replace")
        final = chr(data[j])
        names = {"A": "up", "B": "down", "C": "right", "D": "left",
                 "H": "home", "F": "end"}
        if final in names:
            if params.endswith(";5") and final in "CD":
                return "word-" + names[final], j + 1
            return names[final], j + 1
        if final == "~":
            names = {"1": "home", "2": "ignore", "3": "delete",
                     "4": "end", "5": "ignore", "6": "ignore",
                     "7": "home", "8": "end"}
            return names.get(params.split(";")[0], "ignore"), j + 1
        return "ignore", j + 1

    def _escape_action(self, name):
        if self.secret:
            return []
        if name == "up":
            return self._history_move(-1)
        if name == "down":
            return self._history_move(1)
        if name == "left":
            return self._move(self.pos - 1)
        if name == "right":
            return self._move(self.pos + 1)
        if name == "home":
            return self._move(0)
        if name == "end":
            return self._move(len(self.line))
        if name == "delete":
            return self._delete()
        if name in ("word-left", "word-right"):
            head = self.line[:self.pos].rstrip()
            if name == "word-left":
                target = head.rfind(" ") + 1 if " " in head else 0
            else:
                rest = self.line[self.pos:].lstrip()
                skipped = len(self.line[self.pos:]) - len(rest)
                space = rest.find(" ")
                target = self.pos + skipped + (space if space >= 0
                                                else len(rest))
            return self._move(target)
        return []


def parse_completion(captured, prompt):
    """Completed line from a Packet Tracer Tab query, or None.

    Packet Tracer answers Tab by redrawing prompt and completed line,
    e.g. "\\nRouter>show " for the typed text "sh".
    """
    if not prompt:
        return None
    index = captured.rfind(prompt)
    if index < 0:
        return None
    return captured[index + len(prompt):].split("\n")[0].rstrip("\r")


def parse_help(captured, prompt, prefix):
    """Help text from a Packet Tracer ? query, without pager markers."""
    text = captured.replace(" --More-- ", "\n").replace("--More--", "")
    redraw = "\n" + prompt + prefix
    if redraw in text:
        text = text[:text.rfind(redraw)]
    if "\n" in text:
        text = text.split("\n", 1)[1]
    return text.strip("\n")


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
        self.output_uuid = None  # TerminalLine currently subscribed
        self.pending = {}  # msg_id -> [event, result_parts]
        self.reader_started = False
        self.reader_thread = None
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
        # Join the reader instead of abandoning a daemon thread to
        # interpreter shutdown. Shutdown above wakes its recv, so
        # this returns promptly; the timeout only guards a socket
        # that ignores shutdown. Never join ourselves.
        thread = self.reader_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)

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
            # Output from a device we left must not leak into the
            # next session. Event fields carry the object uuid; when
            # one is present and it is not the subscribed line, drop
            # it. No uuid field at all (fake IOS in tests) passes.
            uuids = [p for p in parts[1:4] if len(p) > 8]
            if uuids and self.output_uuid not in uuids:
                return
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
            self.reader_thread = threading.Thread(
                target=self._reader, daemon=True,
                name="chasertty-ptmp-reader")
            self.reader_thread.start()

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
        self.output_uuid = object_uuid
        self._send([104, class_name, object_uuid, "outputWritten", "true"])

    def unsubscribe_output(self, class_name, object_uuid):
        if self.output_uuid == object_uuid:
            self.output_uuid = None
        self._send([104, class_name, object_uuid, "outputWritten",
                    "false"])


def device_line(index):
    return [("network", []), ("getDeviceAt", [(4, index)]), ("getCommandLine", [])]


def is_cli_prompt(prompt):
    """True for an IOS console prompt or a question it is asking.

    A fresh router sits at the initial configuration dialog, so its
    prompt is "Would you like to enter the initial configuration
    dialog? [yes/no]: " instead of Router>. Filtering on Router>
    alone hid every freshly added device from the menu, proven live
    2026-12-24: Router4, Router5, and Router6 all answered that
    dialog prompt and were skipped. Password and username prompts
    count too. Mid-dialog questions such as "Enter enable secret: "
    count as well: pipeline QA 2026-12-26 proved a router answering
    yes then disconnecting vanished from the menu at that prompt,
    so the dialog could never be finished through the menu. A PC
    prompt such as C:\\> is not IOS and stays out.
    """
    text = (prompt or "").strip()
    if not text:
        return True  # logged out at Press RETURN, or banner password
    if is_pc_prompt(text):
        return True  # PC command prompt, proven live 2026-12-24
    return bool(
        PROMPT_RE.match(text)
        or re.search(r"(?i)\b(password|username)\s*:\s*$", text)
        or re.search(r"\[[^\]\n]+\][?:]?\s*$", text)
        or text.endswith("?")
        or text.endswith(":")
        or "Press RETURN to get started" in text)


def _ipc_bool(value):
    return str(value).strip().lower() in ("true", "1", "yes")


_NULL_MARKERS = ("", "0", "0.0", "null", "none", "false", "no",
                 "{}", "[]", "()", "undefined", "nan")


def _signal_present(value):
    """True when an IPC return carries any evidence of a connection.

    Live Packet Tracer 9.0.1 proved the assumed shapes wrong: with
    the console cable visibly plugged in Physical mode, the remote
    port name came back empty and the link return carried nothing
    the old check recognised, so a connected router was blocked.
    Accept every plausible shape instead: a boolean, a non-zero
    number, a remote port name, an object type/uuid field list, or
    a nested dict/list holding any of those. Only explicit null
    markers count as no evidence.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, dict):
        return any(_signal_present(item) for item in value.values())
    if isinstance(value, (list, tuple, set)):
        return any(_signal_present(item) for item in value)
    if value is None:
        return False
    return str(value).strip().lower() not in _NULL_MARKERS


def _link_present(fields):
    return _signal_present(fields)


def physical_mode(pt):
    """True when Packet Tracer shows the Physical workspace.

    AppWindow.isPhysicalMode is in the official IPC API reference.
    Any failure means unknown (None). Default deny, Yudha rule
    2026-12-26: a configuration session opens only on positive
    proof, either a proven Logical workspace or a proven console
    cable in Physical mode. Unknown workspace is not proof of
    Logical, so callers treat None like Physical.
    """
    try:
        return _ipc_bool(pt.call([("appWindow", []),
                                  ("isPhysicalMode", [])])[-1])
    except Exception:  # noqa: BLE001 - unknown workspace
        return None


def _console_probes(index):
    """Independent IPC chains that can each prove a console cable.

    Two routes to the console Port: CiscoDevice.getConsole and
    Device.getPort("Console"), each asked for the remote port name
    and the link. Live 9.0.1 showed one route can answer empty
    while the cable is plugged in, so no single route decides.
    """
    device = [("network", []), ("getDeviceAt", [(4, index)])]
    routes = [device + [("getConsole", [])],
              device + [("getPort", [(8, "Console")])]]
    return [route + [(method, [])] for route in routes
            for method in ("getRemotePortName", "getLink")]


_WRONG_REMOTE_RE = re.compile(
    r"(?i)^(aux|async|ethernet|fastethernet|gigabitethernet|"
    r"serial|console|modem|coaxial|wireless|vlan|loopback)"
    r"[0-9/]*$")


def _remote_port_verdict(fields):
    """True only for an RS232 far end, False for a wrong port.

    The console cable counts only when the far end of the device
    Console port is a PC RS232 port. A cable to Aux, FastEthernet,
    GigabitEthernet, Serial, or another Console port is explicit
    evidence against, even when a link object exists: live QA
    2026-12-26 plugged the cable into Aux and Ethernet ports and
    the old any-signal logic still let the session configure.
    No recognisable port name means no verdict from this probe.
    """
    values = []

    def collect(value):
        if isinstance(value, dict):
            for item in value.values():
                collect(item)
        elif isinstance(value, (list, tuple, set)):
            for item in value:
                collect(item)
        elif value is not None:
            values.append(str(value).strip())

    collect(fields)
    for value in values:
        compact = re.sub(r"[^A-Za-z0-9/]", "", value)
        if compact.lower() == "rs232":
            return True
    for value in values:
        compact = re.sub(r"[^A-Za-z0-9/]", "", value)
        if _WRONG_REMOTE_RE.match(compact):
            return False
    return None


def _link_error_state(exc):
    """Link evidence hidden in a getLink IPC error message.

    Live Packet Tracer 9.0.1 audit 2026-12-26: getLink never
    answers normally. With the console cable plugged in it errors
    naming a Cable cache entry with a uuid filled in. With no
    cable it errors naming a Link cache entry with the uuid
    empty. That error text is the distinction, so read it: True
    for a cable entry with a uuid, False for an empty link entry,
    None for any other error, which stays unknown.
    """
    text = str(exc)
    if "Cable" in text and re.search(
            r"IPC Cache entry:?\s*['\"]?[0-9A-Za-z{][^'\"]{3,}",
            text):
        return True
    if "Link" in text and "IPC Cache entry" in text and \
            not re.search(
                r"IPC Cache entry:?\s*['\"]?[0-9A-Za-z{][^'\"]{3,}",
                text):
        return False
    return None


# CONNECT_TYPES from the official IPC API reference. Only the
# console family counts as a console cable. Live .pka QA
# 2026-12-26: a green straight-through cable from PC-A RS232 to
# R1 Console reported type 8100 and still opened a session under
# the old owner-only check, because the owner probe proves a PC
# is at the far end, not which cable or port it used.
CONSOLE_CABLE_TYPES = {8102, 8108}  # ETHERNET_ROLL, CONSOLE
CABLE_TYPE_NAMES = {
    8100: "straight-through", 8101: "crossover",
    8102: "rollover console", 8103: "fiber", 8104: "phone",
    8105: "cable", 8106: "serial", 8107: "auto",
    8108: "console", 8109: "wireless", 8110: "coaxial",
    8111: "octal", 8112: "cellular", 8113: "usb",
    8114: "custom-io",
}


def _console_link_probes(index, name):
    """Chains reading cable type and both endpoints of the link
    on the device Console port, via both routes to that port.

    Live 9.0.1: getLink alone errors naming a Cable cache entry
    with a uuid when a cable is there and an empty Link entry
    when it is not, but chained calls through getLink answer
    normally: getConnectionType returned 8100 for the green
    straight-through cable, getPort1 Console owned by R1,
    getPort2 RS 232 owned by PC-A.
    """
    device = [("network", []), ("getDeviceAt", [(4, index)])]
    routes = [device + [("getConsole", [])],
              device + [("getPort", [(8, "Console")])]]
    chains = []
    for route in routes:
        link = route + [("getLink", [])]
        chains.append(link + [("getConnectionType", [])])
        for end in ("getPort1", "getPort2"):
            chains.append(link + [(end, []), ("getName", [])])
            chains.append(link + [(end, []),
                                  ("getOwnerDevice", []),
                                  ("getName", [])])
    return chains


def _last_value(fields):
    if isinstance(fields, (list, tuple)) and fields:
        return str(fields[-1]).strip()
    return str(fields).strip() if fields is not None else ""


def _norm_port(value):
    return re.sub(r"[^A-Za-z0-9]", "", value or "").lower()


def console_state(pt, index, name=None, pc_names=None):
    """Console cable verdict, default deny.

    Yudha rule 2026-12-26: in Physical mode a configuration
    session opens only on positive proof of a console cable
    from a PC RS232 port to the device Console port. Every
    other state is refused: straight-through, crossover, any
    other cable type, FastEthernet, Auxiliary, any other port,
    no cable, and unknown with no positive console proof.

    verdict True (reason console-cable) only when the link on
    the Console port reports a console cable type (8108, or
    rollover 8102) and its endpoints are this device Console
    port and a PC RS232 port. pc_names, when given, is the set
    of PC names in the topology and decides owner-is-PC
    exactly. verdict False otherwise, with reason wrong-cable,
    wrong-port, no-cable, or unknown. There is no None verdict:
    unknown denies in Physical mode, and Logical mode never
    consults this verdict to block.
    """
    answered = 0
    remote_wrong = False
    for chain in _console_probes(index):
        if chain[-1][0] != "getRemotePortName":
            continue
        try:
            fields = pt.call(chain)
        except Exception:  # noqa: BLE001 - shape read below
            continue
        answered += 1
        if _remote_port_verdict(fields) is False:
            remote_wrong = True
    # Cable type and endpoints, per route to the Console port.
    link_probes = _console_link_probes(index, name)
    routes = [link_probes[offset:offset + 5]
              for offset in range(0, len(link_probes), 5)]
    link_empty = 0
    for chains in routes:
        info = {}
        for chain, key in zip(chains, ("type", "p1", "p1_owner",
                                       "p2", "p2_owner")):
            try:
                info[key] = _last_value(pt.call(chain))
                answered += 1
            except Exception as exc:  # noqa: BLE001 - shape matters
                if _link_error_state(exc) is False:
                    link_empty += 1
                info[key] = None
        cable_type = None
        if info["type"]:
            try:
                cable_type = int(float(info["type"]))
            except ValueError:
                cable_type = None
        info["cable_type"] = cable_type
        if cable_type is not None and \
                cable_type not in CONSOLE_CABLE_TYPES:
            return {"verdict": False, "reason": "wrong-cable",
                    "cable_type": cable_type, "answered": answered}
        if cable_type in CONSOLE_CABLE_TYPES:
            ends = {(info["p1_owner"], _norm_port(info["p1"])),
                    (info["p2_owner"], _norm_port(info["p2"]))}
            far = None
            for owner, port in ends:
                if port == "rs232":
                    far = owner
            console_end = any(
                port == "console" and (name is None or owner == name)
                for owner, port in ends)
            if console_end and far and far != name and \
                    (pc_names is None or far in pc_names):
                return {"verdict": True, "reason": "console-cable",
                        "cable_type": cable_type,
                        "answered": answered}
            return {"verdict": False, "reason": "wrong-port",
                    "cable_type": cable_type, "answered": answered}
    if remote_wrong:
        return {"verdict": False, "reason": "wrong-port",
                "answered": answered}
    if link_empty:
        return {"verdict": False, "reason": "no-cable",
                "answered": answered}
    return {"verdict": False, "reason": "unknown",
            "answered": answered}

def console_connected(pt, index):
    """True only on positive console cable proof, else False."""
    return console_state(pt, index)["verdict"]


def _parse_power(fields):
    """True/False from a getPower return, None when unreadable."""
    value = fields[-1] if isinstance(fields, (list, tuple)) \
        and fields else fields
    text = str(value).strip().lower()
    if text in ("true", "1", "yes", "on"):
        return True
    if text in ("false", "0", "no", "off"):
        return False
    return None


def device_power(pt, index):
    """Device power state over IPC, None when IPC cannot tell.

    Device.getPower is in the official IPC API reference, for
    PCs and IOS devices alike. Live QA 2026-12-26: with the PC
    powered off the console session still opened, because power
    was never read.
    """
    try:
        return _parse_power(pt.call(
            [("network", []), ("getDeviceAt", [(4, index)]),
             ("getPower", [])]))
    except Exception:  # noqa: BLE001 - unknown power
        return None


def _console_owner_probes(index, name):
    """Chains to the device at the far end of the console cable."""
    device = [("network", []), ("getDeviceAt", [(4, index)])]
    routes = [device + [("getConsole", [])],
              device + [("getPort", [(8, "Console")])]]
    chains = []
    for route in routes:
        other = route + [("getLink", []),
                         ("getOtherPort", [(8, name or ""),
                                           (8, "Console")]),
                         ("getOwnerDevice", [])]
        chains.append(other + [("getName", [])])
        chains.append(other + [("getPower", [])])
    return chains


def console_pc_state(pt, index, name):
    """(PC name, PC power) at the far end, either may be None."""
    pc_name = None
    pc_power = None
    for chain in _console_owner_probes(index, name):
        try:
            fields = pt.call(chain)
        except Exception:  # noqa: BLE001 - unknown far end
            continue
        if chain[-1][0] == "getName":
            value = str(fields[-1]).strip() if fields else ""
            if value and value != name and \
                    value.lower() not in _NULL_MARKERS:
                pc_name = value
        else:
            power = _parse_power(fields)
            if power is not None:
                pc_power = power
    return pc_name, pc_power


def diagnose_console(pt, only_name=None):
    """Raw IPC returns per device, for one manual diagnostic run.

    Prints exactly what Packet Tracer answers for the workspace
    mode and every console probe, so the live return shapes can
    be read off instead of guessed. Contains no key or secret:
    only device names, models, and probe returns.
    """
    lines = []
    try:
        raw = pt.call([("appWindow", []), ("isPhysicalMode", [])])
        lines.append(f"isPhysicalMode raw: {raw!r}")
    except Exception as exc:  # noqa: BLE001 - report, do not hide
        lines.append(f"isPhysicalMode error: {exc!r}")
    count = int(pt.call([("network", []),
                         ("getDeviceCount", [])])[-1])
    for index in range(count):
        base = [("network", []), ("getDeviceAt", [(4, index)])]
        try:
            name = pt.call(base + [("getName", [])])[-1]
        except Exception:  # noqa: BLE001
            continue
        if only_name and name != only_name:
            continue
        try:
            model = pt.call(base + [("getModel", [])])[-1]
        except Exception:  # noqa: BLE001
            model = "?"
        state = console_state(pt, index, name)
        lines.append(f"device index={index} name={name!r} "
                     f"model={model!r} "
                     f"verdict={state['verdict']!r} "
                     f"reason={state['reason']!r} "
                     f"power={device_power(pt, index)!r} "
                     f"console_pc={console_pc_state(pt, index, name)!r}")
        chains = _console_probes(index) \
            + _console_link_probes(index, name) \
            + _console_owner_probes(index, name) \
            + [base + [("getRs232Port", []),
                       ("getRemotePortName", [])],
               base + [("getPower", [])]]
        for chain in chains:
            label = ".".join(step for step, _ in chain[2:])
            try:
                lines.append(f"  {label} raw: {pt.call(chain)!r}")
            except Exception as exc:  # noqa: BLE001
                lines.append(f"  {label} error: {exc!r}")
    return "\n".join(lines)


def needs_console(device):
    """Physical IOS device with no usable console path.

    Default deny: anything but positive console cable proof
    blocks, including wrong cable, wrong port, no cable, and
    unknown. A proven Logical workspace (physical False) never
    blocks; unknown workspace (None) is not proof of Logical.
    """
    return bool(device.get("physical") is not False
                and not is_pc_device(device)
                and (device.get("console") is not True
                     or device.get("console_pc_power") is False))


def console_steps(device, devices):
    """Exact steps to connect the console cable, for the menu refusal."""
    pcs = [d["name"] for d in devices if is_pc_device(d)]
    pc_text = (" or ".join(pcs) if pcs else "a PC in the topology")
    if device.get("console_pc_power") is False \
            and device.get("console") is not False:
        pc = device.get("console_pc") or pc_text
        return (f"[ChaserTTY] The console PC for {device['name']} "
                "is powered off in Physical mode. No session was "
                "opened.\r\n"
                f"1. Power on {pc} in Packet Tracer Physical "
                "mode. The console cable must run from its RS232 "
                f"port to the Console port of {device['name']}.\r\n"
                "2. Come back here and press r to refresh.\r\n"
                f"3. Pick {device['name']} again once it shows "
                "free.\r\n")
    return (f"[ChaserTTY] {device['name']} needs a console cable "
            "in Physical mode. No session was opened.\r\n"
            f"1. In Packet Tracer Physical mode, connect a console "
            f"cable (the blue console cable) from {pc_text} "
            f"(RS232 port) to the Console port of "
            f"{device['name']}. Straight-through, crossover, and "
            "every other cable do not count, and neither do Aux "
            "or Ethernet ports. Configuration requires the "
            "console cable.\r\n"
            "2. Come back here and press r to refresh.\r\n"
            f"3. Pick {device['name']} again once it shows free.\r\n")


def list_devices(pt):
    """Devices with an IOS CLI, as dicts with index, name, model, prompt.

    Proven on Packet Tracer 9.0.1: network.getDeviceCount, then per
    index getName, getModel, and getCommandLine().getPrompt(). A power
    distribution device has no command line and the prompt call errors,
    so it is skipped. A PC prompt such as C:\\> is not IOS, PC command
    prompts are included, proven live with ipconfig and ping on
    PC0 2026-12-24. An empty
    prompt is kept: a logged-out console at Press RETURN has none.

    Each device also carries physical (True, False for proven
    Logical, or None when the workspace is unknown) and console
    (True only on positive console cable proof, else False).
    The console check
    only matters in the Physical workspace, where an activity can
    require a real console cable from a PC before the CLI answers.
    In Logical mode there is normally no console cable and the CLI
    works over IPC, so nothing is blocked there.
    """
    count = int(pt.call([("network", []), ("getDeviceCount", [])])[-1])
    physical = physical_mode(pt)
    devices = []
    for index in range(count):
        base = [("network", []), ("getDeviceAt", [(4, index)])]
        try:
            name = pt.call(base + [("getName", [])])[-1]
            prompt = pt.call(base + [("getCommandLine", []),
                                     ("getPrompt", [])])[-1]
        except Exception:  # noqa: BLE001 - no CLI on this device
            continue
        if not is_cli_prompt(prompt):
            continue
        try:
            model = pt.call(base + [("getModel", [])])[-1]
        except Exception:  # noqa: BLE001
            model = ""
        device = {"index": index, "name": name, "model": model,
                  "prompt": prompt, "physical": physical,
                  "console": None, "console_reason": None,
                  "console_pc": None, "console_pc_power": None,
                  "power": device_power(pt, index)
                  if physical is not False else None}
        devices.append(device)
    if physical is not False:
        pcs = [d for d in devices if is_pc_device(d)]
        pc_names = {d["name"] for d in pcs}
        for device in devices:
            if is_pc_device(device):
                continue
            state = console_state(pt, device["index"],
                                  device["name"], pc_names)
            device["console"] = state["verdict"]
            device["console_reason"] = state["reason"]
            if state["verdict"] is True:
                pc_name, pc_power = console_pc_state(
                    pt, device["index"], device["name"])
                device["console_pc"] = pc_name
                device["console_pc_power"] = pc_power
        for device in devices:
            if is_pc_device(device):
                continue
            if device["console_pc"]:
                for pc in pcs:
                    if pc["name"] == device["console_pc"] and \
                            pc["power"] is not None:
                        device["console_pc_power"] = pc["power"]
            elif device["console"] is True and \
                    device["console_pc_power"] is None and pcs and \
                    all(pc["power"] is False for pc in pcs):
                # Cable proven plugged in, far end unreadable,
                # but every PC in the topology is off, so no
                # console path can be alive. Only for verdict
                # True: a device with no cable stays needs
                # console cable, never console PC off (audit
                # 2026-12-26, S1 and S2 mislabelled).
                device["console_pc_power"] = False
    return devices


def format_menu(devices, registry=None, owner=None,
                device_ports=DEVICE_PORT_COUNT):
    lines = ["Devices with a CLI:"]
    if not devices:
        lines.append("  (none yet, add a device to the topology)")
    for number, device in enumerate(devices, 1):
        model = f" ({device['model']})" if device["model"] else ""
        status = registry.status(device["name"], owner) \
            if registry is not None else "free"
        if status == "free" and needs_console(device):
            status = "console PC off" \
                if device.get("console_pc_power") is False \
                and device.get("console") is not False \
                else "needs console cable"
        port = device_port(device["index"], device_ports)
        where = f"port {port}" if port is not None else "menu only"
        lines.append(f"  {number}. {device['name']}{model} "
                     f"[{status}] {where}")
    lines.append("Select device (number, Enter; r refresh): ")
    return "\r\n".join(lines)


def devices_signature(devices):
    # Console state included: plugging the cable in Physical mode
    # must redraw the menu without a manual refresh.
    return tuple((d["index"], d["name"], d["model"],
                  d.get("physical"), d.get("console"),
                  d.get("console_pc_power"), d.get("power"))
                 for d in devices)


def _open_device(pt, device_index):
    """Subscribe to output, return (name, prompt, line). Already connected."""
    line = device_line(device_index)
    name = pt.call([("network", []), ("getDeviceAt", [(4, device_index)]),
                    ("getName", [])])[-1]
    if not name:
        raise RuntimeError(f"no device at index {device_index} yet")
    prompt = pt.call(line + [("getPrompt", [])])[-1]
    line_uuid = pt.call(line + [("getObjectUuid", [])])[-1]
    pt.subscribe_output("TerminalLine", line_uuid)
    return name, prompt, line, line_uuid


def handle_client(client, device_index=None, app_id=DEFAULT_APP_ID,
                  app_key="",
                  pt_host=PT_HOST, pt_port=PT_PORT,
                  reconnect_delay=1.0, max_delay=5.0,
                  error_hold=120.0, menu_refresh_interval=2.0,
                  registry=None, log_dir="logs", auto_index=None,
                  device_ports=DEVICE_PORT_COUNT, dialog_timeout=3.0,
                  console_check_interval=1.0):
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

    Line editing, arrow-key history and cursor movement run in the
    bridge, see LineEditor. Tab completion and ? help are asked from
    Packet Tracer itself: the typed text plus Tab or ? is sent with
    enterChar, the answer is captured instead of shown, the device
    line is cleared with Ctrl+C, and the result is drawn in PuTTY.
    """
    incoming = queue.Queue(maxsize=200)  # raw PuTTY bytes, None at end
    client_dead = threading.Event()
    send_lock = threading.Lock()
    editor = LineEditor()
    pending = collections.deque()  # commands waiting for a prompt
    end_reason = "PuTTY disconnected"
    capture = {"active": False, "buf": "", "last": 0.0}

    def log(message):
        safe_log(message)

    def transcript(text):
        """Append cleaned output or a command to the device log.

        One file per device per day under logs/, relative to the
        working folder, timestamped. Password prompt input never
        reaches here, and secret values in commands or device
        output are redacted before writing.
        """
        if not log_dir or not selected_name or not text:
            return
        try:
            os.makedirs(log_dir, exist_ok=True)
            safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", selected_name)
            path = os.path.join(
                log_dir, f"{safe}-{time.strftime('%Y%m%d')}.log")
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            with open(path, "a", encoding=ENC) as fh:
                text = redact_secrets(text)
                for line_text in text.replace("\r\n", "\n").split("\n"):
                    if line_text.strip():
                        fh.write(f"[{stamp}] {line_text.rstrip()}\n")
        except OSError:
            pass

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
                data = incoming.get(timeout=min(remaining, 0.25))
            except queue.Empty:
                continue
            if data is None or b"\r" in data or b"\n" in data:
                return

    def read_client():
        try:
            while True:
                data = client.recv(4096)
                if not data:
                    break
                # Bounded queue: if the session loop has ended, do
                # not block forever on a full queue, or the join in
                # the finally below can never complete.
                while not client_dead.is_set():
                    try:
                        incoming.put(data, timeout=0.25)
                        break
                    except queue.Full:
                        continue
        except OSError:
            pass
        finally:
            client_dead.set()
            try:
                incoming.put_nowait(None)
            except queue.Full:
                pass

    client_reader = threading.Thread(
        target=read_client, daemon=True,
        name="chasertty-client-reader")
    client_reader.start()

    pt = None
    line = None
    line_uuid = None
    # device_index None is menu mode: list devices, let the user pick,
    # Ctrl+] returns to the menu mid-session. A fixed index keeps the
    # old direct behavior, reconnecting to that device.
    menu_mode = device_index is None
    registry = registry_for(pt_port) if registry is None else registry
    session_id = uuid.uuid4().hex
    selected = auto_index if auto_index is not None else device_index
    selected_pc = False
    config_lines = collections.deque()  # !send file, one per prompt
    broadcast_pending = None  # command waiting for yes confirmation
    selected_name = ""
    menu_devices = []
    menu_input = ""
    menu_buffer = bytearray()  # typed while the menu reconnects
    next_menu_refresh = 0.0
    next_pc_bg_reassert = 0.0
    next_pc_size_poll = 0.0
    pc_window_size = None  # last (rows, cols) PuTTY reported
    pc_resize_pending = False  # size changed, paint when safe
    size_parser = WindowSizeParser()
    password_hint_shown = False
    dialog_deadline = None  # dialog answer sent, awaiting reply
    dialog_hint_shown = False
    silent_deadline = None  # Physical session opened, no prompt yet
    silent_hint_shown = False
    dialog_kind = "initial configuration"
    # In-session console guard (Physical only): cable pulled or
    # moved mid-session, or the console PC powered off, must end
    # the session with a clear message instead of letting the
    # CLI keep answering over IPC. Live QA 2026-12-26 cases 5,
    # 6, and 9 all kept configuring after the cable moved.
    session_physical = False
    session_console_proven = False
    console_misses = 0
    next_console_check = 0.0
    histories = {}
    saved_states = {}  # device name -> prompt state left via Ctrl+]
    escape_pending = False  # Ctrl+Shift+6 sent, next byte is escape char
    out_filter = OutputFilter()
    delay = reconnect_delay
    ever_connected = False
    waiting_announced = False
    last_wait_reason = ""
    retry_at = 0.0

    def pc_idle():
        """Safe moment for size polling and background paint."""
        return (selected_pc and line is not None
                and not out_filter.busy
                and not out_filter.pager_active
                and not out_filter.more_shown
                and not out_filter.pager_seen
                and not out_filter.waiting_input
                and not out_filter.waiting_password
                and not out_filter.waiting_return
                and not editor.line)

    def pc_paint_if_safe():
        nonlocal pc_resize_pending, next_pc_bg_reassert
        if not pc_resize_pending or not pc_idle():
            return
        pc_resize_pending = False
        next_pc_bg_reassert = time.monotonic() \
            + PC_BG_REASSERT_INTERVAL
        safe_send(PC_BG_PAINT)

    def forward(text):
        nonlocal password_hint_shown, dialog_deadline, silent_deadline
        if line is None:
            return  # menu is showing, device output is not ours
        if text.strip():
            dialog_deadline = None  # device answered, dialog moved on
            silent_deadline = None  # device answered, not silent
        if capture["active"]:
            capture["buf"] += text
            capture["last"] = time.monotonic()
            return
        was_busy = out_filter.busy
        cleaned = out_filter.feed(text)
        editor.secret = out_filter.waiting_password
        editor.record_history = not out_filter.waiting_input
        if out_filter.waiting_return:
            editor.prompt = ""  # logged out, no prompt to redraw
        elif out_filter.prompt:
            editor.prompt = out_filter.prompt
        if not cleaned:
            return
        transcript(cleaned)
        if config_lines and re.search(
                r"(?m)^% (Invalid|Incomplete|Ambiguous)|^%Error",
                cleaned):
            config_lines.clear()
            safe_send("\r\n[ChaserTTY] Config file stopped: device "
                      "reported an error.\r\n")
        if not was_busy and not out_filter.pager_active \
                and cleaned.strip() \
                and not cleaned.rstrip("\r\n ").endswith(editor.prompt):
            # Async output while idle, e.g. a syslog line. Print it on
            # its own line, then redraw prompt and the typed line.
            cleaned = "\r\n" + cleaned.lstrip("\r\n")
            if not cleaned.endswith("\n"):
                cleaned += "\n"
            cleaned += editor.prompt + editor.line
            if editor.pos < len(editor.line):
                cleaned += "\x1b[D" * (len(editor.line) - editor.pos)
        try:
            send_client(cleaned.replace("\r\n", "\n").replace("\n", "\r\n"))
            if selected_pc and not out_filter.busy \
                    and not out_filter.pager_active \
                    and not out_filter.waiting_input \
                    and editor.prompt \
                    and cleaned.rstrip("\r\n ").endswith(editor.prompt) \
                    and not editor.line:
                # PC prompt is back and nothing is typed yet: the
                # safe moment to re-assert the black background and
                # erase below the cursor, so area exposed by a
                # resize during the command turns black too. The
                # prompt text sits before the cursor and survives.
                send_client(PC_BG_PAINT)
            if menu_mode and out_filter.waiting_password \
                    and not password_hint_shown:
                # Once per device visit. Exit typed here is a wrong
                # password like a real console, so name the way out
                # instead of letting the user feel trapped. Bad
                # passwords loops must not repeat the hint.
                password_hint_shown = True
                send_client("\r\n[ChaserTTY] Ctrl+] or Ctrl+C returns "
                            "to the device menu.\r\nPassword: ")
        except OSError as exc:
            log(f"could not send output to PuTTY: {exc}")
            client_dead.set()

    def enter_char(byte):
        # enterChar(byte, SpecialChar): byte type code 1, enum type
        # code 4. Verified on Packet Tracer 9.0.1.
        pt.call(line + [("enterChar", [(1, byte), (4, 0)])])

    def send_command(command):
        out_filter.expect_echo(command)
        # Type code 8 (string) is required; 9 is rejected.
        pt.call(line + [("enterCommand", [(8, command)])])

    def wait_quiet(quiet=0.12, timeout=2.0, marker=None,
                   allow_empty=False):
        # With a marker, wait for the prompt redraw itself, not just
        # a quiet gap: Packet Tracer echoes the typed prefix char by
        # char and the completion redraw can land after a gap longer
        # than quiet under load, which made Tab look dead. A longer
        # quiet gap still ends the wait when no redraw is coming,
        # e.g. an ambiguous completion that only beeps.
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            gap = time.monotonic() - capture["last"]
            if (capture["buf"] or allow_empty) and gap >= quiet and \
                    (marker is None or marker in capture["buf"]
                     or gap >= 0.35):
                return
            time.sleep(0.01)

    def query_device(prefix, key):
        """Ask Packet Tracer to complete prefix (Tab) or explain it (?).

        Returns the captured output. The device line is cleared again
        before returning, so the next command starts empty.
        """
        capture["buf"] = ""
        capture["last"] = time.monotonic()
        capture["active"] = True
        try:
            for byte in prefix.encode(ENC) + key:
                enter_char(byte)
            wait_quiet(timeout=3.0, marker="\n" + editor.prompt)
            if key == b"?":
                # Help can page. Walk the pages, collecting all of it,
                # until the prompt and typed text are redrawn.
                pages = 0
                redraw = "\n" + editor.prompt + prefix
                while "--More--" in capture["buf"] and \
                        redraw not in capture["buf"] and pages < 20:
                    pages += 1
                    enter_char(32)
                    wait_quiet(timeout=3.0, marker=redraw)
            captured = capture["buf"]
            # Clear the device line with Ctrl+U, never Ctrl+C: in
            # Packet Tracer one Ctrl+C in config mode exits to
            # privileged EXEC with a syslog line, captured live
            # 2026-12-26. The cleanup output was swallowed, so the
            # editor kept showing (config)# while the device sat at
            # #, and the next Tab on a config-only command such as
            # security passwords min-length did nothing. Ctrl+U
            # deletes the line and keeps the mode. A pager left
            # over from help is quit with q first, also mode-safe.
            capture["buf"] = ""
            capture["last"] = time.monotonic()
            if "--More--" in captured and \
                    "\n" + editor.prompt + prefix not in captured:
                enter_char(ord("q"))
                wait_quiet(quiet=0.08, timeout=1.0, allow_empty=True)
                capture["buf"] = ""
                capture["last"] = time.monotonic()
            enter_char(21)  # Ctrl+U
            wait_quiet(quiet=0.08, timeout=0.6, allow_empty=True)
            # If the device prompt changed anyway, follow it instead
            # of redrawing a stale prompt over the real mode.
            prompts = re.findall(
                r"(?m)^([A-Za-z0-9_.-]+(?:\([^)]*\))?[#>])",
                capture["buf"])
            if prompts:
                editor.prompt = prompts[-1]
                out_filter.prompt = prompts[-1]
            return captured
        finally:
            capture["active"] = False
            capture["buf"] = ""

    def do_tab():
        prefix = editor.line[:editor.pos]
        if selected_pc:
            safe_send("\a")
            return
        if pt is None or out_filter.busy or not prefix.strip():
            safe_send("\a" if out_filter.waiting_input
                      else "\a" + editor.redraw())
            return
        captured = query_device(prefix, b"\t")
        completed = parse_completion(captured, editor.prompt)
        for _, text in editor.apply_completion(completed):
            safe_send(text)

    def do_help():
        prefix = editor.line[:editor.pos]
        if selected_pc:
            # ? is a normal character in a PC command prompt.
            process_items(editor.feed(b"?"))
            return
        if pt is None or out_filter.busy:
            safe_send("\a" if out_filter.waiting_input
                      else "\a" + editor.redraw())
            return
        captured = query_device(prefix, b"?")
        help_text = parse_help(captured, editor.prompt, prefix)
        if help_text:
            safe_send("\r\n" + help_text.replace("\n", "\r\n") + "\r\n")
        safe_send(editor.redraw())

    def start_send_file(path):
        """Queue a config file, one line per prompt, stop on error."""
        try:
            with open(path, encoding=ENC) as fh:
                lines = [ln.rstrip("\r\n") for ln in fh]
        except OSError as exc:
            safe_send(f"[ChaserTTY] Cannot read {path}: {exc}\r\n"
                      + editor.prompt)
            return
        lines = [ln for ln in lines if ln.strip()
                 and not ln.strip().startswith("!")]
        config_lines.clear()
        config_lines.extend(lines)
        safe_send(f"[ChaserTTY] Sending {len(lines)} lines from "
                  f"{path}, one per prompt. Ctrl+C stops.\r\n")

    def broadcast_skip_reason(device):
        """Why a device cannot take a broadcast, or None if ready.

        Physical mode is strict, audit 2026-12-26: only a device
        with a proven console cable (verdict True), powered on,
        whose console PC is not powered off, is a target. A
        device with no cable, a wrong port, or no power is
        skipped and reported, never claimed as sent. Logical
        mode has no cable by design, so only a known powered
        off device is skipped there.
        """
        if is_pc_device(device):
            return "PC"
        if re.search(r"(?i)password\s*:\s*$",
                     device.get("prompt", "")):
            return "at Password: prompt"
        if device.get("physical") is not False:
            if device.get("console") is not True:
                return "needs console cable"
            if device.get("power") is not True:
                return "powered off"
            if device.get("console_pc_power") is False:
                return "console PC off"
        elif device.get("power") is False:
            return "powered off"
        return None

    def broadcast_targets():
        devices = list_devices(pt)
        targets, skipped = [], []
        for d in devices:
            if d["name"] == selected_name:
                continue
            if registry.status(d["name"], session_id) != "free":
                skipped.append((d["name"], "in use"))
                continue
            reason = broadcast_skip_reason(d)
            if reason:
                if not is_pc_device(d):
                    skipped.append((d["name"], reason))
                continue
            targets.append(d)
        return targets, skipped

    def ask_broadcast(command_text):
        nonlocal broadcast_pending
        if not command_text:
            safe_send("[ChaserTTY] Usage: !broadcast <command>\r\n"
                      + editor.prompt)
            return
        try:
            targets, skipped = broadcast_targets()
        except Exception as exc:  # noqa: BLE001
            safe_send(f"[ChaserTTY] Broadcast failed: {exc}\r\n"
                      + editor.prompt)
            return
        names = ", ".join(d["name"] for d in targets) or "none free"
        # Freeze the target list at confirmation time. Devices added
        # or freed while the user reads the prompt must not join a
        # broadcast they never saw in the list.
        broadcast_pending = (command_text, list(targets))
        skip_text = ""
        if skipped:
            skip_text = " Skipped: " + ", ".join(
                f"{name} ({reason})" for name, reason in skipped) \
                + "."
        safe_send(f"[ChaserTTY] Broadcast '{command_text}' to "
                  f"{names}?{skip_text} Type yes to send, anything "
                  "else cancels.\r\n")

    def do_broadcast(command_text, targets):
        sent, skipped = [], []
        try:
            current = {(d["index"], d["name"]): d
                       for d in list_devices(pt)}
        except Exception:  # noqa: BLE001
            current = {}
        for stored in targets:
            device = current.get((stored["index"], stored["name"]))
            if device is None:
                skipped.append(f"{stored['name']} (gone)")
                continue
            reason = broadcast_skip_reason(device)
            if reason:
                skipped.append(f"{device['name']} ({reason})")
                continue
            if not registry.acquire(device["name"], session_id):
                skipped.append(f"{device['name']} (in use)")
                continue
            try:
                pt.call(device_line(device["index"])
                        + [("enterCommand", [(8, command_text)])])
                sent.append(device["name"])
            except Exception:  # noqa: BLE001
                skipped.append(f"{device['name']} (send failed)")
            finally:
                registry.release(device["name"], session_id)
        safe_send("[ChaserTTY] Broadcast sent to: "
                  + (", ".join(sent) or "none")
                  + ("; skipped: " + ", ".join(skipped) if skipped
                     else "") + "\r\n" + editor.prompt)

    def process_items(items):
        nonlocal escape_pending, broadcast_pending
        nonlocal dialog_deadline, dialog_hint_shown, dialog_kind
        for kind, value in items:
            if kind == "send":
                safe_send(value)
            elif kind == "command":
                if broadcast_pending is not None:
                    (command_text, targets), broadcast_pending = \
                        broadcast_pending, None
                    if value.strip().lower() == "yes":
                        do_broadcast(command_text, targets)
                    else:
                        safe_send("[ChaserTTY] Broadcast cancelled.\r\n"
                                  + editor.prompt)
                    return
                bridge_command = (
                    not selected_pc
                    and not out_filter.waiting_input
                    and not out_filter.waiting_password
                    and not out_filter.waiting_return)
                if bridge_command and value.strip().startswith("!send "):
                    start_send_file(value.strip()[6:].strip())
                    return
                if bridge_command and \
                        value.strip().startswith("!broadcast "):
                    ask_broadcast(value.strip()[11:].strip())
                    return
                if menu_mode and selected_pc \
                        and value.strip().lower() == "exit" \
                        and not out_filter.busy:
                    back_to_menu()
                    return
                if menu_mode and value.strip().lower() in ("exit", "logout") \
                        and editor.prompt.endswith(">") \
                        and not out_filter.busy \
                        and not out_filter.waiting_input \
                        and not out_filter.waiting_return:
                    # Exit from user EXEC returns to the device menu
                    # instead of logging the console out again. From
                    # privileged EXEC the first exit still logs out
                    # like a real console, Press RETURN lands back at
                    # Router>, and the second exit reaches this menu.
                    # Ctrl+] does the same from any mode.
                    back_to_menu()
                    return
                if not out_filter.waiting_password:
                    transcript(editor.prompt + value)
                if out_filter.waiting_input:
                    # Answering a dialog question with no console
                    # cable in Physical mode used to hang in
                    # silence, on switches too. Arm the guard for
                    # every question, initial and setup alike: any
                    # device output clears it in forward(), silence
                    # shows why. The answer itself is forwarded
                    # unchanged below.
                    dialog_kind = "initial configuration" \
                        if "initial configuration dialog" in \
                        (editor.prompt or "") else "setup"
                    if dialog_kind == "initial configuration":
                        out_filter.dialog_mode = True
                    dialog_deadline = time.monotonic() \
                        + dialog_timeout
                    dialog_hint_shown = False
                pending.append(value)
            elif kind == "tab":
                do_tab()
            elif kind == "help":
                do_help()
            elif kind == "ctrl_c":
                pending.clear()
                config_lines.clear()
                if pt is not None:
                    out_filter.expect_echo("")
                    enter_char(3)
            elif kind == "ctrl_z":
                if pt is not None and not out_filter.busy:
                    out_filter.expect_echo("")
                    enter_char(26)
            elif kind == "ctrl_shift_6":
                # IOS escape character, e.g. Ctrl+Shift+6 then x
                # aborts a domain lookup. Forward it and the next
                # byte straight to the device.
                if pt is not None:
                    enter_char(0x1E)
                    escape_pending = True

    def show_menu():
        safe_send(format_menu(menu_devices, registry, session_id,
                              device_ports) + menu_input)

    def refresh_menu(force=False, prefix="\r\n"):
        """Re-query the topology while the menu is open.

        Redraw only when the device list changed, or when forced by
        an empty Enter or r. Devices added or removed in Packet
        Tracer appear without restarting the bridge or PuTTY. This
        never runs inside a device, so a CLI session is not disturbed;
        changes show when the user returns to the menu.
        """
        nonlocal menu_devices
        if pt is None or line is not None:
            return False
        try:
            devices = list_devices(pt)
        except Exception:  # noqa: BLE001 - keep the list we have
            return False
        if not force and devices_signature(devices) == \
                devices_signature(menu_devices) and \
                [registry.status(d["name"], session_id) for d in devices] == \
                [registry.status(d["name"], session_id)
                 for d in menu_devices]:
            return False
        menu_devices = devices
        safe_send(prefix)
        show_menu()
        return True

    def open_selected(index, verb="connected to"):
        """Open device index on the current PT connection. True on success."""
        nonlocal line, line_uuid, selected, selected_name, escape_pending
        nonlocal password_hint_shown, selected_pc
        nonlocal pc_window_size, pc_resize_pending, next_pc_size_poll
        nonlocal session_physical, session_console_proven
        nonlocal console_misses, next_console_check
        nonlocal silent_deadline, silent_hint_shown
        escape_pending = False
        password_hint_shown = False
        opened_device = None
        if menu_mode:
            # Direct device ports bypass the menu pick, so the
            # console check runs here too. A fixed --device-index
            # is the explicit fallback and is never blocked.
            try:
                devices = list_devices(pt)
            except Exception:  # noqa: BLE001 - open will report it
                devices = []
            for device in devices:
                if device["index"] == index:
                    opened_device = device
                    if needs_console(device):
                        safe_send("\r\n"
                                  + console_steps(device, devices))
                        return False
        try:
            name, prompt, new_line, new_uuid = _open_device(pt, index)
        except Exception as exc:  # noqa: BLE001
            safe_send(f"\r\n[ChaserTTY] Could not open device: {exc}\r\n")
            return False
        if not registry.acquire(name, session_id):
            safe_send(f"\r\n[ChaserTTY] {name} is in use by another "
                      "PuTTY session. Pick a free device.\r\n")
            return False
        if selected_name and selected_name != name:
            histories[selected_name] = editor.history
            registry.release(selected_name, session_id)
        selected, selected_name = index, name
        selected_pc = is_pc_prompt(prompt)
        session_physical = bool(opened_device
                                and opened_device.get("physical")
                                is not False
                                and not selected_pc)
        session_console_proven = bool(
            opened_device and opened_device.get("console") is True)
        console_misses = 0
        next_console_check = time.monotonic() \
            + console_check_interval
        # Silent session guard, audit 2026-12-26 case 5: a
        # Physical device with no cable or no power can open
        # with no prompt and then say nothing, and the dialog
        # guard never arms because no question was answered.
        # Arm a deadline instead. Any device output clears it
        # in forward(); silence prints the likely cause and
        # the way out. The session is never cut by this guard.
        silent_hint_shown = False
        silent_deadline = time.monotonic() + dialog_timeout \
            if not selected_pc and not (prompt or "").strip() \
            and physical_mode(pt) is not False else None
        out_filter.dialog_mode = bool(
            prompt and "initial configuration dialog" in prompt)
        pc_window_size = None
        pc_resize_pending = False
        next_pc_size_poll = 0.0
        line, line_uuid = new_line, new_uuid
        state = saved_states.pop(name, None)
        if state:
            # Left mid-prompt via Ctrl+]: the device still waits
            # there, so restore that state instead of pretending a
            # fresh prompt. Typing would otherwise echo a password.
            out_filter.waiting_input = state["waiting_input"]
            out_filter.waiting_password = state["waiting_password"]
            out_filter.waiting_return = state["waiting_return"]
            out_filter.last_line = state["last_line"]
            out_filter._awaiting = state["busy"]
            out_filter._pager_waiting = state["pager"]
            out_filter._more_shown = state["pager"]
            out_filter._pager_seen = state["pager"]
            out_filter.dialog_mode = state.get("dialog_mode", False)
            editor.secret = state["waiting_password"]
            editor.record_history = not state["waiting_input"]
        editor.history = histories.get(name, [])
        editor.line = ""
        editor.pos = 0
        out_filter.prompt = prompt
        out_filter._last_prompt = prompt
        editor.prompt = prompt
        if not state and prompt and not PROMPT_RE.match(prompt.strip()) \
                and not PC_PROMPT_RE.match(prompt.strip()):
            # Opened straight into a question, e.g. the initial
            # configuration dialog on a fresh router. It must accept
            # an answer at once, and a Password: prompt must not echo.
            out_filter.waiting_input = True
            out_filter.waiting_password = bool(re.search(
                r"(?i)\bpassword\s*:\s*$", prompt.strip()))
            out_filter.last_line = prompt
            editor.secret = out_filter.waiting_password
            editor.record_history = False
        if selected_pc:
            # CMD look: black background, light grey text, full
            # window even after a resize. See PC_BG_ON. Reset on
            # the way back to the menu.
            safe_send(PC_BG_ON + "\x1b[2J\x1b[H")
        safe_send(f"ChaserTTY {__version__} {verb} {name} "
                  "(Packet Tracer IPC)\r\n")
        if menu_mode and not selected_pc:
            safe_send("Bridge commands: !send <config file>, "
                      "!broadcast <command> (asks first).\r\n")
        if menu_mode and selected_pc:
            # Short on purpose: the background paint erases column
            # 80, so PC lines must not wrap at 80. See PC_BG_PAINT.
            safe_send("Ctrl+] or exit returns to the device menu.\r\n")
        elif menu_mode:
            safe_send("Ctrl+] returns to the device menu from any "
                      "prompt, including Password:. Ctrl+C does the "
                      "same at Password:. Exit twice also works from "
                      "the user prompt.\r\n")
        if state and state["waiting_password"]:
            safe_send("[ChaserTTY] Ctrl+] or Ctrl+C returns to the "
                      "device menu.\r\nPassword: ")
        elif state and state["waiting_input"] and state["last_line"]:
            safe_send(state["last_line"].strip() + " ")
        elif state and state["pager"]:
            safe_send(" --More-- ")
        elif state and state["waiting_return"]:
            safe_send("Press RETURN to get started.\r\n")
        elif prompt:
            if menu_mode and out_filter.waiting_password:
                password_hint_shown = True
                safe_send("[ChaserTTY] Ctrl+] or Ctrl+C returns to "
                          "the device menu.\r\n")
            safe_send(prompt)
        log(f"{verb} {name}")
        return True

    def back_to_menu():
        nonlocal line, line_uuid, selected, selected_name, menu_input
        nonlocal escape_pending, next_menu_refresh, out_filter, selected_pc
        nonlocal pc_window_size, pc_resize_pending, dialog_deadline
        nonlocal session_physical, session_console_proven
        nonlocal console_misses, silent_deadline
        session_physical = False
        session_console_proven = False
        console_misses = 0
        if selected_pc:
            # Restore PuTTY window background and colors, clear so
            # no black box is left behind the menu.
            safe_send(PC_BG_OFF + "\x1b[2J\x1b[H")
        if selected_name:
            registry.release(selected_name, session_id)
        selected_pc = False
        pc_window_size = None
        pc_resize_pending = False
        config_lines.clear()
        escape_pending = False
        dialog_deadline = None
        silent_deadline = None
        if selected_name:
            histories[selected_name] = editor.history
            saved_states[selected_name] = {
                "waiting_input": out_filter.waiting_input,
                "waiting_password": out_filter.waiting_password,
                "waiting_return": out_filter.waiting_return,
                "last_line": out_filter.last_line,
                "busy": out_filter.busy,
                "pager": out_filter.pager_active
                or out_filter.more_shown or out_filter.pager_seen,
                "dialog_mode": out_filter.dialog_mode,
            }
        editor.secret = False
        editor.record_history = True
        editor.prompt = ""
        # Fresh filter for the menu and the next device. The saved
        # state above restores this device if the user returns to it.
        # Without this, pager or password state from the device just
        # left leaked into the next one.
        out_filter = OutputFilter()
        pending.clear()
        editor.line = ""
        editor.pos = 0
        menu_input = ""
        selected = None
        selected_name = ""
        line = None
        # Keep the IPC connection. Closing it here and reconnecting
        # broke the escape from a password prompt on real Packet
        # Tracer 2026-12-24: the session sat at "Packet Tracer
        # disconnected. Waiting to reconnect" and never reached the
        # menu. Unsubscribe from this device output instead and show
        # a freshly queried menu at once. Reconnect is only for
        # Packet Tracer really closing.
        if pt is not None and line_uuid is not None:
            try:
                pt.unsubscribe_output("TerminalLine", line_uuid)
            except Exception:  # noqa: BLE001 - output filter guards
                pass
        line_uuid = None
        safe_send("\r\n")
        if pt is not None and not pt.closed.is_set():
            if not refresh_menu(force=True, prefix=""):
                show_menu()
            next_menu_refresh = time.monotonic() \
                + menu_refresh_interval

    def process_menu_input(data):
        nonlocal menu_input, menu_devices
        data = re.sub(rb"\x1b\[[0-9;]*[A-Za-z~]|\x1bO[A-Za-z]", b"", data)
        for byte in data:
            if byte in (13, 10):
                safe_send("\r\n")
                choice = menu_input.strip()
                menu_input = ""
                if choice.lower() in ("", "r"):
                    # Manual refresh: re-query the topology now.
                    if not refresh_menu(force=True, prefix=""):
                        show_menu()
                    return
                if choice.isdigit():
                    # The topology may have changed since the list was
                    # drawn. If it did, redraw and let the user pick
                    # from the current list instead of opening the
                    # wrong device by a stale number.
                    if refresh_menu(prefix=""):
                        return
                    if 1 <= int(choice) <= len(menu_devices):
                        device = menu_devices[int(choice) - 1]
                        if needs_console(device):
                            # Refuse before any session opens: in
                            # Physical mode this CLI cannot answer
                            # until the console cable is connected,
                            # and opening it only hangs at the
                            # initial configuration dialog.
                            safe_send(console_steps(device,
                                                    menu_devices))
                            show_menu()
                            return
                        if open_selected(device["index"]):
                            return
                        refresh_menu(force=True, prefix="")
                        return
                safe_send("[ChaserTTY] Type a number from the "
                          "list, or r to refresh.\r\n")
                refresh_menu(force=True, prefix="")
                return
            if byte in (8, 127):
                if menu_input:
                    menu_input = menu_input[:-1]
                    safe_send("\x08 \x08")
            elif 32 <= byte <= 126:
                menu_input += chr(byte)
                safe_send(chr(byte))

    def process_input_clean(data):
        nonlocal escape_pending
        if line is None:
            if pt is not None:
                process_menu_input(data)
            else:
                menu_buffer.extend(data)
            return
        if menu_mode and b"\x1d" in data:
            # Ctrl+] always returns to the menu: pager, busy, a
            # question, and the password prompt included. Without
            # this, exit typed at Password: looped Bad passwords
            # and there was no way back to the device menu.
            head, _, tail = data.partition(b"\x1d")
            if head:
                process_input_clean(head)
            if line is not None:
                back_to_menu()
            if tail:
                process_input_clean(tail)
            return
        if menu_mode and out_filter.waiting_password and b"\x03" in data:
            # Ctrl+C at Password: returns to the menu, like Ctrl+].
            # Exit typed there stays a password attempt, as on a real
            # console, since a password can be the word exit. Outside
            # the password prompt Ctrl+C keeps its normal meaning.
            head, _, tail = data.partition(b"\x03")
            if head:
                process_input_clean(head)
            if line is not None and out_filter.waiting_password:
                back_to_menu()
            if tail:
                process_input_clean(tail)
            return
        if escape_pending:
            # Byte after Ctrl+Shift+6, usually x. It belongs to the
            # device, not the line editor.
            enter_char(data[0])
            escape_pending = False
            if len(data) > 1:
                process_input_clean(data[1:])
            return
        if pt is not None and (out_filter.pager_active
                               or out_filter.more_shown
                               or out_filter.pager_seen):
            # The pager owns the keyboard while its marker is on
            # screen: Space pages, Enter shows one more line, q
            # quits, Ctrl+C interrupts. Rest is ignored, like a
            # real IOS pager. Ignored input must not reach the line
            # editor: queued there, it ran as commands once the
            # prompt returned and output leaked back as invalid
            # input. more_shown and pager_seen matter when a stray
            # or repeated marker chunk cleared pager_active but the
            # device still waits at --More--: without them Enter
            # fell into the busy branch below, was ignored, and
            # the pager never advanced while Ctrl+C still worked.
            # Keypad Enter can arrive as ESC O M; it is still Enter.
            data = data.replace(b"\x1bOM", b"\r")
            previous = None
            for byte in data:
                if escape_pending:
                    enter_char(byte)
                    escape_pending = False
                elif byte == 0x1E:  # Ctrl+Shift+6
                    enter_char(byte)
                    escape_pending = True
                elif byte in (32, 13, 113, 3):
                    out_filter.expect_echo("")
                    if byte == 3:
                        pending.clear()
                        # Print ^C before the device answers, or its
                        # prompt can land first and ^C trails after it.
                        safe_send("^C")
                    enter_char(byte)
                    out_filter.pager_key_sent()
                elif byte == 10 and previous != 13:
                    # LF alone is Enter. CRLF is one Enter, not two:
                    # the CR above already advanced one line, and a
                    # raw LF sent to the device quits its pager.
                    out_filter.expect_echo("")
                    enter_char(13)
                    out_filter.pager_key_sent()
                previous = byte
            return
        if pt is not None and out_filter.busy \
                and not out_filter.waiting_input \
                and not out_filter.waiting_return:
            # A command is running and no prompt is back yet: output
            # streaming, a pager page on its way, or a domain lookup
            # translating. Only interrupt keys reach the device.
            # Everything else is ignored instead of being edited and
            # queued, which is how typed input used to leak back as
            # commands after the prompt returned.
            for byte in data:
                if escape_pending:
                    enter_char(byte)
                    escape_pending = False
                elif byte == 0x1E:  # Ctrl+Shift+6, then x aborts lookup
                    enter_char(byte)
                    escape_pending = True
                elif byte == 3:  # Ctrl+C interrupts the running command
                    pending.clear()
                    out_filter.expect_echo("")
                    safe_send("^C")
                    enter_char(3)
            return
        if b"\x1e" in data:
            head, _, tail = data.partition(b"\x1e")
            if head:
                process_items(editor.feed(head))
            if pt is not None:
                enter_char(0x1E)
                escape_pending = True
            if tail:
                process_input_clean(tail)
            return
        process_items(editor.feed(data))

    def process_input(data):
        nonlocal pc_window_size, pc_resize_pending
        clean, sizes = size_parser.feed(data)
        for size in sizes:
            if selected_pc and size != pc_window_size:
                if pc_window_size is not None:
                    pc_resize_pending = True
                pc_window_size = size
        if clean:
            process_input_clean(clean)
        pc_paint_if_safe()

    wake_echo = False  # queued command still needs its echo after wake

    def flush_pending():
        nonlocal wake_echo
        if not pending and config_lines and pt is not None \
                and line is not None and not out_filter.busy \
                and not out_filter.waiting_input \
                and not out_filter.waiting_return \
                and not out_filter.pager_active:
            config_line = config_lines.popleft()
            # Sent config lines are recorded explicitly, secret
            # values redacted by transcript(), so the log shows
            # what was sent without holding the secrets.
            transcript(editor.prompt + config_line)
            pending.append(config_line)
            if not config_lines:
                safe_send("[ChaserTTY] Config file sent.\r\n")
        while pending and pt is not None and line is not None \
                and not out_filter.pager_active:
            if out_filter.waiting_return:
                # Logged out at Press RETURN. Only a key press wakes
                # the console, enterCommand does nothing there. An
                # empty Enter is the wake itself; a typed command
                # stays queued and runs once the prompt is back.
                out_filter.waiting_return = False
                out_filter.expect_echo("")
                enter_char(13)
                if not pending[0].strip():
                    pending.popleft()
                else:
                    wake_echo = True
                break
            if out_filter.busy and not out_filter.waiting_input:
                break
            command = pending.popleft()
            if wake_echo:
                # The command was typed at the logout screen, before
                # the prompt came back. Echo it after the prompt like
                # a real console, else the next prompt lands on the
                # same line: Router>Router#
                wake_echo = False
                safe_send(command + "\r\n")
            send_command(command)

    try:
        while not client_dead.is_set():
            if pt is not None and pt.closed.is_set():
                log("Packet Tracer closed the IPC connection, "
                    "waiting to reconnect")
                pt.close()
                pt = None
                retry_at = 0.0
            if pt is None and time.monotonic() >= retry_at:
                out_filter = OutputFilter()
                try:
                    candidate = PTMP(app_id, app_key, host=pt_host,
                                     port=pt_port)
                    # Set before subscribing so no output is lost.
                    candidate.on_output = forward
                    candidate.connect()
                    candidate.start_reader()
                    devices = None
                    if selected is None or (menu_mode and selected_name):
                        devices = list_devices(candidate)
                        if selected is not None and not any(
                                d["index"] == selected and
                                d["name"] == selected_name
                                for d in devices):
                            # Topology changed while disconnected.
                            selected = None
                            selected_name = ""
                        if selected is None and not devices \
                                and not menu_mode:
                            raise RuntimeError(
                                "no device with a CLI in the topology yet")
                except AuthError as exc:
                    end_reason = f"authentication failed: {exc}"
                    hold_error(str(exc))
                    return
                except Exception as exc:  # noqa: BLE001
                    try:
                        candidate.close()
                    except Exception:  # noqa: BLE001
                        pass
                    if str(exc) != last_wait_reason:
                        log(f"waiting for Packet Tracer: {exc}")
                        last_wait_reason = str(exc)
                    if not waiting_announced:
                        if ever_connected:
                            safe_send("\r\n[ChaserTTY] Packet Tracer "
                                      "disconnected. Waiting to "
                                      "reconnect. Commands you type now "
                                      "are queued.\r\n")
                        else:
                            safe_send("[ChaserTTY] Waiting for Packet "
                                      "Tracer. Open Packet Tracer and "
                                      "your topology, this session "
                                      "connects on its own.\r\n")
                        waiting_announced = True
                    retry_at = time.monotonic() + delay
                    delay = min(delay * 2, max_delay)
                else:
                    pt = candidate
                    delay = reconnect_delay
                    waiting_announced = False
                    last_wait_reason = ""
                    if selected is None:
                        menu_devices = devices
                        menu_input = ""
                        ever_connected = True
                        safe_send(f"ChaserTTY {__version__} connected "
                                  "to Packet Tracer\r\n")
                        show_menu()
                        next_menu_refresh = time.monotonic() \
                            + menu_refresh_interval
                        if menu_buffer:
                            buffered = bytes(menu_buffer)
                            menu_buffer.clear()
                            process_menu_input(buffered)
                    else:
                        verb = "reconnected to" if ever_connected \
                            else "connected to"
                        if open_selected(selected, verb):
                            ever_connected = True
                            if editor.line:
                                safe_send(editor.line)
                        else:
                            pt.close()
                            pt = None
                            if menu_mode:
                                selected = None
                                selected_name = ""
                            retry_at = time.monotonic() + delay
            try:
                data = incoming.get(
                    timeout=0.02 if pc_idle() else 0.1)
            except queue.Empty:
                data = b""
            if data is None:
                if not ever_connected:
                    end_reason = ("PuTTY disconnected while waiting "
                                  "for Packet Tracer")
                return
            try:
                if pc_idle() and time.monotonic() \
                        >= next_pc_size_poll:
                    # Ask PuTTY its size. The reply is parsed in
                    # process_input and a changed size repaints at
                    # once, so maximize adapts in about one poll
                    # interval. Guarded to the idle PC prompt: no
                    # query while busy, paging, at a question, or
                    # with a half-typed line, and never in the menu
                    # or a router session.
                    next_pc_size_poll = time.monotonic() \
                        + PC_SIZE_POLL_INTERVAL
                    safe_send(PC_SIZE_QUERY)
                pc_paint_if_safe()
                if pc_idle() \
                        and time.monotonic() >= next_pc_bg_reassert:
                    # Fallback for a terminal that never answers
                    # the size query: re-assert on a slow timer.
                    next_pc_bg_reassert = time.monotonic() \
                        + PC_BG_REASSERT_INTERVAL
                    safe_send(PC_BG_PAINT)
                if menu_mode and pt is not None and line is None \
                        and time.monotonic() >= next_menu_refresh:
                    # Dynamic discovery while the menu is open. Only
                    # a changed list redraws, typed input is kept.
                    next_menu_refresh = time.monotonic() \
                        + menu_refresh_interval
                    refresh_menu()
                if data:
                    process_input(data)
                flush_pending()
                if menu_mode and session_physical \
                        and line is not None and not selected_pc \
                        and pt is not None \
                        and not capture["active"] \
                        and time.monotonic() >= next_console_check:
                    next_console_check = time.monotonic() \
                        + console_check_interval
                    if physical_mode(pt) is False:
                        # Switched to Logical mid-session: no cable
                        # is normal there, never disturb the CLI.
                        # Keep session_physical set so the check
                        # resumes if the user flips back to
                        # Physical with the cable gone. Pipeline
                        # QA 2026-12-26: clearing it here let a
                        # cable removed during a Logical detour
                        # stay undetected back in Physical.
                        pass
                    else:
                        state = console_state(pt, selected, selected_name)
                        pc_name, pc_power = (None, None)
                        if state["verdict"] is True:
                            pc_name, pc_power = console_pc_state(
                                pt, selected, selected_name)
                        lost = None
                        if state["verdict"] is False:
                            lost = {"wrong-port": "wrong port",
                                    "wrong-cable": "wrong cable",
                                    }.get(state["reason"],
                                          "cable removed")
                        elif pc_power is False:
                            lost = "console PC powered off"
                        elif state["verdict"] is True:
                            session_console_proven = True
                            console_misses = 0
                        elif session_console_proven:
                            # Was proven connected, now IPC stops
                            # answering for the cable. Three misses
                            # in a row is a pulled cable, one miss
                            # can be a transient IPC hiccup.
                            console_misses += 1
                            if console_misses >= 3:
                                lost = "cable removed"
                        if lost:
                            safe_send(
                                "\r\n[ChaserTTY] Console connection "
                                f"to {selected_name} lost ({lost}) "
                                "in Physical mode. Session closed, "
                                "back to the device menu. Reconnect "
                                "the console cable from a powered PC "
                                "RS232 port to the Console port, "
                                "then pick the device again.\r\n")
                            back_to_menu()
                if dialog_deadline is not None \
                        and not dialog_hint_shown \
                        and line is not None \
                        and time.monotonic() >= dialog_deadline:
                    dialog_hint_shown = True
                    dialog_deadline = None
                    safe_send(
                        "\r\n[ChaserTTY] The device did not answer "
                        f"the {dialog_kind} dialog. In "
                        "Physical mode this usually means the "
                        "console cable is not connected from a PC "
                        f"to {selected_name}, or the device is "
                        "powered off.\r\n"
                        "Connect the console cable in Physical "
                        "mode, or check the power, then press "
                        "Enter here. Ctrl+] returns to the device "
                        "menu.\r\n")
                if silent_deadline is not None \
                        and not silent_hint_shown \
                        and line is not None \
                        and time.monotonic() >= silent_deadline:
                    silent_hint_shown = True
                    silent_deadline = None
                    safe_send(
                        "\r\n[ChaserTTY] The device did not answer: "
                        f"no prompt from {selected_name}. In "
                        "Physical mode this usually means the "
                        "console cable is not connected from a PC "
                        f"to {selected_name}, or the device is "
                        "powered off.\r\n"
                        "Connect the console cable in Physical "
                        "mode, or check the power, then press "
                        "Enter here. Ctrl+] returns to the device "
                        "menu.\r\n")
            except Exception as exc:  # noqa: BLE001
                log(f"connection lost: {exc}")
                if pt is not None:
                    pt.close()
                    pt = None
                retry_at = 0.0
    except Exception as exc:  # noqa: BLE001
        end_reason = f"unexpected error: {exc}"
        hold_error(f"Unexpected bridge error: {exc}")
    finally:
        if selected_name:
            registry.release(selected_name, session_id)
        if pt is not None:
            pt.close()
        client_dead.set()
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
        # Managed shutdown: join the reader so no daemon thread is
        # left printing into a finalizing interpreter (Python 3.13
        # CI crash after all tests passed).
        if client_reader is not threading.current_thread():
            client_reader.join(timeout=2.0)
        log(f"session ended: {end_reason}")


def main(argv=None):
    parser = argparse.ArgumentParser(description="ChaserTTY Packet Tracer PuTTY bridge")
    parser.add_argument("--device-index", type=int, default=None,
                        help="skip the device menu and open this topology "
                             "index directly (fallback if listing fails)")
    parser.add_argument("--port", type=int, default=2323)
    parser.add_argument("--device-ports", type=int, default=20,
                        help="also listen on 2331..2330+N (indexes "
                             "0..N-1), one port "
                             "per topology index, 0 disables")
    parser.add_argument("--diagnose-console", nargs="?", const="",
                        default=None, metavar="DEVICE",
                        help="print raw IPC console probe returns "
                             "for DEVICE (or all devices) and exit; "
                             "no PuTTY listener is started")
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
    if args.diagnose_console is not None:
        pt = PTMP(app_id, app_key)
        try:
            pt.connect()
            pt.start_reader()
            print(diagnose_console(pt, args.diagnose_console or None))
        finally:
            pt.close()
        return
    if args.device_index is None:
        # Fallback: "device_index" in config.local.json skips the menu.
        here = os.path.dirname(os.path.abspath(__file__))
        for path in (os.environ.get("CHASERTTY_CONFIG", ""),
                     os.path.join(os.path.dirname(here),
                                  "config.local.json"),
                     os.path.join(os.getcwd(), "config.local.json")):
            if path and os.path.isfile(path):
                try:
                    with open(path, encoding=ENC) as fh:
                        value = json.load(fh).get("device_index")
                    if isinstance(value, int):
                        args.device_index = value
                except (OSError, ValueError):
                    pass
                break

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
    target = (f"device index {args.device_index}"
              if args.device_index is not None else "device menu")
    safe_log(f"listening on 127.0.0.1:{args.port} -> {target}")
    safe_log("PuTTY: Raw, 127.0.0.1, port "
             f"{args.port}. Local echo Force off, local line editing "
             "Force off. Ctrl+C to stop.")

    def serve(listener, auto_index=None):
        while True:
            try:
                client, addr = listener.accept()
            except OSError:
                return
            safe_log(f"client {addr} auto={auto_index}")
            threading.Thread(
                target=handle_client,
                args=(client, args.device_index, app_id, app_key),
                kwargs={"auto_index": auto_index,
                        "device_ports": args.device_ports},
                daemon=True, name="chasertty-session").start()

    # One port per topology index: index 0 is 2331, index 7 is 2338.
    # Save a PuTTY session per device with its port and name. The
    # menu on the main port shows each device port and free/in use.
    for index in range(min(args.device_ports, DEVICE_PORT_COUNT)):
        port = DEVICE_PORT_BASE + index
        if port == args.port:
            continue
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind(("127.0.0.1", port))
            listener.listen(5)
        except OSError as exc:
            safe_log(f"device port {port} unavailable: {exc}")
            listener.close()
            continue
        threading.Thread(target=serve, args=(listener, index),
                         daemon=True,
                         name="chasertty-device-listener").start()
    if args.device_ports:
        safe_log(f"device ports {DEVICE_PORT_BASE}-"
                 f"{DEVICE_PORT_BASE + min(args.device_ports, DEVICE_PORT_COUNT) - 1}, one per "
                 "topology index, shown in the menu.")
    try:
        serve(server)
    except KeyboardInterrupt:
        safe_log("stopped")


if __name__ == "__main__":
    main()

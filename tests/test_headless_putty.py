"""Headless PuTTY harness: fake IOS + terminal emulator.

The socket tests in test_bridge.py read raw bytes. They cannot see what
a PuTTY window actually shows, because the window keeps a scrollback
and the cursor moves. This harness feeds bridge output into a terminal
emulator and scenarios assert on the final screen plus scrollback,
exactly what the user would read and copy. PuTTY local echo is Force
off, the bridge echoes like a real console.
"""
import os
import socket
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import chasertty_bridge as bridge  # noqa: E402


class Terminal:
    """Small VT emulator: grid, scrollback, cursor, ESC[K/D/C/2J/H.

    Backgrounds are modelled the way real PuTTY 0.85 behaved in
    the 2026-12-24 probe: OSC 4 palette and OSC 11 dynamic colour
    changes are ignored, a default cell stays grey, cells exposed
    by a resize start grey, and only SGR 40 erase paints black.
    Erase-to-end-of-line from column 81 paints to the window edge
    even outside an 80-column grid, which is the bridge paint.
    """

    def __init__(self, rows=24, cols=80):
        self.rows, self.cols = rows, cols
        self.grid = [[" "] * cols for _ in range(rows)]
        self.bg = [["default"] * cols for _ in range(rows)]
        self.palette = {}  # OSC 4 overrides, 258 is default bg
        self.cur_bg = None  # SGR background, None means default
        self.scrollback = []
        self.r = self.c = 0
        self.saved = (0, 0)
        self._esc = ""

    def effective_bg(self, row, col):
        cell = self.bg[row][col]
        if cell == "default":
            return self.palette.get(258, "grey")
        return cell

    def all_background(self, color):
        return all(self.effective_bg(r, c) == color
                   for r in range(self.rows)
                   for c in range(self.cols))

    def resize(self, rows, cols):
        """Grow or shrink like maximizing a PuTTY window."""
        for r in range(min(rows, self.rows)):
            if cols > self.cols:
                self.grid[r] += [" "] * (cols - self.cols)
                self.bg[r] += ["default"] * (cols - self.cols)
            else:
                self.grid[r] = self.grid[r][:cols]
                self.bg[r] = self.bg[r][:cols]
        while len(self.grid) < rows:
            self.grid.append([" "] * cols)
            self.bg.append(["default"] * cols)
        self.grid = self.grid[:rows]
        self.bg = self.bg[:rows]
        self.rows, self.cols = rows, cols
        self.r = min(self.r, rows - 1)
        self.c = min(self.c, cols - 1)

    def _osc(self, seq):
        # Probed real PuTTY ignores OSC 4 and OSC 11 colour changes.
        pass

    def feed(self, text):
        for char in text:
            if self._esc:
                self._esc += char
                if self._esc.startswith("\x1b]"):
                    # OSC sequence, ends at BEL.
                    if char == "\x07":
                        self._osc(self._esc)
                        self._esc = ""
                    continue
                if self._esc in ("\x1b7", "\x1b8"):
                    if self._esc == "\x1b7":
                        self.saved = (self.r, self.c)
                    else:
                        self.r, self.c = self.saved
                    self._esc = ""
                elif char.isalpha() or char == "~":
                    self._escape(self._esc)
                    self._esc = ""
                continue
            if char == "\x1b":
                self._esc = char
            elif char == "\r":
                self.c = 0
            elif char == "\n":
                self._newline()
            elif char == "\x08":
                self.c = max(0, self.c - 1)
            elif char == "\x07":
                pass
            elif char == "\t":
                self.c = min(self.cols - 1, (self.c // 8 + 1) * 8)
            elif char >= " ":
                if self.c >= self.cols:
                    self.c = 0
                    self._newline()
                self.grid[self.r][self.c] = char
                self.bg[self.r][self.c] = self.cur_bg or "default"
                self.c += 1

    def _newline(self):
        if self.r == self.rows - 1:
            self.scrollback.append("".join(self.grid[0]).rstrip())
            self.grid.pop(0)
            self.bg.pop(0)
            self.grid.append([" "] * self.cols)
            self.bg.append([self.cur_bg or "default"] * self.cols)
        else:
            self.r += 1
        self.c = 0

    def _escape(self, seq):
        body = seq[1:]
        if not body.startswith("["):
            return
        final = body[-1]
        params = body[1:-1]
        count = int(params) if params.isdigit() else 1
        erase_bg = self.cur_bg or "default"
        if final == "K":
            for col in range(self.c, self.cols):
                self.grid[self.r][col] = " "
                self.bg[self.r][col] = erase_bg
        elif final == "D":
            self.c = max(0, self.c - count)
        elif final == "C":
            self.c = min(self.cols - 1, self.c + count)
        elif final == "J" and params == "2":
            self.grid = [[" "] * self.cols for _ in range(self.rows)]
            self.bg = [[erase_bg] * self.cols
                       for _ in range(self.rows)]
            self.r = self.c = 0
        elif final == "J":
            # Erase below the cursor, prompt text before it stays.
            for col in range(self.c, self.cols):
                self.grid[self.r][col] = " "
                self.bg[self.r][col] = erase_bg
            for row in range(self.r + 1, self.rows):
                self.grid[row] = [" "] * self.cols
                self.bg[row] = [erase_bg] * self.cols
        elif final == "m":
            for param in params.split(";"):
                if param in ("", "0"):
                    self.cur_bg = None
                elif param == "40":
                    self.cur_bg = "black"
                elif param == "49":
                    self.cur_bg = None
        elif final == "H":
            parts = params.split(";")
            if len(parts) == 2 and all(p.isdigit() for p in parts):
                self.r = min(self.rows - 1, int(parts[0]) - 1)
                self.c = min(self.cols - 1, int(parts[1]) - 1)
            else:
                self.r = self.c = 0

    def screen(self):
        lines = ["".join(row).rstrip() for row in self.grid]
        while lines and not lines[-1]:
            lines.pop()
        return "\n".join(lines)

    def full_text(self):
        return "\n".join(self.scrollback + [self.screen()])

    def cursor_line(self):
        return "".join(self.grid[self.r]).rstrip()


def putty_local_echo(term, data):
    """Echo typed bytes the way PuTTY Raw with local echo on does."""
    i = 0
    while i < len(data):
        byte = data[i]
        i += 1
        if byte == 0x1B:  # escape sequence, PuTTY echoes nothing
            if i < len(data) and data[i] in (0x5B, 0x4F):  # [ or O
                i += 1
                while i < len(data) and not (0x40 <= data[i] <= 0x7E):
                    i += 1
                i += 1
            continue
        if byte == 0x0D:  # Enter
            term.feed("\r\n")
        elif byte in (0x08, 0x7F):  # Backspace erases one cell
            term.feed("\x08 \x08")
        elif byte == 0x09:  # Tab moves to the next tab stop
            term.feed("\t")
        elif byte == 0x03:
            term.feed("^C")
        elif byte == 0x1A:
            term.feed("^Z")
        elif 0x20 <= byte <= 0x7E:
            term.feed(chr(byte))
        # Escape sequences and other controls echo nothing.


VERSION_PAGE_1 = "\n".join(
    [f"Cisco IOS Software, line {i}" for i in range(1, 10)])
VERSION_PAGE_2 = "\n".join(
    [f"Processor board line {i}" for i in range(1, 10)])


class FakeIOS:
    """PTMP server with IOS modes, paging, and realistic chunking."""

    def __init__(self, marker_split=None):
        self.marker_split = marker_split  # None, "early", "late"
        self.commands = []
        self.connections = 0
        self.physical = False  # Physical workspace shown
        self.console_links = set()  # device names with console cable
        self.console_cable_type = {}
        self.console_remote = {}  # device name -> far-end port name
        self.pc_power = {}  # PC name -> bool, default on
        self.current = None
        self.listener = None
        self.port = None
        # Index 0 has no CLI, like the power device in the real lab.
        self.devices = [
            {"name": "Power Distribution Device0",
             "model": "Power Distribution Device", "cli": False},
            {"name": "Router0", "model": "2911", "cli": True,
             "mode": "user", "line_text": "", "pager_page": 0,
             "marker_style": "space"},
            {"name": "Switch0", "model": "2960", "cli": True,
             "mode": "user", "line_text": "", "pager_page": 0,
             "marker_style": "space"},
            {"name": "PC0", "model": "PC-PT", "cli": True,
             "mode": "pc", "line_text": "", "pager_page": 0,
             "marker_style": "space"},
        ]

    def prompt_of(self, dev):
        if dev["mode"] == "pc":
            return "C:\\>"
        base = dev["name"].rstrip("0123456789")
        return {"user": f"{base}>", "priv": f"{base}#",
                "config": f"{base}(config)#", "logout": "",
                "dialog": "Would you like to enter the initial "
                          "configuration dialog? [yes/no]: "}[dev["mode"]]

    def start(self):
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", self.port or 0))
        self.listener.listen(5)
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def stop(self):
        for sock in (self.listener, self.current):
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                sock.close()
        self.listener = self.current = None

    def _accept(self):
        while self.listener is not None:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            self.connections += 1
            self.current = conn
            threading.Thread(target=self._serve, args=(conn,),
                             daemon=True).start()

    def _read_frame(self, conn, buf):
        while b"\0" not in buf:
            data = conn.recv(65536)
            if not data:
                raise EOFError
            buf += data
        head, buf = buf.split(b"\0", 1)
        length = int(head)
        while len(buf) < length:
            data = conn.recv(65536)
            if not data:
                raise EOFError
            buf += data
        return bridge.decode_payload(buf[:length]), buf[length:]

    def _output(self, conn, text):
        conn.sendall(bridge.encode_frame(
            [103, 0, 0, 0, "outputWritten", 0, text]))

    def _marker(self, conn, dev=None):
        self._marker_once(conn, dev)
        if dev is not None and dev.get("repeat_marker"):
            # Same marker chunk again while it is already on screen.
            # This used to clear the bridge pager state, so Enter
            # was swallowed and only Ctrl+C still worked.
            self._marker_once(conn, dev)

    def _marker_once(self, conn, dev=None):
        if self.marker_split == "early":
            self._output(conn, " --")
            time.sleep(0.02)
            self._output(conn, "More-- ")
        elif self.marker_split == "late":
            self._output(conn, " --More-")
            time.sleep(0.02)
            self._output(conn, "- ")
        elif dev is not None and dev.get("pager_marker"):
            self._output(conn, dev["pager_marker"])
        elif dev is not None and dev.get("marker_style") == "crlf":
            # Defensive shape only. The marker captured live on a
            # 2960 switch is " --More-- ", one chunk, like a router.
            self._output(conn, " --More--\r\n")
        else:
            self._output(conn, " --More-- ")

    def _command(self, conn, dev, command):
        self.commands.append(command)
        dev.setdefault("commands", []).append(command)
        if dev["mode"] == "pc":
            if command.strip() == "ipconfig":
                # Real PC shape: blank lines and a prompt with a
                # trailing space, sometimes repeated.
                self._output(conn, f"{command}\n\nIPv4 Address: 0.0.0.0\n"
                                   f"\n{self.prompt_of(dev)} \n"
                                   f"{self.prompt_of(dev)} ")
            elif command.strip().startswith("ping"):
                self._output(conn, f"{command}\nReply from 127.0.0.1: "
                                   f"bytes=32\n{self.prompt_of(dev)}")
            else:
                self._output(conn, f"{command}\n{self.prompt_of(dev)}")
            return
        cmd = command.strip()
        if dev["mode"] == "logout":
            return  # logged out: commands do nothing, RETURN wakes it
        if dev["mode"] == "dialog":
            if dev.get("dialog_stuck"):
                return  # no console cable: answer goes nowhere
            answer = cmd.lower()
            step = dev.get("setup_step")
            if step is None and answer == "yes":
                dev["setup_step"] = 1
                self._output(conn, "\nWould you like to enter basic "
                                   "management setup? [yes/no]: ")
                return
            if step is not None:
                if dev.get("setup_stuck"):
                    return  # setup question never answered
                if step == 1:
                    if answer != "yes":
                        dev["mode"] = "user"
                        dev.pop("setup_step", None)
                        self._output(conn, f"\n{self.prompt_of(dev)}")
                        return
                    dev["setup_step"] = 2
                    self._output(conn, "\nEnter host name [Router]: ")
                    return
                if step == 2:
                    dev["setup_step"] = 3
                    # Plain colon, no bracket: the shape that used
                    # to swallow every setup answer.
                    self._output(conn, "\nEnter enable secret: ")
                    return
                if step == 3:
                    dev["setup_step"] = 4
                    self._output(conn, "\nEnter enable password: ")
                    return
                dev["mode"] = "user"
                dev.pop("setup_step", None)
                self._output(conn, f"\n{self.prompt_of(dev)}")
                return
            dev["mode"] = "user"
            self._output(conn, f"\n{self.prompt_of(dev)}")
            return
        if dev.get("awaiting") == "configure":
            dev["awaiting"] = None
            if cmd in ("", "terminal"):
                dev["mode"] = "config"
                self._output(conn, f"\nEnter configuration commands, "
                                   f"one per line.  End with CNTL/Z.\n"
                                   f"{self.prompt_of(dev)}")
            else:
                self._output(conn, f"\n% Invalid input\n"
                                   f"{self.prompt_of(dev)}")
            return
        if dev.get("awaiting") == "password":
            dev["awaiting"] = None
            if cmd == "testpass":
                dev["mode"] = "user"
                dev["banner"] = False
                self._output(conn, f"\n{self.prompt_of(dev)}")
            else:
                # Bad password: back to Press RETURN, banner and
                # password prompt again on wake. Typing exit here is
                # just a wrong password, the trap from the real lab.
                dev["mode"] = "logout"
                dev["banner"] = True
                self._output(conn, "\n% Bad passwords\n\n\n\n"
                                   "Press RETURN to get started.\n")
            return
        if cmd == "show version":
            dev["pager_page"] = 1
            dev["pager_kind"] = "version"
            self._output(conn, f"{command}\n{VERSION_PAGE_1}\n")
            self._marker(conn, dev)
        elif cmd == "show interfaces":
            dev["pager_page"] = 1
            dev["pager_kind"] = "interfaces"
            self._output(conn, f"{command}\nFastEthernet0/1 is down, "
                               f"line protocol is down\n"
                               f"  Hardware is Lance, address is "
                               f"00d0.bc56.2801\n"
                               f"  MTU 1500 bytes, BW 100000 Kbit\n")
            self._marker(conn, dev)
        elif cmd == "show ip int br":
            # Real lab bug: switch page ends at FastEthernet0/22 with
            # lines still to come, marker chunk carries blank lines
            # after it, and Enter must advance one line at a time.
            dev["pager_page"] = 1
            dev["pager_kind"] = "ipintbr"
            dev["pager_lines"] = [
                "FastEthernet0/23     unassigned      YES manual down"
                "                  down",
                "FastEthernet0/24     unassigned      YES manual down"
                "                  down",
                "Vlan1                unassigned      YES manual down"
                "                  down",
            ]
            dev["pager_marker"] = " --More--\r\n\r\n"
            self._output(conn, f"{command}\nInterface              "
                               f"IP-Address      OK? Method Status\n"
                               f"FastEthernet0/21     unassigned      "
                               f"YES manual down                  down\n"
                               f"FastEthernet0/22     unassigned      "
                               f"YES manual down                  down\n")
            self._marker(conn, dev)
        elif cmd == "foobar":
            # Unknown word at EXEC: IOS tries a domain lookup and
            # waits. Ctrl+Shift+6 then x aborts it, Ctrl+C too.
            dev["translating"] = True
            self._output(conn, f"{command}\nTranslating \"foobar\"..."
                               f"domain server (255.255.255.255)")
        elif cmd == "enable" or cmd.startswith("enable secret") \
                or cmd.startswith("enable password"):
            dev["mode"] = "priv"
            self._output(conn, f"{command}\n{self.prompt_of(dev)}")
        elif cmd == "disable":
            dev["mode"] = "user"
            self._output(conn, f"{command}\n{self.prompt_of(dev)}")
        elif cmd == "exit" and dev["mode"] == "config":
            dev["mode"] = "priv"
            self._output(conn, f"{command}\n{self.prompt_of(dev)}")
        elif cmd == "exit":
            # Real console logout: no prompt until RETURN is pressed.
            # enterCommand cannot wake it, only a key press can.
            dev["mode"] = "logout"
            self._output(conn, f"{command}\n\n\n{dev['name'].rstrip('0123456789')} con0 is now "
                               f"available\n\n\nPress RETURN to get "
                               f"started.\n\n\n")
        elif cmd == "conf":
            # Abbreviated configure asks where from. The question
            # prompt must accept typing, Enter picks terminal.
            dev["awaiting"] = "configure"
            self._output(conn, f"{command}\nConfiguring from terminal, "
                               f"memory, or network [terminal]? ")
        elif cmd == "banner-login":
            dev["awaiting"] = "password"
            self._output(conn, f"{command}\n\nPress RETURN to get "
                               f"started.\n\n\nDilarang masuk\n\n"
                               f"User Access Verification\n\nPassword: ")
        elif cmd in ("configure terminal", "conf t"):
            dev["mode"] = "config"
            self._output(conn, f"{command}\nEnter configuration commands, "
                               f"one per line.  End with CNTL/Z.\n{self.prompt_of(dev)}")
        elif cmd == "show clock":
            self._output(conn, f"{command}\n*05:44:00 UTC Thu Dec 24 2026\n"
                               f"{self.prompt_of(dev)}")
        elif cmd == "":
            self._output(conn, f"\n{self.prompt_of(dev)}")
        else:
            self._output(conn, f"{command}\n% Invalid input detected\n"
                               f"{self.prompt_of(dev)}")

    def _enter_char(self, conn, dev, byte):
        if dev["mode"] == "logout":
            if byte in (13, 10):
                if dev.get("banner"):
                    dev["mode"] = "user"
                    dev["awaiting"] = "password"
                    self._output(conn, "\n\nDilarang masuk\n\n"
                                       "User Access Verification\n\n"
                                       "Password: ")
                else:
                    dev["mode"] = "user"
                    self._output(conn, f"\n{self.prompt_of(dev)}")
            return
        if dev.get("translating"):
            if byte == 0x1E:  # Ctrl+Shift+6 arms the escape character
                dev["escape"] = True
            elif dev.get("escape"):
                dev["escape"] = False
                if byte == ord("x"):
                    dev["translating"] = False
                    self._output(conn, f"\n% Name lookup aborted\n"
                                       f"{self.prompt_of(dev)}")
            elif byte == 3:  # Ctrl+C aborts the lookup too
                dev["translating"] = False
                self._output(conn, f"\n{self.prompt_of(dev)}")
            return
        if dev["pager_page"] and dev.get("pager_kind") == "ipintbr":
            if byte in (13, 10):  # Enter: exactly one more line
                line = dev["pager_lines"].pop(0)
                self._output(conn, f"{line}\n")
                if dev["pager_lines"]:
                    self._marker(conn, dev)
                else:
                    dev["pager_page"] = 0
                    dev.pop("pager_marker", None)
                    self._output(conn, self.prompt_of(dev))
            elif byte == 32:  # Space: the rest of the page
                rest = "\n".join(dev["pager_lines"])
                dev["pager_lines"] = []
                dev["pager_page"] = 0
                dev.pop("pager_marker", None)
                self._output(conn, f"\n{rest}\n{self.prompt_of(dev)}")
            elif byte in (113, 3):  # q or Ctrl+C quits the pager
                dev["pager_page"] = 0
                dev["pager_lines"] = []
                dev.pop("pager_marker", None)
                self._output(conn, f"\n{self.prompt_of(dev)}")
            return
        if dev["pager_page"]:
            if byte == 32:  # Space: lone newline chunk, then next page
                self._output(conn, "\n")
                if dev["pager_page"] == 1:
                    dev["pager_page"] = 2
                    if dev.get("pager_kind") == "interfaces":
                        self._output(conn, "FastEthernet0/2 is down, "
                                           "line protocol is down\n"
                                           "  Hardware is Lance, "
                                           "address is 00d0.bc56.2802\n")
                    else:
                        self._output(conn, f"{VERSION_PAGE_2}\n")
                    self._marker(conn, dev)
                else:
                    dev["pager_page"] = 0
                    if dev.get("pager_kind") == "interfaces":
                        self._output(conn, "Vlan1 is up, line protocol "
                                           f"is up\n{self.prompt_of(dev)}")
                    else:
                        self._output(conn, f"Configuration register is "
                                           f"0x2102\n{self.prompt_of(dev)}")
            elif byte in (13, 10):  # Enter: one more line, marker again
                # Captured live: line chunk, then " --More-- " chunk.
                self._output(conn, "One more line\n")
                self._marker(conn, dev)
            elif byte in (113, 3):  # q or Ctrl+C quits the pager
                dev["pager_page"] = 0
                self._output(conn, f"\n{self.prompt_of(dev)}")
            return
        if byte == 9:  # Tab completion redraws prompt and line
            completed = {"sh": "show ", "en": "enable ",
                         "show cl": "show clock ",
                         "security pass": "security passwords ",
                         "security passwords min-l":
                             "security passwords min-length "}.get(
                             dev["line_text"], dev["line_text"])
            dev["line_text"] = completed
            self._output(conn, f"\n{self.prompt_of(dev)}{completed}")
        elif byte == 0x3F:  # ? help, then redraw
            self._output(conn, f"?\n  clock  Display the system clock\n"
                               f"  version  System hardware and software\n"
                               f"{self.prompt_of(dev)}{dev['line_text']}")
        elif byte == 21:  # Ctrl+U deletes the line, mode kept, silent
            dev["line_text"] = ""
        elif byte == 3:  # Ctrl+C
            dev["line_text"] = ""
            if dev["mode"] == "config":
                # Captured live in Packet Tracer 2026-12-26: one
                # Ctrl+C in config mode exits to privileged EXEC.
                dev["mode"] = "priv"
                self._output(conn, f"\n{self.prompt_of(dev)}\n"
                                   "%SYS-5-CONFIG_I: Configured from "
                                   "console by console\n")
            else:
                self._output(conn, f"\n{self.prompt_of(dev)}")
        elif byte == 26:  # Ctrl+Z leaves config mode, syslog follows
            if dev["mode"] == "config":
                dev["mode"] = "priv"
                self._output(conn, f"^Z\n{self.prompt_of(dev)}\n%SYS-5-CONFIG_I: "
                                   "Configured from console by console\n")
            else:
                self._output(conn, f"\n{self.prompt_of(dev)}")
        elif 0x20 <= byte <= 0x7E:
            dev["line_text"] += chr(byte)
            self._output(conn, chr(byte))

    def _serve(self, conn):
        buf = b""
        try:
            while True:
                fields, buf = self._read_frame(conn, buf)
                kind = fields[0]
                if kind == "0":
                    conn.sendall(bridge.encode_frame([1, "PTMP"]))
                elif kind == "2":
                    conn.sendall(bridge.encode_frame([3, "challenge"]))
                elif kind == "4":
                    conn.sendall(bridge.encode_frame([5, "true"]))
                elif kind == "100":
                    mid = fields[1]
                    index = None
                    if "getDeviceAt" in fields:
                        index = int(fields[fields.index("getDeviceAt") + 2])
                    dev = self.devices[index] if index is not None \
                        and index < len(self.devices) else None
                    if "isPhysicalMode" in fields:
                        value = "true" if self.physical else "false"
                    elif "getDeviceCount" in fields:
                        value = str(len(self.devices))
                    elif dev is None:
                        conn.sendall(bridge.encode_frame([101, mid, "", ""]))
                        continue
                    elif "getConnectionType" in fields or \
                            "getPort1" in fields or \
                            "getPort2" in fields:
                        linked = dev["name"] in self.console_links \
                            or dev["name"] in self.console_remote
                        if not linked:
                            conn.sendall(bridge.encode_frame(
                                [101, mid, "Link",
                                 "IPC Cache entry: "]))
                            continue
                        if "getConnectionType" in fields:
                            value = str(self.console_cable_type.get(
                                dev["name"], 8108))
                        elif "getPort1" in fields:
                            value = dev["name"] \
                                if "getOwnerDevice" in fields \
                                else "Console"
                        elif "getOwnerDevice" in fields:
                            value = "PC0"
                        else:
                            value = self.console_remote.get(
                                dev["name"], "RS 232")
                    elif "getPower" in fields:
                        if "getOwnerDevice" in fields:
                            value = str(self.pc_power.get(
                                "PC0", True)).lower()
                        elif dev["mode"] == "pc":
                            value = str(self.pc_power.get(
                                dev["name"], True)).lower()
                        else:
                            value = str(dev.get("power", True)).lower()
                    elif "getOwnerDevice" in fields:
                        value = "PC0" if dev["name"] in \
                            self.console_links or dev["name"] in \
                            self.console_remote else ""
                    elif "getRemotePortName" in fields:
                        if "getRs232Port" in fields:
                            value = "Console" if self.console_links \
                                or self.console_remote else ""
                        elif dev["mode"] == "pc":
                            conn.sendall(bridge.encode_frame(
                                [101, mid, "Port", "no console"]))
                            continue
                        else:
                            value = self.console_remote.get(
                                dev["name"],
                                "RS232" if dev["name"] in
                                self.console_links else "")
                    elif "getLink" in fields:
                        value = "link-uuid" if dev["name"] in \
                            self.console_links or dev["name"] in \
                            self.console_remote else ""
                    elif "getName" in fields:
                        value = dev["name"]
                    elif "getModel" in fields:
                        value = dev["model"]
                    elif "getPrompt" in fields:
                        if not dev["cli"]:
                            conn.sendall(bridge.encode_frame(
                                [101, mid, "TerminalLine",
                                 "IPC Cache entry: "]))
                            continue
                        value = self.prompt_of(dev)
                    elif "getObjectUuid" in fields:
                        value = f"uuid-{index}"
                    else:
                        value = ""
                    conn.sendall(bridge.encode_frame([102, mid, value]))
                    if "enterCommand" in fields:
                        command = fields[fields.index("enterCommand") + 2]
                        self._command(conn, dev, command)
                    elif "enterChar" in fields:
                        byte = int(fields[fields.index("enterChar") + 2])
                        self._enter_char(conn, dev, byte)
        except (EOFError, OSError):
            pass


class PuttySession:
    """One bridge session driven through the terminal emulator."""

    def __init__(self, fake, **extra):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        self.sock = socket.create_connection(listener.getsockname(),
                                             timeout=10)
        accepted, _ = listener.accept()
        listener.close()
        self.term = Terminal()
        self._lock = threading.Lock()
        self._pump_thread = threading.Thread(
            target=self._pump, daemon=True, name="test-putty-pump")
        self._pump_thread.start()
        self._session_thread = threading.Thread(
            target=bridge.handle_client,
            args=(accepted, None, "net.chasertty.bridge", "test-key"),
            kwargs={"pt_port": fake.port, "reconnect_delay": 0.05,
                    "max_delay": 0.1, "menu_refresh_interval": 0.1,
                    **extra},
            daemon=True, name="test-bridge-session")
        self._session_thread.start()

    def _pump(self):
        held = b""
        try:
            while True:
                data = self.sock.recv(65536)
                if not data:
                    return
                with self._lock:
                    self.term.feed(data.decode("utf-8", errors="replace"))
                    rows, cols = self.term.rows, self.term.cols
                # Real PuTTY Raw answers CSI 18t with its size.
                held += data
                queries = held.count(b"\x1b[18t")
                held = held[-4:]
                for _ in range(queries):
                    self.sock.sendall(
                        f"\x1b[8;{rows};{cols}t".encode())
        except OSError:
            pass

    def select(self, number=1):
        assert self.wait_screen("Select device"), self.screen()
        self.type(f"{number}\r")

    def type(self, data):
        if isinstance(data, str):
            data = data.encode()
        self.sock.sendall(data)

    def wait_screen(self, needle, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if needle in self.term.full_text():
                    return True
            time.sleep(0.02)
        return False

    def wait_count(self, needle, count, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.full_text().count(needle) >= count:
                return True
            time.sleep(0.02)
        return False

    def wait_cursor(self, text, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.cursor_line() == text:
                return True
            time.sleep(0.02)
        return False

    def settle(self, seconds=0.4):
        time.sleep(seconds)

    def screen(self):
        with self._lock:
            return self.term.screen()

    def full_text(self):
        with self._lock:
            return self.term.full_text()

    def cursor_line(self):
        with self._lock:
            return self.term.cursor_line()

    def resize(self, rows, cols):
        with self._lock:
            self.term.resize(rows, cols)

    def all_background(self, color):
        with self._lock:
            return self.term.all_background(color)

    def wait_background(self, color, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.all_background(color):
                return True
            time.sleep(0.02)
        return False

    def close(self):
        # Managed shutdown: wake both threads and join them, so no
        # daemon session is left logging into interpreter shutdown
        # (the Python 3.13 CI crash after all tests passed).
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()
        self._session_thread.join(timeout=5)
        self._pump_thread.join(timeout=5)


class HeadlessPuttyTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeIOS()
        self.fake.start()
        self.putty = PuttySession(self.fake)
        self.putty.select(1)
        self.assertTrue(self.putty.wait_screen("connected to Router0"))
        self.putty.settle(0.2)

    def tearDown(self):
        self.putty.close()
        self.fake.stop()

    def test_enable_exit_logout_return_prompt(self):
        self.putty.type("enable\r")
        self.assertTrue(self.putty.wait_screen("Router#"))
        self.assertTrue(self.putty.wait_cursor("Router#"), "\n" + self.putty.screen())
        self.putty.type("exit\r")
        self.assertTrue(self.putty.wait_screen("Press RETURN to get "
                                               "started."))
        self.putty.settle(0.6)
        # RETURN wakes the console, back to user EXEC.
        self.putty.type("\r")
        self.putty.settle(0.6)
        self.assertEqual(self.putty.cursor_line(), "Router>",
                         "\n" + self.putty.screen())
        self.putty.type("enable\r")
        self.putty.settle(0.6)
        self.assertEqual(self.putty.cursor_line(), "Router#",
                         "\n" + self.putty.screen())

    def test_typed_command_at_press_return_runs_after_wake(self):
        self.putty.type("enable\r")
        self.putty.settle()
        self.putty.type("exit\r")
        self.assertTrue(self.putty.wait_screen("Press RETURN to get "
                                               "started."))
        self.putty.settle(0.6)
        # Typing enable and Enter at the logout screen wakes the
        # console first, then the queued command runs.
        self.putty.type("enable\r")
        self.putty.settle(0.8)
        self.assertEqual(self.putty.cursor_line(), "Router#",
                         "\n" + self.putty.screen())

    def test_disable_returns_user_prompt(self):
        self.putty.type("enable\r")
        self.putty.settle()
        self.putty.type("disable\r")
        self.putty.settle(0.6)
        self.assertEqual(self.putty.cursor_line(), "Router>",
                         "\n" + self.putty.screen())

    def test_show_version_pager_no_marker_left(self):
        self.putty.type("enable\r")
        self.putty.settle()
        self.putty.type("show version\r")
        self.assertTrue(self.putty.wait_screen("--More--"))
        self.putty.type(" ")
        self.putty.settle(0.6)
        self.putty.type(" ")
        self.assertTrue(self.putty.wait_screen("Configuration register"))
        self.putty.settle()
        self.assertNotIn("--More--", self.putty.full_text(),
                         "\n" + self.putty.full_text())
        self.assertEqual(self.putty.cursor_line(), "Router#")

    def test_configure_terminal_ctrl_z(self):
        self.putty.type("enable\r")
        self.putty.settle()
        self.putty.type("configure terminal\r")
        self.assertTrue(self.putty.wait_screen("Router(config)#"))
        self.putty.settle()
        self.putty.type(b"\x1a")
        self.assertTrue(self.putty.wait_screen("%SYS-5-CONFIG_I"))
        self.putty.settle()
        self.assertEqual(self.putty.cursor_line(), "Router#",
                         "\n" + self.putty.screen())

    def test_history_arrows(self):
        self.putty.type("enable\r")
        self.putty.settle()
        self.putty.type("show clock\r")
        self.assertTrue(self.putty.wait_screen("*05:44:00"))
        self.putty.settle()
        self.putty.type(b"\x1b[A")
        self.putty.settle()
        self.assertEqual(self.putty.cursor_line(), "Router#show clock",
                         "\n" + self.putty.screen())
        self.putty.type(b"\x1b[B")
        self.assertTrue(self.putty.wait_cursor("Router#"), "\n" + self.putty.screen())
        self.putty.type(b"\x1b[A\r")
        self.putty.settle(0.6)
        self.assertEqual(self.fake.commands[-1], "show clock")

    def test_tab_completion(self):
        self.putty.type("sh\t")
        self.putty.settle(0.8)
        self.assertEqual(self.putty.cursor_line(), "Router>show",
                         "\n" + self.putty.screen())
        self.putty.type("clock\r")
        self.assertTrue(self.putty.wait_screen("*05:44:00"))

    def test_tab_in_config_keeps_config_mode(self):
        # Live bug 2026-12-26: the Tab query cleared the device
        # line with Ctrl+C, which exits config mode in Packet
        # Tracer. The editor kept showing (config)# while the
        # device sat at #, so the next Tab on a config-only
        # command did nothing and the mode looked like it jumped.
        self.putty.type("enable\r")
        self.assertTrue(self.putty.wait_cursor("Router#"))
        self.putty.type("conf t\r")
        self.assertTrue(self.putty.wait_cursor("Router(config)#"))
        self.putty.type("security passwords min-l\t")
        self.putty.settle(0.8)
        self.assertEqual(
            self.putty.cursor_line(),
            "Router(config)#security passwords min-length",
            "\n" + self.putty.screen())
        # Tab again after clearing: still config, still completes.
        self.putty.type(b"\x15")
        self.putty.type("security pass\t")
        self.putty.settle(0.8)
        self.assertEqual(
            self.putty.cursor_line(),
            "Router(config)#security passwords",
            "\n" + self.putty.screen())
        self.putty.type(b"\x15")
        self.putty.type("security passwords\r")
        self.putty.settle(0.8)
        self.assertEqual(self.putty.cursor_line(), "Router(config)#",
                         "\n" + self.putty.screen())

    def test_help_question_mark(self):
        self.putty.type("show ?")
        self.assertTrue(self.putty.wait_screen("Display the system clock"))
        self.putty.settle(0.6)
        self.assertEqual(self.putty.cursor_line(), "Router>show",
                         "\n" + self.putty.screen())

    def test_backspace_and_midline_insert(self):
        self.putty.type("show clokx")
        self.putty.type(b"\x7f\x7f")  # delete x, k -> show clo
        self.putty.type("ck\r")
        self.assertTrue(self.putty.wait_screen("*05:44:00"))
        self.assertEqual(self.fake.commands[-1], "show clock")
        # Mid-line insert: type "show lock", go left 4, insert c.
        self.putty.type("show lock")
        self.putty.type(b"\x1b[D\x1b[D\x1b[D\x1b[D")
        self.putty.type("c")
        self.putty.settle()
        self.assertEqual(self.putty.cursor_line(), "Router>show clock",
                         "\n" + self.putty.screen())
        self.putty.type("\r")
        self.putty.settle(0.6)
        self.assertEqual(self.fake.commands[-1], "show clock")

    def test_ctrl_c_clears_line(self):
        self.putty.type("show ver")
        self.putty.type(b"\x03")
        self.putty.settle(0.6)
        self.assertEqual(self.putty.cursor_line(), "Router>",
                         "\n" + self.putty.screen())
        self.putty.type("enable\r")
        self.assertTrue(self.putty.wait_cursor("Router#"), "\n" + self.putty.screen())

    def test_disconnect_reconnect_queued(self):
        self.putty.type("enable\r")
        self.putty.settle()
        self.fake.stop()
        self.assertTrue(self.putty.wait_screen("Waiting to reconnect"))
        self.putty.type("show clock\r")
        self.putty.settle()
        self.fake.start()
        self.assertTrue(self.putty.wait_screen("reconnected to Router0"))
        self.assertTrue(self.putty.wait_screen("*05:44:00"))
        self.putty.settle()
        self.assertEqual(self.putty.cursor_line(), "Router#",
                         "\n" + self.putty.screen())


class DeviceMenuTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeIOS()
        self.fake.start()
        self.putty = PuttySession(self.fake)

    def tearDown(self):
        self.putty.close()
        self.fake.stop()

    def test_menu_lists_cli_devices_only(self):
        self.assertTrue(self.putty.wait_screen("Select device"))
        text = self.putty.full_text()
        self.assertIn("1. Router0 (2911)", text)
        self.assertIn("2. Switch0 (2960)", text)
        self.assertNotIn("Power Distribution", text)

    def test_invalid_choice_shows_menu_again(self):
        self.assertTrue(self.putty.wait_screen("Select device"))
        self.putty.type("9\r")
        self.assertTrue(self.putty.wait_screen("Type a number"))
        self.putty.select(1)
        self.assertTrue(self.putty.wait_screen("connected to Router0"))
        self.assertTrue(self.putty.wait_cursor("Router>"), "\n" + self.putty.screen())

    def test_menu_dynamic_add_remove_and_dialog_device(self):
        # Real lab: Router4-6 were fresh, sitting at the initial
        # configuration dialog, and the menu hid them. A device added
        # while the menu is open must appear on its own, a removed
        # device must disappear, and opening the fresh one must let
        # the user answer the dialog.
        self.assertTrue(self.putty.wait_screen("Select device"))
        self.fake.devices.append(
            {"name": "Router1", "model": "ISR4321", "cli": True,
             "mode": "dialog", "line_text": "", "pager_page": 0,
             "marker_style": "space"})
        self.assertTrue(self.putty.wait_screen("4. Router1 (ISR4321)"),
                        "\n" + self.putty.full_text())
        # Manual refresh with r redraws the current list.
        before = self.putty.full_text().count("Select device")
        self.putty.type("r\r")
        self.assertTrue(self.putty.wait_count("Select device",
                                              before + 1))
        # Removing Switch0 shifts the list, Router1 becomes number 3.
        self.fake.devices = [d for d in self.fake.devices
                             if d["name"] != "Switch0"]
        self.assertTrue(self.putty.wait_screen("3. Router1 (ISR4321)"),
                        "\n" + self.putty.full_text())
        self.putty.type("3\r")
        self.assertTrue(self.putty.wait_screen("connected to Router1"))
        self.assertTrue(self.putty.wait_screen("[yes/no]:"),
                        "\n" + self.putty.full_text())
        self.putty.type("no\r")
        self.assertTrue(self.putty.wait_cursor("Router>"),
                        "\n" + self.putty.screen())

    def test_switch_pager_history_tab_help(self):
        self.putty.select(2)
        self.assertTrue(self.putty.wait_screen("connected to Switch0"))
        self.assertTrue(self.putty.wait_cursor("Switch>"), "\n" + self.putty.screen())
        self.putty.type("sh\t")
        self.putty.settle(0.8)
        self.assertEqual(self.putty.cursor_line(), "Switch>show",
                         "\n" + self.putty.screen())
        self.putty.type("\x03")
        self.putty.settle(0.6)
        self.putty.type("show ?")
        self.assertTrue(self.putty.wait_screen("Display the system clock"))
        self.assertTrue(self.putty.wait_cursor("Switch>show"), "\n" + self.putty.screen())
        self.putty.type("\x03")
        self.putty.settle(0.6)
        self.putty.type("enable\r")
        self.assertTrue(self.putty.wait_cursor("Switch#"), "\n" + self.putty.screen())
        self.putty.type("show version\r")
        self.assertTrue(self.putty.wait_screen("--More--"))
        self.putty.type(" ")
        self.putty.settle(0.6)
        self.putty.type(" ")
        self.assertTrue(self.putty.wait_screen("Configuration register"))
        self.putty.settle()
        self.assertNotIn("--More--", self.putty.full_text(),
                         "\n" + self.putty.full_text())
        self.assertEqual(self.putty.cursor_line(), "Switch#")
        self.putty.type(b"\x1b[A")
        self.assertTrue(self.putty.wait_cursor("Switch#show version"), "\n" + self.putty.screen())

    def test_switch_interfaces_pager_crlf_no_input_leak(self):
        # Real lab bug: switch marker chunk ends with CRLF. The pager
        # must still own the keyboard, junk typed at --More-- must not
        # leak back as commands, and Ctrl+C must stop paging clean.
        self.putty.select(2)
        self.assertTrue(self.putty.wait_screen("connected to Switch0"))
        self.assertTrue(self.putty.wait_cursor("Switch>"),
                        "\n" + self.putty.screen())
        self.putty.type("enable\r")
        self.assertTrue(self.putty.wait_cursor("Switch#"),
                        "\n" + self.putty.screen())
        self.putty.type("show interfaces\r")
        self.assertTrue(self.putty.wait_screen("--More--"))
        self.putty.settle()
        # Junk at the pager: letters ignored, Enter shows one line.
        self.putty.type("xyz\r")
        self.assertTrue(self.putty.wait_screen("One more line"))
        self.putty.settle()
        self.putty.type(" ")
        self.assertTrue(self.putty.wait_screen("FastEthernet0/2"))
        self.assertTrue(self.putty.wait_screen("--More--"))
        self.putty.settle()
        # Ctrl+C quits the pager and lands on a clean prompt.
        self.putty.type(b"\x03")
        self.assertTrue(self.putty.wait_cursor("Switch#"),
                        "\n" + self.putty.screen())
        self.putty.settle()
        text = self.putty.full_text()
        self.assertNotIn("--More--", text, "\n" + text)
        self.assertNotIn("Invalid input", text, "\n" + text)
        self.assertNotIn("Translating", text, "\n" + text)
        self.assertNotIn("xyz", self.fake.commands)
        # Next command runs normally, nothing queued leaked ahead.
        self.putty.type("show clock\r")
        self.assertTrue(self.putty.wait_screen("*05:44:00"))
        self.assertEqual(self.fake.commands[-1], "show clock")

    def test_switch_ip_int_br_pager_enter_advances(self):
        # Real lab bug: show ip int br on the switch stopped at
        # --More-- after FastEthernet0/22 and Enter never advanced.
        self.putty.select(2)
        self.assertTrue(self.putty.wait_screen("connected to Switch0"))
        self.assertTrue(self.putty.wait_cursor("Switch>"),
                        "\n" + self.putty.screen())
        self.putty.type("enable\r")
        self.assertTrue(self.putty.wait_cursor("Switch#"),
                        "\n" + self.putty.screen())
        self.putty.type("show ip int br\r")
        self.assertTrue(self.putty.wait_screen("--More--"))
        self.putty.settle()
        # Enter shows exactly one more line, marker comes back.
        self.putty.type("\r")
        self.assertTrue(self.putty.wait_screen("FastEthernet0/23"))
        self.assertTrue(self.putty.wait_screen("--More--"))
        self.putty.settle()
        self.assertNotIn("FastEthernet0/24", self.putty.full_text())
        self.putty.type("\r")
        self.assertTrue(self.putty.wait_screen("FastEthernet0/24"))
        self.assertTrue(self.putty.wait_screen("--More--"))
        self.putty.settle()
        # Space shows the rest and lands on a clean prompt.
        self.putty.type(" ")
        self.assertTrue(self.putty.wait_screen("Vlan1"))
        self.assertTrue(self.putty.wait_cursor("Switch#"),
                        "\n" + self.putty.screen())
        self.putty.settle()
        text = self.putty.full_text()
        self.assertNotIn("--More--", text, "\n" + text)
        self.assertNotIn("Invalid input", text, "\n" + text)
        self.assertNotIn("Translating", text, "\n" + text)
        # q quits the same pager clean.
        self.putty.type("show ip int br\r")
        self.assertTrue(self.putty.wait_screen("--More--"))
        self.putty.settle()
        self.putty.type("q")
        self.assertTrue(self.putty.wait_cursor("Switch#"),
                        "\n" + self.putty.screen())
        self.putty.settle()
        self.assertNotIn("--More--", self.putty.full_text())

    def test_switch_pager_repeated_marker_enter_advances(self):
        # Real lab bug, Switch4 2960: show interfaces stopped at
        # --More--, Enter repeatedly never advanced, Ctrl+C worked.
        # Raw chunks captured live: marker " --More-- " alone, Enter
        # answers one line chunk then the marker chunk again. A
        # repeated marker chunk must not clear the pager state.
        self.fake.devices[2]["repeat_marker"] = True
        self.putty.select(2)
        self.assertTrue(self.putty.wait_screen("connected to Switch0"))
        self.putty.type("enable\r")
        self.assertTrue(self.putty.wait_cursor("Switch#"),
                        "\n" + self.putty.screen())
        self.putty.type("show interfaces\r")
        self.assertTrue(self.putty.wait_screen("--More--"))
        self.putty.settle()
        # CRLF is one Enter: exactly one more line, marker back.
        self.putty.type(b"\r\n")
        self.assertTrue(self.putty.wait_screen("One more line"))
        self.assertTrue(self.putty.wait_screen("--More--"))
        self.putty.settle()
        self.assertEqual(
            self.putty.full_text().count("One more line"), 1,
            "\n" + self.putty.full_text())
        # Enter again still advances, state was not cleared.
        self.putty.type(b"\r")
        self.putty.settle()
        self.assertEqual(
            self.putty.full_text().count("One more line"), 2,
            "\n" + self.putty.full_text())
        # Space pages, q quits clean, no marker left behind.
        self.putty.type(" ")
        self.assertTrue(self.putty.wait_screen("FastEthernet0/2"))
        self.putty.settle()
        self.putty.type("q")
        self.assertTrue(self.putty.wait_cursor("Switch#"),
                        "\n" + self.putty.screen())
        self.putty.settle()
        text = self.putty.full_text()
        self.assertNotIn("--More--", text, "\n" + text)
        self.assertNotIn("Invalid input", text, "\n" + text)
        self.assertNotIn("Translating", text, "\n" + text)

    def test_router_pager_enter_and_q(self):
        self.putty.select(1)
        self.assertTrue(self.putty.wait_screen("connected to Router0"))
        self.assertTrue(self.putty.wait_cursor("Router>"),
                        "\n" + self.putty.screen())
        self.putty.type("enable\r")
        self.assertTrue(self.putty.wait_cursor("Router#"),
                        "\n" + self.putty.screen())
        self.putty.type("show interfaces\r")
        self.assertTrue(self.putty.wait_screen("--More--"))
        self.putty.settle()
        self.putty.type("\r")
        self.assertTrue(self.putty.wait_screen("One more line"))
        self.assertTrue(self.putty.wait_screen("--More--"))
        self.putty.settle()
        self.putty.type("q")
        self.assertTrue(self.putty.wait_cursor("Router#"),
                        "\n" + self.putty.screen())
        self.putty.settle()
        self.assertNotIn("--More--", self.putty.full_text())
        # Ctrl+C quits the router pager clean too.
        self.putty.type("show interfaces\r")
        self.assertTrue(self.putty.wait_screen("--More--"))
        self.putty.settle()
        self.putty.type(b"\x03")
        self.assertTrue(self.putty.wait_cursor("Router#"),
                        "\n" + self.putty.screen())
        self.putty.settle()
        self.assertNotIn("--More--", self.putty.full_text())

    def test_ctrl_shift_6_aborts_domain_lookup(self):
        self.putty.select(2)
        self.assertTrue(self.putty.wait_screen("connected to Switch0"))
        self.assertTrue(self.putty.wait_cursor("Switch>"),
                        "\n" + self.putty.screen())
        self.putty.type("foobar\r")
        self.assertTrue(self.putty.wait_screen("Translating"))
        self.putty.settle()
        # Ctrl+Shift+6 and x in separate packets.
        self.putty.type(b"\x1e")
        self.putty.settle(0.2)
        self.putty.type("x")
        self.assertTrue(self.putty.wait_screen("Name lookup aborted"))
        self.assertTrue(self.putty.wait_cursor("Switch>"),
                        "\n" + self.putty.screen())
        # Same packet this time.
        self.putty.type("foobar\r")
        self.assertTrue(self.putty.wait_count("Translating", 2))
        self.putty.settle()
        self.putty.type(b"\x1ex")
        self.assertTrue(self.putty.wait_count("Name lookup aborted", 2))
        self.assertTrue(self.putty.wait_cursor("Switch>"),
                        "\n" + self.putty.screen())

    def test_ctrl_bracket_switches_device(self):
        self.putty.select(1)
        self.assertTrue(self.putty.wait_screen("connected to Router0"))
        self.putty.settle()
        self.putty.type("show clock\r")
        self.assertTrue(self.putty.wait_screen("*05:44:00"))
        self.putty.settle()
        self.putty.type(b"\x1d")  # Ctrl+] back to the menu
        self.assertTrue(self.putty.wait_count("Select device", 2))
        self.putty.type("2\r")
        self.assertTrue(self.putty.wait_screen("connected to Switch0"))
        self.assertTrue(self.putty.wait_cursor("Switch>"), "\n" + self.putty.screen())
        # History is per device: Switch0 has none yet.
        self.putty.type(b"\x1b[A")
        self.assertTrue(self.putty.wait_cursor("Switch>"), "\n" + self.putty.screen())
        self.putty.type(b"\x1d")
        self.assertTrue(self.putty.wait_count("Select device", 3))
        self.putty.type("1\r")
        self.assertTrue(self.putty.wait_cursor("Router>"),
                        "\n" + self.putty.screen())
        self.putty.type(b"\x1b[A")
        self.assertTrue(self.putty.wait_cursor("Router>show clock"),
                        "\n" + self.putty.screen())



    def test_conf_question_prompt_accepts_enter(self):
        # Real lab bug: R1#conf asks Configuring from terminal,
        # memory, or network [terminal]? and typing did nothing.
        self.putty.select(1)
        self.assertTrue(self.putty.wait_screen("connected to Router0"))
        self.putty.type("enable\r")
        self.assertTrue(self.putty.wait_cursor("Router#"),
                        "\n" + self.putty.screen())
        self.putty.type("conf\r")
        self.assertTrue(self.putty.wait_screen("[terminal]?"))
        self.putty.settle()
        self.putty.type("\r")  # Enter picks terminal
        self.assertTrue(self.putty.wait_cursor("Router(config)#"),
                        "\n" + self.putty.screen())

    def test_password_prompt_no_echo_and_ctrl_bracket_escapes(self):
        # Real lab bug: password typed at the banner prompt showed
        # on screen, and exit there looped Bad passwords with no
        # way back to the device menu.
        self.putty.select(1)
        self.assertTrue(self.putty.wait_screen("connected to Router0"))
        self.putty.type("banner-login\r")
        self.assertTrue(self.putty.wait_screen("Password:"))
        self.putty.settle()
        self.putty.type("testpass")
        self.putty.settle()
        self.assertNotIn("testpass", self.putty.full_text(),
                         "\n" + self.putty.full_text())
        self.putty.type("\r")
        self.assertTrue(self.putty.wait_cursor("Router>"),
                        "\n" + self.putty.screen())
        # Password is not in history either.
        self.putty.type(b"\x1b[A")
        self.putty.settle()
        self.assertNotIn("testpass", self.putty.cursor_line())
        self.putty.type(b"\x03")
        self.putty.settle()
        # Wrong password loops to Press RETURN and the banner again.
        self.putty.type("banner-login\r")
        self.assertTrue(self.putty.wait_count("Password:", 2))
        self.putty.settle()
        self.putty.type("exit\r")
        self.assertTrue(self.putty.wait_screen("Bad passwords"))
        self.putty.settle()
        self.putty.type("\r")
        self.assertTrue(self.putty.wait_count("Password:", 3))
        self.putty.settle()
        # Ctrl+] escapes the password prompt back to the menu.
        self.putty.type(b"\x1d")
        self.assertTrue(self.putty.wait_count("Select device", 2),
                        "\n" + self.putty.full_text())
        self.putty.type("2\r")
        self.assertTrue(self.putty.wait_screen("connected to Switch0"))
        self.assertTrue(self.putty.wait_cursor("Switch>"),
                        "\n" + self.putty.screen())


    def test_return_to_device_still_at_password_prompt(self):
        # Leaving via Ctrl+] and coming back: the device still waits
        # at Password:, so typing must stay secret there too.
        self.putty.select(1)
        self.assertTrue(self.putty.wait_screen("connected to Router0"))
        self.putty.type("banner-login\r")
        self.assertTrue(self.putty.wait_screen("Password:"))
        self.putty.settle()
        self.putty.type(b"\x1d")
        self.assertTrue(self.putty.wait_count("Select device", 2))
        self.putty.type("1\r")
        self.assertTrue(self.putty.wait_count("Password:", 2),
                        "\n" + self.putty.full_text())
        self.putty.settle()
        self.putty.type("testpass")
        self.putty.settle()
        self.assertEqual(self.putty.full_text().count("testpass"), 0,
                         "\n" + self.putty.full_text())
        self.putty.type("\r")
        self.assertTrue(self.putty.wait_cursor("Router>"),
                        "\n" + self.putty.screen())

    def test_ctrl_c_escapes_password_with_one_hint(self):
        # Exit at Password: stays a password attempt. Ctrl+C is the
        # second way out, and the hint shows once, not on every
        # Bad passwords loop.
        self.putty.select(1)
        self.assertTrue(self.putty.wait_screen("connected to Router0"))
        self.putty.type("banner-login\r")
        self.assertTrue(self.putty.wait_screen(
            "[ChaserTTY] Ctrl+] or Ctrl+C returns to the device menu."))
        self.putty.settle()
        self.putty.type("exit\r")
        self.assertTrue(self.putty.wait_screen("Bad passwords"))
        self.putty.settle()
        self.putty.type("\r")
        self.assertTrue(self.putty.wait_count("Password:", 3))
        self.putty.settle()
        self.assertEqual(
            self.putty.full_text().count(
                "Ctrl+] or Ctrl+C returns to the device menu"), 1,
            "\n" + self.putty.full_text())
        self.putty.type(b"\x03")  # Ctrl+C back to the menu
        self.assertTrue(self.putty.wait_count("Select device", 2),
                        "\n" + self.putty.full_text())
        # Escape must not close the IPC connection. On real Packet
        # Tracer that left the session stuck at Waiting to reconnect.
        self.assertNotIn("Waiting to reconnect",
                         self.putty.full_text())
        self.putty.type("2\r")
        self.assertTrue(self.putty.wait_screen("connected to Switch0"))
        self.assertTrue(self.putty.wait_cursor("Switch>"),
                        "\n" + self.putty.screen())

    def test_ctrl_bracket_escapes_pager_and_busy(self):
        # Ctrl+] must work from every state, pager and busy too.
        self.putty.select(1)
        self.assertTrue(self.putty.wait_screen("connected to Router0"))
        self.putty.type("enable\r")
        self.assertTrue(self.putty.wait_cursor("Router#"),
                        "\n" + self.putty.screen())
        self.putty.type("show version\r")
        self.assertTrue(self.putty.wait_screen("--More--"))
        self.putty.settle()
        self.putty.type(b"\x1d")
        self.assertTrue(self.putty.wait_count("Select device", 2),
                        "\n" + self.putty.full_text())
        # Router0 is still in its pager, so busy is tested on Switch0.
        self.putty.type("2\r")
        self.assertTrue(self.putty.wait_screen("connected to Switch0"))
        self.putty.settle()
        self.putty.type("foobar\r")
        self.assertTrue(self.putty.wait_screen("Translating"))
        self.putty.settle()
        self.putty.type(b"\x1d")
        self.assertTrue(self.putty.wait_count("Select device", 3),
                        "\n" + self.putty.full_text())

    def test_exit_twice_returns_to_menu(self):
        self.putty.select(1)
        self.assertTrue(self.putty.wait_screen("connected to Router0"))
        self.assertTrue(self.putty.wait_cursor("Router>"),
                        "\n" + self.putty.screen())
        self.putty.type("enable\r")
        self.assertTrue(self.putty.wait_cursor("Router#"),
                        "\n" + self.putty.screen())
        # First exit from Router# logs the console out, like real IOS.
        self.putty.type("exit\r")
        self.assertTrue(self.putty.wait_screen("Press RETURN to get "
                                               "started."))
        self.putty.settle(0.6)
        self.putty.type("\r")
        self.assertTrue(self.putty.wait_cursor("Router>"),
                        "\n" + self.putty.screen())
        # Second exit, from Router>, returns to the device menu
        # instead of logging out again. It is not sent to the device.
        self.putty.type("exit\r")
        self.assertTrue(self.putty.wait_count("Select device", 2),
                        "\n" + self.putty.full_text())
        self.assertEqual(self.fake.commands.count("exit"), 1)
        self.putty.type("2\r")
        self.assertTrue(self.putty.wait_screen("connected to Switch0"))
        self.assertTrue(self.putty.wait_cursor("Switch>"),
                        "\n" + self.putty.screen())
        # Exit straight from user EXEC also reaches the menu.
        self.putty.type("exit\r")
        self.assertTrue(self.putty.wait_count("Select device", 3),
                        "\n" + self.putty.full_text())
        self.assertEqual(self.fake.commands.count("exit"), 1)


class PagerSplitMarkerTest(unittest.TestCase):
    def run_split(self, split):
        fake = FakeIOS(marker_split=split)
        fake.start()
        putty = PuttySession(fake)
        try:
            putty.select(1)
            self.assertTrue(putty.wait_screen("connected to Router0"))
            putty.type("show version\r")
            self.assertTrue(putty.wait_screen("--More--"))
            putty.settle()
            putty.type(" ")
            putty.settle(0.6)
            putty.type(" ")
            self.assertTrue(putty.wait_screen("Configuration register"))
            putty.settle()
            self.assertNotIn("--More--", putty.full_text(),
                             f"split={split}\n" + putty.full_text())
        finally:
            putty.close()
            fake.stop()

    def test_marker_split_early(self):
        self.run_split("early")

    def test_marker_split_late(self):
        self.run_split("late")


if __name__ == "__main__":
    unittest.main()

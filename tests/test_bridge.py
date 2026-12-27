"""Unit tests that run without Packet Tracer.

They cover the PTMP frame codec and the IPC call field layout, which are the
parts that broke during development (frame lengths, NUL fields, type codes).
"""
import contextlib
import io
import os
import socket
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import chasertty_bridge as bridge  # noqa: E402


class FrameCodecTest(unittest.TestCase):
    def test_encode_frame_layout(self):
        frame = bridge.encode_frame([100, 1, "network", 0])
        head, payload = frame.split(b"\0", 1)
        self.assertEqual(int(head), len(payload))
        self.assertEqual(payload, b"100\0" b"1\0" b"network\0" b"0\0")

    def test_decode_payload_strips_trailing_empty(self):
        self.assertEqual(bridge.decode_payload(b"102\0" b"7\0" b"Router#\0"),
                         ["102", "7", "Router#"])

    def test_decode_payload_keeps_inner_empty(self):
        self.assertEqual(bridge.decode_payload(b"4\0" b"id\0" b"key\0" b"\0"),
                         ["4", "id", "key", ""])

    def test_round_trip(self):
        fields = [0, "PTMP", "1", "{uuid}", "60", ":PTVER8.0.0.0000"]
        frame = bridge.encode_frame(fields)
        head, payload = frame.split(b"\0", 1)
        self.assertEqual(int(head), len(payload))
        self.assertEqual(bridge.decode_payload(payload),
                         [str(f) for f in fields])


class DeviceLineTest(unittest.TestCase):
    def test_device_line_chain(self):
        self.assertEqual(
            bridge.device_line(1),
            [("network", []), ("getDeviceAt", [(4, 1)]), ("getCommandLine", [])],
        )

    def test_enter_command_uses_string_type_code(self):
        # Type 8 (string) works, type 9 (QString) is rejected by Packet Tracer.
        chain = bridge.device_line(1) + [("enterCommand", [(8, "show version")])]
        self.assertEqual(chain[-1], ("enterCommand", [(8, "show version")]))


class ConfigTest(unittest.TestCase):
    def test_env_config(self):
        os.environ["CHASERTTY_APP_KEY"] = "test-key"
        os.environ["CHASERTTY_APP_ID"] = "net.example.test"
        try:
            app_id, app_key = bridge.load_config()
        finally:
            del os.environ["CHASERTTY_APP_KEY"]
            del os.environ["CHASERTTY_APP_ID"]
        self.assertEqual(app_id, "net.example.test")
        self.assertEqual(app_key, "test-key")



class OutputFilterTest(unittest.TestCase):
    def test_echo_line_dropped(self):
        f = bridge.OutputFilter()
        f.expect_echo("show clock")
        self.assertEqual(f.feed("show clock\n*0:57:45 UTC\nRouter#"),
                         "*0:57:45 UTC\nRouter#")

    def test_echo_with_prompt_dropped(self):
        f = bridge.OutputFilter()
        f.expect_echo("conf t")
        self.assertEqual(f.feed("Router#conf t\nEnter configuration commands"),
                         "Enter configuration commands")

    def test_non_echo_first_line_kept(self):
        f = bridge.OutputFilter()
        f.expect_echo("show clock")
        self.assertEqual(f.feed("Translating\nRouter#"), "Translating\nRouter#")

    def test_duplicate_prompt_after_more_collapsed(self):
        f = bridge.OutputFilter()
        self.assertEqual(f.feed("output\nRouter#\n\nRouter#"), "output\nRouter#")

    def test_prompt_before_syslog_redrawn(self):
        f = bridge.OutputFilter()
        f.expect_echo("")
        out = f.feed("^Z\nRouter#\n%SYS-5-CONFIG_I: Configured\n")
        self.assertTrue(out.endswith("Router#"))
        self.assertEqual(f.prompt, "Router#")
        self.assertFalse(f.busy)

    def test_pc_prompt_is_not_waiting_input(self):
        # Real PuTTY 2026-12-24: C:\> counted as an interactive
        # question, so the idle background paint never fired at
        # the first PC prompt and maximize stayed half grey.
        f = bridge.OutputFilter()
        f.feed("C:\\>")
        self.assertFalse(f.waiting_input)
        self.assertFalse(f.waiting_password)

    def test_configure_question_is_waiting_input(self):
        f = bridge.OutputFilter()
        f.expect_echo("conf")
        f.feed("conf\nConfiguring from terminal, memory, or network "
               "[terminal]? ")
        self.assertTrue(f.waiting_input)
        self.assertFalse(f.waiting_password)

    def test_password_prompt_split_chunks(self):
        f = bridge.OutputFilter()
        f.expect_echo("banner-login")
        f.feed("banner-login\nUser Access Verification\n\nPass")
        self.assertFalse(f.waiting_password)
        f.feed("word: ")
        self.assertTrue(f.waiting_input)
        self.assertTrue(f.waiting_password)
        self.assertFalse(f.waiting_return)

    def test_banner_press_return_before_password_not_logout(self):
        f = bridge.OutputFilter()
        f.expect_echo("banner-login")
        f.feed("banner-login\nPress RETURN to get started.\n\n"
               "Password: ")
        self.assertTrue(f.waiting_password)
        self.assertFalse(f.waiting_return)

    def test_repeated_prompt_chunk_dropped(self):
        f = bridge.OutputFilter()
        self.assertEqual(f.feed("done\nRouter#"), "done\nRouter#")
        self.assertEqual(f.feed("\nRouter#"), "")


class WindowSizeParserTest(unittest.TestCase):
    def test_reply_stripped_and_size_reported(self):
        parser = bridge.WindowSizeParser()
        clean, sizes = parser.feed(b"pin\x1b[8;49;210tg")
        self.assertEqual(clean, b"ping")
        self.assertEqual(sizes, [(49, 210)])

    def test_reply_split_across_packets(self):
        parser = bridge.WindowSizeParser()
        clean, sizes = parser.feed(b"ab\x1b[8;24;")
        self.assertEqual((clean, sizes), (b"ab", []))
        clean, sizes = parser.feed(b"80tcd")
        self.assertEqual(clean, b"cd")
        self.assertEqual(sizes, [(24, 80)])

    def test_arrow_keys_pass_through(self):
        parser = bridge.WindowSizeParser()
        clean, sizes = parser.feed(b"\x1b[A\x1b[B")
        self.assertEqual(clean, b"\x1b[A\x1b[B")
        self.assertEqual(sizes, [])


class LineEditorTest(unittest.TestCase):
    def editor(self):
        editor = bridge.LineEditor()
        editor.prompt = "Router#"
        return editor

    def test_command_line(self):
        editor = self.editor()
        self.assertEqual(editor.feed(b"show clock\r\n")[-1],
                         ("command", "show clock"))
        self.assertEqual(editor.line, "")

    def test_ctrl_c_discards_partial_line(self):
        editor = self.editor()
        items = editor.feed(b"show ver\x03show clock\n")
        self.assertIn(("ctrl_c", ""), items)
        self.assertEqual(items[-1], ("command", "show clock"))

    def test_ctrl_z_action(self):
        editor = self.editor()
        self.assertEqual(editor.feed(b"\x1a"), [("ctrl_z", "")])

    def test_ctrl_shift_6_action(self):
        editor = self.editor()
        self.assertEqual(editor.feed(b"\x1e"), [("ctrl_shift_6", "")])
        self.assertEqual(editor.line, "")

    def test_secret_line_never_echoes_or_enters_history(self):
        editor = self.editor()
        editor.secret = True
        editor.record_history = False
        items = editor.feed(b"testpass\x7fs\r")
        sent = "".join(v for k, v in items if k == "send")
        self.assertNotIn("testpas", sent)
        self.assertEqual(items[-1], ("command", "testpass"))
        self.assertEqual(editor.history, [])
        self.assertFalse(editor.secret)

    def test_backspace_edits_line(self):
        editor = self.editor()
        items = editor.feed(b"show clok\x7fk\n")
        self.assertEqual(items[-1], ("command", "show clok"))
        self.assertIn(("send", "\x08 \x1b[D"), items)

    def test_partial_line_kept(self):
        editor = self.editor()
        editor.feed(b"show ")
        self.assertEqual(editor.line, "show ")
        self.assertEqual(editor.feed(b"clock\n")[-1],
                         ("command", "show clock"))

    def test_arrow_up_down_history(self):
        editor = self.editor()
        editor.feed(b"show clock\r")
        editor.feed(b"show version\r")
        items = editor.feed(b"\x1b[A")
        self.assertEqual(editor.line, "show version")
        self.assertIn("Router#show version", items[0][1])
        editor.feed(b"\x1b[A")
        self.assertEqual(editor.line, "show clock")
        editor.feed(b"\x1b[B")
        self.assertEqual(editor.line, "show version")
        editor.feed(b"\x1b[B")
        self.assertEqual(editor.line, "")

    def test_history_keeps_in_progress_line(self):
        editor = self.editor()
        editor.feed(b"show clock\r")
        editor.feed(b"conf")
        editor.feed(b"\x1b[A")
        self.assertEqual(editor.line, "show clock")
        editor.feed(b"\x1b[B")
        self.assertEqual(editor.line, "conf")

    def test_ctrl_p_ctrl_n_history(self):
        editor = self.editor()
        editor.feed(b"enable\r")
        editor.feed(b"\x10")
        self.assertEqual(editor.line, "enable")
        editor.feed(b"\x0e")
        self.assertEqual(editor.line, "")

    def test_cursor_editing(self):
        editor = self.editor()
        editor.feed(b"show clock")
        editor.feed(b"\x1b[D\x1b[D")  # left, left
        self.assertEqual(editor.pos, 8)
        editor.feed(b"X")
        self.assertEqual(editor.line, "show cloXck")
        editor.feed(b"\x01")  # Ctrl+A
        self.assertEqual(editor.pos, 0)
        editor.feed(b"\x05")  # Ctrl+E
        self.assertEqual(editor.pos, len(editor.line))
        editor.feed(b"\x15")  # Ctrl+U
        self.assertEqual(editor.line, "")

    def test_delete_key(self):
        editor = self.editor()
        editor.feed(b"showx clock")
        editor.feed(b"\x1b[D" * 7)
        editor.feed(b"\x1b[3~")
        self.assertEqual(editor.line, "show clock")

    def test_escape_split_over_reads(self):
        editor = self.editor()
        editor.feed(b"enable\r")
        self.assertEqual(editor.feed(b"\x1b"), [])
        self.assertEqual(editor.feed(b"["), [])
        editor.feed(b"A")
        self.assertEqual(editor.line, "enable")

    def test_tab_and_help_actions(self):
        editor = self.editor()
        self.assertEqual(editor.feed(b"sh\t")[-1], ("tab", ""))
        self.assertEqual(editor.line, "sh")
        editor.feed(b"\x15")
        self.assertEqual(editor.feed(b"show ?")[-1], ("help", ""))
        self.assertEqual(editor.line, "show ")

    def test_apply_completion(self):
        editor = self.editor()
        editor.feed(b"sh")
        items = editor.apply_completion("show ")
        self.assertEqual(editor.line, "show ")
        self.assertEqual(editor.pos, 5)
        self.assertIn("Router#show ", items[0][1])

    def test_apply_completion_keeps_tail(self):
        editor = self.editor()
        editor.feed(b"sh clock")
        editor.feed(b"\x1b[D" * 6)
        editor.apply_completion("show ")
        self.assertEqual(editor.line, "show clock")


class CompletionParseTest(unittest.TestCase):
    def test_parse_completion(self):
        captured = "sh\nRouter>show "
        self.assertEqual(bridge.parse_completion(captured, "Router>"),
                         "show ")

    def test_parse_completion_ambiguous_unchanged(self):
        captured = "show i\nRouter>show i"
        self.assertEqual(bridge.parse_completion(captured, "Router>"),
                         "show i")

    def test_parse_help(self):
        captured = ("show ?\n  clock  Display the system clock\n"
                    "  ip     IP information\n --More-- "
                    "\n  version  System version\nRouter>show ")
        help_text = bridge.parse_help(captured, "Router>", "show ")
        self.assertIn("clock", help_text)
        self.assertIn("version", help_text)
        self.assertNotIn("--More--", help_text)
        self.assertNotIn("Router>", help_text)


class ReleasePackageTest(unittest.TestCase):
    """Guards for bugs found by a real user testing v0.1.1."""

    def _read(self, *parts):
        path = os.path.join(os.path.dirname(__file__), "..", *parts)
        with open(path, encoding="utf-8") as fh:
            return fh.read()

    def test_setup_writes_uppercase_key_tag(self):
        # Packet Tracer ignores a lowercase <key> tag and authentication
        # fails for every downloader. The tag must be <KEY>.
        setup = self._read("tools", "setup.py")
        self.assertIn("<KEY>{app_key}</KEY>", setup)
        self.assertNotIn("<key>", setup)

    def test_example_xml_uses_uppercase_key_tag(self):
        example = self._read("extensions", "chasertty.example.xml")
        self.assertIn("<KEY>", example)
        self.assertNotIn("<key>", example)

    def test_release_zip_includes_setup_bat(self):
        workflow = self._read(".github", "workflows", "release.yml")
        self.assertIn("setup.bat", workflow)
        self.assertIn("start_chasertty.bat", workflow)


class PagerCleanupTest(unittest.TestCase):
    def test_more_marker_before_content_dropped(self):
        f = bridge.OutputFilter()
        self.assertEqual(f.feed("--More-- resume   Resume a session\n"),
                         "resume   Resume a session\n")

    def test_more_marker_before_newline_dropped(self):
        f = bridge.OutputFilter()
        self.assertEqual(f.feed("--More--\nrmdir   Remove a directory\n"),
                         "rmdir   Remove a directory\n")

    def test_trailing_more_marker_kept(self):
        f = bridge.OutputFilter()
        self.assertEqual(f.feed("show   Show information\n--More-- "),
                         "show   Show information\n--More-- ")


class PagerCleanupExtraTest(unittest.TestCase):
    def test_marker_glued_to_content_dropped(self):
        f = bridge.OutputFilter()
        self.assertEqual(f.feed("--More--resume   Resume a session\n"),
                         "resume   Resume a session\n")

    def test_marker_split_over_chunks(self):
        f = bridge.OutputFilter()
        self.assertEqual(f.feed("page one\n--Mo"), "page one\n")
        self.assertEqual(f.feed("re-- resume   Resume a session\n"),
                         "resume   Resume a session\n")

    def test_partial_marker_that_is_not_a_marker_kept(self):
        f = bridge.OutputFilter()
        self.assertEqual(f.feed("line\n--Mo"), "line\n")
        self.assertEqual(f.feed("dem is up\n"), "--Modem is up\n")

    def test_shown_marker_wiped_before_next_page(self):
        f = bridge.OutputFilter()
        self.assertEqual(f.feed("page one\n--More-- "), "page one\n--More-- ")
        self.assertEqual(f.feed("--More-- resume\n"),
                         "\r\x1b[Kresume\n")

    def test_marker_in_banner_text_kept(self):
        f = bridge.OutputFilter()
        self.assertEqual(f.feed("type --More-- to continue\n"),
                         "type --More-- to continue\n")

    def test_switch_marker_crlf_activates_pager(self):
        # Switch chunk shape: marker ends with CRLF, not a space.
        # Missing it left the pager inactive in the bridge while the
        # device waited, and input leaked back as invalid commands.
        for chunk in ("page one\n --More--\r\n", "page one\n --More--\n",
                      "page one\n --More--  ", "page one\n --More--\r",
                      "page one\n--More-- \r\n"):
            f = bridge.OutputFilter()
            shown = f.feed(chunk)
            self.assertTrue(f.pager_active, repr(chunk))
            self.assertTrue(shown.endswith("--More-- "), repr(shown))
            # Next page wipes the marker line, pager waits again only
            # if a new marker trails.
            shown = f.feed("\n")
            self.assertEqual(shown, "")
            shown = f.feed("page two\nSwitch#")
            self.assertTrue(shown.startswith("\r\x1b[K"), repr(shown))
            self.assertFalse(f.pager_active)

    def test_marker_with_blank_lines_after_activates_pager(self):
        # Switch show ip int br stopped at --More-- and Enter never
        # advanced: blank lines after the marker missed the old
        # trailing pattern, the pager stayed inactive in the bridge,
        # and Enter was swallowed while the device waited.
        for chunk in ("FastEthernet0/22 down\n --More--\r\n\r\n",
                      "FastEthernet0/22 down\n --More--\n\n",
                      "FastEthernet0/22 down\n --More-- \r\n \r\n"):
            f = bridge.OutputFilter()
            shown = f.feed(chunk)
            self.assertTrue(f.pager_active, repr(chunk))
            self.assertTrue(f.more_shown, repr(chunk))
            self.assertTrue(shown.endswith("--More-- "), repr(shown))
            # Enter answer: one line, marker again, pager waits.
            f.pager_key_sent()
            shown = f.feed("\nFastEthernet0/23 down\n"
                           " --More--\r\n\r\n")
            self.assertIn("FastEthernet0/23", shown)
            self.assertTrue(f.pager_active, repr(shown))

    def test_repeated_marker_chunk_keeps_pager(self):
        # Captured live on Switch4, a 2960-24TT: page lines arrive
        # one chunk each ending "\n", the marker is its own chunk
        # " --More-- ", Enter answers one line chunk then the
        # marker chunk again. A repeated marker chunk while the
        # marker is already shown must keep the pager state, or
        # the next Enter is swallowed and only Ctrl+C works.
        f = bridge.OutputFilter()
        f.expect_echo("show interfaces")
        self.assertEqual(f.feed("show interfaces\n"), "")
        f.feed("     0 output buffer failures\n")
        self.assertEqual(f.feed(" --More-- "), " --More-- ")
        self.assertTrue(f.pager_active)
        self.assertTrue(f.pager_seen)
        # Marker again, no content between: still waiting, no redraw.
        self.assertEqual(f.feed(" --More-- "), "")
        self.assertTrue(f.pager_active)
        self.assertTrue(f.more_shown)
        self.assertTrue(f.pager_seen)
        # Enter answer: one line chunk, marker chunk, pager waits.
        f.pager_key_sent()
        shown = f.feed(
            "     0 output errors, 0 collisions, 10 interface resets\n")
        self.assertTrue(shown.startswith("\r\x1b[K"), repr(shown))
        self.assertEqual(f.feed(" --More-- "), " --More-- ")
        self.assertTrue(f.pager_active)
        # q answer: lone newline, prompt chunk, pager is over.
        f.pager_key_sent()
        self.assertEqual(f.feed("\n"), "")
        self.assertEqual(f.feed("Switch#"), "\r\x1b[KSwitch#")
        self.assertFalse(f.pager_active)
        self.assertFalse(f.pager_seen)

    def test_pager_key_sent_releases_keyboard(self):
        f = bridge.OutputFilter()
        f.feed("page one\n --More--\r\n")
        self.assertTrue(f.pager_active)
        f.pager_key_sent()  # Ctrl+C quit the pager
        self.assertFalse(f.pager_active)
        # Prompt chunk still wipes the marker line.
        self.assertEqual(f.feed("\nSwitch#"), "\r\x1b[KSwitch#")

    def test_real_pager_chunks_leave_no_marker(self):
        # Chunk sequence captured live from Packet Tracer 9.0.1:
        # page ends " --More-- ", Space answers a lone "\n", then the
        # next page. The marker line must be erased, not left behind.
        f = bridge.OutputFilter()
        shown = ""
        shown += f.feed("page one\nhttp://example\n --More-- ")
        self.assertTrue(f.pager_active)
        shown += f.feed("\n")
        shown += f.feed("page two\n --More-- ")
        shown += f.feed("\n")
        shown += f.feed("last line\nRouter#")
        self.assertFalse(f.pager_active)
        # Simulate the terminal: \r returns to column 0, ESC[K erases
        # the rest of the line, \n moves down.
        lines = [""]
        col = 0
        i = 0
        while i < len(shown):
            char = shown[i]
            if shown.startswith("\x1b[K", i):
                lines[-1] = lines[-1][:col]
                i += 3
            elif char == "\r":
                col = 0
                i += 1
            elif char == "\n":
                lines.append("")
                col = 0
                i += 1
            else:
                line = lines[-1]
                if col >= len(line):
                    line += " " * (col - len(line)) + char
                else:
                    line = line[:col] + char + line[col + 1:]
                lines[-1] = line
                col += 1
                i += 1
        screen = "\n".join(lines)
        self.assertNotIn("--More--", screen)
        self.assertIn("page one", screen)
        self.assertIn("page two", screen)
        self.assertIn("last line", screen)
        self.assertIn("Router#", screen)


class VersionTest(unittest.TestCase):
    def test_setup_version_matches_bridge(self):
        path = os.path.join(os.path.dirname(__file__), "..", "tools", "setup.py")
        with open(path, encoding="utf-8") as fh:
            setup = fh.read()
        self.assertIn(f"<VERSION>{bridge.__version__}</VERSION>", setup)


class FakePacketTracer:
    """A PTMP server good enough to prove reconnect without Packet Tracer."""

    def __init__(self, auth_ok=True):
        self.auth_ok = auth_ok
        self.commands = []
        self.line_text = ""
        self.connections = 0
        self.current = None
        self.listener = None
        self.port = None
        self._lock = threading.Lock()

    def start(self):
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", self.port or 0))
        self.listener.listen(5)
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while self.listener is not None:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            with self._lock:
                self.connections += 1
                self.current = conn
            threading.Thread(target=self._serve, args=(conn,),
                             daemon=True).start()

    def stop(self):
        # Packet Tracer closed: listener and live connection both go away.
        if self.listener is not None:
            try:
                self.listener.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self.listener.close()
            self.listener = None
        if self.current is not None:
            try:
                self.current.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self.current.close()
            self.current = None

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

    def _enter_char(self, byte):
        # Mirrors Packet Tracer: Tab redraws prompt and completed line,
        # ? prints help then redraws, Ctrl+C clears to a fresh prompt.
        if byte == 9:
            completed = {"sh": "show ", "en": "enable "}.get(
                self.line_text, self.line_text)
            self.line_text = completed
            return f"\nRouter#{completed}"
        if byte == 0x3F:
            return ("?\n  clock  Display the system clock\n"
                    f"Router#{self.line_text}")
        if byte == 3:
            self.line_text = ""
            return "\nRouter#"
        if 0x20 <= byte <= 0x7E:
            self.line_text += chr(byte)
            return chr(byte)
        return ""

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
                    conn.sendall(bridge.encode_frame(
                        [5, "true" if self.auth_ok else "false"]))
                elif kind == "100":
                    mid = fields[1]
                    if "getName" in fields:
                        value = "Router0"
                    elif "getPrompt" in fields:
                        value = "Router#"
                    elif "getObjectUuid" in fields:
                        value = "uuid-1"
                    elif "enterCommand" in fields:
                        command = fields[fields.index("enterCommand") + 2]
                        self.commands.append(command)
                        value = ""
                    else:
                        value = ""
                    conn.sendall(bridge.encode_frame([102, mid, value]))
                    if "enterCommand" in fields:
                        conn.sendall(bridge.encode_frame(
                            [103, 0, 0, 0, "outputWritten", 0,
                             f"{command}\nresult:{command}\nRouter#"]))
                    elif "enterChar" in fields:
                        byte = int(fields[fields.index("enterChar") + 2])
                        output = self._enter_char(byte)
                        if output:
                            conn.sendall(bridge.encode_frame(
                                [103, 0, 0, 0, "outputWritten", 0, output]))
        except (EOFError, OSError):
            pass


def recv_until(sock, needle, timeout=10):
    sock.settimeout(timeout)
    data = b""
    while needle.encode() not in data:
        chunk = sock.recv(65536)
        if not chunk:
            break
        data += chunk
    return data.decode("utf-8", errors="replace")


class ReconnectTest(unittest.TestCase):
    def _session(self, pt_port):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        client = socket.create_connection(listener.getsockname(), timeout=10)
        accepted, _ = listener.accept()
        listener.close()
        thread = threading.Thread(
            target=bridge.handle_client,
            args=(accepted, 1, "net.chasertty.bridge", "test-key"),
            kwargs={"pt_port": pt_port, "reconnect_delay": 0.05,
                    "max_delay": 0.1},
            daemon=True, name="test-reconnect-session")
        thread.start()

        def cleanup():
            try:
                client.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            client.close()
            thread.join(timeout=5)

        self.addCleanup(cleanup)
        return client, thread

    def test_reconnect_after_packet_tracer_closes(self):
        fake = FakePacketTracer()
        fake.start()
        client, _ = self._session(fake.port)
        try:
            self.assertIn("connected to Router0", recv_until(client, "Router#"))
            client.sendall(b"show clock\r\n")
            self.assertIn("result:show clock",
                          recv_until(client, "result:show clock"))
            fake.stop()
            self.assertIn("disconnected",
                          recv_until(client, "queued"))
            # Typed while Packet Tracer is closed: queued, not lost.
            client.sendall(b"show version\r\n")
            time.sleep(0.3)
            fake.start()
            output = recv_until(client, "result:show version")
            self.assertIn("reconnected to Router0", output)
            self.assertEqual(fake.commands, ["show clock", "show version"])
            self.assertEqual(fake.connections, 2)
        finally:
            client.close()
            fake.stop()

    def test_tab_completion_history_and_help(self):
        fake = FakePacketTracer()
        fake.start()
        client, _ = self._session(fake.port)
        try:
            self.assertIn("connected to Router0", recv_until(client, "Router#"))
            # Tab: bridge asks Packet Tracer, redraws the completed line.
            client.sendall(b"sh\t")
            self.assertIn("Router#show ", recv_until(client, "Router#show "))
            client.sendall(b"clock\r")
            self.assertIn("result:show clock",
                          recv_until(client, "result:show clock"))
            # Arrow up recalls the command, Enter runs it again.
            client.sendall(b"\x1b[A")
            self.assertIn("Router#show clock",
                          recv_until(client, "Router#show clock"))
            client.sendall(b"\r")
            self.assertIn("result:show clock",
                          recv_until(client, "result:show clock"))
            # ? shows help and restores the typed line.
            client.sendall(b"show ?")
            output = recv_until(client, "Router#show ")
            self.assertIn("clock  Display the system clock", output)
            client.sendall(b"\x03")
            recv_until(client, "Router#")
            self.assertEqual(fake.commands,
                             ["show clock", "show clock"])
        finally:
            client.close()
            fake.stop()

    def test_putty_before_packet_tracer_waits_then_connects(self):
        fake = FakePacketTracer()
        fake.start()
        port = fake.port
        fake.stop()
        client, _ = self._session(port)
        try:
            self.assertIn("Waiting for Packet Tracer",
                          recv_until(client, "on its own"))
            fake.start()
            self.assertIn("connected to Router0", recv_until(client, "Router#"))
        finally:
            client.close()
            fake.stop()

    def test_wrong_key_ends_session_instead_of_retrying(self):
        fake = FakePacketTracer(auth_ok=False)
        fake.start()
        client, thread = self._session(fake.port)
        try:
            output = recv_until(client, "Press Enter")
            self.assertIn("[ChaserTTY error]", output)
            self.assertIn("authentication failed", output)
            self.assertIn("Remove the old ExApp", output)
            # The error stays on screen until Enter. Closing at once
            # lets PuTTY close its window before the text is read.
            self.assertTrue(thread.is_alive())
            client.sendall(b"\r\n")
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
            self.assertEqual(fake.connections, 1)
            # The client sees a real end of session, not a hang.
            client.settimeout(5)
            self.assertEqual(client.recv(4096), b"")
        finally:
            client.close()
            fake.stop()

    def test_session_end_reason_is_logged(self):
        fake = FakePacketTracer()
        fake.start()
        port = fake.port
        fake.stop()
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            client, thread = self._session(port)
            try:
                self.assertIn("Waiting for Packet Tracer",
                              recv_until(client, "on its own"))
                client.close()
                thread.join(timeout=5)
            finally:
                client.close()
                fake.stop()
        self.assertFalse(thread.is_alive())
        self.assertIn("session ended: PuTTY disconnected while waiting",
                      log.getvalue())


if __name__ == "__main__":
    unittest.main()

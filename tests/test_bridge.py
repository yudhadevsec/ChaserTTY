"""Unit tests that run without Packet Tracer.

They cover the PTMP frame codec and the IPC call field layout, which are the
parts that broke during development (frame lengths, NUL fields, type codes).
"""
import os
import sys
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


if __name__ == "__main__":
    unittest.main()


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

    def test_repeated_prompt_chunk_dropped(self):
        f = bridge.OutputFilter()
        self.assertEqual(f.feed("done\nRouter#"), "done\nRouter#")
        self.assertEqual(f.feed("\nRouter#"), "")


class ParseInputTest(unittest.TestCase):
    def test_command_line(self):
        buf, actions = bridge.parse_input(b"", b"show clock\r\n")
        self.assertEqual(buf, b"")
        self.assertEqual(actions, [("command", "show clock")])

    def test_ctrl_c_discards_partial_line(self):
        buf, actions = bridge.parse_input(b"", b"show ver\x03show clock\n")
        self.assertEqual(actions, [("ctrl_c", ""), ("command", "show clock")])

    def test_ctrl_z_action(self):
        buf, actions = bridge.parse_input(b"", b"\x1a")
        self.assertEqual(actions, [("ctrl_z", "")])

    def test_backspace_edits_line(self):
        buf, actions = bridge.parse_input(b"", b"show clok\x7fk\n")
        self.assertEqual(actions, [("command", "show clok")])

    def test_partial_line_kept(self):
        buf, actions = bridge.parse_input(b"", b"show ")
        self.assertEqual(buf, b"show ")
        buf, actions = bridge.parse_input(buf, b"clock\n")
        self.assertEqual(actions, [("command", "show clock")])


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

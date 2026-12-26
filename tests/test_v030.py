"""v0.3.0 console server: multi session, PC prompt, logs, send, broadcast."""
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import chasertty_bridge as bridge  # noqa: E402
from test_headless_putty import FakeIOS, PuttySession  # noqa: E402


class RegistryTest(unittest.TestCase):
    def test_lock_status_release(self):
        reg = bridge.SessionRegistry()
        self.assertEqual(reg.status("Router0"), "free")
        self.assertTrue(reg.acquire("Router0", "a"))
        self.assertFalse(reg.acquire("Router0", "b"))
        self.assertEqual(reg.status("Router0", "b"), "in use")
        self.assertEqual(reg.status("Router0", "a"), "yours")
        reg.release("Router0", "b")  # not the owner, no effect
        self.assertEqual(reg.status("Router0"), "in use")
        reg.release("Router0", "a")
        self.assertEqual(reg.status("Router0"), "free")

    def test_pc_prompt_recognised(self):
        self.assertTrue(bridge.is_cli_prompt("C:\\>"))
        self.assertTrue(bridge.is_pc_prompt("C:\\>"))
        self.assertFalse(bridge.is_pc_prompt("Router>"))

    def test_setup_dialog_mid_question_recognised(self):
        # Pipeline QA 2026-12-26: a router that answered yes to the
        # initial dialog then disconnected vanished from the menu at
        # "Enter enable secret: ", so the dialog could not be
        # finished through the menu.
        self.assertTrue(bridge.is_cli_prompt("  Enter enable secret: "))
        self.assertTrue(bridge.is_cli_prompt("  Enter host name [Router]: "))
        self.assertTrue(
            bridge.is_cli_prompt("Configure SNMP Network Management? [no]: "))


class ConsoleServerTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeIOS()
        self.fake.start()
        self.registry = bridge.SessionRegistry()
        self.tmp = tempfile.TemporaryDirectory()
        self.sessions = []

    def tearDown(self):
        for session in self.sessions:
            session.close()
        self.fake.stop()
        self.tmp.cleanup()

    def open_session(self, **extra):
        extra.setdefault("registry", self.registry)
        extra.setdefault("log_dir", self.tmp.name)
        session = PuttySession(self.fake, **extra)
        self.sessions.append(session)
        return session

    def test_multi_session_lock_and_status(self):
        first = self.open_session()
        first.select(1)
        self.assertTrue(first.wait_screen("connected to Router0"))
        second = self.open_session()
        self.assertTrue(second.wait_screen("Router0 (2911) [in use]"))
        second.select(1)
        self.assertTrue(second.wait_screen("is in use by another"))
        # Second window takes the switch instead, both run at once.
        second.type("r\r")
        self.assertTrue(second.wait_screen("Select device"))
        second.select(2)
        self.assertTrue(second.wait_screen("connected to Switch0"))
        first.type("show clock\r")
        second.type("show clock\r")
        self.assertTrue(first.wait_screen("*05:44:00"))
        self.assertTrue(second.wait_screen("*05:44:00"))

    def test_pc_cmd_black_and_exit_to_menu(self):
        session = self.open_session()
        self.assertTrue(session.wait_screen("PC0 (PC-PT) [free]"))
        session.select(3)
        self.assertTrue(session.wait_screen("connected to PC0"))
        self.assertTrue(session.wait_screen("C:\\>"))
        session.type("ipconfig\r")
        self.assertTrue(session.wait_screen("IPv4 Address: 0.0.0.0"))
        time.sleep(0.5)
        # One prompt for the typed command, one fresh prompt after.
        self.assertEqual(session.screen().count("C:\\>"), 2,
                         session.screen())
        session.type("exit\r")
        self.assertTrue(session.wait_screen("Select device"))

    def test_pc_background_full_after_resize(self):
        # Real test 2026-12-24: PuTTY opened small, PC entered,
        # window maximized, black only covered the old box and the
        # new area stayed PuTTY grey. The whole window must adapt.
        session = self.open_session()
        session.resize(24, 80)
        self.assertTrue(session.wait_screen("PC0 (PC-PT) [free]"))
        session.select(3)
        self.assertTrue(session.wait_screen("connected to PC0"))
        self.assertTrue(session.wait_background("black"),
                        session.screen())
        session.type("ipconfig\r")
        self.assertTrue(session.wait_screen("IPv4 Address: 0.0.0.0"))
        time.sleep(0.5)
        # Maximize: newly exposed rows and columns turn black too,
        # output and the fresh prompt survive the resize. Size
        # polling must adapt in well under the old 1-2 second
        # fallback paint interval.
        started = time.monotonic()
        session.resize(40, 120)
        self.assertTrue(session.wait_background("black", timeout=0.6),
                        session.screen())
        self.assertLess(time.monotonic() - started, 0.6)
        self.assertEqual(session.screen().count("C:\\>"), 2,
                         session.screen())
        self.assertIn("IPv4 Address: 0.0.0.0", session.screen())
        # Resize again with a half-typed line: background adapts,
        # the typed line is not erased by the re-assert.
        session.type("pin")
        time.sleep(0.3)
        session.resize(30, 100)
        self.assertTrue(session.wait_background("black"),
                        session.screen())
        self.assertTrue(session.cursor_line().endswith("C:\\> pin"),
                        session.cursor_line())
        session.type("\x15exit\r")
        self.assertTrue(session.wait_screen("Select device"))
        # Back at the menu the PuTTY background is restored, and a
        # resize there does not bring the black back.
        self.assertTrue(session.wait_background("grey"),
                        session.screen())
        session.resize(40, 120)
        time.sleep(0.3)
        self.assertTrue(session.all_background("grey"),
                        session.screen())

    def test_transcript_log_without_password(self):
        session = self.open_session()
        session.select(1)
        self.assertTrue(session.wait_screen("connected to Router0"))
        session.type("banner-login\r")
        self.assertTrue(session.wait_screen("Password:"))
        time.sleep(0.5)
        session.type("testpass\r")
        time.sleep(0.5)
        session.type("show clock\r")
        self.assertTrue(session.wait_screen("*05:44:00"))
        time.sleep(0.2)
        logs = [os.path.join(self.tmp.name, name)
                for name in os.listdir(self.tmp.name)]
        self.assertTrue(logs)
        text = "".join(open(path, encoding="utf-8").read()
                       for path in logs)
        self.assertIn("show clock", text)
        self.assertNotIn("testpass", text)

    def test_send_config_file_stops_on_error(self):
        path = os.path.join(self.tmp.name, "cfg.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("enable\nbogus-command\nshow clock\n")
        session = self.open_session()
        session.select(1)
        self.assertTrue(session.wait_screen("connected to Router0"))
        session.type(f"!send {path}\r")
        self.assertTrue(session.wait_screen("Config file stopped"))
        self.assertIn("enable", self.fake.commands)
        self.assertNotIn("show clock", self.fake.commands)

    def test_broadcast_asks_first(self):
        session = self.open_session()
        session.select(1)
        self.assertTrue(session.wait_screen("connected to Router0"))
        session.type("!broadcast show clock\r")
        self.assertTrue(session.wait_screen("Broadcast 'show clock'"))
        self.assertTrue(session.wait_screen("Switch0"))
        session.type("no\r")
        self.assertTrue(session.wait_screen("Broadcast cancelled"))
        switch = self.fake.devices[2]
        self.assertNotIn("show clock", switch.get("commands", []))
        session.type("!broadcast show clock\r")
        self.assertTrue(session.wait_count("Broadcast 'show clock'", 2))
        session.type("yes\r")
        self.assertTrue(session.wait_screen("Broadcast sent to: Switch0"))
        self.assertIn("show clock", switch.get("commands", []))


if __name__ == "__main__":
    unittest.main()


class ReviewFixTest(unittest.TestCase):
    """Ghifari review of PR #4: ports, broadcast freeze, secrets, guards."""

    def setUp(self):
        self.fake = FakeIOS()
        self.fake.start()
        self.registry = bridge.SessionRegistry()
        self.tmp = tempfile.TemporaryDirectory()
        self.sessions = []

    def tearDown(self):
        for session in self.sessions:
            session.close()
        self.fake.stop()
        self.tmp.cleanup()

    def open_session(self, **extra):
        extra.setdefault("registry", self.registry)
        extra.setdefault("log_dir", self.tmp.name)
        session = PuttySession(self.fake, **extra)
        self.sessions.append(session)
        return session

    def log_text(self):
        return "".join(
            open(os.path.join(self.tmp.name, name),
                 encoding="utf-8").read()
            for name in os.listdir(self.tmp.name)
            if name.endswith(".log"))

    def test_device_port_mapping_and_menu_cap(self):
        self.assertEqual(bridge.device_port(0), 2331)
        self.assertEqual(bridge.device_port(7), 2338)
        self.assertEqual(bridge.device_port(19), 2350)
        self.assertIsNone(bridge.device_port(20))
        menu = bridge.format_menu([
            {"index": 0, "name": "Router0", "model": "2911",
             "physical": False},
            {"index": 19, "name": "Router19", "model": "2911",
             "physical": False},
            {"index": 20, "name": "Router20", "model": "2911",
             "physical": False},
        ])
        self.assertIn("Router0 (2911) [free] port 2331", menu)
        self.assertIn("Router19 (2911) [free] port 2350", menu)
        self.assertIn("Router20 (2911) [free] menu only", menu)
        self.assertNotIn("2351", menu)
        devices = [
            {"index": 0, "name": "Router0", "model": "2911",
             "physical": False},
            {"index": 1, "name": "Router1", "model": "2911",
             "physical": False},
        ]
        small = bridge.format_menu(devices, device_ports=1)
        self.assertIn("Router0 (2911) [free] port 2331", small)
        self.assertIn("Router1 (2911) [free] menu only", small)
        self.assertNotIn("2332", small)
        none = bridge.format_menu(devices, device_ports=0)
        self.assertIn("Router0 (2911) [free] menu only", none)
        self.assertNotIn("port 233", none)

    def test_redact_secrets_shapes(self):
        cases = [
            ("enable secret hunter2", "hunter2"),
            ("enable password 0 hunter2", "hunter2"),
            ("username admin password hunter2", "hunter2"),
            ("username admin secret 5 $1$abc", "$1$abc"),
            ("snmp-server community public RO", "public"),
            ("key-string hunter2", "hunter2"),
            ("crypto isakmp key hunter2 address 10.0.0.1", "hunter2"),
            ("crypto isakmp key 0 hunter2 address 10.0.0.1", "hunter2"),
            ("radius-server key hunter2", "hunter2"),
            ("radius-server key 7 hunter2", "hunter2"),
            ("wpa-psk ascii 0 hunter2", "hunter2"),
            ("wpa-psk ascii hunter2", "hunter2"),
            ("pre-shared-key ascii hunter2", "hunter2"),
            ("pre-shared-key hex hunter2", "hunter2"),
            ("ntp authentication-key 1 md5 hunter2", "hunter2"),
            ("ip ospf message-digest-key 1 md5 hunter2", "hunter2"),
            ("vrrp 1 authentication hunter2", "hunter2"),
            ("vrrp 1 authentication md5 key-string hunter2", "hunter2"),
        ]
        for command, secret in cases:
            redacted = bridge.redact_secrets(command)
            self.assertNotIn(secret, redacted, command)
            self.assertIn("<redacted>", redacted, command)
        self.assertEqual(bridge.redact_secrets("show clock"),
                         "show clock")
        self.assertEqual(
            bridge.redact_secrets("crypto key generate rsa"),
            "crypto key generate rsa")

    def test_broadcast_targets_frozen_at_confirmation(self):
        session = self.open_session()
        session.select(1)
        self.assertTrue(session.wait_screen("connected to Router0"))
        session.type("!broadcast show clock\r")
        self.assertTrue(session.wait_screen("Broadcast 'show clock'"))
        self.assertTrue(session.wait_screen("Switch0"))
        # A device added after the prompt must not join the send.
        self.fake.devices.append(
            {"name": "Router9", "model": "2911", "cli": True,
             "mode": "user", "line_text": "", "pager_page": 0,
             "marker_style": "space"})
        session.type("yes\r")
        self.assertTrue(session.wait_screen("Broadcast sent to: Switch0"))
        self.assertNotIn("show clock",
                         self.fake.devices[-1].get("commands", []))

    def test_broadcast_locked_after_confirmation_is_skipped(self):
        session = self.open_session()
        session.select(1)
        self.assertTrue(session.wait_screen("connected to Router0"))
        session.type("!broadcast show clock\r")
        self.assertTrue(session.wait_screen("Switch0"))
        other = self.open_session()
        other.select(2)
        self.assertTrue(other.wait_screen("connected to Switch0"))
        session.type("yes\r")
        self.assertTrue(session.wait_screen("skipped: Switch0"))
        self.assertNotIn(
            "show clock", self.fake.devices[2].get("commands", []))

    def test_send_and_manual_secrets_redacted_in_log(self):
        path = os.path.join(self.tmp.name, "cfg.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("enable secret file-secret\nshow clock\n")
        session = self.open_session()
        session.select(1)
        self.assertTrue(session.wait_screen("connected to Router0"))
        session.type("enable secret manual-secret\r")
        time.sleep(0.5)
        session.type(f"!send {path}\r")
        self.assertTrue(session.wait_screen("Config file sent"))
        time.sleep(0.3)
        text = self.log_text()
        self.assertIn("enable secret <redacted>", text)
        self.assertNotIn("manual-secret", text)
        self.assertNotIn("file-secret", text)

    def test_bridge_commands_not_intercepted_on_pc_or_password(self):
        session = self.open_session()
        session.select(3)  # PC0
        self.assertTrue(session.wait_screen("connected to PC0"))
        session.type("!broadcast show clock\r")
        time.sleep(0.5)
        pc = self.fake.devices[3]
        self.assertIn("!broadcast show clock", pc.get("commands", []))
        session.type("\x1d")  # Ctrl+] back to menu
        self.assertTrue(session.wait_screen("Select device"))
        session.select(1)
        self.assertTrue(session.wait_screen("connected to Router0"))
        session.type("banner-login\r")
        self.assertTrue(session.wait_screen("Password:"))
        time.sleep(0.5)
        session.type("!send whatever\r")
        # Treated as a password attempt, not a bridge command.
        self.assertTrue(session.wait_screen("Bad passwords"))

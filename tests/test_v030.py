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
        session.type("exit\r")
        self.assertTrue(session.wait_screen("Select device"))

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

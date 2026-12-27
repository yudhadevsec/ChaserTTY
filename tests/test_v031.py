"""v0.3.1 Physical console cable detection and dialog guard."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

import chasertty_bridge as bridge  # noqa: E402
from test_headless_putty import FakeIOS, PuttySession  # noqa: E402


class FakePT:
    """Scripted IPC answers for list_devices unit tests."""

    def __init__(self, physical=True, remote="", link=(),
                 console_error=False, pc_power=True,
                 cable_type="auto"):
        self.physical = physical
        self.remote = remote
        self.link = link
        self.console_error = console_error
        self.pc_power = pc_power
        # auto: a named remote port means a console cable type;
        # a bare link object alone proves nothing (default deny).
        self.cable_type = (8108 if remote else None) \
            if cable_type == "auto" else cable_type

    def call(self, chain):
        methods = [name for name, _ in chain]
        if "isPhysicalMode" in methods:
            return ["true" if self.physical else "false"]
        if "getDeviceCount" in methods:
            return ["2"]
        index = dict(chain)["getDeviceAt"][0][1]
        if "getConnectionType" in methods or \
                "getPort1" in methods or "getPort2" in methods:
            if self.console_error or index == 1:
                raise RuntimeError("no console port")
            if self.cable_type is None:
                if self.link:
                    raise RuntimeError("generic ipc failure")
                raise RuntimeError(
                    "IPC error: ['Link', 'IPC Cache entry: ']")
            if "getConnectionType" in methods:
                return ["4", str(self.cable_type)]
            if "getPort1" in methods:
                return ["9", "Router0"] \
                    if "getOwnerDevice" in methods else ["8", "Console"]
            if "getOwnerDevice" in methods:
                return ["9", "PC0"]
            return ["8", self.remote or "RS 232"]
        if "getPower" in methods:
            if "getOwnerDevice" in methods or index == 1:
                return [str(self.pc_power).lower()]
            return ["true"]
        if "getOwnerDevice" in methods:
            return ["PC0" if self.remote else ""]
        if "getRs232Port" in methods:
            return ["Console" if self.remote else ""]
        if "getRemotePortName" in methods or "getLink" in methods:
            if self.console_error or index == 1:
                raise RuntimeError("no console port")
            if "getRemotePortName" in methods:
                return [self.remote]
            return list(self.link)
        if "getName" in methods:
            return ["Router0" if index == 0 else "PC0"]
        if "getModel" in methods:
            return ["2911" if index == 0 else "PC-PT"]
        if "getPrompt" in methods:
            return ["Router>" if index == 0 else "C:\\>"]
        return [""]


class ConsoleDetectionTest(unittest.TestCase):
    def test_physical_without_cable_needs_console(self):
        devices = bridge.list_devices(FakePT())
        self.assertTrue(bridge.needs_console(devices[0]))
        self.assertFalse(bridge.needs_console(devices[1]))
        menu = bridge.format_menu(devices)
        self.assertIn("[needs console cable]", menu)

    def test_physical_with_cable_is_free(self):
        devices = bridge.list_devices(FakePT(remote="RS232"))
        self.assertFalse(bridge.needs_console(devices[0]))
        self.assertIn("[free]", bridge.format_menu(devices))

    def test_link_object_alone_is_not_proof(self):
        # Default deny: a link signal with no cable type and no
        # endpoints is not positive console proof.
        devices = bridge.list_devices(FakePT(link=("Link", "uuid-1")))
        self.assertIs(devices[0]["console"], False)
        self.assertTrue(bridge.needs_console(devices[0]))

    def test_logical_without_cable_is_not_blocked(self):
        devices = bridge.list_devices(FakePT(physical=False))
        self.assertFalse(bridge.needs_console(devices[0]))
        self.assertIn("[free]", bridge.format_menu(devices))

    def test_unknown_console_is_blocked_in_physical(self):
        # Default deny Yudha 2026-12-26: unknown without positive
        # console proof refuses in Physical mode.
        devices = bridge.list_devices(FakePT(console_error=True))
        self.assertIs(devices[0]["console"], False)
        self.assertEqual(devices[0]["console_reason"], "unknown")
        self.assertTrue(bridge.needs_console(devices[0]))
        self.assertIn("[needs console cable]",
                      bridge.format_menu(devices))

    def test_steps_name_pc_and_refresh(self):
        devices = bridge.list_devices(FakePT())
        steps = bridge.console_steps(devices[0], devices)
        self.assertIn("PC0", steps)
        self.assertIn("press r to refresh", steps)
        self.assertIn("No session was opened", steps)


class TolerantSignalTest(unittest.TestCase):
    def test_signal_shapes(self):
        for value in (True, 1, 2.5, "RS232", ["Link", "uuid-1"],
                      ["12", "{abc}"], {"uuid": "abc"}, [["x"]],
                      "true"):
            self.assertTrue(bridge._signal_present(value), value)
        for value in (False, 0, 0.0, "", "null", "None", "false",
                      "0", [], {}, None, ["", "null"], {"a": ""}):
            self.assertFalse(bridge._signal_present(value), value)

    def test_link_error_unknown_denies_in_physical(self):
        class LinkErrors(FakePT):
            def call(self, chain):
                if "getLink" in [n for n, _ in chain]:
                    raise RuntimeError("null link")
                return super().call(chain)
        devices = bridge.list_devices(LinkErrors())
        self.assertIs(devices[0]["console"], False)
        self.assertTrue(bridge.needs_console(devices[0]))

    def test_alternate_route_positive_wins(self):
        class GetPortOnly(FakePT):
            def call(self, chain):
                methods = [n for n, _ in chain]
                if "getConsole" in methods:
                    return [""]
                if "getPort" in methods and \
                        "getRemotePortName" in methods:
                    return ["RS232"]
                return super().call(chain)
        devices = bridge.list_devices(GetPortOnly(remote="RS232"))
        self.assertIs(devices[0]["console"], True)

    def test_diagnostic_prints_raw_without_secret(self):
        text = bridge.diagnose_console(FakePT(remote="RS232"),
                                       only_name="Router0")
        self.assertIn("isPhysicalMode raw", text)
        self.assertIn("getConsole.getRemotePortName raw", text)
        self.assertIn("RS232", text)
        self.assertIn("verdict=True", text)
        self.assertIn("reason='console-cable'", text)
        self.assertIn("getConnectionType", text)
        self.assertNotIn("name='PC0'", text)


class PhysicalMenuTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeIOS()
        self.fake.physical = True
        self.fake.start()
        self.session = PuttySession(self.fake, log_dir="")

    def tearDown(self):
        self.session.close()
        self.fake.stop()

    def test_menu_marks_and_refuses_without_cable(self):
        s = self.session
        self.assertTrue(s.wait_screen("[needs console cable]"),
                        s.screen())
        s.select(1)
        self.assertTrue(s.wait_screen("needs a console cable"),
                        s.screen())
        self.assertTrue(s.wait_screen("press r to refresh"),
                        s.screen())
        self.assertNotIn("connected to Router0", s.full_text())
        # Menu is back and still usable.
        self.assertTrue(s.wait_screen("Select device"), s.screen())

    def test_plugging_cable_updates_menu_and_opens(self):
        s = self.session
        self.assertTrue(s.wait_screen("[needs console cable]"),
                        s.screen())
        self.fake.console_links.add("Router0")
        self.assertTrue(s.wait_screen("Router0 (2911) [free]"),
                        s.screen())
        s.select(1)
        self.assertTrue(s.wait_screen("connected to Router0"),
                        s.screen())

    def test_broadcast_skips_needs_console(self):
        self.fake.console_links.add("Router0")
        s = self.session
        s.select(1)
        self.assertTrue(s.wait_screen("connected to Router0"),
                        s.screen())
        s.type("!broadcast show clock\r")
        self.assertTrue(s.wait_screen("Broadcast 'show clock' to none"),
                        s.screen())


class DialogGuardTest(unittest.TestCase):
    def test_stuck_dialog_shows_cause_and_exit(self):
        fake = FakeIOS()
        fake.devices[1]["mode"] = "dialog"
        fake.devices[1]["dialog_stuck"] = True
        fake.start()
        try:
            s = PuttySession(fake, log_dir="", dialog_timeout=0.5)
            s.select(1)
            self.assertTrue(
                s.wait_screen("initial configuration dialog"),
                s.screen())
            s.type("no\r")
            self.assertTrue(
                s.wait_screen("did not answer the initial "
                              "configuration dialog"),
                s.screen())
            self.assertIn("console cable is not connected",
                          s.full_text())
            self.assertIn("Ctrl+] returns", s.full_text())
        finally:
            s.close()
            fake.stop()

    def test_answered_dialog_shows_no_guard(self):
        fake = FakeIOS()
        fake.devices[1]["mode"] = "dialog"
        fake.start()
        try:
            s = PuttySession(fake, log_dir="", dialog_timeout=0.5)
            s.select(1)
            self.assertTrue(
                s.wait_screen("initial configuration dialog"),
                s.screen())
            s.type("no\r")
            self.assertTrue(s.wait_screen("Router>"), s.screen())
            s.settle(0.8)
            self.assertNotIn("did not answer", s.full_text())
        finally:
            s.close()
            fake.stop()


class WrongPortAndPowerTest(unittest.TestCase):
    """Live QA 2026-12-26 cases 3 and 5."""

    def test_wrong_remote_port_never_counts(self):
        for remote in ("Aux", "FastEthernet0/0",
                       "GigabitEthernet0/0", "Serial0/0", "Console"):
            devices = bridge.list_devices(
                FakePT(remote=remote, link=("Link", "uuid-1")))
            self.assertIs(devices[0]["console"], False, remote)
            self.assertEqual(devices[0]["console_reason"],
                             "wrong-port")
            self.assertTrue(bridge.needs_console(devices[0]), remote)
            self.assertIn("[needs console cable]",
                          bridge.format_menu(devices))

    def test_rs232_remote_counts(self):
        devices = bridge.list_devices(FakePT(remote="RS232"))
        self.assertIs(devices[0]["console"], True)
        self.assertFalse(bridge.needs_console(devices[0]))

    def test_console_pc_powered_off_blocks(self):
        devices = bridge.list_devices(
            FakePT(remote="RS232", pc_power=False))
        self.assertIs(devices[0]["console"], True)
        self.assertIs(devices[0]["console_pc_power"], False)
        self.assertTrue(bridge.needs_console(devices[0]))
        self.assertIn("[console PC off]",
                      bridge.format_menu(devices))
        steps = bridge.console_steps(devices[0], devices)
        self.assertIn("Power on PC0", steps)
        self.assertIn("No session was opened", steps)

    def test_logical_pc_off_not_blocked(self):
        devices = bridge.list_devices(
            FakePT(physical=False, pc_power=False))
        self.assertFalse(bridge.needs_console(devices[0]))
        self.assertIn("[free]", bridge.format_menu(devices))


class PhysicalSessionGuardTest(unittest.TestCase):
    """Live QA 2026-12-26 cases 3, 5, 6, and 9."""

    def setUp(self):
        self.fake = FakeIOS()
        self.fake.physical = True
        self.fake.console_links.add("Router0")
        self.fake.start()
        self.session = PuttySession(
            self.fake, log_dir="", console_check_interval=0.1)

    def tearDown(self):
        self.session.close()
        self.fake.stop()

    def open_router(self):
        s = self.session
        self.assertTrue(s.wait_screen("Router0 (2911) [free]"),
                        s.screen())
        s.select(1)
        self.assertTrue(s.wait_screen("connected to Router0"),
                        s.screen())
        return s

    def test_cable_removed_mid_session_closes_to_menu(self):
        s = self.open_router()
        self.fake.console_links.discard("Router0")
        self.assertTrue(
            s.wait_screen("Console connection to Router0 lost"),
            s.screen())
        self.assertTrue(s.wait_screen("Select device"), s.screen())

    def test_wrong_port_mid_session_closes_to_menu(self):
        s = self.open_router()
        self.fake.console_remote["Router0"] = "FastEthernet0/0"
        self.assertTrue(s.wait_screen("lost (wrong port)"),
                        s.screen())
        self.assertTrue(s.wait_screen("Select device"), s.screen())

    def test_pc_power_off_mid_session_closes_to_menu(self):
        s = self.open_router()
        self.fake.pc_power["PC0"] = False
        self.assertTrue(
            s.wait_screen("lost (console PC powered off)"),
            s.screen())
        self.assertTrue(s.wait_screen("Select device"), s.screen())

    def test_pc_power_off_refused_before_open(self):
        self.fake.pc_power["PC0"] = False
        s = self.session
        self.assertTrue(s.wait_screen("[console PC off]"),
                        s.screen())
        s.select(1)
        self.assertTrue(s.wait_screen("Power on PC0"), s.screen())
        self.assertNotIn("connected to Router0", s.full_text())
        self.assertTrue(s.wait_screen("Select device"), s.screen())

    def test_logical_session_never_kicked(self):
        fake = FakeIOS()
        fake.start()
        try:
            s = PuttySession(fake, log_dir="",
                             console_check_interval=0.1)
            s.select(1)
            self.assertTrue(s.wait_screen("connected to Router0"),
                            s.screen())
            s.settle(0.6)
            s.type("show clock\r")
            self.assertTrue(s.wait_screen("05:44:00"), s.screen())
            self.assertNotIn("Console connection", s.full_text())
        finally:
            s.close()
            fake.stop()


class SetupDialogTest(unittest.TestCase):
    """Live QA 2026-12-26 cases 8 and 13."""

    def test_switch_stuck_dialog_shows_guard(self):
        fake = FakeIOS()
        fake.devices[2]["mode"] = "dialog"
        fake.devices[2]["dialog_stuck"] = True
        fake.start()
        try:
            s = PuttySession(fake, log_dir="", dialog_timeout=0.5)
            s.select(2)
            self.assertTrue(
                s.wait_screen("initial configuration dialog"),
                s.screen())
            s.type("no\r")
            self.assertTrue(
                s.wait_screen("did not answer the initial "
                              "configuration dialog"),
                s.screen())
            self.assertIn("Ctrl+] returns", s.full_text())
        finally:
            s.close()
            fake.stop()

    def test_setup_yes_yes_answers_forwarded(self):
        fake = FakeIOS()
        fake.devices[1]["mode"] = "dialog"
        fake.start()
        try:
            s = PuttySession(fake, log_dir="", dialog_timeout=0.5)
            s.select(1)
            self.assertTrue(
                s.wait_screen("initial configuration dialog"),
                s.screen())
            s.type("yes\r")
            self.assertTrue(
                s.wait_screen("basic management setup"), s.screen())
            s.type("yes\r")
            self.assertTrue(s.wait_screen("Enter host name"),
                            s.screen())
            s.type("R1\r")
            self.assertTrue(s.wait_screen("Enter enable secret"),
                            s.screen())
            s.type("secretpass\r")
            self.assertTrue(s.wait_screen("Enter enable password"),
                            s.screen())
            s.type("enablepass\r")
            self.assertTrue(s.wait_screen("Router>"), s.screen())
            self.assertNotIn("did not answer", s.full_text())
            for answer in ("yes", "R1", "secretpass", "enablepass"):
                self.assertIn(answer, fake.commands)
        finally:
            s.close()
            fake.stop()

    def test_setup_stuck_shows_guard_not_cut(self):
        fake = FakeIOS()
        fake.devices[1]["mode"] = "dialog"
        fake.devices[1]["setup_stuck"] = True
        fake.start()
        try:
            s = PuttySession(fake, log_dir="", dialog_timeout=0.5)
            s.select(1)
            self.assertTrue(
                s.wait_screen("initial configuration dialog"),
                s.screen())
            s.type("yes\r")
            self.assertTrue(
                s.wait_screen("basic management setup"), s.screen())
            s.type("yes\r")
            self.assertTrue(
                s.wait_screen("did not answer the setup dialog"),
                s.screen())
            self.assertIn("Ctrl+] returns", s.full_text())
        finally:
            s.close()
            fake.stop()


class LiveShapePT:
    """Exact IPC shapes from the 2026-12-26 Avelo audit diagnose.

    R1 plugged PC-A to Console, S1 no cable and powered off.
    getRemotePortName answers ['9', ''] for both, getLink errors
    for both: Cable cache entry with uuid for R1, Link cache
    entry empty for S1. Owner probe answers PC-A for R1 and
    errors the same Link shape for S1.
    """

    def __init__(self, pc_power=True, owner="PC-A",
                 cable_type=8108):
        self.pc_power = pc_power
        self.owner = owner
        self.cable_type = cable_type
        self.devices = [("R1", "ISR4321", "R1>"),
                        ("S1", "2960", "S1>"),
                        ("PC-A", "PC-PT", "C:\\>")]

    def call(self, chain):
        methods = [name for name, _ in chain]
        if "isPhysicalMode" in methods:
            return ["2", "true"]
        if "getDeviceCount" in methods:
            return ["3"]
        index = dict(chain)["getDeviceAt"][0][1]
        name, model, prompt = self.devices[index]
        if "getConnectionType" in methods or \
                "getPort1" in methods or "getPort2" in methods:
            if index != 0:
                raise RuntimeError(
                    "IPC error: ['Link', 'IPC Cache entry: ']")
            if self.cable_type is None:
                raise RuntimeError("generic ipc failure")
            if "getConnectionType" in methods:
                return ["4", str(self.cable_type)]
            if "getPort1" in methods:
                return ["9", "R1"] if "getOwnerDevice" in methods \
                    else ["8", "Console"]
            if "getOwnerDevice" in methods:
                return ["9", self.owner]
            return ["8", "RS 232"]
        if "getOwnerDevice" in methods:
            if index == 0:
                if "getPower" in methods:
                    return ["2", str(self.pc_power).lower()]
                return ["9", self.owner]
            raise RuntimeError(
                "IPC error: ['Link', 'IPC Cache entry: ']")
        if "getRemotePortName" in methods:
            return ["9", ""]
        if "getLink" in methods:
            if index == 0:
                raise RuntimeError(
                    "IPC error: ['Cable', 'IPC Cache entry: "
                    "{11111111-2222-3333-4444-555555555555}']")
            raise RuntimeError(
                "IPC error: ['Link', 'IPC Cache entry: ']")
        if "getPower" in methods:
            if index == 2:
                return ["2", str(self.pc_power).lower()]
            return ["2", "true" if index == 0 else "false"]
        if "getName" in methods:
            return ["9", name]
        if "getModel" in methods:
            return ["9", model]
        if "getPrompt" in methods:
            return ["9", prompt]
        return ["9", ""]


class LiveAuditShapeTest(unittest.TestCase):
    """Audit 2026-12-26: one cable must free only its device."""

    def test_one_cable_only_r1_free(self):
        devices = bridge.list_devices(LiveShapePT())
        by_name = {d["name"]: d for d in devices}
        self.assertIs(by_name["R1"]["console"], True)
        self.assertEqual(by_name["R1"]["console_reason"],
                         "console-cable")
        self.assertEqual(by_name["R1"]["console_pc"], "PC-A")
        self.assertIs(by_name["S1"]["console"], False)
        self.assertEqual(by_name["S1"]["console_reason"],
                         "no-cable")
        menu = bridge.format_menu(devices)
        self.assertIn("R1 (ISR4321) [free]", menu)
        self.assertIn("S1 (2960) [needs console cable]", menu)
        self.assertTrue(bridge.needs_console(by_name["S1"]))
        self.assertFalse(bridge.needs_console(by_name["R1"]))

    def test_pc_off_labels_only_cabled_device(self):
        devices = bridge.list_devices(LiveShapePT(pc_power=False))
        menu = bridge.format_menu(devices)
        self.assertIn("R1 (ISR4321) [console PC off]", menu)
        self.assertIn("S1 (2960) [needs console cable]", menu)
        self.assertNotIn("S1 (2960) [console PC off]", menu)

    def test_owner_not_pc_is_wrong_port(self):
        devices = bridge.list_devices(LiveShapePT(owner="S1"))
        self.assertIs(devices[0]["console"], False)
        self.assertEqual(devices[0]["console_reason"],
                         "wrong-port")
        self.assertTrue(bridge.needs_console(devices[0]))

    def test_diagnose_live_shape_verdicts(self):
        text = bridge.diagnose_console(LiveShapePT())
        self.assertIn("name='R1'", text)
        self.assertIn("verdict=True", text)
        self.assertIn("reason='console-cable'", text)
        self.assertIn("name='S1'", text)
        self.assertIn("verdict=False", text)
        self.assertIn("reason='no-cable'", text)


class DefaultDenyCableTest(unittest.TestCase):
    """Yudha manual QA 2026-12-26: green straight-through cable
    PC-A RS232 to R1 Console opened a session. Default deny:
    only a console cable to the Console port opens Physical."""

    def test_straight_through_live_shape_denied(self):
        # Exact live shape: type 8100, R1 Console, PC-A RS 232,
        # remote name empty, owner answers PC-A.
        devices = bridge.list_devices(LiveShapePT(cable_type=8100))
        by_name = {d["name"]: d for d in devices}
        self.assertIs(by_name["R1"]["console"], False)
        self.assertEqual(by_name["R1"]["console_reason"],
                         "wrong-cable")
        self.assertTrue(bridge.needs_console(by_name["R1"]))
        menu = bridge.format_menu(devices)
        self.assertIn("R1 (ISR4321) [needs console cable]", menu)
        steps = bridge.console_steps(by_name["R1"], devices)
        self.assertIn("blue console cable", steps)
        self.assertIn("Straight-through", steps)
        self.assertIn("No session was opened", steps)

    def test_crossover_and_other_cables_denied(self):
        for cable_type in (8101, 8103, 8106, 8107, 8109, 8113):
            devices = bridge.list_devices(
                LiveShapePT(cable_type=cable_type))
            self.assertIs(devices[0]["console"], False, cable_type)
            self.assertEqual(devices[0]["console_reason"],
                             "wrong-cable", cable_type)
            self.assertTrue(bridge.needs_console(devices[0]))

    def test_console_and_rollover_cables_allowed(self):
        for cable_type in (8108, 8102):
            devices = bridge.list_devices(
                LiveShapePT(cable_type=cable_type))
            self.assertIs(devices[0]["console"], True, cable_type)
            self.assertFalse(bridge.needs_console(devices[0]))

    def test_owner_alone_is_not_proof(self):
        # Owner answers PC-A but cable type is unreadable:
        # unknown denies, owner alone never opens Physical.
        devices = bridge.list_devices(LiveShapePT(cable_type=None))
        self.assertIs(devices[0]["console"], False)
        self.assertEqual(devices[0]["console_reason"], "unknown")
        self.assertTrue(bridge.needs_console(devices[0]))

    def test_logical_straight_topology_not_blocked(self):
        devices = bridge.list_devices(
            FakePT(physical=False, remote="RS232",
                   cable_type=8100))
        self.assertFalse(bridge.needs_console(devices[0]))
        self.assertIn("[free]", bridge.format_menu(devices))


class SilentSessionGuardTest(unittest.TestCase):
    def test_silent_physical_session_shows_cause(self):
        fake = FakeIOS()
        fake.physical = True
        fake.console_links.add("Router0")
        fake.devices[1]["mode"] = "logout"
        fake.start()
        try:
            s = PuttySession(fake, log_dir="", dialog_timeout=0.5)
            s.select(1)
            self.assertTrue(
                s.wait_screen("did not answer: no prompt"),
                s.screen())
            self.assertIn("console cable is not connected",
                          s.full_text())
            self.assertIn("Ctrl+] returns", s.full_text())
            s.type("\x1d")
            self.assertTrue(s.wait_screen("Select device"),
                            s.screen())
        finally:
            s.close()
            fake.stop()

    def test_broadcast_reports_skipped_reason(self):
        fake = FakeIOS()
        fake.physical = True
        fake.console_links.add("Router0")
        fake.start()
        try:
            s = PuttySession(fake, log_dir="")
            s.select(1)
            self.assertTrue(s.wait_screen("connected to Router0"),
                            s.screen())
            s.type("!broadcast show clock\r")
            self.assertTrue(
                s.wait_screen("Skipped: Switch0"),
                s.screen())
            self.assertIn("needs console", s.full_text())
            s.type("yes\r")
            self.assertTrue(
                s.wait_screen("Broadcast sent to: none"),
                s.screen())
            self.assertNotIn(
                "show clock",
                fake.devices[2].get("commands", []))
        finally:
            s.close()
            fake.stop()


if __name__ == "__main__":
    unittest.main()

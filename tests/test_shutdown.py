"""Regression tests for the Python 3.13 CI shutdown crash.

CI run on main: all 144 tests passed on Python 3.13, then the
process crashed during interpreter shutdown with a fatal
stdout-lock error from a daemon thread. Session threads were
abandoned instead of joined, and their log lines raced
finalization. These tests pin the managed-shutdown behavior.
"""
import contextlib
import io
import os
import socket
import subprocess
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import chasertty_bridge as bridge  # noqa: E402


class SafeLogTest(unittest.TestCase):
    def test_log_line_format(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            bridge.safe_log("hello")
        self.assertEqual(out.getvalue(), "[ChaserTTY] hello\n")

    def test_log_dropped_while_finalizing(self):
        out = io.StringIO()
        with mock.patch.object(bridge.sys, "is_finalizing",
                               return_value=True):
            with contextlib.redirect_stdout(out):
                bridge.safe_log("too late")
        self.assertEqual(out.getvalue(), "")

    def test_log_survives_closed_stdout(self):
        class Closed:
            def write(self, text):
                raise ValueError("I/O operation on closed file")

            def flush(self):
                raise ValueError("I/O operation on closed file")

        with contextlib.redirect_stdout(Closed()):
            bridge.safe_log("nowhere to go")  # must not raise


class PtmpReaderShutdownTest(unittest.TestCase):
    def test_close_joins_reader_thread(self):
        left, right = socket.socketpair()
        pt = object.__new__(bridge.PTMP)
        pt.sock = left
        pt.buf = b""
        pt.pending = {}
        pt.on_output = None
        pt.output_uuid = None
        pt.reader_started = False
        pt.reader_thread = None
        pt.send_lock = threading.Lock()
        pt.closed = threading.Event()
        try:
            pt.start_reader()
            self.assertTrue(pt.reader_thread.is_alive())
            pt.close()
            self.assertFalse(pt.reader_thread.is_alive())
            self.assertTrue(pt.closed.is_set())
        finally:
            right.close()
            left.close()


class DaemonLogExitTest(unittest.TestCase):
    def test_process_exits_cleanly_with_logging_daemon(self):
        src = os.path.join(os.path.dirname(__file__), "..", "src")
        script = (
            "import sys, threading, time\n"
            f"sys.path.insert(0, {src!r})\n"
            "import chasertty_bridge as bridge\n"
            "def spam():\n"
            "    while True:\n"
            "        bridge.safe_log('daemon line')\n"
            "        time.sleep(0.001)\n"
            "threading.Thread(target=spam, daemon=True).start()\n"
            "time.sleep(0.3)\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("Fatal Python error", proc.stderr)


if __name__ == "__main__":
    unittest.main()

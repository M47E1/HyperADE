import subprocess
import sys
import unittest
from queue import Queue
from threading import Thread

from hyperade_adapter_base.process import attach_process_tree, start_process_group, terminate_process


class ProcessTreeTests(unittest.TestCase):
    def test_stop_reaps_real_child_and_grandchild(self):
        # The grandchild holds stdout open and announces its own startup.
        parent = (
            "import subprocess,sys,time;"
            "subprocess.Popen([sys.executable,'-S','-c',"
            "'import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);print(123,flush=True);time.sleep(15)']);"
            "time.sleep(15)"
        )
        child = start_process_group(subprocess.Popen, [sys.executable, "-S", "-c", parent],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        lines = Queue()

        def read():
            lines.put(child.stdout.readline())
            lines.put(child.stdout.readline())

        reader = Thread(target=read, daemon=True)
        reader.start()
        try:
            self.assertEqual(lines.get(timeout=5).strip(), b"123")
            self.assertIsNone(child.poll())
            self.assertTrue(terminate_process(child, 1))
            self.assertIsNotNone(child.poll())
            self.assertEqual(lines.get(timeout=4), b"")
        finally:
            terminate_process(child, 1)
            reader.join(16)
            child.stdout.close()
            child.stderr.close()

    def test_attach_does_not_read_mock_handle(self):
        attach_process_tree(object())

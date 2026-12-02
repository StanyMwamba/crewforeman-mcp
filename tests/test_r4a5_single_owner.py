"""Single-owner job execution (2026-11-22 runaway regression).

A worker must renew its admission lease on a timer, independent of status
writes, so a long silent vendor phase never looks orphaned.
"""
import threading
import unittest
from unittest import mock

from crewforeman_mcp import jobs


class _Store:
    heartbeat_seconds = 2.0

    def __init__(self):
        self.calls = []
        self.event = threading.Event()

    def heartbeat(self, work_id, token, pid=None):
        self.calls.append((work_id, token, pid))
        self.event.set()
        return True


class HeartbeatLoopTest(unittest.TestCase):
    def test_lease_renewed_without_status_writes(self):
        store = _Store()
        stop = threading.Event()
        with mock.patch.object(jobs, "_admission_store", store), \
                mock.patch.object(jobs, "_admission_work_id", "w1"), \
                mock.patch.object(jobs, "_admission_token", 7), \
                mock.patch.object(jobs, "_admission_released", False):
            t = threading.Thread(target=jobs._admission_heartbeat_loop,
                                 args=(stop,), daemon=True)
            t.start()
            self.assertTrue(store.event.wait(5.0))
            stop.set()
            t.join(5.0)
        self.assertFalse(t.is_alive())
        self.assertEqual(store.calls[0][:2], ("w1", 7))

    def test_no_heartbeat_after_release(self):
        store = _Store()
        stop = threading.Event()
        with mock.patch.object(jobs, "_admission_store", store), \
                mock.patch.object(jobs, "_admission_work_id", "w1"), \
                mock.patch.object(jobs, "_admission_token", 7), \
                mock.patch.object(jobs, "_admission_released", True):
            t = threading.Thread(target=jobs._admission_heartbeat_loop,
                                 args=(stop,), daemon=True)
            t.start()
            self.assertFalse(store.event.wait(1.5))
            stop.set()
            t.join(5.0)
        self.assertEqual(store.calls, [])


if __name__ == "__main__":
    unittest.main()

"""A scheduled job that starts late still runs.

APScheduler's default misfire_grace_time is 1 s: a job that starts more
than 1 s after its time is dropped, with only a log warning.  On the
installed desktop that lateness is routine: server.log and gui_app.log
from 11-28 to 11-30 hold about 30 "Run time of job ... was missed by
0:00:01.0" to 1.97 lines.  So a person's timed message
(core.agent_tools send_message_in_seconds, told "Message scheduled
successfully"), an agent's scheduled run (the cron jobs in reuse_recipe)
or the zombie reaper could silently not happen.  rv_e11c's review of
e11cc32d7.

Both module schedulers are the real, running ones; each gets a one-shot
job dated 5 s in the past.

    python -m pytest tests/unit/test_a_late_scheduled_job_still_runs.py -q
"""
import os
import sys
import threading
import time
import unittest
from datetime import datetime

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from hartos import create_recipe as cr  # noqa: E402
from hartos import reuse_recipe as rr  # noqa: E402


def _a_late_job_runs(scheduler):
    ran = threading.Event()
    job = scheduler.add_job(ran.set, 'date',
                            run_date=datetime.fromtimestamp(time.time() - 5))
    try:
        return ran.wait(5)
    finally:
        try:
            job.remove()
        except Exception:
            pass  # a date job that ran is already gone


class TestALateJobStillRuns(unittest.TestCase):
    def test_reuse_scheduler(self):
        """The scheduler behind the person's cron runs, the timed messages
        and the send mark's clear."""
        self.assertTrue(rr.scheduler.running)
        self.assertTrue(_a_late_job_runs(rr.scheduler), (
            'a job 5 s late was dropped: a timed message or a scheduled '
            'run would silently not happen'))

    def test_create_scheduler(self):
        """CREATE's scheduler, which the zombie reaper also uses."""
        self.assertTrue(cr.scheduler.running)
        self.assertTrue(_a_late_job_runs(cr.scheduler), (
            'a job 5 s late was dropped'))


if __name__ == '__main__':
    unittest.main()

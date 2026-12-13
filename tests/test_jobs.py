# Copyright (C) 2026 Fobal - https://github.com/Fobal/fab-downloader
# SPDX-License-Identifier: GPL-3.0-only
import unittest
from pathlib import Path

from fabdl.jobs import CANCELLED, DONE, FAILED, QUEUED, RUNNING, Job, JobQueue


def _job(asset_id="a1", key=None):
    return Job(asset_id, asset_id.upper(), "UE_5.3", key or asset_id, Path("out"), lambda s, c: None, lambda r: None)


class JobQueueTests(unittest.TestCase):
    def test_runs_one_job_at_a_time_in_order(self):
        jobs = JobQueue()
        first, second = _job("a1"), _job("a2")
        self.assertTrue(jobs.add(first))
        self.assertTrue(jobs.add(second))

        self.assertIs(jobs.start_next(), first)
        self.assertIsNone(jobs.start_next(), "the first is still running")
        self.assertEqual((first.state, second.state, jobs.waiting), (RUNNING, QUEUED, 1))

        jobs.finish(first, DONE)
        self.assertIs(jobs.start_next(), second)
        jobs.finish(second, FAILED, "boom")
        self.assertFalse(jobs.active)
        self.assertIsNone(jobs.start_next())

    def test_refuses_a_job_that_saves_where_a_waiting_one_does(self):
        jobs = JobQueue()
        running = _job("a1", key="same")
        jobs.add(running)
        jobs.start_next()

        self.assertFalse(jobs.add(_job("a2", key="same")))

        jobs.finish(running, DONE)
        self.assertTrue(jobs.add(_job("a2", key="same")), "the earlier one has finished")

    def test_cancel_waiting_leaves_the_running_job(self):
        jobs = JobQueue()
        running, waiting = _job("a1"), _job("a2")
        jobs.add(running)
        jobs.add(waiting)
        jobs.start_next()

        self.assertEqual(jobs.cancel_waiting(), [waiting])

        self.assertEqual((running.state, waiting.state), (RUNNING, CANCELLED))
        self.assertTrue(jobs.active)

    def test_a_new_run_starts_once_the_queue_is_empty(self):
        jobs = JobQueue()
        first = _job("a1")
        jobs.add(first)
        jobs.start_next()
        jobs.finish(first, DONE)

        second = _job("a2")
        jobs.add(second)

        self.assertEqual(jobs.run, [second])
        self.assertIs(jobs.latest("a1"), first, "earlier jobs still show in their rows")

    def test_describes_progress(self):
        job = _job()
        self.assertEqual(job.describe(), "Queued")
        job.state = RUNNING
        self.assertEqual(job.describe(), "Preparing")
        job.done, job.total = 3, 8
        self.assertEqual(job.describe(), "37%")
        job.state = CANCELLED
        self.assertEqual(job.describe(), "Cancelled")


if __name__ == "__main__":
    unittest.main()

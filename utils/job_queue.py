"""Bounded single-worker queue with cooperative cancellation."""
from collections import deque
from threading import Condition, Event, Lock, Thread
import logging

LOG = logging.getLogger(__name__)

class JobCancelled(Exception):
    pass

class QueueFull(Exception):
    pass

class JobControl:
    def __init__(self):
        self.event = Event()
        self.lock = Lock()
        self.committing = False

    def check(self):
        if self.event.is_set():
            raise JobCancelled()

    def request_cancel(self):
        with self.lock:
            if self.committing:
                return False
            self.event.set()
            return True

    def begin_commit(self):
        # Cancellation and publication have a clear ordering.
        with self.lock:
            self.check()
            self.committing = True


class JobQueue:
    def __init__(self, runner, max_pending=8):
        self.runner = runner
        self.max_pending = max_pending
        self.condition = Condition()
        self.pending = deque()
        self.active = None
        self.closed = False
        self.worker = Thread(target=self._loop, name="translation-worker", daemon=True)
        self.worker.start()

    def submit(self, job, model_key):
        with self.condition:
            if self.closed or len(self.pending) >= self.max_pending:
                raise QueueFull()
            self.pending.append((job, model_key, JobControl()))
            self.condition.notify()

    def status(self, job_id):
        with self.condition:
            for position, (job, _, _) in enumerate(self.pending, 1):
                if job.job_id == job_id:
                    return {"queue_position": position, "cancel_requested": False}
            if self.active and self.active[0].job_id == job_id:
                return {"queue_position": None,
                        "cancel_requested": self.active[2].event.is_set()}
            return {"queue_position": None, "cancel_requested": False}

    def cancel(self, job_id):
        with self.condition:
            for item in self.pending:
                job, _, _ = item
                if job.job_id == job_id:
                    job.cancel()
                    self.pending.remove(item)
                    return "cancelled"
            if self.active and self.active[0].job_id == job_id:
                job, _, control = self.active
                if job.manifest["status"] in {"pending", "processing"} and control.request_cancel():
                    return "cancel_requested"
            return None

    def _loop(self):
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.closed or self.pending)
                if self.closed:
                    return
                self.active = self.pending.popleft()
                job, model_key, control = self.active
            try:
                self.runner(job, model_key=model_key, control=control)
            except Exception:
                LOG.exception("Job %s failed", job.job_id)
            finally:
                with self.condition:
                    self.active = None

    def close(self):
        with self.condition:
            self.closed = True
            for job, _, _ in self.pending:
                job.cancel()
            self.pending.clear()
            if self.active:
                self.active[2].request_cancel()
            self.condition.notify_all()
        # Allow in-flight HTTP calls to finish; no new work is accepted.
        self.worker.join()

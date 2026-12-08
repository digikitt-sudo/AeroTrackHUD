"""Serialized background analysis pipeline queue.

One analysis runs at a time (each one decodes gigabytes of footage); jobs queue FIFO.
State is persisted per-run in <run_dir>/job.json so the UI can poll it — and so
a restart never loses the last known state. Clear failure state: exceptions are
recorded with the stage that failed.
"""

import datetime
import json
import os
import queue
import threading

from .jsonio import write_json
from .pipeline import run_pipeline


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


class JobManager:
    def __init__(self):
        self._queue: "queue.Queue[str]" = queue.Queue()
        self._thread = None
        self._lock = threading.Lock()  # guards job.json writes

    # -- persistence ----------------------------------------------------------
    def _read(self, run_dir: str) -> dict:
        path = os.path.join(run_dir, "job.json")
        if os.path.exists(path):
            with open(path) as fh:
                return json.load(fh)
        return {"status": "queued", "stage": None, "stages": {}, "error": None}

    def _save(self, run_dir: str, state: dict) -> None:
        state["updated_at"] = _now()
        write_json(os.path.join(run_dir, "job.json"), state)

    # -- public API -------------------------------------------------------------
    def enqueue(self, run_dir: str) -> dict:
        """Mark a run queued and hand it to the (single) worker."""
        with self._lock:
            state = {"status": "queued", "stage": None, "stages": {}, "error": None}
            self._save(run_dir, state)
        self.start()
        self._queue.put(run_dir)
        return state

    def start(self):
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, daemon=True, name="aerotrackhud-worker")
                self._thread.start()

    # -- worker -----------------------------------------------------------------
    def _loop(self):
        while True:
            run_dir = self._queue.get()
            try:
                self._execute(run_dir)
            finally:
                self._queue.task_done()

    def _execute(self, run_dir: str):
        with self._lock:
            state = self._read(run_dir)
            state["status"] = "running"
            self._save(run_dir, state)

        def on_stage(name: str, status: str):
            with self._lock:
                st = self._read(run_dir)
                st.setdefault("stages", {})[name] = status
                if status == "running":
                    st["stage"] = name
                elif st.get("stage") == name:
                    st["stage"] = None
                self._save(run_dir, st)

        try:
            run_pipeline(run_dir, on_stage=on_stage)
            with self._lock:
                st = self._read(run_dir)
                st["status"] = "done"
                st["stage"] = None
                self._save(run_dir, st)
        except Exception as err:  # clear failure state per run
            with self._lock:
                st = self._read(run_dir)
                st["status"] = "failed"
                st["error"] = f"{type(err).__name__}: {err}"
                self._save(run_dir, st)


manager = JobManager()

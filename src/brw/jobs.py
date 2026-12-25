"""Bounded single-worker background render job manager with cancellation and shutdown cleanup."""

from __future__ import annotations

import atexit
import datetime as dt
import threading
import uuid
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from . import engine, errors

MAX_PENDING_JOBS = 4
MAX_HISTORY = 32


def _now_iso() -> str:
    return dt.datetime.now(dt.UTC).astimezone().isoformat(timespec="seconds")


class RenderJobManager:
    """Runs background renders on a single worker thread (prevents GPU contention) with bounded queue/history."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="brw-render")
        self._jobs: OrderedDict[str, dict[str, Any]] = OrderedDict()
        atexit.register(self.shutdown_all)

    def start_job(
        self,
        *,
        run_name: str,
        mode: str = "final",
        cameras: list[str] | None = None,
        save_blend: bool = True,
        transparent_bg: bool | None = None,
        samples: int | None = None,
        output_tag: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            active_count = sum(1 for r in self._jobs.values() if r["status"] in {"queued", "running"})
            if active_count >= MAX_PENDING_JOBS:
                raise RuntimeError(
                    f"Render queue is full ({active_count}/{MAX_PENDING_JOBS} active jobs). "
                    "Wait for an existing job or cancel one first."
                )

            job_id = uuid.uuid4().hex[:12]
            cancel_event = threading.Event()
            proc_holder: dict[str, Any] = {}
            rec: dict[str, Any] = {
                "job_id": job_id,
                "run_name": run_name,
                "mode": mode,
                "cameras": cameras or [],
                "status": "queued",
                "created_at": _now_iso(),
                "started_at": None,
                "finished_at": None,
                "result": None,
                "error": None,
                "_cancel_event": cancel_event,
                "_proc_holder": proc_holder,
            }
            self._jobs[job_id] = rec
            self._evict_old_completed_locked()

        def _worker() -> None:
            if cancel_event.is_set():
                with self._lock:
                    rec["status"] = "cancelled"
                    rec["finished_at"] = _now_iso()
                return
            with self._lock:
                rec["status"] = "running"
                rec["started_at"] = _now_iso()
            try:
                report = engine.render_run(
                    run_name=run_name,
                    mode=mode,
                    cameras=cameras,
                    save_blend=save_blend,
                    transparent_bg=transparent_bg,
                    samples=samples,
                    output_tag=output_tag,
                    cancel_event=cancel_event,
                    proc_holder=proc_holder,
                    keep_failed_log=True,
                )
                with self._lock:
                    rec["status"] = "cancelled" if cancel_event.is_set() else "completed"
                    rec["result"] = report
                    rec["finished_at"] = _now_iso()
            except Exception as exc:
                cancelled = cancel_event.is_set()
                error = "Render cancelled." if cancelled else errors.report_failure(exc, f"render job {job_id}")
                with self._lock:
                    rec["status"] = "cancelled" if cancelled else "failed"
                    rec["error"] = error
                    rec["finished_at"] = _now_iso()

        self._executor.submit(_worker)
        return self._public_view(rec)

    def get_status(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            rec = self._jobs.get(job_id)
            if rec is None:
                raise KeyError(f"Render job '{job_id}' not found.")
            return self._public_view(rec)

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            rec = self._jobs.get(job_id)
            if rec is None:
                raise KeyError(f"Render job '{job_id}' not found.")
            rec["_cancel_event"].set()
            proc = rec["_proc_holder"].get("proc")
            if rec["status"] in {"queued", "running"}:
                rec["status"] = "cancelling"

        if proc is not None:
            engine.terminate_process_tree(proc)

        return self.get_status(job_id)

    def shutdown_all(self) -> None:
        with self._lock:
            entries = list(self._jobs.values())
        for rec in entries:
            if rec["status"] in {"queued", "running", "cancelling"}:
                rec["_cancel_event"].set()
                proc = rec["_proc_holder"].get("proc")
                if proc is not None:
                    engine.terminate_process_tree(proc)
        self._executor.shutdown(wait=False, cancel_futures=True)

    def _evict_old_completed_locked(self) -> None:
        while len(self._jobs) > MAX_HISTORY:
            evicted = False
            for jid, rec in list(self._jobs.items()):
                if rec["status"] not in {"queued", "running", "cancelling"}:
                    del self._jobs[jid]
                    evicted = True
                    break
            if not evicted:
                break

    @staticmethod
    def _public_view(rec: dict[str, Any]) -> dict[str, Any]:
        return {
            "job_id": rec["job_id"],
            "run_name": rec["run_name"],
            "mode": rec["mode"],
            "cameras": rec["cameras"],
            "status": rec["status"],
            "created_at": rec["created_at"],
            "started_at": rec["started_at"],
            "finished_at": rec["finished_at"],
            "result": rec["result"],
            "error": rec["error"],
        }

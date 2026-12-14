"""Background jobs, each recorded in the jobs table so the pages can show progress and errors.

One job of each kind runs at a time: starting a kind that is already running returns the running job instead of a
second copy (pressing a button twice no longer starts eight downloads). A running job can be asked to stop; it stops
after the instruments already in progress (each_instrument checks before starting the next one)."""
import asyncio
import contextvars

from ..data.sync import now_ist
from ..db import SessionLocal
from ..models import Job

RUNNING: dict[str, int] = {}          # job type -> id of the job of that type running in this app
STOP: set[int] = set()                # ids asked to stop
CURRENT: contextvars.ContextVar[int | None] = contextvars.ContextVar("current_job", default=None)
RESTART_NOTE = "stopped by restart: the app was stopped while this job ran"


class JobStopped(Exception):
    """Raised inside a job when it was asked to stop."""


def stop_requested() -> bool:
    """True inside a job that was asked to stop."""
    job_id = CURRENT.get()
    return job_id is not None and job_id in STOP


def check_stop() -> None:
    if stop_requested():
        raise JobStopped()


def request_stop(job_id: int) -> bool:
    """Ask a running job to stop. False when no job with that id runs in this app."""
    if job_id not in RUNNING.values():
        return False
    STOP.add(job_id)
    with SessionLocal() as db:
        j = db.get(Job, job_id)
        if j is not None and j.status == "running":
            j.progress = ((j.progress or "") + " · stopping after the current instruments")[:255]
            db.commit()
    return True


def running_id(job_type: str) -> int | None:
    return RUNNING.get(job_type)


def mark_left_over(db) -> int:
    """At start-up: jobs still marked running were cut off when the app stopped. They are closed with a note."""
    n = 0
    for j in db.query(Job).filter(Job.status == "running").all():
        if j.id in RUNNING.values():
            continue
        j.status, j.error, j.ended_at = "stopped", RESTART_NOTE, now_ist()
        n += 1
    db.commit()
    return n


def _new_row(job_type: str) -> int:
    with SessionLocal() as db:
        job = Job(type=job_type, status="running", started_at=now_ist())
        db.add(job)
        db.commit()
        return job.id


async def run_job(job_type: str, work, job_id: int | None = None) -> int:
    """Run `work(db, report)` and record the outcome. Never raises: a failure is stored on the job row.
    When a job of the same type is already running (and this is not that job), nothing new is started and the
    running job's id is returned."""
    if job_id is None:
        if job_type in RUNNING:
            return RUNNING[job_type]
        job_id = _new_row(job_type)
        RUNNING[job_type] = job_id
    token = CURRENT.set(job_id)

    def report(text: str):
        with SessionLocal() as d2:
            j = d2.get(Job, job_id)
            j.progress = text[:255]
            d2.commit()

    status, error = "done", None
    try:
        with SessionLocal() as db:
            try:
                await work(db, report)
                if job_id in STOP:
                    status, error = "stopped", "stopped on request"
            except JobStopped:
                db.rollback()
                status, error = "stopped", "stopped on request"
            except Exception as exc:
                db.rollback()
                if job_id in STOP:
                    status, error = "stopped", f"stopped on request ({type(exc).__name__}: {exc})"
                else:
                    status, error = "failed", f"{type(exc).__name__}: {exc}"
        with SessionLocal() as d2:
            j = d2.get(Job, job_id)
            j.status, j.error, j.ended_at = status, error, now_ist()
            d2.commit()
    finally:
        CURRENT.reset(token)
        if RUNNING.get(job_type) == job_id:
            del RUNNING[job_type]
        STOP.discard(job_id)
    return job_id


def start_job(job_type: str, work) -> int:
    """Start a job without waiting for it. Returns the job id for progress polling.
    If a job of this type is already running, that job's id is returned and nothing new starts."""
    if job_type in RUNNING:
        return RUNNING[job_type]
    job_id = _new_row(job_type)
    RUNNING[job_type] = job_id
    asyncio.get_running_loop().create_task(run_job(job_type, work, job_id))
    return job_id

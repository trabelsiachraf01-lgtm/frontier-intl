"""Runs the scheduled jobs by itself, so the app needs no external cron.

Two jobs: `collect` (ingest, summarize, extract, score) runs at each of its times and only adds
data; `digest` (report and alert) runs once a day. Each run is recorded in `runs`, and a job
is due when its latest scheduled time has passed and nothing finished since. A job that fails is
retried after a pause, and `on_failure` hears about the first failure of a streak, not each retry.
An app that was down at a scheduled time makes up that run when it starts.
"""

import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from .audiences import AUDIENCES
from .logger import get_logger
from .models import Report, Run, current_run, utcnow

log = get_logger(__name__)

CHECK_SECONDS = 15 * 60
RETRY_AFTER = timedelta(minutes=30)


def digests_exist(session: Session, slot: datetime) -> bool:
    """Whether every audience already has a digest for the day of `slot`."""
    start_of_day = datetime.combine(slot.date(), time.min)
    for audience in AUDIENCES.values():
        latest = session.scalar(select(func.max(Report.created_at)).where(Report.audience == audience.key))
        if latest is None or latest < start_of_day:
            return False
    return True


@dataclass(frozen=True)
class Job:
    name: str  # recorded in runs
    times: tuple[time, ...]  # wall-clock times in the scheduler's timezone
    run: Callable[[Session], None]  # given a session of its own
    # Work done some other way counts too: a digest made by hand means no digest job is due.
    done: Callable[[Session, datetime], bool] = lambda session, slot: False


def latest_slot(times: tuple[time, ...], now: datetime, zone: ZoneInfo) -> datetime | None:
    """The latest scheduled time today (in `zone`) that has passed, as naive UTC. None before
    the day's first. `now` is naive UTC."""
    local = now.replace(tzinfo=UTC).astimezone(zone)
    passed = [slot for slot in (datetime.combine(local.date(), at, tzinfo=zone) for at in times) if slot <= local]
    return max(passed).astimezone(UTC).replace(tzinfo=None) if passed else None


class Scheduler:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        jobs: list[Job],
        zone: ZoneInfo,
        check_seconds: float = CHECK_SECONDS,
        retry_after: timedelta = RETRY_AFTER,
        clock: Callable[[], datetime] = utcnow,
        on_failure: Callable[[str, str], None] | None = None,
    ):
        self._sessions = sessions
        self._jobs = jobs
        self._zone = zone
        self._check_seconds = check_seconds
        self._retry_after = retry_after
        self._clock = clock
        self._on_failure = on_failure

    def due(self, job: Job, now: datetime) -> bool:
        slot = latest_slot(job.times, now, self._zone)
        if slot is None:
            return False
        with self._sessions() as session:
            runs = session.scalars(
                select(Run).where(Run.job == job.name, Run.started_at >= slot).order_by(Run.id.desc())
            ).all()
            if any(run.finished_at is not None and run.error is None for run in runs):
                return False
            if job.done(session, slot):
                return False
            last = runs[0] if runs else None
            if last is not None and last.finished_at is not None and now - last.finished_at < self._retry_after:
                return False  # it failed a moment ago
        return True

    def execute(self, job: Job, now: datetime) -> None:
        """Run a job and record it. A failing job never raises."""
        with self._sessions() as session:
            previous = session.scalar(select(Run).where(Run.job == job.name).order_by(Run.id.desc()).limit(1))
            streak = previous is not None and previous.error is not None
            run = Run(job=job.name, started_at=now)
            session.add(run)
            session.commit()
            log.info("%s starting", job.name)
            token = current_run.set(run.id)  # its LLM calls are stamped with this run
            try:
                with self._sessions() as work:  # apart from the run record, so a failure can't spoil it
                    job.run(work)
            except Exception as error:
                run.error = f"{type(error).__name__}: {error}"[:500]
                log.exception("%s failed; it will be retried in %s", job.name, self._retry_after)
                if self._on_failure and not streak:
                    self._notify(job.name, run.error)
            else:
                log.info("%s finished", job.name)
            finally:
                current_run.reset(token)
            run.finished_at = self._clock()
            session.commit()

    def _notify(self, job: str, error: str) -> None:
        try:
            self._on_failure(job, error)
        except Exception:  # telling someone must never take the loop down
            log.exception("could not report the %s failure", job)

    def tick(self, now: datetime) -> list[str]:
        """Run every job that is due. Returns their names."""
        ran = []
        for job in self._jobs:
            if self.due(job, now):
                self.execute(job, now)
                ran.append(job.name)
        return ran

    def start(self) -> None:
        """Check in the background, starting now, so a missed run is made up at once."""

        def loop() -> None:
            stop = threading.Event()
            while True:
                self.tick(self._clock())
                stop.wait(self._check_seconds)

        for job in self._jobs:
            log.info(
                "scheduler: %s at %s (%s)",
                job.name,
                ", ".join(at.strftime("%H:%M") for at in job.times),
                self._zone.key,
            )
        threading.Thread(target=loop, name="scheduler", daemon=True).start()

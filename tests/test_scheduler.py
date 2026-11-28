"""Scheduler tests: a fake clock and fake jobs, over a small in-memory database."""

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from frontier_intl.audiences import AUDIENCES
from frontier_intl.cli import parse_times
from frontier_intl.db import get_engine, session_factory
from frontier_intl.jobs import collect, digest, schedule
from frontier_intl.llm import CostTracker
from frontier_intl.models import LlmCall, Report, Run
from frontier_intl.scheduler import Job, Scheduler, digests_exist, latest_slot

UTC = ZoneInfo("UTC")
BERLIN = ZoneInfo("Europe/Berlin")


def at(hour, minute=0, day=3):
    return datetime(2026, 11, day, hour, minute)  # naive UTC, as everywhere in the app


@pytest.fixture
def sessions():
    return session_factory(get_engine(":memory:"))


class Counter:
    def __init__(self, effect=None):
        self.calls, self._effect = 0, effect

    def __call__(self, session):
        assert session is not None  # every job gets a session of its own
        self.calls += 1
        if self._effect:
            self._effect()


def scheduler(sessions, jobs, now_holder=None, **kwargs):
    clock = (lambda: now_holder[0]) if now_holder else (lambda: at(23, 59))
    return Scheduler(sessions, jobs, UTC, clock=clock, **kwargs)


# slots


def test_the_latest_slot_is_the_latest_one_that_has_passed_today():
    times = (time(6), time(18))
    assert latest_slot(times, at(5, 59), UTC) is None
    assert latest_slot(times, at(6, 0), UTC) == at(6)
    assert latest_slot(times, at(17, 59), UTC) == at(6)
    assert latest_slot(times, at(18, 1), UTC) == at(18)


def test_slots_follow_the_timezone_including_daylight_saving():
    # Berlin is UTC+1 in November and UTC+2 in July, so 09:00 there is 08:00 and 07:00 UTC
    assert latest_slot((time(9),), datetime(2026, 11, 3, 8, 0), BERLIN) == datetime(2026, 11, 3, 8, 0)
    assert latest_slot((time(9),), datetime(2026, 11, 3, 7, 59), BERLIN) is None
    assert latest_slot((time(9),), datetime(2026, 7, 3, 7, 0), BERLIN) == datetime(2026, 7, 3, 7, 0)
    assert latest_slot((time(9),), datetime(2026, 7, 3, 6, 59), BERLIN) is None


# jobs


def test_a_job_runs_when_its_time_comes_is_recorded_and_not_repeated(sessions):
    job = Counter()
    jobs = [Job("collect", (time(6), time(18)), job)]
    s = scheduler(sessions, jobs)

    assert s.tick(at(5, 59)) == []
    assert s.tick(at(6, 1)) == ["collect"]
    assert s.tick(at(6, 20)) == []  # the 06:00 run is done
    assert s.tick(at(18, 1)) == ["collect"]  # the second slot of the day
    assert job.calls == 2

    with sessions() as session:
        runs = session.query(Run).order_by(Run.id).all()
    assert [(run.job, run.started_at, run.error is None, run.finished_at is not None) for run in runs] == [
        ("collect", at(6, 1), True, True),
        ("collect", at(18, 1), True, True),
    ]


def test_a_missed_slot_is_made_up_when_the_app_starts(sessions):
    job = Counter()
    assert scheduler(sessions, [Job("collect", (time(6), time(18)), job)]).tick(at(15, 0)) == ["collect"]
    assert job.calls == 1  # the 06:00 slot, once; not also yesterday's


def test_jobs_are_independent(sessions):
    collect, digest = Counter(), Counter()
    jobs = [Job("collect", (time(6),), collect), Job("digest", (time(9),), digest)]
    s = scheduler(sessions, jobs)

    assert s.tick(at(6, 5)) == ["collect"]
    assert s.tick(at(9, 5)) == ["digest"]
    assert (collect.calls, digest.calls) == (1, 1)


def test_a_failing_job_is_recorded_retried_later_and_never_crashes_the_loop(sessions, caplog):
    now = [at(6, 1)]

    def fail():
        raise RuntimeError("provider down")

    job = Counter(fail)
    s = scheduler(sessions, [Job("collect", (time(6),), job)], now, retry_after=timedelta(minutes=30))

    assert s.tick(at(6, 1)) == ["collect"]  # fails, is logged, does not raise
    assert "provider down" in caplog.text
    now[0] = at(6, 2)
    assert s.tick(at(6, 20)) == []  # too soon to retry
    now[0] = at(6, 40)
    assert s.tick(at(6, 40)) == ["collect"]  # retried
    assert job.calls == 2

    with sessions() as session:
        errors = [run.error for run in session.query(Run).order_by(Run.id)]
    assert errors == ["RuntimeError: provider down"] * 2


def test_the_first_failure_of_a_streak_is_reported_and_each_retry_is_not(sessions):
    heard, now = [], [at(6, 1)]

    def fail(_session):
        raise RuntimeError("provider down")

    s = scheduler(
        sessions,
        [Job("collect", (time(6),), fail)],
        now,
        retry_after=timedelta(minutes=30),
        on_failure=lambda job, error: heard.append((job, error)),
    )
    s.tick(at(6, 1))
    now[0] = at(6, 40)
    s.tick(at(6, 40))  # the retry fails too

    assert heard == [("collect", "RuntimeError: provider down")]


def test_a_failure_after_a_success_is_reported_again_and_a_broken_reporter_changes_nothing(sessions):
    heard, now, broken = [], [at(6, 1)], [False]

    def sometimes(_session):
        if now[0] > at(7):
            raise RuntimeError("down again")

    def hear(job, error):
        heard.append(job)
        if broken[0]:
            raise OSError("slack is down")

    s = scheduler(sessions, [Job("collect", (time(6), time(18)), sometimes)], now, on_failure=hear)
    s.tick(at(6, 1))  # succeeds
    now[0] = at(18, 1)
    broken[0] = True
    assert s.tick(at(18, 1)) == ["collect"]  # fails, the report fails, the loop carries on
    assert heard == ["collect"]


def test_a_run_that_crashed_unfinished_is_retried_at_once(sessions):
    with sessions() as session:
        session.add(Run(job="collect", started_at=at(6, 1)))  # no finish time: the process died
        session.commit()
    job = Counter()
    assert scheduler(sessions, [Job("collect", (time(6),), job)]).tick(at(6, 30)) == ["collect"]


# the digest: one a day, however it was made


def add_digests(sessions, when, audiences=None):
    with sessions() as session:
        session.add_all(Report(audience=key, markdown="digest", created_at=when) for key in audiences or AUDIENCES)
        session.commit()


def test_the_digest_job_does_not_run_when_the_day_already_has_digests(sessions):
    add_digests(sessions, at(8, 30))  # made by hand, or by an earlier run
    job = Counter()
    assert scheduler(sessions, [Job("digest", (time(9),), job, digests_exist)]).tick(at(9, 5)) == []
    assert job.calls == 0


def test_the_digest_job_runs_when_an_audience_has_no_digest_today(sessions):
    add_digests(sessions, at(8, 30), audiences=("ai_team",))
    add_digests(sessions, at(8, 30, day=2), audiences=("research",))  # yesterday's does not count
    job = Counter()
    assert scheduler(sessions, [Job("digest", (time(9),), job, digests_exist)]).tick(at(9, 5)) == ["digest"]


# the schedule the app builds


def test_the_default_schedule_is_two_collections_and_one_digest_that_counts_one_made_by_hand():
    jobs, seconds = schedule(datetime(2026, 11, 3, 12, 0))
    assert [(job.name, job.times, job.run) for job in jobs] == [
        ("collect", (time(6), time(18)), collect),
        ("digest", (time(9),), digest),
    ]
    assert jobs[1].done is digests_exist
    assert seconds == 15 * 60


def test_demo_mode_collects_now_and_replaces_todays_digest_shortly_after():
    jobs, seconds = schedule(datetime(2026, 11, 3, 14, 20, 30), demo_minutes=3)
    assert [(job.name, job.times) for job in jobs] == [
        ("collect", (time(14, 19, 30),)),  # a minute ago, so it is due on the first check
        ("digest", (time(14, 23, 30),)),
    ]
    assert (jobs[1].run.func, jobs[1].run.keywords) == (digest, {"force": True})
    assert seconds == 5


def test_times_are_parsed_from_a_comma_list():
    assert parse_times("06:00,18:30") == (time(6), time(18, 30))


def test_every_llm_call_made_during_a_run_is_stamped_with_it_and_none_after(sessions):
    def work(session):
        CostTracker(session).record(
            prompt="score", model="m", input_tokens=1, cached_tokens=0, output_tokens=1, cost_usd=0.01
        )
        session.commit()

    scheduler(sessions, [Job("collect", (time(6),), work)]).tick(at(6, 1))
    with sessions() as session:
        CostTracker(session).record(prompt="x", model="m", input_tokens=1, cached_tokens=0, output_tokens=1, cost_usd=0)
        session.commit()
        run = session.query(Run).one()
        assert [call.run_id for call in session.query(LlmCall).order_by(LlmCall.id)] == [run.id, None]

"""Synthetic restart checks for interval job scheduling."""
import ast
from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path
from types import SimpleNamespace


SOURCE = Path(__file__).resolve().parents[1] / "app.py"


def load_helper():
    tree = ast.parse(SOURCE.read_text())
    fn = next((node for node in tree.body if isinstance(node, ast.FunctionDef)
               and node.name == "_resume_scheduled_jobs"), None)
    assert fn is not None, "scheduler has no deterministic resume helper"
    module = ast.fix_missing_locations(ast.Module(body=[fn], type_ignores=[]))
    namespace = {"datetime": datetime, "timedelta": timedelta,
                 "timezone": timezone, "log": logging.getLogger("synthetic")}
    exec(compile(module, str(SOURCE), "exec"), namespace)
    return namespace[fn.name]


class Scheduler:
    def __init__(self, now):
        self.now = now
        self.jobs = [SimpleNamespace(id=name, next_run_time=None,
                     trigger=SimpleNamespace(interval=timedelta(seconds=seconds)))
                     for name, seconds in (("charlie", 21600), ("alpha", 21600),
                                           ("bravo", 21600), ("short", 1800))]
    def get_jobs(self): return list(self.jobs)
    def get_job(self, job_id): return next(job for job in self.jobs if job.id == job_id)
    def resume_job(self, job_id):
        job = self.get_job(job_id)
        job.next_run_time = self.now + job.trigger.interval
        return job
    def modify_job(self, job_id, **changes):
        for key, value in changes.items(): setattr(self.get_job(job_id), key, value)


def test_six_hour_jobs_have_fixed_separate_slots_across_restarts():
    resume = load_helper()
    morning = datetime(2026, 1, 1, 1, 0, tzinfo=timezone.utc)
    first = Scheduler(morning)
    later = Scheduler(morning + timedelta(hours=1))
    resume(first, now=morning)
    resume(later, now=later.now)
    initial = {j.id: j.next_run_time for j in first.jobs}
    restarted = {j.id: j.next_run_time for j in later.jobs}
    assert [initial[j] for j in ("alpha", "bravo", "charlie")] == [
        datetime(2026, 1, 1, 6, minute, tzinfo=timezone.utc) for minute in (0, 2, 4)]
    assert all(initial[name] == restarted[name] for name in ("alpha", "bravo", "charlie"))
    assert initial["short"] == morning + timedelta(minutes=30)
    assert restarted["short"] == later.now + timedelta(minutes=30)


def test_scheduler_uses_the_resume_helper():
    tree = ast.parse(SOURCE.read_text())
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_start_scheduler")
    assert any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
               and n.func.id == "_resume_scheduled_jobs" for n in ast.walk(fn))

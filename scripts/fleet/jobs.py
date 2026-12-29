"""On-disk agents waiting for their start time (`fleet new --at`).

    scheduled ─► starting ─► (file gone: it is an agent now)
        ▲            └─────► failed, with the reason
        └── rm deletes the file; the timer then finds nothing to do

Whoever starts, cancels or adds a job holds that name's lock, so a job never
starts twice. The lock is held for the whole start: "starting" with nobody
holding the lock means the start was cut off.
"""

import fcntl
import os
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from enum import StrEnum
from pathlib import Path

from fleet.store import read_json, write_json_atomically

LOCK_POLL_SECONDS = 0.05
CUT_OFF = 'the start was cut off (did the PC, WSL or tmux stop?)'


class JobStatus(StrEnum):
    SCHEDULED = 'scheduled'
    STARTING = 'starting'
    FAILED = 'failed'


@dataclass(frozen=True)
class ScheduledJob:
    name: str
    job_id: str
    start_at: float
    created_at: float
    kind: str
    repo: str
    worktree: str
    base: str
    prompt: str
    extra_args: list[str]
    binary: str
    hook_path: str
    session: str
    tmux_socket: str
    auto_trust: bool
    autopilot: bool
    env: dict[str, str] = field(default_factory=dict)
    status: str = JobStatus.SCHEDULED
    error: str = ''


class JobBusyError(ValueError):
    """Someone else is starting or changing this job right now."""


class JobStore:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.jobs_dir = root / 'scheduled'

    def path(self, name: str) -> Path:
        return self.jobs_dir / f'{name}.json'

    def save(self, job: ScheduledJob) -> None:
        write_json_atomically(self.path(job.name), asdict(job))

    def delete(self, name: str) -> None:
        self.path(name).unlink(missing_ok=True)

    def forget_started(self, name: str) -> None:
        """A start cut off at the very end leaves its file behind."""
        job = self.read(name)
        if job is not None and job.status == JobStatus.STARTING:
            self.delete(name)

    def read(self, name: str) -> ScheduledJob | None:
        """As written; `load` is the one that knows about cut-off starts."""
        data = read_json(self.path(name))
        try:
            return None if data is None else ScheduledJob(**data)
        except TypeError:
            return None

    def load(self, name: str) -> ScheduledJob | None:
        job = self.read(name)
        if job is None or job.status != JobStatus.STARTING:
            return job
        if (self.root / 'agents' / f'{name}.json').exists():
            return None
        if self.is_locked(name):
            return job
        # It may have finished between the read and the lock check.
        job = self.read(name)
        if job is None or job.status != JobStatus.STARTING:
            return job
        return replace(job, status=JobStatus.FAILED, error=CUT_OFF)

    def list_jobs(self) -> list[ScheduledJob]:
        names = [path.stem for path in self.jobs_dir.glob('[!.]*.json')]
        jobs = [job for name in names if (job := self.load(name)) is not None]
        return sorted(jobs, key=lambda job: (job.start_at, job.name))

    def is_locked(self, name: str) -> bool:
        try:
            with self.lock(name, wait_seconds=0):
                return False
        except JobBusyError:
            return True

    @contextmanager
    def lock(self, name: str, wait_seconds: float) -> Generator[None]:
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        lock_file = os.open(
            self.jobs_dir / f'.{name}.lock',
            os.O_RDWR | os.O_CREAT,
            0o600,
        )
        deadline = time.monotonic() + wait_seconds
        try:
            while True:
                try:
                    fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        msg = f'{name!r} is starting right now; see `fleet ls`'
                        raise JobBusyError(msg) from None
                time.sleep(LOCK_POLL_SECONDS)
            yield
        finally:
            os.close(lock_file)

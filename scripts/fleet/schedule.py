"""`fleet new --at`: check now, wait in Windows, check again and start.

fleet new --at ─► checks ─► job file (0600) ─► Windows timer
                                                  │ at the time, or when
                                                  ▼ the PC is back on
      fleet start NAME --job ID ─► claim ─► checks ─► spawn_agent
"""

import os
import shutil
import subprocess
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from fleet.agents import validate_agent_name
from fleet.clock import show_time
from fleet.hook import ping_commands, run_pings
from fleet.jobs import JobStatus, JobStore, ScheduledJob
from fleet.ops import (
    ANNOUNCE_ENV,
    AUTOPILOT_ENV,
    LAUNCHER_PATH,
    SpawnRequest,
    check_name_free,
    current_ref,
    request_command,
    spawn_agent,
)
from fleet.store import AgentRecord, Store
from fleet.tmux import Tmux
from fleet.trust import source_is_trusted
from fleet.wintimer import Timer
from fleet.worktree import git, repo_root, worktree_path

# tmux refuses a command over 16 KB; the rest is room for the environment.
MAX_COMMAND_BYTES = 15_000
# The timer waits its turn; a person at the keyboard is told to try again.
TIMER_WAIT_SECONDS = 120
PERSON_WAIT_SECONDS = 1
ANY_JOB = ''
# Windows never fires a timer made after its own start time.
MIN_LEAD_SECONDS = 5

Ping = Callable[[list[list[str]]], None]


@dataclass(frozen=True)
class StartOutcome:
    job: ScheduledJob
    record: AgentRecord | None


def registered_worktrees(root: Path) -> list[tuple[Path, str]]:
    """(folder, branch ref) of each worktree git knows, even deleted ones."""
    found = []
    blocks = git(root, 'worktree', 'list', '--porcelain').split('\n\n')
    for block in filter(None, blocks):
        lines = block.splitlines()
        refs = [
            line.removeprefix('branch ')
            for line in lines
            if line.startswith('branch ')
        ]
        folder = Path(lines[0].removeprefix('worktree '))
        found.append((folder, ''.join(refs)))
    return found


def check_worktree(root: Path, name: str, base: str) -> None:
    planned = worktree_path(root, name)
    if planned.exists() and not (planned / '.git').exists():
        msg = f'{planned} exists but is not a git worktree'
        raise ValueError(msg)
    for folder, ref in registered_worktrees(root):
        if folder == planned and not planned.exists():
            msg = (
                f'git still lists the deleted worktree {planned}; '
                f'clear it with: git -C {root} worktree prune'
            )
            raise ValueError(msg)
        if folder != planned and ref == f'refs/heads/{name}':
            msg = f'branch {name!r} is already checked out in {folder}'
            raise ValueError(msg)
    nested = git(
        root,
        *('for-each-ref', '--format=%(refname:short)', f'refs/heads/{name}/'),
    ).split()
    if nested:
        msg = f'branch {nested[0]!r} exists, so git cannot make {name!r}'
        raise ValueError(msg)
    commit = f'{base}^{{commit}}'
    try:
        git(
            root,
            *('rev-parse', '--verify', '--quiet', '--end-of-options', commit),
        )
    except subprocess.CalledProcessError:
        msg = f'base {base!r} is not a branch, tag or commit in {root}'
        raise ValueError(msg) from None


def check_can_start(store: Store, request: SpawnRequest) -> None:
    """Everything `spawn_agent` needs, found out while someone is awake."""
    validate_agent_name(request.name)
    check_name_free(store, request.name, request.job_id)
    root = repo_root(request.repo_dir)
    check_worktree(root, request.name, request.base)
    for program in ('tmux', request.binary):
        if shutil.which(program) is None:
            msg = f'{program!r} is not installed or not on PATH'
            raise ValueError(msg)
    if request.auto_trust and not source_is_trusted(root):
        msg = (
            f'{root} is not a trusted folder yet, so the agent would stop at '
            'its trust question. Run the agent there once and say yes, or '
            'pass --no-trust to answer it yourself after the start'
        )
        raise ValueError(msg)
    size = sum(len(os.fsencode(arg)) + 1 for arg in request_command(request))
    if size > MAX_COMMAND_BYTES:
        msg = (
            f'the task is too long for tmux ({size} bytes with its options, '
            f'max {MAX_COMMAND_BYTES}): put it in a file and point at it'
        )
        raise ValueError(msg)


def task_name(job: ScheduledJob) -> str:
    return f'fleet-{job.name}-{job.job_id[:8]}'


def timer_command(job: ScheduledJob, state_dir: Path) -> list[str]:
    """An interactive login shell: agents need its PATH and variables."""
    return [
        *('/bin/bash', '-li', str(LAUNCHER_PATH), 'start', job.name),
        *('--job', job.job_id, '--state-dir', str(state_dir)),
    ]


def absolute_program(name: str) -> str:
    found = shutil.which(name)
    return name if found is None else str(Path(found).absolute())


def schedule_agent(
    store: Store,
    timer: Timer,
    request: SpawnRequest,
    start_at: float,
    tmux_socket: str,
) -> ScheduledJob:
    timer.check()
    root = repo_root(request.repo_dir)
    request = replace(
        request,
        base=request.base or current_ref(request.repo_dir),
        binary=absolute_program(request.binary),
    )
    check_can_start(store, request)
    keep = (*ANNOUNCE_ENV, *(AUTOPILOT_ENV if request.autopilot else ()))
    job = ScheduledJob(
        name=request.name,
        job_id=uuid.uuid4().hex,
        start_at=start_at,
        created_at=time.time(),
        kind=request.kind,
        repo=str(root),
        worktree=str(worktree_path(root, request.name)),
        base=request.base,
        prompt=request.prompt,
        extra_args=list(request.extra_args),
        binary=request.binary,
        hook_path=request.hook_path,
        session=request.session,
        tmux_socket=tmux_socket,
        auto_trust=request.auto_trust,
        autopilot=request.autopilot,
        env={
            key: request.env[key] for key in keep if request.env.get(key, '')
        },
    )
    jobs = JobStore(store.root)
    with jobs.lock(job.name, PERSON_WAIT_SECONDS):
        check_name_free(store, job.name)
        if start_at - time.time() < MIN_LEAD_SECONDS:
            msg = (
                f'{show_time(start_at)} is now or already past; '
                'pick a later --at, or leave it out to start now'
            )
            raise ValueError(msg)
        jobs.save(job)
        try:
            timer.create(
                task_name(job),
                start_at,
                timer_command(job, store.root.absolute()),
            )
        except BaseException:
            jobs.delete(job.name)
            raise
    return job


def job_request(
    job: ScheduledJob,
    parent: Mapping[str, str] = os.environ,
) -> SpawnRequest:
    return SpawnRequest(
        kind=job.kind,
        name=job.name,
        repo_dir=Path(job.repo),
        base=job.base,
        prompt=job.prompt,
        extra_args=job.extra_args,
        binary=job.binary,
        hook_path=job.hook_path,
        session=job.session,
        auto_trust=job.auto_trust,
        autopilot=job.autopilot,
        env={**parent, **job.env},
        job_id=job.job_id,
    )


def reason_of(error: Exception) -> str:
    stderr = getattr(error, 'stderr', '')
    text = stderr if isinstance(stderr, str) and stderr.strip() else str(error)
    return ' '.join(text.split()) or type(error).__name__


def has_started(store: Store, job: ScheduledJob) -> bool:
    return (
        job.status == JobStatus.STARTING
        and store.record_path(job.name).exists()
    )


def claim(
    jobs: JobStore,
    store: Store,
    name: str,
    job_id: str,
) -> ScheduledJob | None:
    """Call with the lock held. A timer never retries; a person may."""
    job = jobs.read(name)
    if job is None or job_id not in {job.job_id, ANY_JOB}:
        return None
    if has_started(store, job):
        return None
    if job_id != ANY_JOB and job.status != JobStatus.SCHEDULED:
        return None
    claimed = replace(job, status=JobStatus.STARTING, error='')
    jobs.save(claimed)
    return claimed


def start_job(
    store: Store,
    timer: Timer,
    name: str,
    job_id: str = ANY_JOB,
    ping: Ping = run_pings,
) -> StartOutcome | None:
    """None when there is nothing left to start."""
    jobs = JobStore(store.root)
    if jobs.read(name) is None:
        return None
    wait = PERSON_WAIT_SECONDS if job_id == ANY_JOB else TIMER_WAIT_SECONDS
    with jobs.lock(name, wait):
        job = claim(jobs, store, name, job_id)
        if job is None:
            return None
        request = job_request(job)
        record = None
        name_was_taken = store.record_path(name).exists()
        try:
            check_can_start(store, request)
            tmux = Tmux(job.tmux_socket or None)
            record = spawn_agent(store, tmux, request)
        except Exception as error:
            # Answering the trust dialog comes last: by then it is running.
            if not name_was_taken and store.record_path(name).exists():
                record = store.load(name)
            else:
                job = replace(
                    job,
                    status=JobStatus.FAILED,
                    error=reason_of(error),
                )
                jobs.save(job)
        if record is not None:
            jobs.delete(name)
        timer.delete(task_name(job))
    if record is None:
        flag = {'FLEET_AUTOPILOT': '1'} if job.autopilot else {}
        ping(
            ping_commands(name, 'failed to start', {**request.env, **flag}),
        )
    return StartOutcome(job, record)


def cancel_job(store: Store, timer: Timer, name: str) -> bool:
    """Whether the Windows timer is gone too; without a job it does nothing."""
    jobs = JobStore(store.root)
    with jobs.lock(name, PERSON_WAIT_SECONDS):
        job = jobs.read(name)
        if job is None or has_started(store, job):
            msg = f'{name!r} has already started; see `fleet ls`'
            raise ValueError(msg)
        jobs.delete(name)
    return timer.delete(task_name(job)) or job.status == JobStatus.FAILED

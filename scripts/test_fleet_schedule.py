"""Tests for `fleet new --at`: jobs, their timer, starting and cancelling.

A real tmux server on a private socket, a fake agent CLI, and fake
schtasks.exe / wslpath programs: no real Windows timer is ever made.
"""

import json
import os
import shutil
import stat
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from fleet import cli, schedule
from fleet.agents import AgentState
from fleet.gc import agent_using
from fleet.jobs import CUT_OFF, JobStatus, JobStore, ScheduledJob
from fleet.ops import OVERDUE_SECONDS, dashboard_rows
from fleet.palette import agent_entries, by_urgency
from fleet.schedule import start_job
from fleet.store import AgentRecord, Store
from fleet.tmux import Tmux
from fleet.wintimer import WindowsTimer, task_xml
from fleet.worktree import branch_exists, git

pytestmark = pytest.mark.skipif(
    shutil.which('tmux') is None,
    reason='tmux not installed',
)
TASK = '{http://schemas.microsoft.com/windows/2004/02/mit/task}'
AGENT = '#!/usr/bin/env bash\nprintf "%s\\0" "$@" >> "${0}.args"\nsleep 60\n'
SCHTASKS = """#!/usr/bin/env bash
here="${0%/*}"
printf '%s\\n' "$*" >> "${here}/schtasks.log"
[[ "$1" == /Create ]] && cp "$5" "${here}/task.xml"
[[ -e "${here}/refuse" ]] && { echo 'ERROR: Access is denied.' >&2; exit 1; }
exit 0
"""


@dataclass
class Bench:
    root: Path
    repo: Path
    store: Store
    jobs: JobStore
    tmux: Tmux
    monkeypatch: pytest.MonkeyPatch

    @property
    def bin(self) -> Path:
        return self.root / 'bin'

    def timer_calls(self) -> list[str]:
        log = self.bin / 'schtasks.log'
        return log.read_text().splitlines() if log.exists() else []

    def new(self, name: str = 'night', *args: str) -> int:
        return cli.main(
            [
                *('new', name, '-C', str(self.repo), '--at', '2:22am'),
                *('-p', 'do $(it) `now`', *args),
            ],
        )

    def plain_new(self) -> int:
        return cli.main(['new', 'night', '-C', str(self.repo), '-p', 'x'])

    def job(self, name: str = 'night') -> ScheduledJob:
        job = self.jobs.load(name)
        assert job is not None
        return job

    def fire(self, name: str = 'night') -> int:
        """What the Windows timer runs, minus the shell around it."""
        job = self.job(name)
        return cli.main(
            [
                *('start', name, '--job', job.job_id),
                *('--state-dir', str(self.store.root)),
            ],
        )

    def agent_args(self) -> list[str]:
        path = self.bin / 'claude.args'
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if path.exists() and path.read_text():
                return path.read_text().split('\0')
            time.sleep(0.02)
        msg = 'the agent never ran'
        raise AssertionError(msg)


@pytest.fixture
def bench(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Bench]:
    socket = f'fleet-test-{uuid.uuid4().hex[:8]}'
    for key in [*os.environ]:
        if key.startswith(('FLEET_', 'TMUX')) or key == 'PERSONAL_ALERT_TOPIC':
            monkeypatch.delenv(key)
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    programs = {
        'claude': AGENT,
        'schtasks.exe': SCHTASKS,
        'wslpath': '#!/usr/bin/env bash\necho "$2"\n',
        'curl': f'#!/usr/bin/env bash\necho "$*" >> {bin_dir}/curl.log\n',
    }
    for program, text in programs.items():
        (bin_dir / program).write_text(text)
        (bin_dir / program).chmod(0o755)
    monkeypatch.setenv('PATH', str(bin_dir), prepend=':')
    monkeypatch.setenv('WSL_DISTRO_NAME', 'Debian')
    monkeypatch.setenv('FLEET_STATE_DIR', str(tmp_path / 'state'))
    monkeypatch.setenv('FLEET_TMUX_SOCKET', socket)
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', '/dev/null')
    for who in ('AUTHOR', 'COMMITTER'):
        monkeypatch.setenv(f'GIT_{who}_NAME', 't')
        monkeypatch.setenv(f'GIT_{who}_EMAIL', 't@t')
    monkeypatch.setattr('sys.stdin.isatty', lambda: False)
    monkeypatch.setattr('fleet.cli.scan_agent_processes', list)
    monkeypatch.setattr('fleet.ops.claude_hooks_installed', lambda: True)
    monkeypatch.setattr('fleet.schedule.source_is_trusted', lambda _: True)
    monkeypatch.setattr('fleet.ops.source_is_trusted', lambda _: False)
    repo = tmp_path / 'proj'
    repo.mkdir()
    git(repo, 'init', '-q', '-b', 'main')
    git(repo, 'commit', '-q', '--allow-empty', '-m', 'init')
    store = Store(tmp_path / 'state')
    tmux = Tmux(socket)
    yield Bench(tmp_path, repo, store, JobStore(store.root), tmux, monkeypatch)
    subprocess.run(  # noqa: S603
        [*tmux.base, 'kill-server'],
        check=False,
        capture_output=True,
    )


def test_new_at_waits_and_touches_no_repo(
    bench: Bench,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert bench.new() == 0
    out = capsys.readouterr().out
    job = bench.job()
    start = datetime.fromtimestamp(job.start_at)
    assert (start.hour, start.minute) == (2, 22)
    assert 0 < job.start_at - time.time() <= 25 * 3600
    assert f'{start:%Y-%m-%d} 02:22' in out
    assert 'fleet rm night' in out
    assert job.base == 'main'
    assert not Path(job.worktree).exists()
    assert not branch_exists(bench.repo, 'night')
    assert bench.tmux.all_panes() == []


def test_task_text_is_private_and_not_in_the_timer(bench: Bench) -> None:
    bench.new()
    mode = stat.S_IMODE(bench.jobs.path('night').stat().st_mode)
    assert mode == 0o600  # noqa: PLR2004
    xml = (bench.bin / 'task.xml').read_text(encoding='utf-16')
    assert 'do $(it)' not in xml
    assert bench.job().job_id in xml


def test_task_xml_is_an_exact_moment_and_quotes_arguments() -> None:
    start = datetime(2026, 12, 29, 7, 22, tzinfo=UTC).timestamp()
    xml = task_xml(start, 'My Distro', 'u', ['/bin/bash', 'a & b', 'c'])
    task = ET.fromstring(xml.partition('\n')[2])  # noqa: S314
    boundary = task.find(f'.//{TASK}StartBoundary')
    arguments = task.find(f'.//{TASK}Arguments')
    late = task.find(f'.//{TASK}StartWhenAvailable')
    assert boundary is not None
    assert boundary.text == '2026-12-29T07:22:00Z'
    assert arguments is not None
    assert arguments.text == (
        '--headless wsl.exe -d "My Distro" -u u --cd / --exec '
        '/bin/bash "a & b" c'
    )
    assert late is not None
    assert late.text == 'true'


def test_firing_starts_the_agent_from_the_base_as_it_is_then(
    bench: Bench,
) -> None:
    bench.new('night', '--', '--model', 'opus')
    git(bench.repo, 'commit', '-q', '--allow-empty', '-m', 'later')
    git(bench.repo, 'checkout', '-q', '-b', 'elsewhere')
    assert bench.fire() == 0
    record = bench.store.load('night')
    assert record.base == 'main'
    head = git(Path(record.worktree), 'log', '-1', '--format=%s').strip()
    assert head == 'later'
    args = bench.agent_args()
    assert args[:4] == ['-n', 'night', '--model', 'opus']
    assert args[5].startswith('do $(it) `now`\n')
    assert bench.jobs.load('night') is None
    assert bench.timer_calls()[-1].startswith('/Delete /F /TN fleet-night-')


def test_a_timer_firing_twice_starts_one_agent(bench: Bench) -> None:
    bench.new()
    job_id = bench.job().job_id
    results = []

    def fire() -> None:
        results.append(
            start_job(bench.store, WindowsTimer(), 'night', job_id),
        )

    threads = [threading.Thread(target=fire) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len([r for r in results if r is not None]) == 1
    assert len(bench.tmux.panes()) == 1


def test_old_timer_does_not_start_a_newer_job(bench: Bench) -> None:
    bench.new()
    old = bench.job().job_id
    cli.main(['rm', 'night'])
    bench.new()
    assert start_job(bench.store, WindowsTimer(), 'night', old) is None
    assert bench.job().status == JobStatus.SCHEDULED


@pytest.mark.parametrize('flag', [[], ['--branch'], ['--worktree']])
def test_rm_cancels_and_touches_nothing_else(
    bench: Bench,
    flag: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    git(bench.repo, 'branch', 'night')
    bench.new()
    job_id = bench.job().job_id
    assert cli.main(['rm', 'night', *flag]) == 0
    assert 'removed scheduled agent' in capsys.readouterr().out
    assert bench.jobs.list_jobs() == []
    assert branch_exists(bench.repo, 'night')
    assert bench.timer_calls()[-1].startswith('/Delete')
    assert start_job(bench.store, WindowsTimer(), 'night', job_id) is None


def test_rm_says_when_the_timer_stays_behind(
    bench: Bench,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bench.new()
    (bench.bin / 'refuse').touch()
    assert cli.main(['rm', 'night']) == 0
    assert 'timer could not be removed' in capsys.readouterr().err
    assert bench.jobs.list_jobs() == []


def test_timer_that_cannot_be_made_leaves_no_job(
    bench: Bench,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (bench.bin / 'refuse').touch()
    assert bench.new() == 1
    assert 'Access is denied' in capsys.readouterr().err
    assert bench.jobs.list_jobs() == []


def untrusted(bench: Bench) -> None:
    bench.monkeypatch.setattr(
        'fleet.schedule.source_is_trusted',
        lambda _: False,
    )


def no_agent_cli(bench: Bench) -> None:
    bench.monkeypatch.setenv('FLEET_CLAUDE_BIN', 'no-such-agent')


def not_wsl(bench: Bench) -> None:
    bench.monkeypatch.delenv('WSL_DISTRO_NAME')


def branch_in_use(bench: Bench) -> None:
    git(bench.repo, 'checkout', '-q', '-b', 'night')


def folder_in_the_way(bench: Bench) -> None:
    (bench.root / 'proj-worktrees' / 'night').mkdir(parents=True)


def name_waiting(bench: Bench) -> None:
    assert bench.new() == 0


def name_running(bench: Bench) -> None:
    save_record(bench.store)


def save_record(store: Store) -> None:
    store.save(
        AgentRecord(
            name='night',
            kind='claude',
            repo='/r',
            worktree='/w',
            branch='night',
            base='main',
            prompt='p',
            created_at=1.0,
            window_id='@99',
        ),
    )


def deleted_worktree(bench: Bench) -> None:
    folder = bench.root / 'proj-worktrees' / 'night'
    git(bench.repo, 'worktree', 'add', '-q', str(folder))
    shutil.rmtree(folder)


def nested_branch(bench: Bench) -> None:
    git(bench.repo, 'branch', 'night/one')


def slow_typing(bench: Bench) -> None:
    bench.monkeypatch.setattr(
        'fleet.cli.parse_start',
        lambda _text, now: now - 60,
    )


def nothing(_bench: Bench) -> None:
    pass


@pytest.mark.parametrize(
    ('arrange', 'args', 'reason'),
    [
        (untrusted, [], 'not a trusted folder'),
        (no_agent_cli, [], "'no-such-agent' is not installed"),
        (not_wsl, [], 'needs WSL'),
        (branch_in_use, [], 'already checked out in'),
        (folder_in_the_way, [], 'not a git worktree'),
        (deleted_worktree, [], 'worktree prune'),
        (nested_branch, [], "branch 'night/one' exists"),
        (slow_typing, [], 'already past'),
        (name_waiting, [], "scheduled agent 'night' already exists"),
        (name_running, [], "agent 'night' already exists"),
        (nothing, ['-b', 'nope'], "base 'nope' is not"),
        (nothing, ['-b=--all'], "base '--all' is not"),
        (nothing, ['-C', '/'], 'not inside a git repository'),
        (nothing, ['-p', 'x' * 16_000], 'too long for tmux'),
        (nothing, ['--at', '1999-01-01 09:00'], 'in the past'),
    ],
)
def test_what_can_fail_fails_now(
    bench: Bench,
    capsys: pytest.CaptureFixture[str],
    arrange: Callable[[Bench], None],
    args: list[str],
    reason: str,
) -> None:
    arrange(bench)
    before = bench.jobs.list_jobs()
    try:
        code: object = bench.new('night', *args)
    except SystemExit as stopped:
        code = stopped.code
    assert code not in {0, None}
    assert reason in capsys.readouterr().err
    assert bench.jobs.list_jobs() == before


def test_no_trust_schedules_in_an_untrusted_repo(bench: Bench) -> None:
    untrusted(bench)
    assert bench.new('night', '--no-trust') == 0
    assert bench.fire() == 0


def test_failed_start_is_kept_with_its_reason_and_can_be_retried(
    bench: Bench,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bench.new()
    git(bench.repo, 'branch', '-m', 'main', 'trunk')
    assert bench.fire() == 1
    capsys.readouterr()
    assert cli.main(['ls']) == 0
    out = capsys.readouterr().out
    assert out.startswith('failed ')
    assert "did not start: base 'main' is not a branch" in out

    job = bench.job()
    again = start_job(bench.store, WindowsTimer(), 'night', job.job_id)
    assert again is None, 'the timer never retries'
    git(bench.repo, 'branch', '-m', 'trunk', 'main')
    assert cli.main(['start', 'night']) == 0
    assert bench.store.load('night').name == 'night'
    assert bench.jobs.list_jobs() == []


def test_unexpected_error_is_kept_too(
    bench: Bench,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def explode(*_args: object) -> None:
        raise RuntimeError

    bench.new()
    monkeypatch.setattr(schedule, 'spawn_agent', explode)
    assert bench.fire() == 1
    assert bench.job().error == 'RuntimeError'


@pytest.mark.parametrize('autopilot', [True, False])
def test_failed_start_pings_like_the_agent_would(
    bench: Bench,
    monkeypatch: pytest.MonkeyPatch,
    *,
    autopilot: bool,
) -> None:
    monkeypatch.setenv('FLEET_NTFY_TOPIC', 'topic-x')
    bench.new('night', *(['--autopilot'] if autopilot else []))
    monkeypatch.delenv('FLEET_NTFY_TOPIC')
    git(bench.repo, 'branch', '-m', 'main', 'trunk')
    pings: list[list[str]] = []
    start_job(
        bench.store,
        WindowsTimer(),
        'night',
        bench.job().job_id,
        ping=pings.extend,
    )
    assert [p[-2:] for p in pings] == (
        [['fleet: night failed to start', 'https://ntfy.sh/topic-x']]
        if autopilot
        else []
    )


def test_error_after_the_agent_runs_is_not_a_failed_start(
    bench: Bench,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def spawn_then_explode(*_args: object) -> None:
        save_record(bench.store)
        raise OSError

    bench.new()
    monkeypatch.setattr(schedule, 'spawn_agent', spawn_then_explode)
    assert bench.fire() == 0
    assert bench.jobs.list_jobs() == []


def test_length_check_is_the_same_now_and_at_the_start(bench: Bench) -> None:
    bench.new('night', '--', '--model', 'opus')
    seen = schedule.request_command(schedule.job_request(bench.job()))
    size = sum(len(arg.encode()) + 1 for arg in seen)
    cli.main(['rm', 'night'])
    bench.monkeypatch.setattr(schedule, 'MAX_COMMAND_BYTES', size - 1)
    assert bench.new('night', '--', '--model', 'opus') == 1


def test_job_is_kept_when_another_agent_took_its_name(bench: Bench) -> None:
    bench.new()
    save_record(bench.store)
    assert bench.fire() == 1
    assert 'already exists' in bench.job().error


def test_plain_new_waits_for_whoever_holds_the_name(bench: Bench) -> None:
    with bench.jobs.lock('night', 0):
        assert bench.plain_new() == 1
    assert not branch_exists(bench.repo, 'night')


@pytest.mark.parametrize(
    ('dirty', 'flags', 'code'),
    [
        (False, ['--branch'], 0),
        (True, ['--branch'], 1),
        (True, ['--branch', '--force'], 0),
    ],
)
def test_rm_can_clean_up_after_a_failed_start(
    bench: Bench,
    flags: list[str],
    code: int,
    *,
    dirty: bool,
) -> None:
    bench.new()
    job = bench.job()
    bench.jobs.save(replace(job, status=JobStatus.FAILED, error='tmux'))
    git(bench.repo, 'worktree', 'add', '-q', job.worktree, '-b', 'night')
    if dirty:
        (Path(job.worktree) / 'new.txt').touch()
    assert cli.main(['rm', 'night', *flags]) == code
    kept = code != 0
    assert Path(job.worktree).exists() is kept
    assert branch_exists(bench.repo, 'night') is kept
    assert bool(bench.jobs.list_jobs()) is kept


@pytest.mark.parametrize('name', ['feature/night', '../x'])
def test_start_refuses_a_name_that_is_a_path(bench: Bench, name: str) -> None:
    assert cli.main(['start', name]) == 1
    assert not bench.jobs.jobs_dir.exists()


def test_start_cut_off_half_way_shows_as_failed(bench: Bench) -> None:
    bench.new()
    job = bench.job()
    bench.jobs.save(replace(job, status=JobStatus.STARTING))
    assert bench.job().status == JobStatus.FAILED
    assert bench.job().error == CUT_OFF
    timer = WindowsTimer()
    assert start_job(bench.store, timer, 'night', job.job_id) is None
    with bench.jobs.lock('night', 0):
        assert bench.job().status == JobStatus.STARTING


def test_start_cut_off_at_the_very_end_is_just_an_agent(bench: Bench) -> None:
    bench.new()
    bench.jobs.save(replace(bench.job(), status=JobStatus.STARTING))
    save_record(bench.store)
    assert [r.key for r in dashboard_rows(bench.store, bench.tmux, [])] == [
        'agent:night',
    ]
    assert cli.main(['start', 'night']) == 1
    assert cli.main(['rm', 'night']) == 0
    assert dashboard_rows(bench.store, bench.tmux, []) == []


def test_busy_job_cannot_be_cancelled(
    bench: Bench,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bench.new()
    with bench.jobs.lock('night', 0):
        assert cli.main(['rm', 'night']) == 1
    assert 'starting right now' in capsys.readouterr().err
    assert bench.job().status == JobStatus.SCHEDULED


def test_ls_lists_waiting_jobs_soonest_first(
    bench: Bench,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for name, when in (('a', '2099-01-02 09:00'), ('b', '2099-01-01 09:00')):
        assert bench.new(name, '--at', when) == 0
    capsys.readouterr()
    cli.main(['ls'])
    lines = capsys.readouterr().out.splitlines()
    assert [line.split()[2] for line in lines] == ['b', 'a']
    assert all(line.startswith('scheduled ') for line in lines)
    assert '2099-01-01 09:00' in lines[0]
    cli.main(['ls', '--json'])
    row = json.loads(capsys.readouterr().out)[0]
    assert (row['state'], row['managed']) == ('scheduled', True)
    assert row['start_at'] == bench.job('b').start_at


def test_job_windows_never_started_says_so(bench: Bench) -> None:
    bench.new()
    late = time.time() - OVERDUE_SECONDS - 60
    bench.jobs.save(replace(bench.job(), start_at=late))
    [row] = dashboard_rows(bench.store, bench.tmux, [])
    assert row.state is AgentState.SCHEDULED
    assert 'late, Windows has not started it' in row.message


def test_unreadable_job_file_is_not_a_crash(bench: Bench) -> None:
    bench.jobs.jobs_dir.mkdir(parents=True)
    bench.jobs.path('odd').write_text('{"name": "odd"}')
    assert bench.jobs.list_jobs() == []


@pytest.mark.parametrize(
    'argv',
    [['attach', 'night'], ['send', 'night', 'hi'], ['pr', 'night']],
)
def test_commands_for_running_agents_say_it_is_waiting(
    bench: Bench,
    argv: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    bench.new()
    assert cli.main(argv) == 1
    assert 'has not started yet' in capsys.readouterr().err
    bench.jobs.save(
        replace(bench.job(), status=JobStatus.FAILED, error='boom'),
    )
    assert cli.main(argv) == 1
    assert 'did not start: boom' in capsys.readouterr().err


def test_gc_keeps_a_worktree_a_waiting_job_will_use(bench: Bench) -> None:
    bench.new()
    worktree = Path(bench.job().worktree).resolve()
    agents = cli.gc_agent_cwds()
    assert agent_using(worktree, agents) == 'night (scheduled)'


def test_palette_offers_only_cancel(bench: Bench) -> None:
    bench.new()
    rows = by_urgency(dashboard_rows(bench.store, bench.tmux, []))
    assert [(e.label, e.action) for e in agent_entries(rows)] == [
        ('✕ cancel night', 'stop'),
    ]


@pytest.mark.usefixtures('bench')
def test_start_without_a_job(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(['start', 'nope']) == 1
    assert "no scheduled agent named 'nope'" in capsys.readouterr().err


def test_replay_command_keeps_the_time() -> None:
    line = cli.replay_command(
        name='x',
        kind='claude',
        repo_dir=Path('/r'),
        base='',
        prompt='',
        extra_args=[],
        at='tomorrow 9am',
    )
    assert line == "fleet new x -a claude -C /r --at 'tomorrow 9am'"

"""Tests for fleet.ops: spawning agents into tmux and reading their state.

The end-to-end tests drive a real tmux server on a private socket with a
fake agent binary, so nothing touches the user's own tmux sessions.
"""

import dataclasses
import os
import shutil
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from fleet.agents import AgentState, step_brief
from fleet import ops
from fleet.ops import (
    agent_env,
    DashboardRow,
    SpawnRequest,
    agent_views,
    dashboard_rows,
    ensure_dashboard,
    kill_agent,
    resolve_state,
    sibling_panes,
    spawn_agent,
    with_shell,
)
from fleet.procs import AgentProcess
from fleet.store import LiveState, Store
from fleet.tmux import PaneInfo, Tmux
from fleet.worktree import branch_exists, git

HOOK = Path(__file__).parent / 'fleet-hook.sh'
GIT_ENV = {
    'GIT_CONFIG_GLOBAL': '/dev/null',
    'GIT_AUTHOR_NAME': 't',
    'GIT_AUTHOR_EMAIL': 't@t',
    'GIT_COMMITTER_NAME': 't',
    'GIT_COMMITTER_EMAIL': 't@t',
}

# Records its argv/cwd, reports "idle" through the real hook, then echoes
# each line it is sent so tests can see what reached it.
FAKE_AGENT = """#!/usr/bin/env bash
out="${FAKE_AGENT_OUT}"
printf '%s\\n' "$@" > "${out}.args"
pwd > "${out}.cwd"
echo '{}' | "${FLEET_HOOK}" claude Stop
while IFS= read -r line; do
    printf '%s\\n' "${line}" >> "${out}.input"
    [[ "${line}" == quit ]] && exit 0
done
"""


def live(state: AgentState) -> LiveState:
    return LiveState(state=state, event='e', message='', updated_at=1.0)


def pane(*, dead: bool = False) -> PaneInfo:
    return PaneInfo(
        window_id='@1',
        window_name='x',
        pane_id='%1',
        dead=dead,
        session='fleet',
    )


@pytest.mark.parametrize(
    ('live_state', 'pane_info', 'age', 'expected'),
    [
        (live(AgentState.WORKING), None, 1, AgentState.GONE),
        (live(AgentState.WORKING), pane(dead=True), 1, AgentState.EXITED),
        (None, pane(dead=True), 1, AgentState.EXITED),
        (None, pane(), 1, AgentState.UNKNOWN),
        (live(AgentState.WAITING), pane(), 1, AgentState.WAITING),
        (live(AgentState.IDLE), pane(), 999, AgentState.IDLE),
        # No hook yet long after launch: a trust/login dialog is waiting.
        (None, pane(), 60, AgentState.WAITING),
    ],
)
def test_resolve_state(
    live_state: LiveState | None,
    pane_info: PaneInfo | None,
    age: float,
    expected: AgentState,
) -> None:
    assert resolve_state(live_state, pane_info, age) == expected


needs_tmux = pytest.mark.skipif(
    shutil.which('tmux') is None,
    reason='tmux not installed',
)


def wait_for(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    msg = 'condition not met before timeout'
    raise AssertionError(msg)


@pytest.fixture
def tmux() -> Iterator[Tmux]:
    server = Tmux(socket=f'fleet-test-{uuid.uuid4().hex[:8]}')
    yield server
    subprocess.run(  # noqa: S603
        [*server.base, 'kill-server'],
        check=False,
        capture_output=True,
    )


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key, value in GIT_ENV.items():
        monkeypatch.setenv(key, value)
    path = tmp_path / 'proj'
    path.mkdir()
    for cmd in (
        ['git', 'init', '-q', '-b', 'main'],
        ['git', 'commit', '-q', '--allow-empty', '-m', 'init'],
    ):
        subprocess.run(  # noqa: S603
            cmd,
            cwd=path,
            check=True,
            env={**os.environ, **GIT_ENV},
        )
    return path


@pytest.fixture
def fake_agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    binary = tmp_path / 'fake-agent'
    binary.write_text(FAKE_AGENT)
    binary.chmod(0o755)
    out = tmp_path / 'agent-out'
    monkeypatch.setenv('FAKE_AGENT_OUT', str(out))
    return out


def make_request(
    repo: Path,
    tmp_path: Path,
    name: str = 'fix-x',
) -> SpawnRequest:
    return SpawnRequest(
        kind='claude',
        name=name,
        repo_dir=repo,
        base='',
        prompt='fix the thing',
        extra_args=[],
        binary=str(tmp_path / 'fake-agent'),
        hook_path=str(HOOK),
        session='fleet',
    )


@needs_tmux
def test_spawn_agent_end_to_end(
    tmux: Tmux,
    repo: Path,
    fake_agent: Path,
    tmp_path: Path,
) -> None:
    store = Store(tmp_path / 'state')
    record = spawn_agent(store, tmux, make_request(repo, tmp_path))

    assert record.base == 'main'
    assert record.worktree == str(repo.parent / 'proj-worktrees' / 'fix-x')
    assert record.prompt == 'fix the thing'
    assert store.load('fix-x') == record

    args_file = fake_agent.with_suffix('.args')
    wait_for(args_file.exists)
    args = args_file.read_text().splitlines()
    brief = step_brief(str(ops.LAUNCHER_PATH))
    assert args[-4:] == ['--', 'fix the thing', '', brief]
    assert (
        fake_agent.with_suffix('.cwd').read_text().strip() == record.worktree
    )

    wait_for(lambda: store.read_state('fix-x') is not None)
    views = agent_views(store, tmux)
    assert [(v.record.name, v.state) for v in views] == [
        ('fix-x', AgentState.IDLE),
    ]

    tmux.send_text(record.window_id, 'hello agent')
    input_file = fake_agent.with_suffix('.input')
    wait_for(
        lambda: (
            input_file.exists() and 'hello agent' in input_file.read_text()
        ),
    )

    tmux.send_text(record.window_id, 'quit')
    wait_for(lambda: agent_views(store, tmux)[0].state == AgentState.EXITED)


def discovered(
    pid: int,
    *,
    socket: str = '',
    pane: str = '',
    fleet_agent: str = '',
    background: bool = False,
    cwd: str = '/home/u/projects/api',
) -> AgentProcess:
    return AgentProcess(
        pid=pid,
        kind='claude',
        cwd=cwd,
        start_time=500,
        tmux_socket=socket,
        tmux_pane=pane,
        fleet_agent=fleet_agent,
        background=background,
    )


@needs_tmux
def test_dashboard_rows_include_sessions_fleet_did_not_start(
    tmux: Tmux,
    tmp_path: Path,
) -> None:
    window_id = tmux.new_window(
        'mine',
        'editor',
        tmp_path,
        {},
        ['sleep', '30'],
    )
    pane_id = tmux.panes()[window_id].pane_id
    store = Store(tmp_path / 'state')
    store.write_session(
        11,
        500,
        AgentState.WAITING,
        'Notification',
        'allow?',
        1.0,
    )
    procs = [
        discovered(11, socket=tmux.socket_name, pane=pane_id),
        discovered(12, cwd='/home/u/projects/web'),
        discovered(13, background=True),
        discovered(14, fleet_agent='fix-x'),
    ]
    rows = {
        row.key: row for row in dashboard_rows(store, tmux, procs, hooks_on={})
    }
    assert set(rows) == {'pid:11', 'pid:12', 'pid:13'}
    in_tmux = rows['pid:11']
    assert (in_tmux.state, in_tmux.message) == (AgentState.WAITING, 'allow?')
    assert in_tmux.target == pane_id
    assert in_tmux.where == 'tmux mine:editor'
    assert in_tmux.name == 'api'
    assert in_tmux.record is None
    assert (rows['pid:12'].state, rows['pid:12'].target) == (
        AgentState.UNKNOWN,
        '',
    )
    assert rows['pid:12'].where == 'terminal'
    assert rows['pid:13'].where == 'background'


@needs_tmux
def test_unprompted_session_is_idle_when_hooks_are_on(
    tmux: Tmux,
    tmp_path: Path,
) -> None:
    procs = [discovered(12, cwd='/home/u/projects/web')]
    store = Store(tmp_path / 'state')
    [row] = dashboard_rows(store, tmux, procs, hooks_on={'claude': True})
    assert (row.state, row.message) == (
        AgentState.IDLE,
        'new session, no prompt yet',
    )


@needs_tmux
def test_dashboard_rows_mirror_the_shell_pane_beside_an_agent(
    tmux: Tmux,
    tmp_path: Path,
) -> None:
    window_id = tmux.new_window('mine', 'w', tmp_path, {}, ['sleep', '30'])
    agent_pane = tmux.panes()[window_id].pane_id
    shell_pane = tmux.split_pane(agent_pane, tmp_path, {}, ['bash'])
    procs = [discovered(11, socket=tmux.socket_name, pane=agent_pane)]
    [row] = dashboard_rows(Store(tmp_path / 'state'), tmux, procs)
    assert row.shell_target == shell_pane
    assert row.shell == '$ idle'


def make_row(target: str) -> DashboardRow:
    return DashboardRow(
        key='pid:1',
        kind='copilot',
        name='x',
        state=AgentState.IDLE,
        message='',
        cwd=Path('/x'),
        diff_base='HEAD',
        target=target,
        started_at=1.0,
        where='tmux s:w',
        record=None,
    )


def test_with_shell_flags_a_running_script_and_skips_agent_panes() -> None:
    def info(pane_id: str, command: str, window: str = '@1') -> PaneInfo:
        return PaneInfo(
            window,
            'w',
            pane_id,
            dead=False,
            session='s',
            command=command,
        )

    panes = [
        info('%1', 'copilot'),
        info('%2', 'npm'),
        info('%3', 'claude'),
        info('%4', 'bash', window='@2'),
    ]
    row = with_shell(make_row('%1'), panes)
    assert (row.shell, row.shell_target) == ('▶ npm', '%2')
    assert with_shell(make_row('%4'), panes).shell == ''


@needs_tmux
def test_dashboard_rows_ignore_pane_ids_from_another_tmux_server(
    tmux: Tmux,
    tmp_path: Path,
) -> None:
    window_id = tmux.new_window(
        'mine',
        'editor',
        tmp_path,
        {},
        ['sleep', '30'],
    )
    pane_id = tmux.panes()[window_id].pane_id
    procs = [discovered(11, socket='some-other-server', pane=pane_id)]
    [row] = dashboard_rows(Store(tmp_path / 'state'), tmux, procs)
    assert row.target == ''


@needs_tmux
def test_dashboard_rows_prune_state_of_dead_sessions(
    tmux: Tmux,
    tmp_path: Path,
) -> None:
    store = Store(tmp_path / 'state')
    store.write_session(99, 1, AgentState.IDLE, 'Stop', '', 1.0)
    dashboard_rows(store, tmux, [])
    assert not store.session_path(99).exists()


@needs_tmux
def test_dashboard_rows_list_fleet_agents_with_window_target(
    tmux: Tmux,
    repo: Path,
    fake_agent: Path,  # noqa: ARG001
    tmp_path: Path,
) -> None:
    store = Store(tmp_path / 'state')
    record = spawn_agent(store, tmux, make_request(repo, tmp_path))
    [row] = dashboard_rows(store, tmux, [])
    assert (row.key, row.target, row.where) == (
        'agent:fix-x',
        record.window_id,
        'fleet',
    )
    assert row.record == record
    assert row.diff_base == 'main'


@needs_tmux
def test_ensure_dashboard_is_idempotent(tmux: Tmux, tmp_path: Path) -> None:
    command = ['bash', '-c', 'sleep 30']
    first = ensure_dashboard(tmux, 'fleet', command, tmp_path)
    second = ensure_dashboard(tmux, 'fleet', command, tmp_path)
    assert first == second
    dash_windows = [
        p for p in tmux.panes().values() if p.window_name == 'dash'
    ]
    assert len(dash_windows) == 1


@needs_tmux
def test_ensure_dashboard_respawns_after_quit(
    tmux: Tmux,
    tmp_path: Path,
) -> None:
    """Pressing q in the dashboard must not leave Alt+W on a dead pane."""
    marker = tmp_path / 'second-run'
    command = ['bash', '-c', f'test -f {marker} || exit 0; sleep 30']
    window_id = ensure_dashboard(tmux, 'fleet', command, tmp_path)
    wait_for(lambda: tmux.panes()[window_id].dead)
    marker.write_text('')
    assert ensure_dashboard(tmux, 'fleet', command, tmp_path) == window_id
    wait_for(lambda: not tmux.panes()[window_id].dead)


@needs_tmux
def test_ensure_dashboard_joins_session_agents_already_use(
    tmux: Tmux,
    repo: Path,
    fake_agent: Path,  # noqa: ARG001
    tmp_path: Path,
) -> None:
    record = spawn_agent(
        Store(tmp_path / 'state'),
        tmux,
        make_request(repo, tmp_path),
    )
    dash = ensure_dashboard(
        tmux,
        'fleet',
        ['bash', '-c', 'sleep 30'],
        tmp_path,
    )
    panes = tmux.panes()
    assert panes[dash].session == panes[record.window_id].session == 'fleet'


@needs_tmux
def test_spawn_second_agent_joins_existing_session(
    tmux: Tmux,
    repo: Path,
    fake_agent: Path,  # noqa: ARG001
    tmp_path: Path,
) -> None:
    store = Store(tmp_path / 'state')
    first = spawn_agent(store, tmux, make_request(repo, tmp_path, 'one'))
    second = spawn_agent(store, tmux, make_request(repo, tmp_path, 'two'))
    assert first.window_id != second.window_id
    panes = tmux.panes()
    assert panes[first.window_id].session == 'fleet'
    assert panes[second.window_id].window_name == 'two'


@needs_tmux
def test_agent_that_dies_at_once_keeps_its_window(
    tmux: Tmux,
    repo: Path,
    tmp_path: Path,
) -> None:
    """A missing or crashing agent CLI must show as exited, not vanish."""
    store = Store(tmp_path / 'state')
    request = make_request(repo, tmp_path)
    crashing = dataclasses.replace(request, binary='false')
    record = spawn_agent(store, tmux, crashing)
    wait_for(lambda: agent_views(store, tmux)[0].state == AgentState.EXITED)
    assert record.window_id in tmux.panes()


@needs_tmux
def test_reused_name_ignores_late_state_from_killed_agent(
    tmux: Tmux,
    repo: Path,
    tmp_path: Path,
) -> None:
    """A killed Claude fires SessionEnd after `fleet rm` deleted its state."""
    store = Store(tmp_path / 'state')
    store.write_state('fix-x', AgentState.EXITED, 'SessionEnd', '', 1.0)
    silent_agent = tmp_path / 'silent-agent'
    silent_agent.write_text('#!/bin/sh\nexec sleep 30\n')
    silent_agent.chmod(0o755)
    request = make_request(repo, tmp_path)
    spawn_agent(
        store,
        tmux,
        dataclasses.replace(request, binary=str(silent_agent)),
    )
    assert agent_views(store, tmux)[0].state == AgentState.UNKNOWN


@needs_tmux
def test_spawn_refuses_duplicate_name(
    tmux: Tmux,
    repo: Path,
    fake_agent: Path,  # noqa: ARG001
    tmp_path: Path,
) -> None:
    store = Store(tmp_path / 'state')
    spawn_agent(store, tmux, make_request(repo, tmp_path))
    with pytest.raises(ValueError, match='already exists'):
        spawn_agent(store, tmux, make_request(repo, tmp_path))


@needs_tmux
def test_spawn_agent_can_split_an_existing_pane(
    tmux: Tmux,
    repo: Path,
    fake_agent: Path,  # noqa: ARG001
    tmp_path: Path,
) -> None:
    window_id = tmux.new_window('mine', 'ed', tmp_path, {}, ['sleep', '60'])
    host = tmux.panes()[window_id].pane_id
    store = Store(tmp_path / 'state')
    request = dataclasses.replace(
        make_request(repo, tmp_path),
        split_from=host,
    )
    record = spawn_agent(store, tmux, request)

    assert record.window_id.startswith('%')
    assert not tmux.has_session('fleet')
    split = {p.pane_id: p for p in tmux.all_panes()}[record.window_id]
    assert split.window_id == window_id
    wait_for(lambda: store.read_state('fix-x') is not None)
    assert agent_views(store, tmux)[0].state == AgentState.IDLE

    kill_agent(store, tmux, record, remove_checkout=False, force=False)
    assert [p.pane_id for p in tmux.all_panes()] == [host]


@needs_tmux
def test_kill_agent_keeps_worktree_unless_asked(
    tmux: Tmux,
    repo: Path,
    fake_agent: Path,  # noqa: ARG001
    tmp_path: Path,
) -> None:
    store = Store(tmp_path / 'state')
    record = spawn_agent(store, tmux, make_request(repo, tmp_path))
    kill_agent(store, tmux, record, remove_checkout=False, force=False)
    assert record.window_id not in tmux.panes()
    assert Path(record.worktree).is_dir()
    assert store.list_records() == []


@needs_tmux
def test_kill_agent_refuses_dirty_worktree_without_force(
    tmux: Tmux,
    repo: Path,
    fake_agent: Path,  # noqa: ARG001
    tmp_path: Path,
) -> None:
    store = Store(tmp_path / 'state')
    record = spawn_agent(store, tmux, make_request(repo, tmp_path))
    (Path(record.worktree) / 'wip.txt').write_text('unsaved work')
    with pytest.raises(ValueError, match='uncommitted'):
        kill_agent(store, tmux, record, remove_checkout=True, force=False)
    assert Path(record.worktree, 'wip.txt').exists()
    assert store.list_records() == [record]


@needs_tmux
def test_kill_agent_removes_worktree_and_branch(
    tmux: Tmux,
    repo: Path,
    fake_agent: Path,  # noqa: ARG001
    tmp_path: Path,
) -> None:
    store = Store(tmp_path / 'state')
    record = spawn_agent(store, tmux, make_request(repo, tmp_path))
    kill_agent(
        store,
        tmux,
        record,
        remove_checkout=True,
        remove_branch=True,
        force=False,
    )
    assert not Path(record.worktree).exists()
    assert not branch_exists(repo, record.branch)


@needs_tmux
def test_kill_agent_refuses_unpushed_branch_without_force(
    tmux: Tmux,
    repo: Path,
    fake_agent: Path,  # noqa: ARG001
    tmp_path: Path,
) -> None:
    store = Store(tmp_path / 'state')
    record = spawn_agent(store, tmux, make_request(repo, tmp_path))
    git(Path(record.worktree), 'commit', '--allow-empty', '-m', 'local only')
    with pytest.raises(ValueError, match='unpushed'):
        kill_agent(
            store,
            tmux,
            record,
            remove_checkout=True,
            remove_branch=True,
            force=False,
        )
    assert branch_exists(repo, record.branch)
    kill_agent(
        store,
        tmux,
        record,
        remove_checkout=True,
        remove_branch=True,
        force=True,
    )
    assert not branch_exists(repo, record.branch)


def test_review_agent_defaults_to_copilot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv('FLEET_REVIEW_AGENT', raising=False)
    monkeypatch.setenv('FLEET_DEFAULT_AGENT', 'claude')
    assert ops.review_agent_kind(None) == 'copilot'


@pytest.mark.parametrize(
    ('autopilot', 'parent', 'extra'),
    [
        (False, {'FLEET_SPEAK': '1', 'OTHER': 'x'}, {'FLEET_SPEAK': '1'}),
        (
            True,
            {'PERSONAL_ALERT_TOPIC': 't', 'FLEET_NTFY_TOPIC': 'u'},
            {
                'FLEET_AUTOPILOT': '1',
                'PERSONAL_ALERT_TOPIC': 't',
                'FLEET_NTFY_TOPIC': 'u',
            },
        ),
        (False, {}, {}),
    ],
)
def test_agent_env_passes_announce_settings(
    autopilot: bool,  # noqa: FBT001
    parent: dict[str, str],
    extra: dict[str, str],
) -> None:
    env = agent_env(
        'a',
        'id',
        '/h',
        Path('/s'),
        autopilot=autopilot,
        parent=parent,
    )
    assert env == {
        'FLEET_AGENT': 'a',
        'FLEET_LAUNCH_ID': 'id',
        'FLEET_HOOK': '/h',
        'FLEET_STATE_DIR': '/s',
        **extra,
    }


ATTACH_WAIT_SECONDS = 10


def wait_until(check: Callable[[], bool]) -> bool:
    deadline = time.monotonic() + ATTACH_WAIT_SECONDS
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.05)
    return False


def sessions(tmux: Tmux, *args: str) -> dict[str, str]:
    """Session name -> active window id."""
    result = tmux.run(
        'list-sessions',
        *args,
        '-F',
        '#{session_name} #{window_id}',
        check=False,
    )
    return dict(line.split() for line in result.stdout.splitlines())


def windows_of(tmux: Tmux, session: str) -> set[str]:
    return {p.window_id for p in tmux.all_panes() if p.session == session}


def stand_in(
    tmux: Tmux,
    pane_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('TMUX', f'/tmp/tmux-1/{tmux.socket_name},1,0')  # noqa: S108
    monkeypatch.setenv('TMUX_PANE', pane_id)


def test_attach_opens_a_pane_here_and_closing_it_keeps_the_agent(
    tmux: Tmux,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleep = ['sleep', '60']
    first = tmux.new_window('fleet', 'one', tmp_path, {}, sleep)
    agent = tmux.new_window('fleet', 'two', tmp_path, {}, sleep)
    home = tmux.new_window('Session', 'home', tmp_path, {}, sleep)
    here = tmux.panes()[home].pane_id
    stand_in(tmux, here, monkeypatch)

    subprocess.run(tmux.attach_command(agent), check=True)  # noqa: S603

    def viewing() -> dict[str, str]:
        return {
            name: window
            for name, window in sessions(tmux).items()
            if name not in ('fleet', 'Session')
        }

    assert wait_until(lambda: list(viewing().values()) == [agent])
    assert sessions(tmux)['fleet'] == first
    panes = [p for p in tmux.all_panes() if p.window_id == home]
    assert len(panes) == 2  # noqa: PLR2004
    ids = [p.pane_id for p in tmux.all_panes()]
    assert len(ids) == len(set(ids))
    assert sibling_panes(here, tmux.all_panes()) == []

    view = next(p.pane_id for p in panes if p.pane_id != here)
    tmux.kill_window(view)
    assert wait_until(lambda: not viewing())
    assert windows_of(tmux, 'fleet') == {first, agent}


def test_attach_from_the_agents_own_session_jumps(
    tmux: Tmux,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleep = ['sleep', '60']
    dash = tmux.new_window('fleet', 'dash', tmp_path, {}, sleep)
    agent = tmux.new_window('fleet', 'one', tmp_path, {}, sleep)
    stand_in(tmux, tmux.panes()[dash].pane_id, monkeypatch)
    assert tmux.attach_command(agent) == tmux.jump_command(agent)


def test_attach_outside_tmux_attaches_the_terminal(
    tmux: Tmux,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = tmux.new_window('fleet', 'one', tmp_path, {}, ['sleep', '60'])
    monkeypatch.delenv('TMUX', raising=False)
    monkeypatch.delenv('TMUX_PANE', raising=False)
    assert 'attach-session' in tmux.attach_command(agent)


def test_attach_to_a_closed_window_says_so(tmux: Tmux) -> None:
    with pytest.raises(ValueError, match='no longer running'):
        tmux.attach_command('@99')


def test_attach_focuses_an_agent_that_shares_its_window(
    tmux: Tmux,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleep = ['sleep', '60']
    dash = tmux.new_window('fleet', 'dash', tmp_path, {}, sleep)
    agent = tmux.split_pane(dash, tmp_path, {}, sleep)
    home = tmux.new_window('Session', 'home', tmp_path, {}, sleep)
    stand_in(tmux, tmux.panes()[home].pane_id, monkeypatch)

    subprocess.run(tmux.attach_command(agent), check=True)  # noqa: S603

    def active_pane() -> str:
        shown = tmux.run('display-message', '-p', '-t', dash, '#{pane_id}')
        return shown.stdout.strip()

    assert wait_until(lambda: active_pane() == agent)


@pytest.mark.parametrize('split', [False, True])
def test_jump_names_the_agents_session_not_an_open_view(
    tmux: Tmux,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    split: bool,  # noqa: FBT001
) -> None:
    sleep = ['sleep', '60']
    window = tmux.new_window('fleet', 'one', tmp_path, {}, sleep)
    target = tmux.split_pane(window, tmp_path, {}, sleep) if split else window
    tmux.run('new-session', '-d', '-t', '=fleet', '-s', 'fleet-view-x')
    monkeypatch.delenv('TMUX', raising=False)

    jump = tmux.jump_command(target)

    for index, arg in enumerate(jump):
        if arg != '-t':
            continue
        resolved = tmux.run(
            'display-message',
            '-p',
            '-t',
            jump[index + 1],
            '#{session_name} #{window_id}',
        )
        assert jump[index + 1].startswith('=fleet:')
        assert resolved.stdout.split() == ['fleet', window]
    if split:
        assert jump[-1].endswith(target)

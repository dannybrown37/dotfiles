"""What each dashboard key does: to tmux, git, the store and the screen.

No test here can reach a live agent. Every outside program fleet runs is a
fake on PATH that logs its arguments, tmux is a recorder, and HOME, the
state dir and the git repos are all throwaway.
"""

import asyncio
import json
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Awaitable, Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import override

import pytest
from textual.pilot import Pilot
from textual.widgets import Button, DataTable, Input, Markdown, TextArea
from textual.widgets._toast import Toast

from fleet import tui
from fleet.agents import AgentState
from fleet.jobs import JobStore, ScheduledJob
from fleet.palette import PaletteEntry
from fleet.procs import AgentProcess
from fleet.radar import PullRequest, Review, ReviewCache
from fleet.store import AgentRecord, Store
from fleet.tmux import Tmux
from fleet.tui import FleetApp
from fleet.work import Fetchers
from test_fleet_tui import cell_text, make_pr, modal_field

GIT_ENV = {
    'GIT_CONFIG_GLOBAL': '/dev/null',
    'GIT_AUTHOR_NAME': 't',
    'GIT_AUTHOR_EMAIL': 't@t',
    'GIT_COMMITTER_NAME': 't',
    'GIT_COMMITTER_EMAIL': 't@t',
    'GIT_PAGER': 'cat',
}
FAKE_PROGRAMS = (
    'claude',
    'copilot',
    'explorer.exe',
    'fake-browser',
    'gh',
    'lazygit',
    'powershell.exe',
    'schtasks.exe',
    'tmux',
    'win32yank.exe',
    'xdg-open',
)
# Answers come from the longest match: `gh.pr.view` before `gh`.
FAKE_PROGRAM = """#!/usr/bin/env bash
here="${0%/*}"
name="${0##*/}"
{ printf '%s\\x1f' "${name}" "$@"; printf '\\x1e'; } >> "${here}/calls.log"
answer="${here}/answers/${name}.${1:-}.${2:-}"
[[ -e "${answer}" ]] || answer="${here}/answers/${name}"
[[ -e "${answer}" ]] || exit 0
cat "${answer}"
cat "${answer}.err" >&2
exit "$(cat "${answer}.code")"
"""


@dataclass(frozen=True)
class FakePrograms:
    bin_dir: Path

    def answer(
        self,
        command: str,
        stdout: str = '',
        *,
        stderr: str = '',
        code: int = 0,
    ) -> None:
        path = self.bin_dir / 'answers' / command.replace(' ', '.')
        path.with_name(path.name + '.err').write_text(stderr)
        path.with_name(path.name + '.code').write_text(str(code))
        path.write_text(stdout)

    def calls(self, program: str) -> list[list[str]]:
        log = self.bin_dir / 'calls.log'
        raw = log.read_text() if log.exists() else ''
        parsed = [call.split('\x1f')[:-1] for call in raw.split('\x1e')[:-1]]
        return [call[1:] for call in parsed if call[0] == program]


@pytest.fixture(autouse=True)
def programs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakePrograms:
    bin_dir = tmp_path / 'bin'
    (bin_dir / 'answers').mkdir(parents=True)
    for name in FAKE_PROGRAMS:
        script = bin_dir / name
        script.write_text(FAKE_PROGRAM)
        script.chmod(0o755)
    for name in [*os.environ]:
        if name.startswith('FLEET_') or name in {'TMUX', 'TMUX_PANE'}:
            monkeypatch.delenv(name)
    for key, value in GIT_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv('PATH', str(bin_dir), prepend=':')
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.setenv('BROWSER', 'fake-browser')
    monkeypatch.setenv('FLEET_STATE_DIR', str(tmp_path / 'state'))
    # These read the real ~/.claude and ~/.copilot, found at import time.
    monkeypatch.setattr('fleet.ops.claude_hooks_installed', lambda: False)
    monkeypatch.setattr('fleet.ops.copilot_hooks_installed', lambda: False)
    monkeypatch.setattr('fleet.ops.source_is_trusted', lambda _root: False)
    fake = FakePrograms(bin_dir)
    fake.answer('gh pr view', stderr='no pull requests found', code=1)
    return fake


@dataclass
class FakeTmux(Tmux):
    """The real command building, with nothing behind it."""

    panes_open: list[str] = field(default_factory=list)
    screen: dict[str, str] = field(default_factory=dict)
    failing: dict[str, str] = field(default_factory=dict)
    sent: list[list[str]] = field(default_factory=list)
    typed: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        super().__init__()

    @override
    def run(
        self,
        *args: str,
        stdin: str | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        self.sent.append(list(args))
        if stdin is not None:
            self.typed.append(stdin)
        verb = args[0]
        if verb in self.failing:
            if check:
                raise subprocess.CalledProcessError(
                    1,
                    ['tmux', *args],
                    stderr=self.failing[verb],
                )
            return subprocess.CompletedProcess(args, 1, '', '')
        target = args[args.index('-t') + 1] if '-t' in args else ''
        stdout = {
            'list-panes': '\n'.join(self.panes_open),
            'capture-pane': self.screen.get(target, ''),
            'new-window': '@77\n',
            'split-window': '%88\n',
        }.get(verb, '')
        return subprocess.CompletedProcess(args, 0, stdout, '')

    def verbs(self, verb: str) -> list[list[str]]:
        return [args for args in self.sent if args[0] == verb]


def pane(
    window_id: str,
    pane_id: str,
    command: str = 'claude',
    window: str = 'work',
) -> str:
    return '\t'.join((window_id, window, pane_id, '0', 'fleet', command))


@dataclass
class Fleet:
    """One dashboard and everything around it, to act on and to check."""

    root: Path
    monkeypatch: pytest.MonkeyPatch
    store: Store
    tmux: FakeTmux = field(default_factory=FakeTmux)
    prs: list[PullRequest] = field(default_factory=list)
    my_prs: list[PullRequest] = field(default_factory=list)
    processes: list[AgentProcess] = field(default_factory=list)
    suspended: list[bool] = field(default_factory=list)

    @property
    def projects(self) -> Path:
        return self.root / 'projects'

    def agent(
        self,
        name: str = 'fix-x',
        *,
        worktree: Path | None = None,
        repo: Path | None = None,
        prompt: str = 'fix the flaky test',
        running: bool = True,
        state: AgentState | None = AgentState.IDLE,
    ) -> AgentRecord:
        number = len(self.store.list_records()) + 1
        record = AgentRecord(
            name=name,
            kind='claude',
            repo=str(repo or self.root),
            worktree=str(worktree or self.root / 'missing'),
            branch=name,
            base='main',
            prompt=prompt,
            created_at=time.time() - 3600,
            window_id=f'@{number}',
        )
        self.store.save(record)
        if running:
            self.tmux.panes_open.append(pane(f'@{number}', f'%{number}'))
        if state is not None:
            self.set_state(name, state)
        return record

    def set_state(
        self,
        name: str,
        state: AgentState,
        message: str = '',
    ) -> None:
        self.store.write_state(name, state, 'e', message, time.time())

    def session(self, cwd: str, pid: int = 4321, pane_id: str = '') -> None:
        """A session fleet did not start."""
        self.processes.append(
            AgentProcess(
                pid=pid,
                kind='copilot',
                cwd=cwd,
                start_time=1,
                tmux_socket='default' if pane_id else '',
                tmux_pane=pane_id,
                fleet_agent='',
                background=False,
            ),
        )

    def app(self) -> FleetApp:
        return FleetApp(
            self.store,
            self.tmux,
            fetch_prs=lambda: self.prs,
            fetch_my_prs=lambda: self.my_prs,
            projects=self.projects,
            scan_processes=lambda: self.processes,
            work_fetchers=Fetchers(
                org_repos=lambda _orgs, _cache: ([], []),
                jira_config=lambda _env: None,
                tickets=lambda _config: [],
                alarms=lambda _profiles: [],
                mentions=lambda _config: [],
            ),
            work_env={},
        )

    def run(
        self,
        scenario: Callable[[Pilot[int], FleetApp], Awaitable[None]],
        app: FleetApp | None = None,
    ) -> None:
        dashboard = app or self.app()

        @contextmanager
        def suspend() -> Generator[None]:
            """The headless driver cannot hand over the terminal."""
            self.suspended.append(True)
            yield

        self.monkeypatch.setattr(dashboard, 'suspend', suspend)

        async def runner() -> None:
            async with dashboard.run_test(
                size=(180, 50),
                notifications=True,
            ) as pilot:
                await settle(pilot)
                await scenario(pilot, dashboard)

        asyncio.run(runner())


@pytest.fixture
def fleet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fleet:
    (tmp_path / 'projects').mkdir()
    return Fleet(tmp_path, monkeypatch, Store(tmp_path / 'state'))


async def settle(pilot: Pilot[int]) -> None:
    await pilot.app.workers.wait_for_complete()
    await pilot.pause()


async def eventually(
    pilot: Pilot[int],
    check: Callable[[], bool],
    what: str,
) -> None:
    for _ in range(100):
        if check():
            return
        await pilot.pause(0.05)
    raise AssertionError(what)


def toasts(pilot: Pilot[int]) -> list[str]:
    return [str(toast.render()) for toast in pilot.app.screen.query(Toast)]


async def toast(pilot: Pilot[int], text: str) -> str:
    """The first toast on screen that has `text`."""
    await eventually(
        pilot,
        lambda: any(text in shown for shown in toasts(pilot)),
        f'no toast with {text!r}',
    )
    return next(shown for shown in toasts(pilot) if text in shown)


def on_screen(pilot: Pilot[int]) -> str:
    lines = pilot.app.screen._compositor.render_strips()  # noqa: SLF001
    return '\n'.join(strip.text for strip in lines)


async def see(pilot: Pilot[int], text: str) -> None:
    for _ in range(100):
        if text in on_screen(pilot):
            return
        await pilot.pause(0.05)
    msg = f'{text!r} is not on screen:\n{on_screen(pilot)}'
    raise AssertionError(msg)


def screen_name(pilot: Pilot[int]) -> str:
    return type(pilot.app.screen).__name__


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603
        ['git', *args],  # noqa: S607
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


@pytest.fixture
def repo(fleet: Fleet) -> Path:
    path = fleet.projects / 'api'
    path.mkdir()
    git(path, 'init', '-q', '-b', 'main')
    (path / 'a.txt').write_text('one\n')
    git(path, 'add', '.')
    git(path, 'commit', '-qm', 'init')
    git(path, 'remote', 'add', 'origin', 'https://github.com/acme/api.git')
    return path


@pytest.fixture
def checkout(fleet: Fleet, repo: Path) -> Path:
    """The worktree of a running agent called fix-x."""
    path = fleet.projects / 'api-worktrees' / 'fix-x'
    git(repo, 'worktree', 'add', '-q', '-b', 'fix-x', str(path))
    fleet.agent('fix-x', worktree=path, repo=repo)
    return path


def commit(cwd: Path, name: str, text: str) -> None:
    (cwd / name).write_text(text)
    git(cwd, 'add', '.')
    git(cwd, 'commit', '-qm', f'add {name}')


# ---- the agents table -------------------------------------------------------


@pytest.mark.parametrize(
    ('rollup', 'mark'),
    [
        ([{'status': 'COMPLETED', 'conclusion': 'SUCCESS'}], '✓'),
        ([{'status': 'COMPLETED', 'conclusion': 'FAILURE'}], '✗'),
        ([{'status': 'IN_PROGRESS'}], '⟳'),
        ([], '·'),
    ],
)
def test_agent_row_shows_its_branch_changes_and_pr_checks(
    fleet: Fleet,
    checkout: Path,
    programs: FakePrograms,
    rollup: list[dict[str, str]],
    mark: str,
) -> None:
    commit(checkout, 'b.txt', 'one\ntwo\n')
    (checkout / 'a.txt').write_text('')
    (checkout / 'new.txt').write_text('x')
    git(checkout, 'branch', '-m', 'renamed')
    url = 'https://github.com/acme/api/pull/12'
    pr = {'number': 12, 'url': url, 'statusCheckRollup': rollup}
    programs.answer('gh pr view', json.dumps(pr))

    async def scenario(pilot: Pilot[int], app: FleetApp) -> None:
        await pilot.press('ctrl+r')
        table = app.query_one('#agents-table', DataTable)
        assert cell_text(table, 0, 5) == 'renamed'
        assert cell_text(table, 0, 6) == '+2 -1 1c 1new'
        assert cell_text(table, 0, 7) == f'#12 {mark}'
        await pilot.press('o')
        await pilot.pause()

    fleet.run(scenario)
    assert programs.calls('fake-browser') == [[url]]


def test_agent_without_a_checkout_shows_dashes(fleet: Fleet) -> None:
    fleet.agent()

    async def scenario(pilot: Pilot[int], app: FleetApp) -> None:
        await pilot.press('ctrl+r')
        table = app.query_one('#agents-table', DataTable)
        assert [cell_text(table, 0, n) for n in (6, 7)] == ['-', '-']

    fleet.run(scenario)


def test_dashboard_works_without_the_gh_program(
    fleet: Fleet,
    checkout: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The PR lookup used to take the dashboard down when gh was missing."""
    only_git = fleet.root / 'only-git'
    only_git.mkdir()
    (only_git / 'git').symlink_to(shutil.which('git') or '/usr/bin/git')
    monkeypatch.setenv('PATH', str(only_git))
    (checkout / 'new.txt').write_text('x')

    async def scenario(pilot: Pilot[int], app: FleetApp) -> None:
        await pilot.press('ctrl+r')
        await settle(pilot)
        table = app.query_one('#agents-table', DataTable)
        assert cell_text(table, 0, 6) == '+0 -0 1new'
        assert cell_text(table, 0, 7) == '-'

    fleet.run(scenario)


def test_notes_say_why_a_row_has_no_state(fleet: Fleet) -> None:
    fleet.agent('silent', prompt='', state=None)
    fleet.session('/home/u/web')

    async def scenario(_pilot: Pilot[int], app: FleetApp) -> None:
        table = app.query_one('#agents-table', DataTable)
        assert 'waiting' in cell_text(table, 0, 0)
        assert 'answer its startup dialog' in cell_text(table, 0, 9)
        assert cell_text(table, 1, 0) == '· no data'
        assert 'hooks off?' in cell_text(table, 1, 9)

    fleet.run(scenario)


def test_tab_counts_the_agents_that_need_you(fleet: Fleet) -> None:
    fleet.agent('busy', state=AgentState.WORKING)
    fleet.agent('done')

    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await see(pilot, 'Agents (1/2)')

    fleet.run(scenario)


def test_agent_that_stops_working_calls_you_once(fleet: Fleet) -> None:
    fleet.agent('fix-x', state=AgentState.WORKING)

    async def scenario(pilot: Pilot[int], app: FleetApp) -> None:
        assert toasts(pilot) == []
        fleet.set_state('fix-x', AgentState.WAITING, 'allow Bash?')
        app.refresh_agents()
        app.refresh_agents()
        shown = await toast(pilot, 'agent needs you')
        assert 'fix-x (fleet): ● waiting' in shown
        assert len(toasts(pilot)) == 1

    fleet.run(scenario)


def test_cursor_follows_the_agent_when_the_order_changes(
    fleet: Fleet,
) -> None:
    fleet.agent('aaa')
    fleet.agent('bbb')

    async def scenario(pilot: Pilot[int], app: FleetApp) -> None:
        await pilot.press('j')
        fleet.set_state('bbb', AgentState.WAITING)
        app.refresh_agents()
        await pilot.pause()
        assert [row.name for row in app.rows] == ['bbb', 'aaa']
        assert app.query_one('#agents-table', DataTable).cursor_row == 0

    fleet.run(scenario)


# ---- the preview ------------------------------------------------------------


def test_preview_shows_the_newest_output_and_the_shell_beside_it(
    fleet: Fleet,
) -> None:
    fleet.agent()
    fleet.tmux.panes_open.append(pane('@1', '%9', 'npm'))
    output = ''.join(f'line {n}\n' for n in range(500))
    fleet.tmux.screen = {'@1': output, '%9': 'tests are running\n'}

    async def scenario(pilot: Pilot[int], app: FleetApp) -> None:
        table = app.query_one('#agents-table', DataTable)
        assert cell_text(table, 0, 4) == '▶ npm'
        app.refresh_preview()
        await pilot.pause()
        app.refresh_preview()
        await see(pilot, 'line 499')
        await see(pilot, 'tests are running')
        assert 'line 1 ' not in on_screen(pilot)

    fleet.run(scenario)


def test_preview_explains_an_empty_dashboard(fleet: Fleet) -> None:
    async def scenario(pilot: Pilot[int], app: FleetApp) -> None:
        app.refresh_preview()
        await see(pilot, 'No agents. Press n')

    fleet.run(scenario)


def test_preview_explains_a_session_without_a_pane(fleet: Fleet) -> None:
    fleet.session('/home/u/web')

    async def scenario(pilot: Pilot[int], app: FleetApp) -> None:
        app.refresh_preview()
        await see(pilot, 'terminal session in /home/u/web: no tmux pane')

    fleet.run(scenario)


# ---- jumping in -------------------------------------------------------------


def test_enter_attaches_when_the_dashboard_is_outside_tmux(
    fleet: Fleet,
    programs: FakePrograms,
) -> None:
    fleet.agent()

    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await pilot.press('enter')
        await pilot.pause()

    fleet.run(scenario)
    [command] = programs.calls('tmux')
    assert command[-3:] == ['attach-session', '-t', '=fleet:@1']
    assert fleet.suspended == [True]


def test_enter_switches_the_client_when_inside_tmux(
    fleet: Fleet,
    programs: FakePrograms,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('TMUX', '/nowhere/default,1,0')
    fleet.agent()

    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await pilot.press('enter')
        await pilot.pause()

    fleet.run(scenario)
    assert programs.calls('tmux') == [['switch-client', '-t', '=fleet:@1']]
    assert fleet.suspended == []


def test_enter_on_an_agent_without_a_pane_says_so(
    fleet: Fleet,
    programs: FakePrograms,
) -> None:
    fleet.agent(running=False)

    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await pilot.press('enter')
        await toast(pilot, 'fix-x (fleet) has no tmux pane to jump to')

    fleet.run(scenario)
    assert programs.calls('tmux') == []


@pytest.mark.parametrize('key', ['enter', 's', 'd', 'L', 'p', 'x', 'X'])
def test_agent_keys_without_an_agent_do_nothing_bad(
    fleet: Fleet,
    programs: FakePrograms,
    key: str,
) -> None:
    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await pilot.press(key)
        await pilot.pause()
        assert screen_name(pilot) == 'Screen'
        if key != 'enter':
            await toast(pilot, 'no agent selected; press n to start one')

    fleet.run(scenario)
    assert fleet.suspended == []
    assert programs.calls('lazygit') == []


# ---- starting an agent ------------------------------------------------------


def test_new_agent_form_starts_the_agent_in_its_own_worktree(
    fleet: Fleet,
    repo: Path,
) -> None:
    async def scenario(pilot: Pilot[int], app: FleetApp) -> None:
        await pilot.press('n')
        (await modal_field(pilot, '#name', Input)).value = ' add-login '
        app.screen.query_one('#repo', Input).value = str(repo)
        app.screen.query_one('#prompt', TextArea).text = 'Add a login page\n'
        await pilot.press('ctrl+s')
        await toast(pilot, 'started claude agent add-login')
        names = [row.name for row in app.rows]
        assert names == ['add-login']

    fleet.run(scenario)
    record = fleet.store.load('add-login')
    worktree = fleet.projects / 'api-worktrees' / 'add-login'
    assert record.worktree == str(worktree)
    assert (record.base, record.window_id) == ('main', '@77')
    assert git(worktree, 'branch', '--show-current') == 'add-login\n'
    [respawn] = fleet.tmux.verbs('respawn-pane')
    assert respawn[-1].startswith('Add a login page')
    assert 'FLEET_AGENT=add-login' in respawn


def test_new_agent_form_passes_kind_and_base(
    fleet: Fleet,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('FLEET_DEFAULT_AGENT', 'copilot')
    git(repo, 'branch', 'release')
    commit(repo, 'later.txt', 'only on main')

    async def scenario(pilot: Pilot[int], app: FleetApp) -> None:
        app.action_new(str(repo), 'hotfix')
        base = await modal_field(pilot, '#base', Input)
        base.value = 'release'
        base.focus()
        await pilot.press('enter')
        await toast(pilot, 'started copilot agent hotfix')

    fleet.run(scenario)
    record = fleet.store.load('hotfix')
    assert (record.kind, record.base) == ('copilot', 'release')
    assert not (Path(record.worktree) / 'later.txt').exists()


def test_new_agent_form_needs_a_name(fleet: Fleet) -> None:
    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await pilot.press('n')
        await modal_field(pilot, '#name', Input)
        await pilot.press('ctrl+s')
        await toast(pilot, 'name is required')
        assert screen_name(pilot) == 'NewAgentScreen'

    fleet.run(scenario)
    assert fleet.store.list_records() == []


def test_agent_that_cannot_start_shows_the_reason(
    fleet: Fleet,
    tmp_path: Path,
) -> None:
    async def scenario(pilot: Pilot[int], app: FleetApp) -> None:
        app.action_new(str(tmp_path / 'state'), 'fix-y')
        await modal_field(pilot, '#name', Input)
        await pilot.press('ctrl+s')
        shown = await toast(pilot, 'could not start fix-y')
        assert 'not inside a git repository' in shown

    fleet.run(scenario)
    assert fleet.store.list_records() == []
    assert fleet.tmux.verbs('new-window') == []


# ---- sending a message ------------------------------------------------------


async def write_message(pilot: Pilot[int], text: str) -> None:
    await pilot.press('s')
    (await modal_field(pilot, '#message', TextArea)).text = text


def test_send_types_the_message_into_the_agents_pane(fleet: Fleet) -> None:
    fleet.agent()

    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await write_message(pilot, 'run the tests\nthen stop\n')
        await see(pilot, 'Message to fix-x')
        await pilot.press('ctrl+s')
        await toast(pilot, 'sent to fix-x')

    fleet.run(scenario)
    assert fleet.tmux.typed == ['run the tests\nthen stop']
    assert fleet.tmux.verbs('send-keys') == [
        ['send-keys', '-t', '@1', 'Enter'],
    ]


@pytest.mark.parametrize(
    ('text', 'key'),
    [('never mind', 'escape'), ('  \n', 'ctrl+s')],
)
def test_send_cancelled_or_blank_types_nothing(
    fleet: Fleet,
    text: str,
    key: str,
) -> None:
    fleet.agent()

    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await write_message(pilot, text)
        await pilot.press(key)
        await pilot.pause()
        assert screen_name(pilot) == 'Screen'
        assert toasts(pilot) == []

    fleet.run(scenario)
    assert fleet.tmux.typed == []


def test_send_to_an_agent_without_a_pane_says_so(fleet: Fleet) -> None:
    fleet.agent(running=False)

    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await pilot.press('s')
        await toast(pilot, 'fix-x has no tmux pane to type into')
        assert screen_name(pilot) == 'Screen'

    fleet.run(scenario)


def test_send_to_an_agent_that_quit_meanwhile_does_not_crash(
    fleet: Fleet,
) -> None:
    fleet.agent()

    async def scenario(pilot: Pilot[int], app: FleetApp) -> None:
        await write_message(pilot, 'hello?')
        fleet.tmux.failing = {'paste-buffer': "can't find window: @1"}
        await pilot.press('ctrl+s')
        await toast(pilot, "could not send to fix-x: can't find window: @1")
        assert app.is_running
        assert not any('sent to' in shown for shown in toasts(pilot))

    fleet.run(scenario)


# ---- diff, lazygit, browser -------------------------------------------------


def test_diff_shows_everything_since_the_agent_branched(
    fleet: Fleet,
    repo: Path,
    checkout: Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    commit(repo, 'main-only.txt', 'not the agent')
    commit(checkout, 'b.txt', 'committed line\n')
    (checkout / 'a.txt').write_text('uncommitted line\n')

    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await pilot.press('d')
        await pilot.pause()

    fleet.run(scenario)
    shown = capfd.readouterr().out
    assert '+committed line' in shown
    assert '+uncommitted line' in shown
    assert 'main-only' not in shown
    assert fleet.suspended == [True]


def test_diff_outside_git_says_so(fleet: Fleet) -> None:
    fleet.agent()

    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await pilot.press('d')
        shown = await toast(pilot, 'cannot diff fix-x')
        assert 'is not a git checkout' in shown

    fleet.run(scenario)
    assert fleet.suspended == []


def test_lazygit_opens_in_the_agents_checkout(
    fleet: Fleet,
    checkout: Path,
    programs: FakePrograms,
) -> None:
    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await pilot.press('L')
        await pilot.pause()

    fleet.run(scenario)
    assert programs.calls('lazygit') == [['-p', str(checkout)]]
    assert fleet.suspended == [True]


@pytest.mark.parametrize('tab_key', ['1', '2', '3'])
def test_browser_key_without_a_pr_says_so(
    fleet: Fleet,
    programs: FakePrograms,
    tab_key: str,
) -> None:
    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await pilot.press(tab_key, 'o')
        await toast(pilot, 'no PR here yet')

    fleet.run(scenario)
    assert programs.calls('fake-browser') == []


@pytest.mark.parametrize('key', ['o', 'enter'])
def test_browser_key_opens_the_selected_review(
    fleet: Fleet,
    programs: FakePrograms,
    key: str,
) -> None:
    fleet.prs = [make_pr(4, ('src/a.py',))]

    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await pilot.press('2', key)
        await pilot.pause()

    fleet.run(scenario)
    assert programs.calls('fake-browser') == [[fleet.prs[0].url]]


@pytest.mark.parametrize('action', ['browser', 'open-url'])
def test_missing_browser_never_crashes_the_dashboard(
    fleet: Fleet,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    """`o` and the palette's browser entry used to take fleet down."""
    monkeypatch.setenv('BROWSER', 'no-such-browser')
    fleet.prs = [make_pr(4, ('src/a.py',))]
    url = fleet.prs[0].url

    async def scenario(pilot: Pilot[int], app: FleetApp) -> None:
        await pilot.press('2', 'o')
        await toast(pilot, f'could not open {url}')
        app.clear_notifications()
        await eventually(pilot, lambda: not toasts(pilot), 'toast stayed')
        app.run_palette_entry(PaletteEntry('', '', action, url))
        await toast(pilot, 'set $BROWSER?')
        assert app.is_running

    fleet.run(scenario)


# ---- shipping a draft PR ----------------------------------------------------


def test_draft_pr_key_commits_pushes_and_opens_the_pr(
    fleet: Fleet,
    repo: Path,
    checkout: Path,
    programs: FakePrograms,
) -> None:
    origin = fleet.root / 'origin.git'
    git(fleet.root, 'init', '-q', '--bare', str(origin))
    git(repo, 'remote', 'set-url', 'origin', str(origin))
    (checkout / 'b.txt').write_text('done\n')
    (checkout / '.fleet').mkdir()
    (checkout / '.fleet' / 'pr.md').write_text('feat: add b\n\nWhy: asked.\n')
    url = 'https://github.com/acme/api/pull/30'
    programs.answer('gh pr create', f'{url}\n')

    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await pilot.press('p')
        await toast(pilot, f'draft PR: {url}')
        await settle(pilot)

    fleet.run(scenario)
    assert git(origin, 'log', '-1', '--format=%s', 'fix-x') == 'feat: add b\n'
    assert programs.calls('fake-browser') == [[url]]


def test_draft_pr_before_the_agent_hands_off_says_so(
    fleet: Fleet,
    checkout: Path,
    programs: FakePrograms,
) -> None:
    (checkout / 'b.txt').write_text('half done\n')

    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await pilot.press('p')
        await toast(pilot, 'fix-x: no .fleet/pr.md yet')

    fleet.run(scenario)
    assert git(checkout, 'log', '--format=%s') == 'init\n'
    assert programs.calls('fake-browser') == []


def test_draft_pr_with_a_broken_browser_still_reports_the_pr(
    fleet: Fleet,
    checkout: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = 'https://github.com/acme/api/pull/31'
    monkeypatch.setenv('BROWSER', 'no-such-browser')
    monkeypatch.setattr('fleet.tui.open_draft_pr', lambda *_args: url)
    assert checkout.is_dir()

    async def scenario(pilot: Pilot[int], app: FleetApp) -> None:
        await pilot.press('p')
        await toast(pilot, f'draft PR: {url}')
        await toast(pilot, f'could not open {url}')
        assert app.is_running

    fleet.run(scenario)


def test_draft_pr_needs_a_fleet_agent(fleet: Fleet) -> None:
    fleet.session('/home/u/web')

    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await pilot.press('p')
        await toast(pilot, 'web is not a fleet agent: no branch to ship')

    fleet.run(scenario)


# ---- stopping ---------------------------------------------------------------


def test_delete_removes_agent_worktree_and_branch(
    fleet: Fleet,
    repo: Path,
    checkout: Path,
) -> None:
    async def scenario(pilot: Pilot[int], app: FleetApp) -> None:
        await pilot.press('x')
        await see(pilot, 'Delete fix-x?')
        assert 'will be lost' not in on_screen(pilot)
        await pilot.press('y')
        await toast(pilot, 'deleted fix-x')
        assert app.query_one('#agents-table', DataTable).row_count == 0

    fleet.run(scenario)
    assert fleet.store.list_records() == []
    assert not checkout.exists()
    assert git(repo, 'branch', '--list', 'fix-x') == ''
    assert fleet.tmux.verbs('kill-window') == [['kill-window', '-t', '@1']]


@pytest.mark.parametrize('key', ['n', 'escape', 'click no'])
def test_answering_no_keeps_the_agent(
    fleet: Fleet,
    checkout: Path,
    key: str,
) -> None:
    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await pilot.press('x')
        await see(pilot, 'Delete fix-x?')
        if key == 'click no':
            await pilot.click('#no')
        else:
            await pilot.press(key)
        await eventually(
            pilot,
            lambda: screen_name(pilot) == 'Screen',
            'the question stayed open',
        )

    fleet.run(scenario)
    assert [r.name for r in fleet.store.list_records()] == ['fix-x']
    assert checkout.is_dir()
    assert fleet.tmux.verbs('kill-window') == []


def test_delete_warns_about_work_that_would_be_lost(
    fleet: Fleet,
    checkout: Path,
) -> None:
    commit(checkout, 'b.txt', 'only here')
    (checkout / 'c.txt').write_text('not even committed')

    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await pilot.press('x')
        await see(pilot, 'UNCOMMITTED changes will be lost.')
        await see(pilot, '1 UNPUSHED commit(s) will be lost.')
        yes = await modal_field(pilot, '#yes', Button)
        yes.press()
        await toast(pilot, 'deleted fix-x')

    fleet.run(scenario)
    assert not checkout.exists()


def test_stop_only_keeps_the_worktree_and_branch(
    fleet: Fleet,
    repo: Path,
    checkout: Path,
) -> None:
    (checkout / 'c.txt').write_text('keep me')

    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await pilot.press('X')
        await see(pilot, 'Worktree and branch fix-x are kept.')
        await pilot.press('y')
        await toast(pilot, 'stopped fix-x')

    fleet.run(scenario)
    assert fleet.store.list_records() == []
    assert (checkout / 'c.txt').read_text() == 'keep me'
    assert 'fix-x' in git(repo, 'branch', '--list', 'fix-x')


def test_delete_that_git_refuses_shows_why_and_keeps_the_record(
    fleet: Fleet,
    repo: Path,
    checkout: Path,
) -> None:
    git(repo, 'worktree', 'lock', str(checkout))

    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await pilot.press('x')
        await see(pilot, 'Delete fix-x?')
        await pilot.press('y')
        await toast(pilot, 'locked working tree')

    fleet.run(scenario)
    assert [r.name for r in fleet.store.list_records()] == ['fix-x']
    assert checkout.is_dir()


def test_delete_with_a_broken_checkout_does_not_crash(
    fleet: Fleet,
    checkout: Path,
) -> None:
    """A checkout that lost its .git used to take the dashboard down."""
    (checkout / '.git').unlink()

    async def scenario(pilot: Pilot[int], app: FleetApp) -> None:
        await pilot.press('x')
        shown = await toast(pilot, 'cannot check fix-x')
        assert 'not a git repository' in shown
        assert app.is_running
        assert screen_name(pilot) == 'Screen'

    fleet.run(scenario)
    assert (checkout / 'a.txt').exists()


# ---- review radar -----------------------------------------------------------


def test_review_tabs_explain_an_empty_list(fleet: Fleet) -> None:
    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await pilot.press('2')
        await see(pilot, 'No open review requests.')
        await pilot.press('3')
        await see(pilot, 'You have no open PRs.')

    fleet.run(scenario)


def test_radar_that_cannot_reach_github_names_the_tab(fleet: Fleet) -> None:
    def down() -> list[PullRequest]:
        msg = 'gh: not logged in'
        raise ValueError(msg)

    async def scenario(pilot: Pilot[int], app: FleetApp) -> None:
        await toast(pilot, 'radar (My PRs): gh: not logged in')
        await pilot.press('2')
        table = app.query_one('#reviews-table', DataTable)
        assert table.row_count == 1

    fleet.prs = [make_pr(1, ('README.md',))]
    app = fleet.app()
    app.fetch_my_prs = down
    fleet.run(scenario, app)


def test_unreviewed_pr_preview_says_why_and_how_to_review(
    fleet: Fleet,
) -> None:
    fleet.prs = [make_pr(1, ('README.md',)), make_pr(2, ('src/auth/a.py',))]

    async def scenario(pilot: Pilot[int], app: FleetApp) -> None:
        await pilot.press('2')
        preview = app.query_one('#reviews-preview', Markdown)
        assert '**PR 2** · sam' in preview.source
        assert 'Why: auth' in preview.source
        assert 'Press **r**' in preview.source
        await pilot.press('j')
        await pilot.pause()
        assert '**PR 1** · sam' in preview.source

    fleet.run(scenario)


def test_review_key_runs_the_reviewer_and_keeps_the_result(
    fleet: Fleet,
    programs: FakePrograms,
) -> None:
    pr = make_pr(5, ('src/a.py',))
    fleet.prs = [pr, make_pr(6, ('src/b.py',))]
    programs.answer('copilot', 'RISK: high\nSUMMARY: drops a table\n')

    async def scenario(pilot: Pilot[int], app: FleetApp) -> None:
        await pilot.press('2', 'j')
        selected = app.selected_review()
        assert selected is not None
        await pilot.press('r')
        shown = await toast(pilot, 'high risk')
        assert f'acme/api#{selected.pr.number}' in shown
        await settle(pilot)
        again = app.selected_review()
        assert again is not None
        assert again.pr == selected.pr
        assert app.reviewing == set()
        preview = app.query_one('#reviews-preview', Markdown)
        assert 'drops a table' in preview.source

    fleet.run(scenario)
    assert len(programs.calls('copilot')) == 1
    [saved] = (fleet.root / 'state' / 'reviews').iterdir()
    assert 'drops a table' in saved.read_text()


def test_row_shows_reviewing_and_a_second_press_does_not_run_twice(
    fleet: Fleet,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fleet.prs = [make_pr(5, ('src/a.py',))]
    started: list[int] = []
    release = threading.Event()

    def slow_review(pr: PullRequest, *_args: str, own: bool) -> Review:
        assert not own
        started.append(pr.number)
        assert release.wait(timeout=10)
        return Review('RISK: low\nSUMMARY: fine', 'copilot')

    monkeypatch.setattr('fleet.tui.radar.run_review', slow_review)

    async def scenario(pilot: Pilot[int], app: FleetApp) -> None:
        await pilot.press('2', 'r')
        try:
            await see(pilot, '⟳ reviewing…')
            await pilot.press('r')
            await pilot.pause()
        finally:
            release.set()
        await toast(pilot, 'low risk')
        await settle(pilot)
        table = app.query_one('#reviews-table', DataTable)
        assert 'reviewing' not in cell_text(table, 0, 4)

    fleet.run(scenario)
    assert started == [5]


def test_failed_review_is_shown_and_not_saved(
    fleet: Fleet,
    programs: FakePrograms,
) -> None:
    fleet.prs = [make_pr(5, ('src/a.py',))]
    programs.answer('gh pr diff', stderr='HTTP 502', code=1)

    async def scenario(pilot: Pilot[int], app: FleetApp) -> None:
        await pilot.press('2', 'r')
        await toast(pilot, 'review of acme/api#5 failed')
        await settle(pilot)
        assert app.reviewing == set()

    fleet.run(scenario)
    assert programs.calls('copilot') == []
    assert not (fleet.root / 'state' / 'reviews').exists()


def test_review_all_skips_prs_that_already_have_one(
    fleet: Fleet,
    programs: FakePrograms,
) -> None:
    fleet.prs = [make_pr(n, ('src/a.py',)) for n in (1, 2, 3)]
    ReviewCache(fleet.root / 'state' / 'reviews').put(
        fleet.prs[1],
        Review('RISK: low\nSUMMARY: seen', 'copilot'),
    )
    programs.answer('copilot', 'RISK: medium\nSUMMARY: new\n')

    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await pilot.press('2', 'R')
        await settle(pilot)

    fleet.run(scenario)
    diffed = [args[2] for args in programs.calls('gh') if args[1] == 'diff']
    assert diffed == [fleet.prs[0].url, fleet.prs[2].url]


@pytest.mark.parametrize(
    ('tmux_env', 'split_panes', 'window_id'),
    [
        ('/nowhere/default,1,0', ['%5'], '%88'),
        ('/nowhere/other-server,1,0', [], '@77'),
    ],
)
def test_agent_review_opens_beside_the_dashboard_only_on_its_own_server(
    fleet: Fleet,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    tmux_env: str,
    split_panes: list[str],
    window_id: str,
) -> None:
    monkeypatch.setenv('TMUX', tmux_env)
    monkeypatch.setenv('TMUX_PANE', '%5')
    monkeypatch.setenv('FLEET_REVIEW_AGENT', 'claude')
    fleet.prs = [make_pr(7, ('src/a.py',))]

    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await pilot.press('2', 'a')
        await toast(pilot, 'started claude agent review-api-7')

    fleet.run(scenario)
    record = fleet.store.load('review-api-7')
    assert record.repo == str(repo)
    assert 'gh pr checkout 7' in record.prompt
    assert 'Do not push, comment, approve' in record.prompt
    splits = fleet.tmux.verbs('split-window')
    assert [args[args.index('-t') + 1] for args in splits] == split_panes
    assert record.window_id == window_id
    [respawn] = fleet.tmux.verbs('respawn-pane')
    assert '--autopilot' not in respawn


def test_agent_review_without_a_selected_pr_does_nothing(
    fleet: Fleet,
) -> None:
    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await pilot.press('2', 'a', 'r')
        await settle(pilot)
        assert toasts(pilot) == []

    fleet.run(scenario)
    assert fleet.store.list_records() == []


# ---- text from outside is shown as written ----------------------------------

AWKWARD = ('[/x] closes nothing', '[codex] fix login', '[ABC-1] fix login')


@pytest.mark.parametrize('title', AWKWARD)
def test_brackets_in_a_pr_title_are_shown_not_styled(
    fleet: Fleet,
    title: str,
) -> None:
    """`[/x]` in a title used to crash the dashboard, `[codex]` vanished."""
    fleet.prs = [replace(make_pr(1, ('src/auth/a.py',)), title=title)]
    ReviewCache(fleet.root / 'state' / 'reviews').put(
        fleet.prs[0],
        Review(f'RISK: low\nSUMMARY: {title}', 'copilot'),
    )

    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await pilot.press('2')
        await see(pilot, f'acme/api#1  {title}')
        await see(pilot, f'{title}  [auth')
        await pilot.press('ctrl+p')
        await see(pilot, f'acme/api#1 {title}')
        await see(pilot, f'  {title}')

    fleet.run(scenario)


@pytest.mark.parametrize('text', AWKWARD)
def test_brackets_in_an_agent_message_are_shown_not_styled(
    fleet: Fleet,
    text: str,
) -> None:
    fleet.agent()
    fleet.set_state('fix-x', AgentState.WAITING, text)

    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await see(pilot, text)

    fleet.run(scenario)


@pytest.mark.parametrize('text', AWKWARD)
def test_brackets_in_a_toast_are_shown_not_styled(
    fleet: Fleet,
    programs: FakePrograms,
    text: str,
) -> None:
    programs.answer('gh repo clone', stderr=text, code=1)

    async def scenario(pilot: Pilot[int], app: FleetApp) -> None:
        app.run_palette_entry(
            PaletteEntry('', '', 'new-agent-remote', 'acme/web'),
        )
        assert text in await toast(pilot, 'clone failed')
        assert screen_name(pilot) == 'Screen'

    fleet.run(scenario)


def test_textuals_own_toasts_keep_their_styling(fleet: Fleet) -> None:
    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await pilot.press('ctrl+c')
        shown = await toast(pilot, 'to quit the app')
        assert 'Press ctrl+q to quit the app' in shown

    fleet.run(scenario)


def test_brackets_in_a_folder_name_are_shown_in_the_send_dialog(
    fleet: Fleet,
) -> None:
    fleet.session('/home/u/app/[slug]', pane_id='%6')
    fleet.tmux.panes_open.append(pane('@6', '%6', 'copilot'))

    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await pilot.press('s')
        await see(pilot, 'Message to [slug]')

    fleet.run(scenario)


# ---- palette ----------------------------------------------------------------


async def pick(pilot: Pilot[int], query: str, label: str) -> None:
    await pilot.press('ctrl+p')
    await see(pilot, 'Search')
    await pilot.press(*query)
    await see(pilot, label)
    await pilot.pause(0.2)
    await pilot.press('enter')
    await eventually(
        pilot,
        lambda: screen_name(pilot) != 'CommandPalette',
        'the palette stayed open',
    )


def test_palette_lists_agents_reviews_repos_and_the_copied_pr(
    fleet: Fleet,
    repo: Path,
    programs: FakePrograms,
) -> None:
    fleet.agent()
    fleet.prs = [make_pr(4, ('src/a.py',))]
    programs.answer(
        'win32yank.exe',
        'look: https://github.com/acme/web/pull/99 please',
    )

    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await pilot.press('ctrl+p')
        await see(pilot, 'agent review clipboard PR acme/web/pull/99')
        await see(pilot, '→ fix-x')
        await see(pilot, 'acme/api#4 PR 4')
        await pilot.press(*'agent in')
        await see(pilot, f'+ new agent in {repo.name}')

    fleet.run(scenario)


@pytest.mark.parametrize(
    ('query', 'label', 'screen'),
    [
        ('send to', '✉ send to fix-x', 'SendScreen'),
        ('delete', '✕ delete fix-x', 'ConfirmScreen'),
        ('start', '+ new agent', 'NewAgentScreen'),
    ],
)
def test_palette_opens_the_matching_dialog(
    fleet: Fleet,
    query: str,
    label: str,
    screen: str,
) -> None:
    fleet.agent()
    query = 'new agent' if query == 'start' else query

    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await pick(pilot, query, label)
        assert screen_name(pilot) == screen

    fleet.run(scenario)


def test_palette_new_agent_in_a_repo_fills_in_its_folder(
    fleet: Fleet,
    repo: Path,
) -> None:
    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await pick(pilot, 'agent in api', '+ new agent in api')
        assert (await modal_field(pilot, '#repo', Input)).value == str(repo)

    fleet.run(scenario)


def test_palette_acts_on_its_own_agent_not_the_selected_one(
    fleet: Fleet,
    programs: FakePrograms,
) -> None:
    fleet.agent('aaa')
    fleet.agent('bbb')

    async def scenario(pilot: Pilot[int], app: FleetApp) -> None:
        selected = app.selected_row()
        assert selected is not None
        assert selected.name == 'aaa'
        app.run_palette_entry(PaletteEntry('', '', 'jump', 'agent:bbb'))
        app.run_palette_entry(PaletteEntry('', '', 'diff', 'agent:bbb'))
        await toast(pilot, 'cannot diff bbb')

    fleet.run(scenario)
    [command] = programs.calls('tmux')
    assert command[-1] == '=fleet:@2'


def test_palette_review_entries_select_and_review_that_pr(
    fleet: Fleet,
    repo: Path,
) -> None:
    fleet.prs = [make_pr(1, ('src/auth/a.py',)), make_pr(2, ('README.md',))]
    assert repo.is_dir()

    async def scenario(pilot: Pilot[int], app: FleetApp) -> None:
        url = fleet.prs[1].url
        app.run_palette_entry(PaletteEntry('', '', 'open-review', url))
        await pilot.pause()
        assert app.active_tab() == 'reviews'
        selected = app.selected_review()
        assert selected is not None
        assert selected.pr.number == 2  # noqa: PLR2004
        app.run_palette_entry(PaletteEntry('', '', 'deep-review', url))
        await toast(pilot, 'started copilot agent review-api-2')

    fleet.run(scenario)
    assert fleet.store.load('review-api-2').kind == 'copilot'


def test_palette_refresh_reloads_agents_and_reviews(fleet: Fleet) -> None:
    async def scenario(pilot: Pilot[int], app: FleetApp) -> None:
        fleet.agent()
        fleet.prs = [make_pr(8, ('src/a.py',))]
        app.run_palette_entry(PaletteEntry('', '', 'refresh'))
        await settle(pilot)
        assert [row.name for row in app.rows] == ['fix-x']
        await see(pilot, 'Reviews (1)')

    fleet.run(scenario)


def test_ticket_that_left_your_list_opens_no_form(fleet: Fleet) -> None:
    async def scenario(pilot: Pilot[int], app: FleetApp) -> None:
        app.run_palette_entry(PaletteEntry('', '', 'jira-agent', 'ABC-7'))
        await toast(pilot, 'ABC-7 is no longer in your Jira list')
        assert screen_name(pilot) == 'Screen'

    fleet.run(scenario)


def test_window_that_cannot_open_shows_the_tmux_error(
    fleet: Fleet,
    programs: FakePrograms,
) -> None:
    fleet.tmux.failing = {'new-window': 'no space for new window'}

    async def scenario(pilot: Pilot[int], app: FleetApp) -> None:
        app.run_palette_entry(
            PaletteEntry('', '', 'run', 'logs-api', ('aws', 'logs')),
        )
        await toast(pilot, 'could not open logs-api: no space for new window')

    fleet.run(scenario)
    assert programs.calls('tmux') == []


def test_clone_refuses_a_name_that_is_not_a_repo(
    fleet: Fleet,
    programs: FakePrograms,
) -> None:
    async def scenario(pilot: Pilot[int], app: FleetApp) -> None:
        app.run_palette_entry(
            PaletteEntry('', '', 'new-agent-remote', '../../etc'),
        )
        await toast(pilot, 'expected owner/repo')

    fleet.run(scenario)
    assert programs.calls('gh') == []


# ---- outside programs -------------------------------------------------------


def test_slow_or_missing_clipboard_tool_reads_as_empty(
    programs: FakePrograms,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    programs.answer('win32yank.exe', 'copied text')
    assert tui.read_clipboard() == 'copied text'

    def hang(command: Sequence[str], **_kwargs: object) -> None:
        raise subprocess.TimeoutExpired(command, 1)

    monkeypatch.setattr('fleet.tui.subprocess.run', hang)
    assert tui.read_clipboard() == ''
    monkeypatch.setattr('fleet.tui.shutil.which', lambda _name: None)
    assert tui.read_clipboard() == ''


@pytest.mark.parametrize(
    ('env', 'expected'),
    [
        ({'FLEET_PROJECTS_DIR': '/srv/code'}, Path('/srv/code')),
        ({'HOME': '/home/u'}, Path('/home/u/projects')),
    ],
)
def test_projects_dir(
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
    expected: Path,
) -> None:
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert tui.projects_dir() == expected


def test_run_dashboard_uses_the_configured_store_and_tmux_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('FLEET_TMUX_SOCKET', 'private')
    ran: list[FleetApp] = []

    def fake_run(app: FleetApp) -> None:
        ran.append(app)

    monkeypatch.setattr(FleetApp, 'run', fake_run)
    assert tui.run_dashboard() == 0
    [app] = ran
    assert app.store.agents_dir == tmp_path / 'state' / 'agents'
    assert app.tmux.socket_name == 'private'


# ---- waiting jobs (`fleet new --at`) -------------------------------------


def waiting_job(
    fleet: Fleet,
    status: str = 'scheduled',
    error: str = '',
) -> None:
    job = ScheduledJob(
        name='night',
        job_id='j1',
        start_at=time.time() + 7230,
        created_at=time.time(),
        kind='claude',
        repo=str(fleet.root),
        worktree=str(fleet.root / 'proj-worktrees' / 'night'),
        base='main',
        prompt='sweep the [old] logs',
        extra_args=[],
        binary='claude',
        hook_path='',
        session='fleet',
        tmux_socket='',
        auto_trust=True,
        autopilot=False,
        status=status,
        error=error,
    )
    JobStore(fleet.store.root).save(job)


def test_waiting_job_shows_when_it_starts_and_cannot_be_used_yet(
    fleet: Fleet,
) -> None:
    waiting_job(fleet)

    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await see(pilot, '◷ scheduled')
        await see(pilot, 'in 2h')
        await see(pilot, 'fleet start night')
        await see(pilot, 'sweep the [old] logs')
        for key in ('enter', 's', 'd', 'L', 'p'):
            await pilot.press(key)
            await toast(pilot, 'night is not running')
            assert screen_name(pilot) != 'SendScreen'
            pilot.app.clear_notifications()
            await pilot.pause()

    fleet.run(scenario)


def test_waiting_job_is_cancelled_from_the_dashboard(fleet: Fleet) -> None:
    waiting_job(fleet)

    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await see(pilot, '◷ scheduled')
        await pilot.press('x')
        await see(pilot, 'Cancel night?')
        await pilot.press('n')
        await pilot.pause()
        assert JobStore(fleet.store.root).load('night') is not None
        await pilot.press('x')
        await see(pilot, 'Cancel night?')
        await pilot.press('y')
        await toast(pilot, 'cancelled night')
        assert JobStore(fleet.store.root).load('night') is None

    fleet.run(scenario)


def test_job_that_started_meanwhile_is_not_cancelled(fleet: Fleet) -> None:
    waiting_job(fleet)

    async def scenario(pilot: Pilot[int], _app: FleetApp) -> None:
        await see(pilot, '◷ scheduled')
        await pilot.press('x')
        await see(pilot, 'Cancel night?')
        JobStore(fleet.store.root).delete('night')
        await pilot.press('y')
        await toast(pilot, 'has already started')

    fleet.run(scenario)


def test_job_that_fails_to_start_calls_you(fleet: Fleet) -> None:
    waiting_job(fleet)

    async def scenario(pilot: Pilot[int], app: FleetApp) -> None:
        await see(pilot, '◷ scheduled')
        with JobStore(fleet.store.root).lock('night', 0):
            waiting_job(fleet, status='starting')
            app.refresh_agents()
            await see(pilot, '… starting')
        waiting_job(fleet, status='failed', error='no such base')
        app.refresh_agents()
        await toast(pilot, '✗ failed')
        await see(pilot, 'did not start: no such base')
        await see(pilot, 'Agents (1/1)')

    fleet.run(scenario)

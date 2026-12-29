"""The fleet dashboard: agents, review radar and a Ctrl+P action palette."""

import asyncio
import json
import os
import shutil
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar, override

from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.command import DiscoveryHit, Hit, Hits, Provider
from textual.containers import Horizontal, Vertical
from textual.notifications import SeverityLevel
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    Markdown,
    Select,
    Static,
    TabbedContent,
    TabPane,
    TextArea,
)

from fleet import jira, radar
from fleet.agents import AGENT_KINDS, AgentState
from fleet.autopilot import open_draft_pr
from fleet.browser import open_url
from fleet.errors import describe_error
from fleet.github_org import clone_command
from fleet.ops import (
    HOOK_PATH,
    DashboardRow,
    SpawnRequest,
    agent_binary,
    dashboard_rows,
    default_agent_kind,
    default_store,
    default_tmux,
    fleet_session,
    kill_agent,
    review_agent_kind,
    spawn_agent,
)
from fleet.palette import (
    PaletteEntry,
    RankedReview,
    by_urgency,
    cloned_remotes,
    find_local_clone,
    find_repos,
    palette_entries,
    parse_pr_url,
    pr_from_text,
    review_agent_name,
)
from fleet.procs import AgentProcess, scan_agent_processes, tmux_socket_name
from fleet.schedule import cancel_job
from fleet.store import AgentRecord, Store, default_state_dir
from fleet.tmux import Tmux
from fleet.wintimer import WindowsTimer
from fleet.work import (
    Fetchers,
    WorkItems,
    live_fetchers,
    load_work_items,
    work_summary,
)
from fleet.worktree import (
    DiffStat,
    current_branch,
    diff_stat,
    git,
    is_dirty,
    unpushed_commits,
)

AGENT_REFRESH_SECONDS = 2.0
PREVIEW_REFRESH_SECONDS = 1.0
# A shell command beside an agent toasts when it ends, if it ran this long.
LONG_COMMAND_SECONDS = 30
SLOW_REFRESH_SECONDS = 30.0
RADAR_REFRESH_SECONDS = 300.0
WORK_REFRESH_SECONDS = 300.0
HIGH_SCORE = 60
REVIEW_TABS = {'reviews': 'Reviews', 'mine': 'My PRs'}
CLONE_TIMEOUT_SECONDS = 600
NEEDS_YOU = frozenset(
    {
        AgentState.WAITING,
        AgentState.IDLE,
        AgentState.ERROR,
        AgentState.FAILED,
        AgentState.EXITED,
    },
)
# Leaving one of these for a state that needs you rings the bell.
CAN_STOP_ALONE = frozenset({AgentState.WORKING})
STATE_STYLE = {
    AgentState.WAITING: ('● waiting', 'bold black on yellow'),
    AgentState.IDLE: ('✓ your turn', 'bold green'),
    AgentState.WORKING: ('⟳ working', 'cyan'),
    AgentState.ERROR: ('✗ error', 'bold red'),
    AgentState.EXITED: ('■ exited', 'dim'),
    AgentState.GONE: ('? gone', 'dim red'),
    AgentState.UNKNOWN: ('… starting', 'dim'),
    AgentState.SCHEDULED: ('◷ scheduled', 'blue'),
    AgentState.FAILED: ('✗ failed', 'bold red'),
}
CHECKS_STYLE = {
    radar.ChecksState.PASSING: ('✓', 'green'),
    radar.ChecksState.FAILING: ('✗', 'bold red'),
    radar.ChecksState.PENDING: ('⟳', 'yellow'),
    radar.ChecksState.NONE: ('·', 'dim'),
}
DEEP_REVIEW_PROMPT = (
    """\
Review pull request {url} locally. Check it out with `gh pr checkout {number}`.
Read the PR description first (`gh pr view {number}`) and judge the change
against it: does the code do what it claims, and is anything claimed missing
or anything changed that the description doesn't mention?
Read the code around every change, and run the relevant tests.
Do not push, comment, approve or post anything to GitHub: report your
findings here, most important first, with file:line references.
Give every finding a clickable GitHub link to the exact line(s), whichever
is most relevant (include both when both help):
- the PR diff: {url}/files#diff-<sha256 of the file path>R<line>
- the base branch:
  https://github.com/<owner>/<repo>/blob/<sha>/<path>#L<start>-L<end>
Use commit SHAs, not branch names, so links stay valid.
End with a recommendation on its own line: `RECOMMENDATION: approve` or
`RECOMMENDATION: withhold approval`, followed by one line of reasoning.
Withhold if there is any blocking (⛰ mountain or 🧗 boulder) finding or the
tests fail.
"""
    + radar.FEEDBACK_LADDER
)


@dataclass(frozen=True)
class AgentPr:
    number: int
    url: str
    checks: radar.ChecksState


def relative_age(seconds: float) -> str:
    if seconds < 60:  # noqa: PLR2004
        return f'{int(seconds)}s'
    if seconds < 3600:  # noqa: PLR2004
        return f'{int(seconds // 60)}m'
    if seconds < 86400:  # noqa: PLR2004
        return f'{int(seconds // 3600)}h'
    return f'{int(seconds // 86400)}d'


def age_cell(row: DashboardRow, now: float) -> str:
    age = now - row.started_at
    return f'in {relative_age(-age)}' if age < 0 else relative_age(age)


def format_diff(stat: DiffStat | None) -> Text:
    if stat is None:
        return Text('-', style='dim')
    text = Text()
    text.append(f'+{stat.added}', style='green')
    text.append(f' -{stat.removed}', style='red')
    extras = []
    if stat.commits:
        extras.append(f'{stat.commits}c')
    if stat.untracked:
        extras.append(f'{stat.untracked}new')
    if extras:
        text.append(' ' + ' '.join(extras), style='dim')
    return text


def job_preview(row: DashboardRow) -> str:
    lines = [
        f'{row.name}: {row.state.value}, start time {row.where}',
        f'Start it now: fleet start {row.name}   Cancel it: x',
        '',
        row.message,
    ]
    if row.job and row.message != row.job.prompt:
        lines += ['', row.job.prompt]
    return '\n'.join(lines)


def literal(text: str) -> str:
    """Text from outside, for a widget that reads `[...]` as styling."""
    return text.replace('[', r'\[')


def review_markdown(text: str) -> str:
    """Markdown joins the RISK/SUMMARY lines into one paragraph; split them."""
    header, separator, body = text.partition('\n\n')
    lines = []
    for line in header.splitlines():
        label, colon, value = line.partition(':')
        if colon and label.strip().lower() in {'risk', 'summary'}:
            lines.append(f'**{label.strip().title()}:** {value.strip()}')
        else:
            return text
    return '  \n'.join(lines) + separator + body


def agent_pr(worktree: Path) -> AgentPr | None:
    try:
        result = subprocess.run(
            ['gh', 'pr', 'view', '--json', 'number,url,statusCheckRollup'],  # noqa: S607
            cwd=worktree,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        # No gh, or the worktree went away since the last refresh.
        return None
    if result.returncode != 0:
        return None
    data = json.loads(result.stdout)
    return AgentPr(
        number=int(data['number']),
        url=str(data['url']),
        checks=radar.checks_state(data.get('statusCheckRollup') or []),
    )


def read_clipboard() -> str:
    """win32yank only: the PowerShell fallback costs a second per read."""
    if shutil.which('win32yank.exe') is None:
        return ''
    try:
        result = subprocess.run(
            ['win32yank.exe', '-o', '--lf'],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=1,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return ''
    return result.stdout


def run_captured(command: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """Runs behind the dashboard: git must fail, not prompt on its TTY."""
    env = os.environ | {
        'GIT_TERMINAL_PROMPT': '0',
        'GIT_SSH_COMMAND': os.environ.get('GIT_SSH_COMMAND', 'ssh')
        + ' -o BatchMode=yes',
    }
    return subprocess.run(  # noqa: S603
        list(command),
        capture_output=True,
        stdin=subprocess.DEVNULL,
        text=True,
        check=False,
        timeout=CLONE_TIMEOUT_SECONDS,
        env=env,
    )


def unsaved_work_warnings(record: AgentRecord) -> list[str]:
    """What deleting the agent's worktree and branch would lose for good."""
    warnings = []
    worktree = Path(record.worktree)
    if worktree.is_dir() and is_dirty(worktree):
        warnings.append('UNCOMMITTED changes will be lost.')
    try:
        unpushed = unpushed_commits(Path(record.repo), record.branch)
    except subprocess.CalledProcessError:
        unpushed = 0
    if unpushed:
        warnings.append(f'{unpushed} UNPUSHED commit(s) will be lost.')
    return warnings


def projects_dir() -> Path:
    return Path(os.environ.get('FLEET_PROJECTS_DIR', Path.home() / 'projects'))


class FleetCommands(Provider):
    entries: list[PaletteEntry]

    @override
    async def startup(self) -> None:
        app = self.app
        assert isinstance(app, FleetApp)
        clipboard = await asyncio.to_thread(read_clipboard)
        repos = await asyncio.to_thread(find_repos, app.projects_dir)
        cloned = (
            await asyncio.to_thread(cloned_remotes, repos)
            if app.work.org_repos
            else frozenset()
        )
        self.entries = palette_entries(
            app.rows,
            app.ranked,
            repos,
            pr_from_text(clipboard),
            work=app.work,
            cloned_repos=cloned,
        )

    def callback(self, entry: PaletteEntry) -> Callable[[], None]:
        app = self.app
        assert isinstance(app, FleetApp)
        return lambda: app.run_palette_entry(entry)

    @override
    async def discover(self) -> Hits:
        for entry in self.entries:
            yield DiscoveryHit(
                literal(entry.label),
                self.callback(entry),
                text=entry.label,
                help=literal(entry.help),
            )

    @override
    async def search(self, query: str) -> Hits:
        matcher = self.matcher(query)
        for entry in self.entries:
            score = matcher.match(entry.label)
            if score > 0:
                yield Hit(
                    score,
                    matcher.highlight(entry.label),
                    self.callback(entry),
                    help=literal(entry.help),
                )


@dataclass(frozen=True)
class NewAgentForm:
    name: str
    kind: str
    repo_dir: str
    base: str
    prompt: str


class NewAgentScreen(ModalScreen[NewAgentForm | None]):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding('escape', 'cancel', 'Cancel'),
        Binding('ctrl+s', 'submit', 'Start'),
    ]

    def __init__(
        self,
        repo_dir: str,
        kind: str,
        name: str = '',
        prompt: str = '',
    ) -> None:
        super().__init__()
        self.repo_dir = repo_dir
        self.kind = kind
        self.agent_name = name
        self.prompt = prompt

    @override
    def compose(self) -> ComposeResult:
        with Vertical(id='dialog'):
            yield Label('New agent  [dim](ctrl+s start · esc cancel)[/]')
            yield Input(
                value=self.agent_name,
                placeholder='name (also the branch)',
                id='name',
            )
            yield Select(
                [(kind, kind) for kind in AGENT_KINDS],
                value=self.kind,
                allow_blank=False,
                id='kind',
            )
            yield Input(value=self.repo_dir, placeholder='repo dir', id='repo')
            yield Input(
                placeholder='base ref (blank = current branch)',
                id='base',
            )
            yield TextArea(self.prompt, id='prompt')

    def action_cancel(self) -> None:
        self.dismiss(None)

    @on(Input.Submitted)
    def action_submit(self) -> None:
        name = self.query_one('#name', Input).value.strip()
        if not name:
            self.notify('name is required', severity='error')
            return
        self.dismiss(
            NewAgentForm(
                name=name,
                kind=str(self.query_one('#kind', Select).value),
                repo_dir=self.query_one('#repo', Input).value.strip() or '.',
                base=self.query_one('#base', Input).value.strip(),
                prompt=self.query_one('#prompt', TextArea).text.strip(),
            ),
        )


class SendScreen(ModalScreen[str | None]):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding('escape', 'cancel', 'Cancel'),
        Binding('ctrl+s', 'submit', 'Send'),
    ]

    def __init__(self, name: str) -> None:
        super().__init__()
        self.agent_name = name

    @override
    def compose(self) -> ComposeResult:
        with Vertical(id='dialog'):
            yield Label(
                f'Message to {literal(self.agent_name)}  '
                '[dim](ctrl+s send · esc cancel)[/]',
            )
            yield TextArea(id='message')

    def action_cancel(self) -> None:
        self.dismiss(None)

    def action_submit(self) -> None:
        self.dismiss(self.query_one('#message', TextArea).text.strip() or None)


class ConfirmScreen(ModalScreen[bool]):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding('y', 'answer(True)', 'Yes'),
        Binding('n,escape', 'answer(False)', 'No'),
    ]

    def __init__(self, question: str) -> None:
        super().__init__()
        self.question = question

    @override
    def compose(self) -> ComposeResult:
        with Vertical(id='dialog'):
            yield Label(self.question)
            with Horizontal():
                yield Button('Yes (y)', id='yes', variant='error')
                yield Button('No (n)', id='no')

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == 'yes')

    def action_answer(self, answer: bool) -> None:  # noqa: FBT001
        self.dismiss(answer)


class FleetApp(App[int]):
    TITLE = 'fleet'
    # Fleet's actions only: Textual's built-ins crowd them out.
    COMMANDS: ClassVar = {FleetCommands}
    CSS = """
    #agents-table, #reviews-table, #mine-table { height: 1fr; }
    #preview, #reviews-preview, #mine-preview {
        height: 2fr; border-top: solid $accent;
    }
    #previews { height: 2fr; border-top: solid $accent; }
    #previews #preview { height: 1fr; width: 1fr; border-top: none; }
    #shell-preview {
        width: 1fr; height: 1fr; border-left: solid $accent; display: none;
    }
    #preview, #shell-preview { overflow-y: auto; }
    #dialog {
        width: 80%; height: auto; max-height: 90%;
        padding: 1 2; border: thick $accent; background: $surface;
    }
    #dialog TextArea { height: 8; }
    ModalScreen { align: center middle; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding('1', 'tab("agents")', 'Agents', show=False),
        Binding('2', 'tab("reviews")', 'Reviews', show=False),
        Binding('3', 'tab("mine")', 'My PRs', show=False),
        Binding('h', 'step_tab(-1)', 'Previous tab', show=False),
        Binding('l', 'step_tab(1)', 'Next tab', show=False),
        Binding('j', 'table("cursor_down")', 'Down', show=False),
        Binding('k', 'table("cursor_up")', 'Up', show=False),
        Binding('g', 'table("scroll_top")', 'Top', show=False),
        Binding('G', 'table("scroll_bottom")', 'Bottom', show=False),
        Binding('ctrl+d', 'table("page_down")', 'Page down', show=False),
        Binding('ctrl+u', 'table("page_up")', 'Page up', show=False),
        Binding('n', 'new', 'New'),
        Binding('s', 'send', 'Send'),
        Binding('d', 'diff', 'Diff'),
        Binding('L', 'lazygit', 'Lazygit'),
        Binding('o', 'browser', 'Browser'),
        Binding('p', 'draft_pr', 'Draft PR'),
        Binding('x', 'stop', 'Delete'),
        Binding('X', 'stop_and_keep', 'Stop only'),
        Binding('r', 'review', 'Pre-review'),
        Binding('R', 'review_all', 'Review all'),
        Binding('a', 'deep_review', 'Agent review'),
        Binding('ctrl+r', 'refresh', 'Refresh', show=False),
        Binding('q', 'quit', 'Quit'),
    ]
    AGENT_ACTIONS = frozenset(
        {'send', 'diff', 'lazygit', 'stop', 'stop_and_keep'},
    )
    REVIEW_ACTIONS = frozenset({'review', 'review_all', 'deep_review'})

    def __init__(
        self,
        store: Store,
        tmux: Tmux,
        fetch_prs: Callable[
            [],
            list[radar.PullRequest],
        ] = radar.fetch_review_requests,
        projects: Path | None = None,
        scan_processes: Callable[
            [],
            list[AgentProcess],
        ] = scan_agent_processes,
        *,
        fetch_my_prs: Callable[
            [],
            list[radar.PullRequest],
        ] = radar.fetch_my_prs,
        work_fetchers: Fetchers | None = None,
        work_env: Mapping[str, str] = os.environ,
    ) -> None:
        super().__init__()
        self.store = store
        self.tmux = tmux
        self.fetch_prs = fetch_prs
        self.fetch_my_prs = fetch_my_prs
        self.scan_processes = scan_processes
        self.work_fetchers = work_fetchers or live_fetchers()
        self.work_env = work_env
        self.work = WorkItems()
        self.reported_work_errors: set[str] = set()
        self.projects_dir = projects or projects_dir()
        self.review_cache = radar.ReviewCache(default_state_dir() / 'reviews')
        self.rows: list[DashboardRow] = []
        self.diffstats: dict[str, DiffStat | None] = {}
        self.branches: dict[str, str | None] = {}
        self.agent_prs: dict[str, AgentPr | None] = {}
        self.prs: dict[str, list[radar.PullRequest]] = {
            tab: [] for tab in REVIEW_TABS
        }
        self.ranked_by: dict[str, list[RankedReview]] = {
            tab: [] for tab in REVIEW_TABS
        }
        self.reviewing: set[str] = set()
        self.last_states: dict[str, AgentState] = {}
        # row key -> (shell status, when it started running)
        self.shell_runs: dict[str, tuple[str, float]] = {}

    @override
    def compose(self) -> ComposeResult:
        yield Header()
        with TabbedContent(id='tabs'):
            with TabPane('Agents', id='agents'):
                yield DataTable(
                    id='agents-table',
                    cursor_type='row',
                    zebra_stripes=True,
                )
                with Horizontal(id='previews'):
                    yield Static(id='preview')
                    yield Static(id='shell-preview')
            for tab, label in REVIEW_TABS.items():
                with TabPane(label, id=tab):
                    yield DataTable(
                        id=f'{tab}-table',
                        cursor_type='row',
                        zebra_stripes=True,
                    )
                    yield Markdown(id=f'{tab}-preview')
        yield Footer()

    def on_mount(self) -> None:
        agents = self.query_one('#agents-table', DataTable)
        agents.add_columns(
            'State',
            'Agent',
            'Name',
            'Where',
            'Shell',
            'Branch',
            'Changes',
            'PR',
            'Age',
            'Note',
        )
        for tab in REVIEW_TABS:
            self.query_one(f'#{tab}-table', DataTable).add_columns(
                'Score',
                '',
                'PR',
                'Title',
                'Why',
            )
        agents.focus()
        self.refresh_agents()
        self.refresh_slow()
        self.refresh_radar()
        self.refresh_work()
        self.set_interval(AGENT_REFRESH_SECONDS, self.refresh_agents)
        self.set_interval(PREVIEW_REFRESH_SECONDS, self.refresh_preview)
        self.set_interval(SLOW_REFRESH_SECONDS, self.refresh_slow)
        self.set_interval(RADAR_REFRESH_SECONDS, self.refresh_radar)
        self.set_interval(WORK_REFRESH_SECONDS, self.refresh_work)

    def toast(
        self,
        message: str,
        *,
        title: str = '',
        severity: SeverityLevel = 'information',
        timeout: float | None = None,
    ) -> None:
        """Shown as written: most toasts quote git, gh or an agent."""
        self.notify(
            message,
            title=title,
            severity=severity,
            timeout=timeout,
            markup=False,
        )

    # ---- which actions apply where --------------------------------------

    def active_tab(self) -> str:
        return self.query_one('#tabs', TabbedContent).active

    @override
    def check_action(
        self,
        action: str,
        parameters: tuple[object, ...],
    ) -> bool | None:
        if action in self.AGENT_ACTIONS:
            return self.active_tab() == 'agents'
        if action in self.REVIEW_ACTIONS:
            return self.active_tab() in REVIEW_TABS
        return True

    @on(TabbedContent.TabActivated)
    def tab_changed(self) -> None:
        self.refresh_bindings()

    def active_table(self) -> DataTable[object]:
        return self.query_one(f'#{self.active_tab()}-table', DataTable)

    def action_tab(self, tab: str) -> None:
        self.query_one('#tabs', TabbedContent).active = tab
        self.active_table().focus()

    def action_step_tab(self, step: int) -> None:
        order = ['agents', *REVIEW_TABS]
        index = order.index(self.active_tab()) + step
        self.action_tab(order[max(0, min(len(order) - 1, index))])

    @property
    def ranked(self) -> list[RankedReview]:
        return self.ranked_by['reviews']

    def review_tab(self) -> str:
        tab = self.active_tab()
        return tab if tab in REVIEW_TABS else 'reviews'

    async def action_table(self, action: str) -> None:
        await self.run_action(action, self.active_table())

    # ---- agents ----------------------------------------------------------

    def find_row(self, key: str) -> DashboardRow | None:
        return next((row for row in self.rows if row.key == key), None)

    def selected_row(self) -> DashboardRow | None:
        table = self.query_one('#agents-table', DataTable)
        if table.row_count == 0 or table.cursor_row < 0:
            return None
        key = table.coordinate_to_cell_key(
            table.cursor_coordinate,
        ).row_key.value
        return self.find_row(str(key))

    def pick_row(self, key: str = '') -> DashboardRow | None:
        row = self.find_row(key) if key else self.selected_row()
        if row is None:
            self.toast(
                'no agent selected; press n to start one',
                severity='warning',
            )
        return row

    def pick_started_row(self, key: str = '') -> DashboardRow | None:
        row = self.pick_row(key)
        if row is None or row.job is None:
            return row
        self.toast(
            f'{row.name} is not running (start time {row.where})',
            severity='warning',
        )
        return None

    def note_for(self, row: DashboardRow) -> str:
        if row.state is AgentState.WAITING and not row.message and row.record:
            return 'no hook yet: answer its startup dialog (enter jumps in)'
        if row.state is AgentState.UNKNOWN and not (row.record or row.job):
            return 'no state yet (hooks off? fleet hooks install)'
        return row.message

    def branch_cell(self, row: DashboardRow) -> Text:
        branch = self.branches.get(row.key) or (
            row.record.branch if row.record else None
        )
        return (
            Text(branch[:30], style='cyan')
            if branch is not None and branch
            else Text('-', style='dim')
        )

    def agents_mounted(self) -> bool:
        return bool(self.query('#agents-table'))

    def refresh_agents(self) -> None:
        if not self.agents_mounted():
            return
        selected = self.selected_row()
        self.rows = by_urgency(
            dashboard_rows(self.store, self.tmux, self.scan_processes()),
        )
        self.announce_state_changes()
        table = self.query_one('#agents-table', DataTable)
        table.clear()
        now = time.time()
        for row in self.rows:
            label, style = STATE_STYLE[row.state]
            if row.state is AgentState.UNKNOWN and not (row.record or row.job):
                label, style = '· no data', 'dim'
            pr = self.agent_prs.get(row.key)
            pr_cell = Text('-', style='dim')
            if pr:
                mark, mark_style = CHECKS_STYLE[pr.checks]
                pr_cell = Text(f'#{pr.number} ') + Text(mark, style=mark_style)
            table.add_row(
                Text(label, style=style),
                row.kind,
                Text(row.name, style='bold' if row.record else ''),
                Text(row.where, style='dim' if not row.target else ''),
                Text(
                    row.shell or '-',
                    style='yellow' if '▶' in row.shell else 'dim',
                ),
                self.branch_cell(row),
                format_diff(self.diffstats.get(row.key)),
                pr_cell,
                age_cell(row, now),
                Text(self.note_for(row).replace('\n', ' ')[:70]),
                key=row.key,
            )
        if selected:
            keys = [row.key for row in self.rows]
            if selected.key in keys:
                table.move_cursor(row=keys.index(selected.key))
        tabs = self.query_one('#tabs', TabbedContent)
        needs_you = sum(row.state in NEEDS_YOU for row in self.rows)
        tabs.get_tab('agents').label = f'Agents ({needs_you}/{len(self.rows)})'

    def announce_state_changes(self) -> None:
        for row in self.rows:
            before = self.last_states.get(row.key)
            stopped = before in CAN_STOP_ALONE and row.state in NEEDS_YOU
            failed = (
                row.state is AgentState.FAILED
                and before is not None
                and before is not AgentState.FAILED
            )
            if stopped or failed:
                label, _ = STATE_STYLE[row.state]
                self.toast(
                    f'{row.name} ({row.where}): {label}',
                    title='agent needs you',
                )
                self.bell()
        self.last_states = {row.key: row.state for row in self.rows}
        self.announce_finished_commands()

    def announce_finished_commands(self) -> None:
        now = time.time()
        runs = {}
        for row in self.rows:
            before = self.shell_runs.get(row.key)
            if '▶' in row.shell:
                runs[row.key] = (
                    before
                    if before and before[0] == row.shell
                    else (row.shell, now)
                )
            if before and before[0] != row.shell:
                elapsed = now - before[1]
                if elapsed >= LONG_COMMAND_SECONDS:
                    command = before[0].replace('▶ ', '')
                    self.toast(
                        f'{row.name}: {command} finished after '
                        f'{relative_age(elapsed)}',
                        title='command done',
                    )
                    self.bell()
        self.shell_runs = runs

    def refresh_preview(self) -> None:
        if not self.agents_mounted() or self.active_tab() != 'agents':
            return
        row = self.selected_row()
        preview = self.query_one('#preview', Static)
        shell = self.query_one('#shell-preview', Static)
        shell.display = bool(row and row.shell_target)
        if row and row.shell_target:
            self.capture_preview(row.shell_target, shell.size.height, shell)
        if row is None:
            preview.update(
                Text(
                    'No agents. Press n (or ctrl+p) to start one.',
                    style='dim',
                ),
            )
        elif row.job:
            preview.update(Text(job_preview(row)))
        elif not row.target:
            preview.update(
                Text(
                    f'{row.where} session in {row.cwd}: no tmux pane to show.',
                    style='dim',
                ),
            )
        else:
            self.capture_preview(row.target, preview.size.height, preview)

    @work(thread=True)
    def capture_preview(self, target: str, height: int, view: Static) -> None:
        """Only as many lines as fit, so the newest output is what shows."""
        captured = self.tmux.capture(target, lines=max(height, 1))
        captured = '\n'.join(
            captured.rstrip('\n').splitlines()[-max(height, 1) :],
        )
        self.call_from_thread(
            view.update,
            Text.from_ansi(captured),
        )

    @work(thread=True, exclusive=True, group='slow')
    def refresh_slow(self) -> None:
        for row in list(self.rows):
            self.diffstats[row.key] = diff_stat(row.cwd, row.diff_base)
            self.branches[row.key] = current_branch(row.cwd)
            if row.cwd.is_dir():
                self.agent_prs[row.key] = agent_pr(row.cwd)

    @on(DataTable.RowSelected, '#agents-table')
    def jump_to_selected(self) -> None:
        row = self.pick_started_row()
        if row:
            self.jump(row)

    def jump(self, row: DashboardRow) -> None:
        if not row.target:
            self.toast(
                f'{row.name} ({row.where}) has no tmux pane to jump to',
                severity='warning',
            )
            return
        self.jump_to_target(row.target)

    def jump_to_target(self, target: str) -> None:
        command = self.tmux.jump_command(target)
        if 'switch-client' in command:
            subprocess.run(command, check=False)  # noqa: S603
            return
        with self.suspend():
            subprocess.run(command, check=False)  # noqa: S603

    def action_new(
        self,
        repo_dir: str = '',
        name: str = '',
        prompt: str = '',
    ) -> None:
        default_repo = repo_dir or str(Path.cwd())
        self.push_screen(
            NewAgentScreen(default_repo, default_agent_kind(), name, prompt),
            self.spawn_from_form,
        )

    def spawn_from_form(self, form: NewAgentForm | None) -> None:
        if form:
            self.spawn(
                form.kind,
                form.name,
                Path(form.repo_dir).expanduser(),
                form.base,
                form.prompt,
            )

    @work(thread=True)
    def spawn(
        self,
        kind: str,
        name: str,
        repo_dir: Path,
        base: str,
        prompt: str,
        *,
        split_here: bool = False,
        extra_args: Sequence[str] = (),
    ) -> None:
        request = SpawnRequest(
            kind=kind,
            name=name,
            repo_dir=repo_dir,
            base=base,
            prompt=prompt,
            extra_args=list(extra_args),
            binary=agent_binary(kind),
            hook_path=str(HOOK_PATH),
            session=fleet_session(),
            auto_trust=True,
            split_from=self.own_pane() if split_here else '',
        )
        try:
            record = spawn_agent(self.store, self.tmux, request)
        except (
            ValueError,
            FileExistsError,
            subprocess.CalledProcessError,
        ) as error:
            detail = getattr(error, 'stderr', '') or error
            self.call_from_thread(
                self.toast,
                f'could not start {name}: {detail}',
                severity='error',
            )
            return
        self.call_from_thread(
            self.toast,
            f'started {record.kind} agent {record.name}',
        )
        self.call_from_thread(self.refresh_agents)

    def action_send(self, key: str = '') -> None:
        row = self.pick_started_row(key)
        if row is None:
            return
        if not row.target:
            self.toast(
                f'{row.name} has no tmux pane to type into',
                severity='warning',
            )
            return

        def send(text: str | None) -> None:
            if text is None or not text:
                return
            try:
                self.tmux.send_text(row.target, text)
            except subprocess.CalledProcessError as error:
                self.toast(
                    f'could not send to {row.name}: {error.stderr or error}',
                    severity='error',
                )
                return
            self.toast(f'sent to {row.name}')

        self.push_screen(SendScreen(row.name), send)

    def action_diff(self, key: str = '') -> None:
        row = self.pick_started_row(key)
        if row is None:
            return
        try:
            merge_base = git(
                row.cwd,
                'merge-base',
                row.diff_base,
                'HEAD',
            ).strip()
        except (subprocess.CalledProcessError, OSError):
            self.toast(
                f'cannot diff {row.name}: {row.cwd} is not a git checkout',
                severity='error',
            )
            return
        diff_command = ['git', '-C', str(row.cwd), 'diff', merge_base]
        with self.suspend():
            subprocess.run(diff_command, check=False)  # noqa: S603

    def action_lazygit(self) -> None:
        row = self.pick_started_row()
        if row is None or shutil.which('lazygit') is None:
            return
        with self.suspend():
            subprocess.run(['lazygit', '-p', str(row.cwd)], check=False)  # noqa: S603, S607

    def action_browser(self) -> None:
        if self.active_tab() in REVIEW_TABS:
            review = self.selected_review()
            url = review.pr.url if review else ''
        else:
            row = self.selected_row()
            pr = self.agent_prs.get(row.key) if row else None
            url = pr.url if pr else ''
        if not url:
            self.toast('no PR here yet', severity='warning')
            return
        self.open_url_or_warn(url)

    def action_draft_pr(self) -> None:
        row = self.pick_started_row()
        if row is None:
            return
        if row.record is None:
            self.toast(
                f'{row.name} is not a fleet agent: no branch to ship',
                severity='warning',
            )
            return
        self.toast(f'shipping {row.name}: commit, push, draft PR…')
        self.ship_draft(row.record.name)

    @work(thread=True, group='ship')
    def ship_draft(self, name: str) -> None:
        record = self.store.load(name)
        try:
            url = open_draft_pr(
                Path(record.worktree),
                record.branch,
                record.base,
            )
        except (ValueError, subprocess.CalledProcessError, OSError) as error:
            detail = getattr(error, 'stderr', '') or error
            self.call_from_thread(
                self.toast,
                f'{name}: {detail}',
                severity='error',
                timeout=15,
            )
            return
        self.call_from_thread(self.toast, f'draft PR: {url}')
        self.open_url_or_warn(url)

    def action_stop(self, key: str = '') -> None:
        self.confirm_stop(key, cleanup=True)

    def action_stop_and_keep(self) -> None:
        self.confirm_stop('', cleanup=False)

    def confirm_stop(self, key: str, *, cleanup: bool) -> None:
        row = self.pick_row(key)
        if row is None:
            return
        if row.job:
            self.confirm_cancel(row)
            return
        record = row.record
        if record is None:
            self.toast(
                'fleet only stops agents it started; jump in and quit there',
                severity='warning',
            )
            return
        question = (
            f'Stop {record.name}? '
            f'Worktree and branch {record.branch} are kept.'
        )
        force = False
        if cleanup:
            try:
                warnings = unsaved_work_warnings(record)
            except subprocess.CalledProcessError as error:
                self.toast(
                    f'cannot check {record.name} for unsaved work: '
                    f'{error.stderr or error} (X stops it, keeps files)',
                    severity='error',
                )
                return
            force = bool(warnings)
            question = '\n'.join(
                [
                    f'Delete {record.name}?',
                    f'Removes worktree {literal(record.worktree)}',
                    f'and branch {record.branch}.',
                    *(f'[bold red]{warning}[/]' for warning in warnings),
                ],
            )

        def answer(yes: bool | None) -> None:  # noqa: FBT001  Textual callback
            if yes is not True:
                return
            try:
                kill_agent(
                    self.store,
                    self.tmux,
                    record,
                    remove_checkout=cleanup,
                    remove_branch=cleanup,
                    force=force,
                )
            except (ValueError, subprocess.CalledProcessError) as error:
                self.toast(
                    str(getattr(error, 'stderr', '') or error),
                    severity='error',
                )
                return
            verb = 'deleted' if cleanup else 'stopped'
            self.toast(f'{verb} {record.name}')
            self.refresh_agents()

        self.push_screen(ConfirmScreen(question), answer)

    def confirm_cancel(self, row: DashboardRow) -> None:
        def answer(yes: bool | None) -> None:  # noqa: FBT001  Textual callback
            if yes is True:
                self.cancel_waiting(row.name)

        question = (
            f'Cancel {row.name}?\nIt is {row.state.value} '
            f'(start time {row.where}). No files are touched.'
        )
        self.push_screen(ConfirmScreen(question), answer)

    @work(thread=True, group='cancel')
    def cancel_waiting(self, name: str) -> None:
        try:
            timer_gone = cancel_job(self.store, WindowsTimer(), name)
        except ValueError as error:
            self.call_from_thread(self.toast, str(error), severity='error')
            return
        self.call_from_thread(self.toast, f'cancelled {name}')
        if not timer_gone:
            self.call_from_thread(
                self.toast,
                f'the Windows timer of {name} could not be removed; '
                'it will find nothing to start',
                severity='warning',
            )
        self.call_from_thread(self.refresh_agents)

    # ---- reviews ---------------------------------------------------------

    def selected_review(self, tab: str = '') -> RankedReview | None:
        tab = tab or self.review_tab()
        table = self.query_one(f'#{tab}-table', DataTable)
        if table.row_count == 0 or table.cursor_row < 0:
            return None
        key = table.coordinate_to_cell_key(
            table.cursor_coordinate,
        ).row_key.value
        return next((r for r in self.ranked_by[tab] if r.pr.url == key), None)

    def refresh_radar(self) -> None:
        self.fetch_radar('reviews', self.fetch_prs)
        self.fetch_radar('mine', self.fetch_my_prs)

    @work(thread=True, group='radar')
    def fetch_radar(
        self,
        tab: str,
        fetch: Callable[[], list[radar.PullRequest]],
    ) -> None:
        try:
            prs = fetch()
        except (subprocess.CalledProcessError, ValueError, OSError) as error:
            self.call_from_thread(
                self.toast,
                f'radar ({REVIEW_TABS[tab]}): {error}',
                severity='error',
            )
            return
        self.prs[tab] = prs
        self.call_from_thread(self.render_reviews, tab)

    def rerank(self) -> None:
        for tab in REVIEW_TABS:
            self.render_reviews(tab)

    def render_reviews(self, tab: str) -> None:
        now = datetime.now(UTC)
        ranked = []
        for pr in self.prs[tab]:
            review = self.review_cache.get(pr)
            score = radar.score_pull_request(
                pr,
                now,
                review.risk if review else '',
            )
            ranked.append(RankedReview(pr=pr, score=score, review=review))
        selected = self.selected_review(tab)
        self.ranked_by[tab] = sorted(
            ranked,
            key=lambda r: r.score.score,
            reverse=True,
        )
        table = self.query_one(f'#{tab}-table', DataTable)
        table.clear()
        for row in self.ranked_by[tab]:
            reviewing = row.pr.url in self.reviewing
            why = ', '.join(row.score.reasons)
            if reviewing:
                why = '⟳ reviewing… ' + why
            elif row.review:
                why = f'{row.review.summary}  [{why}]'
            table.add_row(
                Text(
                    str(row.score.score),
                    style='bold' if row.score.score >= HIGH_SCORE else '',
                ),
                '✎' if row.pr.is_draft else '⚡' if row.score.quick else '',
                f'{row.pr.repo}#{row.pr.number}',
                Text(row.pr.title[:60]),
                Text(why[:120]),
                key=row.pr.url,
            )
        if selected:
            urls = [r.pr.url for r in self.ranked_by[tab]]
            if selected.pr.url in urls:
                table.move_cursor(row=urls.index(selected.pr.url))
        tabs = self.query_one('#tabs', TabbedContent)
        tabs.get_tab(
            tab,
        ).label = f'{REVIEW_TABS[tab]} ({len(self.ranked_by[tab])})'
        self.show_review_preview(tab)

    @on(DataTable.RowHighlighted, '#reviews-table, #mine-table')
    def review_highlighted(self, event: DataTable.RowHighlighted) -> None:
        self.show_review_preview(
            str(event.data_table.id).removesuffix('-table'),
        )

    def show_review_preview(self, tab: str) -> None:
        row = self.selected_review(tab)
        preview = self.query_one(f'#{tab}-preview', Markdown)
        if row is None:
            preview.update(
                '_No open review requests._'
                if tab == 'reviews'
                else '_You have no open PRs._',
            )
        elif row.review:
            preview.update(
                f'**{row.pr.title}** · {row.pr.author} · '
                f'{row.review.agent}\n\n' + review_markdown(row.review.text),
            )
        else:
            preview.update(
                f'**{row.pr.title}** · {row.pr.author}\n\n'
                f'Why: {", ".join(row.score.reasons) or "-"}\n\n'
                '_No pre-review yet. Press **r** to run one locally '
                '(nothing is posted)._',
            )

    @on(DataTable.RowSelected, '#reviews-table, #mine-table')
    def open_selected_review(self) -> None:
        self.action_browser()

    def review_kind(self) -> str:
        return review_agent_kind(None)

    def action_review(self) -> None:
        row = self.selected_review()
        if row:
            self.run_reviews([row.pr], own=self.review_tab() == 'mine')

    def action_review_all(self) -> None:
        tab = self.review_tab()
        self.run_reviews(
            [pr for pr in self.prs[tab] if self.review_cache.get(pr) is None],
            own=tab == 'mine',
        )

    @work(thread=True, group='reviews')
    def run_reviews(
        self,
        prs: list[radar.PullRequest],
        *,
        own: bool = False,
    ) -> None:
        kind = self.review_kind()
        for pr in prs:
            if pr.url in self.reviewing:
                continue
            self.reviewing.add(pr.url)
            self.call_from_thread(self.rerank)
            try:
                review = radar.run_review(
                    pr,
                    kind,
                    agent_binary(kind),
                    os.environ.get('FLEET_REVIEW_MODEL', ''),
                    own=own,
                )
            except (
                subprocess.CalledProcessError,
                subprocess.TimeoutExpired,
                OSError,
            ) as error:
                self.call_from_thread(
                    self.toast,
                    f'review of {pr.repo}#{pr.number} failed: {error}',
                    severity='error',
                )
            else:
                self.review_cache.put(pr, review)
                self.call_from_thread(
                    self.toast,
                    f'{pr.repo}#{pr.number}: {review.risk or "?"} risk',
                )
            finally:
                self.reviewing.discard(pr.url)
            self.call_from_thread(self.rerank)

    def action_deep_review(self, url: str = '') -> None:
        if not url:
            row = self.selected_review()
            url = row.pr.url if row else ''
        if not url:
            return
        owner, repo, number = parse_pr_url(url)
        prompt = DEEP_REVIEW_PROMPT.format(url=url, number=number)
        kind = self.review_kind()
        self.toast(f'🔍 starting {kind} review of {owner}/{repo}#{number}…')
        # Claude has no autopilot mode; it runs interactively.
        extra_args = ['--autopilot'] if kind == 'copilot' else []
        self.with_clone(
            f'{owner}/{repo}',
            lambda clone: self.spawn(
                kind,
                review_agent_name(url),
                clone,
                '',
                prompt,
                split_here=True,
                extra_args=extra_args,
            ),
        )

    def own_pane(self) -> str:
        """The dashboard's own pane, if it runs on fleet's tmux server."""
        pane = os.environ.get('TMUX_PANE', '')
        socket = tmux_socket_name(os.environ.get('TMUX', ''))
        return pane if pane and socket == self.tmux.socket_name else ''

    # ---- palette ---------------------------------------------------------

    def run_palette_entry(self, entry: PaletteEntry) -> None:
        handlers: dict[str, Callable[[], None]] = {
            'jump': lambda: self.jump_to_key(entry.target),
            'send': lambda: self.action_send(entry.target),
            'diff': lambda: self.action_diff(entry.target),
            'stop': lambda: self.action_stop(entry.target),
            'open-review': lambda: self.focus_review(entry.target),
            'deep-review': lambda: self.action_deep_review(entry.target),
            'browser': lambda: self.open_url_or_warn(entry.target),
            'open-url': lambda: self.open_url_or_warn(entry.target),
            'new': self.action_new,
            'new-agent': lambda: self.action_new(entry.target),
            'new-agent-remote': lambda: self.with_clone(
                entry.target,
                lambda clone: self.action_new(str(clone)),
            ),
            'jira-agent': lambda: self.agent_from_ticket(entry.target),
            'run': lambda: self.run_in_window(entry.target, entry.command),
            'refresh': self.action_refresh,
            'review-all': self.action_review_all,
        }
        handlers[entry.action]()

    def open_url_or_warn(self, url: str) -> None:
        try:
            open_url(url)
        except (OSError, ValueError) as error:
            self.toast(
                f'could not open {url}: {error} (set $BROWSER?)',
                severity='error',
            )

    def agent_from_ticket(self, key: str) -> None:
        ticket = next((t for t in self.work.tickets if t.key == key), None)
        if ticket is None:
            self.toast(
                f'{key} is no longer in your Jira list',
                severity='warning',
            )
            return
        self.action_new(
            name=jira.agent_name_for(ticket),
            prompt=jira.ticket_prompt(ticket),
        )

    def run_in_window(self, name: str, command: Sequence[str]) -> None:
        try:
            window_id = self.tmux.new_window(
                fleet_session(),
                name,
                Path.home(),
                {},
                command,
            )
        except subprocess.CalledProcessError as error:
            self.toast(
                f'could not open {name}: {error.stderr or error}',
                severity='error',
            )
            return
        self.jump_to_target(window_id)

    def with_clone(
        self,
        name_with_owner: str,
        then: Callable[[Path], object],
    ) -> None:
        clone = find_local_clone(
            find_repos(self.projects_dir),
            name_with_owner,
        )
        if clone:
            then(clone)
            return
        self.clone_repo(name_with_owner, then)

    @work(thread=True, group='clone')
    def clone_repo(
        self,
        name_with_owner: str,
        then: Callable[[Path], object],
    ) -> None:
        try:
            command, destination = clone_command(
                name_with_owner,
                self.projects_dir,
            )
        except ValueError as error:
            self.call_from_thread(self.toast, str(error), severity='error')
            return
        if destination.exists():
            self.call_from_thread(
                self.toast,
                f'{destination} exists but is not a clone of '
                f'{name_with_owner}',
                severity='error',
            )
            return
        self.call_from_thread(
            self.toast,
            f'cloning {name_with_owner} into {destination}…',
        )
        try:
            result = run_captured(command)
        except (OSError, subprocess.SubprocessError) as error:
            self.call_from_thread(
                self.toast,
                f'clone failed: {describe_error(error)}',
                severity='error',
            )
            return
        if result.returncode != 0:
            self.call_from_thread(
                self.toast,
                f'clone failed: {result.stderr.strip()[:300]}',
                severity='error',
            )
            return
        self.call_from_thread(then, destination)

    @work(thread=True, exclusive=True, group='work')
    def refresh_work(self) -> None:
        items, errors = load_work_items(
            self.work_env,
            default_state_dir(),
            self.work_fetchers,
        )
        self.work = items
        self.call_from_thread(self.show_work_summary)
        for error in errors:
            if error not in self.reported_work_errors:
                self.call_from_thread(self.toast, error, severity='warning')
        self.reported_work_errors = set(errors)

    def show_work_summary(self) -> None:
        self.sub_title = work_summary(self.work)

    def jump_to_key(self, key: str) -> None:
        row = self.pick_row(key)
        if row:
            self.jump(row)

    def focus_review(self, url: str) -> None:
        self.action_tab('reviews')
        urls = [r.pr.url for r in self.ranked]
        if url in urls:
            self.query_one('#reviews-table', DataTable).move_cursor(
                row=urls.index(url),
            )

    def action_refresh(self) -> None:
        self.refresh_agents()
        self.refresh_slow()
        self.refresh_radar()
        self.refresh_work()


def run_dashboard() -> int:
    FleetApp(default_store(), default_tmux()).run()
    return 0

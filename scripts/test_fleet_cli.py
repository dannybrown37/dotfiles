"""Tests for fleet.cli argument handling. Launching is in test_fleet_ops."""

import json
import runpy
import subprocess
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest

from fleet import VERSION, cli
from fleet.aws import Alarm, AwsProfile, LogGroup, ProfileAlarms
from fleet.github_org import OrgRepo
from fleet.jira import DEFAULT_JQL, JiraConfig, Ticket
from fleet.ops import SpawnRequest
from fleet.radar import ChecksState, PullRequest, Review
from fleet.store import AgentRecord, Store
from fleet.work import WorkItems

WORK_ENV = (
    'FLEET_GITHUB_ORGS',
    'FLEET_JIRA_URL',
    'FLEET_JIRA_EMAIL',
    'FLEET_JIRA_TOKEN',
    'FLEET_JIRA_PASS_ENTRY',
    'JIRA_URL',
    'JIRA_API_KEY',
    'FLEET_AWS_PROFILES',
    'FLEET_AWS_LOG_GROUPS',
    'AWS_PROFILE',
)


@pytest.fixture(autouse=True)
def isolated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('FLEET_STATE_DIR', str(tmp_path / 'state'))
    monkeypatch.setenv('FLEET_TMUX_SOCKET', 'fleet-cli-test-unused')
    monkeypatch.setattr('sys.stdin.isatty', lambda: False)
    monkeypatch.setattr('fleet.cli.scan_agent_processes', list)
    for name in WORK_ENV:
        monkeypatch.delenv(name, raising=False)


def test_version_needs_no_state(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli.main(['--version'])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.strip() == f'fleet {VERSION}'


def test_bare_run_off_tty_prints_help(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main([]) == 0
    assert 'usage: fleet' in capsys.readouterr().out


def test_new_without_name_off_tty_names_the_argument(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(['new']) == 2  # noqa: PLR2004
    assert 'NAME' in capsys.readouterr().err


@pytest.mark.parametrize(
    ('argv', 'expected_fleet', 'expected_agent'),
    [
        (['new', 'x'], ['new', 'x'], []),
        (
            ['new', 'x', '--', '--model', 'opus'],
            ['new', 'x'],
            ['--model', 'opus'],
        ),
        (['ls', '--', 'a', '--', 'b'], ['ls'], ['a', '--', 'b']),
    ],
)
def test_split_agent_args(
    argv: list[str],
    expected_fleet: list[str],
    expected_agent: list[str],
) -> None:
    assert cli.split_agent_args(argv) == (expected_fleet, expected_agent)


def test_replay_command_quotes_values() -> None:
    line = cli.replay_command(
        name='fix-x',
        kind='copilot',
        repo_dir=Path('/my repo'),
        base='main',
        prompt="fix the 'thing' *now*",
        extra_args=['--model', 'auto'],
    )
    assert line == (
        "fleet new fix-x -a copilot -C '/my repo' -b main "
        "-p 'fix the '\"'\"'thing'\"'\"' *now*' -- --model auto"
    )


def test_ls_json_lists_records(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    Store(tmp_path / 'state').save(
        AgentRecord(
            name='fix-x',
            kind='claude',
            repo='/r',
            worktree='/w',
            branch='fix-x',
            base='main',
            prompt='p',
            created_at=1.0,
            window_id='@99',
        ),
    )
    assert cli.main(['ls', '--json']) == 0
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]['name'] == 'fix-x'
    assert rows[0]['state'] == 'gone'
    assert rows[0]['managed'] is True


def save_agent(
    tmp_path: Path,
    name: str = 'fix-x',
    launch_id: str = 'L1',
) -> None:
    Store(tmp_path / 'state').save(
        AgentRecord(
            name=name,
            kind='claude',
            repo='/r',
            worktree='/w',
            branch=name,
            base='main',
            prompt='p',
            created_at=1.0,
            window_id='@99',
            launch_id=launch_id,
        ),
    )


def test_ls_json_without_steps_has_null_steps(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    save_agent(tmp_path)
    assert cli.main(['ls', '--json']) == 0
    assert json.loads(capsys.readouterr().out)[0]['steps'] is None


@pytest.mark.parametrize(
    ('argv', 'expected'),
    [
        (
            ['2', '5', 'writing', 'tests'],
            {'done': 2, 'total': 5, 'note': 'writing tests'},
        ),
        (['0', '4'], {'done': 0, 'total': 4, 'note': ''}),
        (['7', '4', 'over'], {'done': 4, 'total': 4, 'note': 'over'}),
    ],
)
def test_step_from_agent_env_shows_in_ls_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    expected: dict[str, object],
) -> None:
    save_agent(tmp_path)
    monkeypatch.setenv('FLEET_AGENT', 'fix-x')
    monkeypatch.setenv('FLEET_LAUNCH_ID', 'L1')
    assert cli.main(['step', *argv]) == 0
    capsys.readouterr()
    assert cli.main(['ls', '--json']) == 0
    assert json.loads(capsys.readouterr().out)[0]['steps'] == expected


def test_step_with_name_uses_the_records_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    save_agent(tmp_path, launch_id='L9')
    monkeypatch.delenv('FLEET_AGENT', raising=False)
    monkeypatch.delenv('FLEET_LAUNCH_ID', raising=False)
    assert cli.main(['step', '1', '3', '--name', 'fix-x']) == 0
    capsys.readouterr()
    assert cli.main(['ls', '--json']) == 0
    steps = json.loads(capsys.readouterr().out)[0]['steps']
    assert steps == {'done': 1, 'total': 3, 'note': ''}


@pytest.mark.parametrize(
    ('argv', 'env', 'message'),
    [
        (['1', '3'], {}, 'not a fleet agent'),
        (['1', '0'], {'FLEET_AGENT': 'fix-x'}, 'TOTAL must be at least 1'),
        (['-1', '3'], {'FLEET_AGENT': 'fix-x'}, 'DONE must be 0 or more'),
        (['1', '3'], {'FLEET_AGENT': 'nobody'}, "no agent named 'nobody'"),
    ],
)
def test_step_errors_are_clean(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    argv: list[str],
    env: dict[str, str],
    message: str,
) -> None:
    save_agent(tmp_path)
    monkeypatch.delenv('FLEET_AGENT', raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert cli.main(['step', *argv]) == 1
    assert message in capsys.readouterr().err


def test_unknown_agent_name_is_a_clean_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(['send', 'nobody', 'hi']) == 1
    assert "no agent named 'nobody'" in capsys.readouterr().err


def test_new_rejects_bad_name_before_touching_git(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(['new', 'bad name', '-p', 'x']) == 1
    assert 'invalid agent name' in capsys.readouterr().err


# ---- work integrations ----------------------

TICKET = Ticket(
    key='ABC-7',
    summary='Fix login',
    status='To Do',
    issue_type='Bug',
    priority='High',
    url='https://tracker.example.test/browse/ABC-7',
    description='Users cannot log in.',
)
JIRA = JiraConfig(
    'https://tracker.example.test',
    'dc',
    '',
    'hush',
    DEFAULT_JQL,
)
PROD = AwsProfile('prod', 'us-east-1')


def test_work_status_needs_no_network(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_fetch(*_args: object) -> None:
        raise AssertionError

    monkeypatch.setattr('fleet.cli.load_work_items', no_fetch)
    monkeypatch.setenv('FLEET_JIRA_URL', 'https://tracker.example.test')
    monkeypatch.setenv('FLEET_JIRA_TOKEN', 'hush')
    assert cli.main(['work', '--status']) == 0
    out = capsys.readouterr().out
    assert 'jira: dc at https://tracker.example.test' in out
    assert 'github: off' in out
    assert 'hush' not in out


def test_work_lists_items_and_fails_on_errors(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    items = WorkItems(
        org_repos=(OrgRepo('acme/api', 'https://github.com/acme/api'),),
        tickets=(TICKET,),
        alarms=(
            ProfileAlarms(
                PROD,
                (Alarm('api-5xx', 'Threshold Crossed', '', PROD),),
                needs_login=False,
                error='',
            ),
        ),
    )
    monkeypatch.setattr(
        'fleet.cli.load_work_items',
        lambda *_args: (items, ['aws dev: AccessDenied']),
    )
    assert cli.main(['work']) == 1
    captured = capsys.readouterr()
    assert 'ABC-7' in captured.out
    assert 'api-5xx' in captured.out
    assert '1 repos' in captured.out
    assert 'aws dev: AccessDenied' in captured.err


def test_work_json(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    items = WorkItems(tickets=(TICKET,))
    monkeypatch.setattr(
        'fleet.cli.load_work_items',
        lambda *_args: (items, []),
    )
    assert cli.main(['work', '--json']) == 0
    data = json.loads(capsys.readouterr().out)
    assert data['tickets'][0]['key'] == 'ABC-7'
    assert data['errors'] == []


def test_new_from_jira_ticket_derives_name_and_prompt(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    requests: list[SpawnRequest] = []

    def fake_spawn(
        _store: object,
        _tmux: object,
        request: SpawnRequest,
    ) -> AgentRecord:
        requests.append(request)
        return AgentRecord(
            name=request.name,
            kind=request.kind,
            repo=str(request.repo_dir),
            worktree='/w',
            branch=request.name,
            base='main',
            prompt=request.prompt,
            created_at=1.0,
            window_id='@1',
        )

    monkeypatch.setattr('fleet.cli.spawn_agent', fake_spawn)
    monkeypatch.setattr('fleet.cli.jira.jira_config', lambda: JIRA)
    monkeypatch.setattr(
        'fleet.cli.jira.fetch_ticket',
        lambda _config, key: TICKET if key == 'ABC-7' else None,
    )
    assert cli.main(['new', '--jira', 'ABC-7', '-C', str(tmp_path)]) == 0
    assert requests[0].name == 'abc-7-fix-login'
    assert 'Users cannot log in.' in requests[0].prompt


def test_new_from_jira_without_config_is_a_clean_error(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr('fleet.cli.jira.jira_config', lambda: None)
    assert cli.main(['new', '--jira', 'ABC-7']) == 1
    assert 'FLEET_JIRA_URL' in capsys.readouterr().err


def test_new_jira_without_key_off_tty_lists_your_tickets(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr('fleet.cli.jira.jira_config', lambda: JIRA)
    monkeypatch.setattr('fleet.cli.jira.fetch_assigned', lambda _c: [TICKET])
    assert cli.main(['new', 'x', '--jira']) == 1
    err = capsys.readouterr().err
    assert 'missing KEY' in err
    assert 'ABC-7' in err


def test_pick_ticket_uses_fzf_choice(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr('sys.stdin.isatty', lambda: True)
    monkeypatch.setattr('fleet.cli.shutil.which', lambda _name: '/usr/bin/fzf')
    shown: list[str] = []

    def fake_fzf(
        command: list[str],
        **kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        shown.append(str(kwargs['input']))
        return subprocess.CompletedProcess(
            command,
            0,
            'ABC-7\tFix login\n',
            '',
        )

    monkeypatch.setattr('fleet.cli.subprocess.run', fake_fzf)
    assert cli.pick_ticket([TICKET]) == TICKET
    assert shown == ['ABC-7\tTo Do\tFix login']


def test_picked_ticket_echoes_the_replay_command(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    def fake_spawn(
        _store: object,
        _tmux: object,
        request: SpawnRequest,
    ) -> AgentRecord:
        return AgentRecord(
            name=request.name,
            kind=request.kind,
            repo=str(request.repo_dir),
            worktree='/w',
            branch=request.name,
            base='main',
            prompt='',
            created_at=1.0,
            window_id='@1',
        )

    monkeypatch.setattr('fleet.cli.spawn_agent', fake_spawn)
    monkeypatch.setattr('fleet.cli.jira.jira_config', lambda: JIRA)
    monkeypatch.setattr('fleet.cli.jira.fetch_assigned', lambda _c: [TICKET])
    monkeypatch.setattr('fleet.cli.pick_ticket', lambda tickets: tickets[0])
    assert (
        cli.main(['new', '--jira', '-C', str(tmp_path), '-a', 'claude']) == 0
    )
    out = capsys.readouterr().out
    assert (
        f'fleet new abc-7-fix-login --jira ABC-7 -a claude -C {tmp_path}'
        in out
    )


def test_new_autopilot_wraps_the_task_and_flags_the_request(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    requests: list[SpawnRequest] = []

    def fake_spawn(
        _store: object,
        _tmux: object,
        request: SpawnRequest,
    ) -> AgentRecord:
        requests.append(request)
        return AgentRecord(
            name=request.name,
            kind=request.kind,
            repo=str(request.repo_dir),
            worktree='/w',
            branch=request.name,
            base='main',
            prompt=request.prompt,
            created_at=1.0,
            window_id='@1',
        )

    monkeypatch.setattr('fleet.cli.spawn_agent', fake_spawn)
    argv = ['new', 'fix-x', '--autopilot', '-p', 'do it', '-C', str(tmp_path)]
    assert cli.main(argv) == 0
    assert requests[0].autopilot is True
    assert requests[0].prompt.startswith('do it')
    assert '.fleet/plan.md' in requests[0].prompt
    assert 'fleet pr fix-x' in capsys.readouterr().out


def test_new_autopilot_needs_a_task(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    argv = ['new', 'fix-x', '--autopilot', '-p', '', '-C', str(tmp_path)]
    assert cli.main(argv) == 1
    assert 'needs a task' in capsys.readouterr().err


def test_pr_opens_draft_for_the_agent_worktree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    Store(tmp_path / 'state').save(
        AgentRecord(
            name='fix-x',
            kind='claude',
            repo='/r',
            worktree='/w',
            branch='fix-x',
            base='main',
            prompt='p',
            created_at=1.0,
            window_id='@99',
        ),
    )
    calls: list[tuple[Path, str, str]] = []

    def fake_open(worktree: Path, branch: str, base: str) -> str:
        calls.append((worktree, branch, base))
        return 'https://github.example.test/o/r/pull/7'

    monkeypatch.setattr('fleet.cli.open_draft_pr', fake_open)
    assert cli.main(['pr', 'fix-x']) == 0
    assert calls == [(Path('/w'), 'fix-x', 'main')]
    assert 'pull/7' in capsys.readouterr().out


def test_work_shows_mentions_in_text_and_json(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        'fleet.cli.load_work_items',
        lambda *_args: (WorkItems(mentions=(TICKET,)), []),
    )
    assert cli.main(['work']) == 0
    assert '💬 ABC-7' in capsys.readouterr().out
    assert cli.main(['work', '--json']) == 0
    assert json.loads(capsys.readouterr().out)['mentions'][0]['key'] == 'ABC-7'


@pytest.fixture
def hook_homes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / 'home'
    source = tmp_path / 'fleet.json'
    source.write_text('{}')
    monkeypatch.setattr(
        'fleet.cli.CLAUDE_SETTINGS',
        home / '.claude' / 'settings.json',
    )
    monkeypatch.setattr(
        'fleet.cli.COPILOT_HOOK_LINK',
        home / '.copilot' / 'hooks' / 'fleet.json',
    )
    monkeypatch.setattr('fleet.cli.COPILOT_HOOK_FILE', source)
    monkeypatch.setattr('fleet.cli.HOOK_PATH', tmp_path / 'fleet-hook.sh')
    return home


def run_hooks(action: str, capsys: pytest.CaptureFixture[str]) -> list[str]:
    """Per-agent verbs, then the status lines, of one `fleet hooks` run."""
    assert cli.main(['hooks', action]) == 0
    lines = capsys.readouterr().out.splitlines()
    return [line.split(':')[0] for line in lines[:2]] + lines[2:]


def test_hooks_install_then_uninstall(
    hook_homes: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (hook_homes / '.claude').mkdir(parents=True)
    (hook_homes / '.copilot').mkdir()

    assert run_hooks('install', capsys) == [
        'installed',
        'installed',
        'claude hooks:  on',
        'copilot hooks: on',
    ]
    assert run_hooks('install', capsys)[:2] == ['already installed'] * 2
    assert run_hooks('uninstall', capsys) == [
        'removed',
        'removed',
        'claude hooks:  off',
        'copilot hooks: off',
    ]


def test_hooks_install_skips_agents_that_are_not_set_up(
    hook_homes: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert run_hooks('install', capsys) == [
        'skipped',
        'skipped',
        'claude hooks:  off',
        'copilot hooks: off',
    ]
    assert not hook_homes.exists()


def test_ls_text_shows_agents_and_how_to_turn_hooks_on(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr('fleet.cli.claude_hooks_installed', lambda: False)
    monkeypatch.setattr('fleet.cli.copilot_hooks_installed', lambda: False)
    save_agent(tmp_path)
    assert cli.main(['ls']) == 0
    shown = capsys.readouterr()
    assert shown.out.split()[:3] == ['gone', 'claude', 'fix-x']
    assert 'fleet hooks install' in shown.err


def test_ls_text_without_agents_says_how_to_start_one(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(['ls']) == 0
    assert 'fleet new NAME' in capsys.readouterr().out


class RecordingTmux:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.killed: list[str] = []

    def send_text(self, window_id: str, text: str) -> None:
        self.sent.append((window_id, text))

    def kill_window(self, window_id: str) -> None:
        self.killed.append(window_id)

    def attach_command(self, window_id: str) -> list[str]:
        return ['attach', window_id]


@pytest.fixture
def tmux(monkeypatch: pytest.MonkeyPatch) -> RecordingTmux:
    recording = RecordingTmux()
    monkeypatch.setattr('fleet.cli.default_tmux', lambda: recording)
    return recording


def test_send_joins_the_words_into_one_message(
    tmp_path: Path,
    tmux: RecordingTmux,
) -> None:
    save_agent(tmp_path)
    assert cli.main(['send', 'fix-x', 'run', 'the', 'tests']) == 0
    assert tmux.sent == [('@99', 'run the tests')]


def test_send_without_text_off_tty_sends_nothing(
    tmp_path: Path,
    tmux: RecordingTmux,
    capsys: pytest.CaptureFixture[str],
) -> None:
    save_agent(tmp_path)
    assert cli.main(['send', 'fix-x']) == 1
    assert 'missing TEXT' in capsys.readouterr().err
    assert tmux.sent == []


def test_rm_stops_the_agent_and_keeps_its_worktree(
    tmp_path: Path,
    tmux: RecordingTmux,
    capsys: pytest.CaptureFixture[str],
) -> None:
    save_agent(tmp_path)
    assert cli.main(['rm', 'fix-x']) == 0
    assert tmux.killed == ['@99']
    assert Store(tmp_path / 'state').list_records() == []
    assert 'worktree kept: /w' in capsys.readouterr().out


@pytest.mark.parametrize('exit_code', [0, 1])
def test_attach_opens_the_window_and_returns_its_exit_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmux: RecordingTmux,
    exit_code: int,
) -> None:
    save_agent(tmp_path)
    ran: list[Sequence[str]] = []

    def fake_run(command: Sequence[str]) -> int:
        ran.append(command)
        return exit_code

    monkeypatch.setattr('fleet.cli.run_interactive', fake_run)
    assert cli.main(['attach', 'fix-x']) == exit_code
    assert ran == [tmux.attach_command('@99')]


@pytest.mark.parametrize(
    ('saved', 'expected'),
    [
        ([], 'no agents yet'),
        (['fix-x', 'fix-y'], 'missing NAME; agents: fix-x, fix-y'),
    ],
)
def test_missing_agent_name_off_tty_lists_the_agents(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    saved: list[str],
    expected: str,
) -> None:
    for name in saved:
        save_agent(tmp_path, name)
    assert cli.main(['attach']) == 1
    assert expected in capsys.readouterr().err


@pytest.fixture
def fzf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Two agents and a fake fzf; its stdin lands in the returned file."""
    save_agent(tmp_path, 'fix-x')
    save_agent(tmp_path, 'fix-y')
    offered = tmp_path / 'offered'
    binary = tmp_path / 'fzf'
    binary.write_text(
        '#!/usr/bin/env bash\n'
        f"cat > '{offered}'\n"
        'printf "%s" "$FZF_PICKS"\n',
    )
    binary.chmod(0o755)
    monkeypatch.setenv('PATH', str(tmp_path), prepend=':')
    monkeypatch.setattr('sys.stdin.isatty', lambda: True)
    return offered


def test_pick_agent_name_uses_the_fzf_choice(
    fzf: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('FZF_PICKS', 'fix-y')
    assert cli.pick_agent_name('NAME') == 'fix-y'
    assert fzf.read_text() == 'fix-x\nfix-y'


@pytest.mark.usefixtures('fzf')
def test_pick_agent_name_fails_when_fzf_is_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('FZF_PICKS', '')
    with pytest.raises(ValueError, match='no agent picked'):
        cli.pick_agent_name('NAME')


def make_pr(number: int, **overrides: object) -> PullRequest:
    fields: dict[str, object] = {
        'repo': 'acme/api',
        'number': number,
        'title': f'PR {number}',
        'author': 'sam',
        'is_bot': False,
        'url': f'https://github.example.test/acme/api/pull/{number}',
        'is_draft': False,
        'created_at': datetime.now(UTC),
        'additions': 1,
        'deletions': 0,
        'files': ('docs/a.md',),
        'head_sha': f'{number}' * 12,
        'checks': ChecksState.PASSING,
    }
    fields.update(overrides)
    return PullRequest(**fields)  # type: ignore[arg-type]


@pytest.fixture
def review_requests(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Two PRs wait on you. Returns the numbers the reviewer was run on."""
    prs = [make_pr(1), make_pr(2, files=('infra/main.tf',))]
    reviewed: list[int] = []

    def fake_review(
        pr: PullRequest,
        kind: str,
        _binary: str,
        _model: str,
    ) -> Review:
        reviewed.append(pr.number)
        text = f'RISK: low\nSUMMARY: looked at {pr.number}'
        return Review(text=text, agent=kind)

    monkeypatch.setattr('fleet.cli.radar.fetch_review_requests', lambda: prs)
    monkeypatch.setattr('fleet.cli.radar.run_review', fake_review)
    return reviewed


def test_radar_lists_the_riskier_pr_first(
    review_requests: list[int],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(['radar']) == 0
    out = capsys.readouterr().out
    assert out.index('acme/api#2') < out.index('acme/api#1')
    assert 'fleet radar --review' in out
    assert review_requests == []


def test_radar_review_runs_once_per_pr_then_reads_the_cache(
    review_requests: list[int],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(['radar', '--review', '-a', 'claude']) == 0
    assert 'looked at 1' in capsys.readouterr().out
    assert cli.main(['radar', '--review', '--json']) == 0
    rows = json.loads(capsys.readouterr().out)
    assert review_requests == [1, 2]
    assert [row['summary'] for row in rows] == ['looked at 2', 'looked at 1']
    assert all(Path(row['review_path']).is_file() for row in rows)


def test_radar_without_requests_says_so(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr('fleet.cli.radar.fetch_review_requests', list)
    assert cli.main(['radar']) == 0
    assert 'no open review requests' in capsys.readouterr().out


def test_python_dash_m_fleet_runs_the_cli(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr('sys.argv', ['fleet', 'send', 'nobody', 'hi'])
    with pytest.raises(SystemExit) as exit_info:
        runpy.run_module('fleet', run_name='__main__')
    assert exit_info.value.code == 1
    assert "no agent named 'nobody'" in capsys.readouterr().err


def test_bare_run_on_a_tty_opens_the_dashboard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr('sys.stdin.isatty', lambda: True)
    monkeypatch.setattr('sys.stdout.isatty', lambda: True)
    monkeypatch.setattr('fleet.tui.run_dashboard', lambda: 7)
    assert cli.main([]) == 7  # noqa: PLR2004


@pytest.fixture
def answers(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What the user types at each prompt, in order."""
    typed: list[str] = []
    monkeypatch.setattr('sys.stdin.isatty', lambda: True)
    monkeypatch.setattr('builtins.input', lambda _text: typed.pop(0))
    return typed


@pytest.fixture
def spawned(monkeypatch: pytest.MonkeyPatch) -> list[SpawnRequest]:
    requests: list[SpawnRequest] = []

    def fake_spawn(
        _store: object,
        _tmux: object,
        request: SpawnRequest,
    ) -> AgentRecord:
        requests.append(request)
        return AgentRecord(
            name=request.name,
            kind=request.kind,
            repo=str(request.repo_dir),
            worktree='/w',
            branch=request.name,
            base='main',
            prompt=request.prompt,
            created_at=1.0,
            window_id='@1',
        )

    monkeypatch.setattr('fleet.cli.spawn_agent', fake_spawn)
    return requests


def test_new_asks_for_name_and_task_then_prints_the_replay(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    answers: list[str],
    spawned: list[SpawnRequest],
) -> None:
    answers += [' fix-x ', ' fix the login ']
    argv = ['new', '-C', str(tmp_path), '-a', 'claude', '--', '--model', 'x']
    assert cli.main(argv) == 0
    [request] = spawned
    assert (request.name, request.prompt) == ('fix-x', 'fix the login')
    assert request.extra_args == ['--model', 'x']
    assert (
        f"fleet new fix-x -a claude -C {tmp_path} -b main -p 'fix the login'"
        ' -- --model x'
    ) in capsys.readouterr().out


def test_new_reads_the_task_from_a_pipe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    spawned: list[SpawnRequest],
) -> None:
    monkeypatch.setattr('sys.stdin.read', lambda: 'piped task\n')
    assert cli.main(['new', 'fix-x', '-C', str(tmp_path)]) == 0
    assert spawned[0].prompt == 'piped task'
    assert 'Run again with' not in capsys.readouterr().out


def test_send_asks_for_the_message_on_a_tty(
    tmp_path: Path,
    tmux: RecordingTmux,
    answers: list[str],
) -> None:
    save_agent(tmp_path)
    answers.append('carry on')
    assert cli.main(['send', 'fix-x']) == 0
    assert tmux.sent == [('@99', 'carry on')]


def test_send_to_a_closed_window_shows_the_tmux_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmux: RecordingTmux,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def closed(window_id: str, _text: str) -> None:
        raise subprocess.CalledProcessError(
            1,
            ['tmux', 'paste-buffer', '-t', window_id],
            stderr="can't find window: @99\n",
        )

    monkeypatch.setattr(tmux, 'send_text', closed)
    save_agent(tmp_path)
    assert cli.main(['send', 'fix-x', 'hi']) == 1
    assert capsys.readouterr().err == (
        'fleet: error: tmux paste-buffer -t @99 failed: '
        "can't find window: @99\n"
    )


def test_rm_branch_says_what_it_removed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmux: RecordingTmux,
    capsys: pytest.CaptureFixture[str],
) -> None:
    deleted: list[tuple[Path, str]] = []
    monkeypatch.setattr('fleet.ops.unpushed_commits', lambda _r, _b: 0)
    monkeypatch.setattr(
        'fleet.ops.delete_branch',
        lambda root, branch: deleted.append((root, branch)),
    )
    save_agent(tmp_path)
    assert cli.main(['rm', 'fix-x', '--branch']) == 0
    assert tmux.killed == ['@99']
    assert deleted == [(Path('/r'), 'fix-x')]
    out = capsys.readouterr().out
    assert out == "removed agent 'fix-x', its worktree and branch\n"


def test_cockpit_opens_the_dashboard_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class CockpitTmux:
        def panes(self) -> dict[str, object]:
            return {}

        def new_window(
            self,
            session: str,
            name: str,
            _cwd: Path,
            _env: dict[str, str],
            command: Sequence[str],
        ) -> str:
            opened.append((session, name, Path(command[0]).name))
            return '@5'

        def jump_command(self, target: str) -> list[str]:
            return ['jump', target]

    opened: list[tuple[str, str, str]] = []
    ran: list[Sequence[str]] = []

    def fake_run(command: Sequence[str]) -> int:
        ran.append(command)
        return 3

    monkeypatch.delenv('FLEET_SESSION', raising=False)
    monkeypatch.setattr('fleet.cli.default_tmux', CockpitTmux)
    monkeypatch.setattr('fleet.cli.run_interactive', fake_run)
    assert cli.main(['cockpit']) == 3  # noqa: PLR2004
    assert opened == [('fleet', 'dash', 'fleet.sh')]
    assert ran == [['jump', '@5']]


def test_work_shows_logins_quiet_profiles_and_log_groups(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dev = AwsProfile('dev', '')
    broken = AwsProfile('broken', '')
    items = WorkItems(
        alarms=(
            ProfileAlarms(dev, (), needs_login=True, error=''),
            ProfileAlarms(PROD, (), needs_login=False, error=''),
            ProfileAlarms(broken, (), needs_login=False, error='denied'),
        ),
        log_groups=(LogGroup('/aws/lambda/api', PROD),),
    )
    monkeypatch.setattr('fleet.cli.load_work_items', lambda *_: (items, []))
    assert cli.main(['work']) == 0
    assert capsys.readouterr().out.splitlines() == [
        '🔑 dev: login expired, run: aws sso login --profile dev',
        f'✓ {PROD.label}: no alarms firing',
        f'📜 /aws/lambda/api ({PROD.label})',
    ]


def test_pick_ticket_without_tickets_names_the_setting() -> None:
    with pytest.raises(ValueError, match='FLEET_JIRA_JQL'):
        cli.pick_ticket([])


@pytest.mark.usefixtures('fzf')
def test_pick_ticket_fails_when_fzf_is_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('FZF_PICKS', '')
    with pytest.raises(ValueError, match='no ticket picked'):
        cli.pick_ticket([TICKET])

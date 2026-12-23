"""Tests for scripts/fleet-hook.sh, the entry both agent CLIs call."""

import json
import os
import shutil
import subprocess
import time
from io import StringIO
from pathlib import Path

import pytest

from fleet import hook
from fleet.agents import AgentState
from fleet.store import Store, default_state_dir

HOOK = Path(__file__).parent / 'fleet-hook.sh'


def run_hook(
    args: list[str],
    stdin: str,
    env_overrides: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith('FLEET_')}
    return subprocess.run(  # noqa: S603
        [str(HOOK), *args],
        input=stdin,
        env={**env, **env_overrides},
        capture_output=True,
        text=True,
        check=False,
    )


def read_state(state_dir: Path, name: str) -> dict[str, object]:
    path = state_dir / 'agents' / f'{name}.state.json'
    data: object = json.loads(path.read_text())
    assert isinstance(data, dict)
    return {str(key): value for key, value in data.items()}


def test_hook_writes_state_for_fleet_agent(tmp_path: Path) -> None:
    result = run_hook(
        ['claude', 'Stop'],
        '{"session_id": "s"}',
        {'FLEET_AGENT': 'fix-x', 'FLEET_STATE_DIR': str(tmp_path)},
    )
    assert result.returncode == 0
    assert read_state(tmp_path, 'fix-x')['state'] == 'idle'


def test_hook_records_launch_id(tmp_path: Path) -> None:
    run_hook(
        ['claude', 'Stop'],
        '{}',
        {
            'FLEET_AGENT': 'fix-x',
            'FLEET_LAUNCH_ID': 'abc123',
            'FLEET_STATE_DIR': str(tmp_path),
        },
    )
    assert read_state(tmp_path, 'fix-x')['launch_id'] == 'abc123'


def test_hook_keeps_notification_message(tmp_path: Path) -> None:
    run_hook(
        ['claude', 'Notification'],
        json.dumps({'message': 'Claude needs permission to use Bash'}),
        {'FLEET_AGENT': 'fix-x', 'FLEET_STATE_DIR': str(tmp_path)},
    )
    state = read_state(tmp_path, 'fix-x')
    assert state['state'] == 'waiting'
    assert state['message'] == 'Claude needs permission to use Bash'


def test_hook_without_fleet_agent_writes_no_agent_state(
    tmp_path: Path,
) -> None:
    result = run_hook(
        ['copilot', 'agentStop'],
        '{}',
        {'FLEET_STATE_DIR': str(tmp_path)},
    )
    assert result.returncode == 0
    assert not (tmp_path / 'agents').exists()


@pytest.mark.parametrize(
    'stdin',
    ['not json', '', '[1, 2]'],
)
def test_hook_survives_bad_stdin(tmp_path: Path, stdin: str) -> None:
    result = run_hook(
        ['copilot', 'agentStop'],
        stdin,
        {'FLEET_AGENT': 'a', 'FLEET_STATE_DIR': str(tmp_path)},
    )
    assert result.returncode == 0
    assert read_state(tmp_path, 'a')['state'] == 'idle'


def test_hook_is_silent_on_stdout(tmp_path: Path) -> None:
    """Claude feeds UserPromptSubmit stdout to the model as context."""
    result = run_hook(
        ['claude', 'UserPromptSubmit'],
        '{"prompt": "hi"}',
        {'FLEET_AGENT': 'a', 'FLEET_STATE_DIR': str(tmp_path)},
    )
    assert result.stdout == ''
    assert result.stderr == ''


def test_hook_is_silent_without_python(tmp_path: Path) -> None:
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    (bin_dir / 'bash').symlink_to(shutil.which('bash') or '/bin/bash')
    result = run_hook(
        ['claude', 'Stop'],
        '{}',
        {
            'FLEET_AGENT': 'a',
            'FLEET_STATE_DIR': str(tmp_path),
            'PATH': str(bin_dir),
        },
    )
    assert (result.returncode, result.stdout, result.stderr) == (0, '', '')


@pytest.mark.parametrize('args', [[], ['claude'], ['claude', 'Stop', 'extra']])
def test_hook_is_silent_on_wrong_arguments(
    tmp_path: Path,
    args: list[str],
) -> None:
    result = run_hook(args, '{}', {'FLEET_STATE_DIR': str(tmp_path)})
    assert (result.returncode, result.stdout, result.stderr) == (0, '', '')


def test_hook_exits_zero_when_state_dir_unwritable(tmp_path: Path) -> None:
    blocker = tmp_path / 'file'
    blocker.write_text('')
    result = run_hook(
        ['claude', 'Stop'],
        '{}',
        {'FLEET_AGENT': 'a', 'FLEET_STATE_DIR': str(blocker / 'sub')},
    )
    assert result.returncode == 0


def test_hook_ignores_unmapped_event(tmp_path: Path) -> None:
    run_hook(
        ['claude', 'PreCompact'],
        '{}',
        {'FLEET_AGENT': 'a', 'FLEET_STATE_DIR': str(tmp_path)},
    )
    assert not (tmp_path / 'agents').exists()


AGENT_PID = 4242
AGENT_START = 99


@pytest.fixture
def agent_parent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        'fleet.hook.find_agent_ancestor',
        lambda _pid: (AGENT_PID, AGENT_START),
    )


@pytest.mark.usefixtures('agent_parent')
def test_handle_writes_session_state_for_any_agent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv('FLEET_AGENT', raising=False)
    monkeypatch.setenv('FLEET_STATE_DIR', str(tmp_path))
    hook.handle('claude', 'Notification', '{"message": "allow Bash?"}')
    live = Store(tmp_path).read_session(AGENT_PID, AGENT_START)
    assert live is not None
    assert (live.state, live.message) == (AgentState.WAITING, 'allow Bash?')
    assert not (tmp_path / 'agents').exists()


@pytest.mark.usefixtures('agent_parent')
@pytest.mark.parametrize(
    'message',
    ['say "hi"\nthen \\ leave', 'naïve café ✓', '\t\x07ctrl'],
)
def test_handle_writes_valid_json_for_awkward_messages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    message: str,
) -> None:
    monkeypatch.setenv('FLEET_AGENT', 'fix-x')
    monkeypatch.setenv('FLEET_STATE_DIR', str(tmp_path))
    hook.handle('copilot', 'notification', json.dumps({'message': message}))
    assert read_state(tmp_path, 'fix-x')['message'] == message
    live = Store(tmp_path).read_session(AGENT_PID, AGENT_START)
    assert live is not None
    assert live.message == message


@pytest.mark.usefixtures('agent_parent')
def test_handle_bad_fleet_name_still_records_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('FLEET_AGENT', '../escape')
    monkeypatch.setenv('FLEET_STATE_DIR', str(tmp_path))
    with pytest.raises(ValueError, match='agent name'):
        hook.handle('claude', 'Stop', '{}')
    assert Store(tmp_path).read_session(AGENT_PID, AGENT_START) is not None


def test_handle_without_agent_ancestor_writes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv('FLEET_AGENT', raising=False)
    monkeypatch.setenv('FLEET_STATE_DIR', str(tmp_path))
    monkeypatch.setattr('fleet.hook.find_agent_ancestor', lambda _pid: None)
    hook.handle('claude', 'Stop', '{}')
    assert list(tmp_path.iterdir()) == []


def test_hook_rejects_agent_name_with_path_traversal(tmp_path: Path) -> None:
    run_hook(
        ['claude', 'Stop'],
        '{}',
        {'FLEET_AGENT': '../escape', 'FLEET_STATE_DIR': str(tmp_path)},
    )
    assert not (tmp_path / 'escape.state.json').exists()
    assert not (tmp_path / 'agents').exists()


NTFY_ENV = {'FLEET_AUTOPILOT': '1', 'FLEET_NTFY_TOPIC': 'topic-x'}


@pytest.mark.parametrize(
    ('state', 'event', 'phrase'),
    [
        ('idle', 'Stop', 'your turn'),
        ('idle', 'agentStop', 'your turn'),
        ('waiting', 'Notification', 'needs you'),
        ('waiting', 'permissionRequest', 'needs you'),
    ],
)
def test_autopilot_agent_pings_ntfy_when_it_needs_you(
    state: str,
    event: str,
    phrase: str,
) -> None:
    [command] = hook.announce_commands('abc-1-fix', state, event, NTFY_ENV)
    assert command[0] == 'curl'
    assert command[-1] == 'https://ntfy.sh/topic-x'
    assert f'fleet: abc-1-fix {phrase}' in command


@pytest.mark.parametrize(
    ('state', 'event'),
    [
        ('working', 'PostToolUse'),
        ('idle', 'Notification'),
        ('idle', 'SessionStart'),
    ],
)
def test_no_ping_while_working_or_on_repeat_idle(
    state: str,
    event: str,
) -> None:
    assert hook.announce_commands('a', state, event, NTFY_ENV) == []


def test_personal_alert_topic_is_the_fallback() -> None:
    env = {'FLEET_AUTOPILOT': '1', 'PERSONAL_ALERT_TOPIC': 'mine'}
    [command] = hook.announce_commands('a', 'idle', 'Stop', env)
    assert command[-1] == 'https://ntfy.sh/mine'


@pytest.mark.parametrize(
    'env',
    [{'FLEET_NTFY_TOPIC': 'topic-x'}, {'FLEET_AUTOPILOT': '1'}],
)
def test_ntfy_needs_autopilot_and_a_topic(env: dict[str, str]) -> None:
    assert hook.announce_commands('a', 'idle', 'Stop', env) == []


def test_speak_says_the_name_with_spaces() -> None:
    [command] = hook.announce_commands(
        'abc-1_fix',
        'idle',
        'Stop',
        {'FLEET_SPEAK': '1'},
    )
    assert command[0] == 'powershell.exe'
    assert "Speak('abc 1 fix your turn')" in command[-1]


def test_speak_and_ntfy_together() -> None:
    env = {**NTFY_ENV, 'FLEET_SPEAK': '1'}
    commands = hook.announce_commands('a', 'idle', 'Stop', env)
    assert [c[0] for c in commands] == ['curl', 'powershell.exe']


def test_hook_still_exits_zero_when_announce_binary_is_missing(
    tmp_path: Path,
) -> None:
    result = run_hook(
        ['claude', 'Stop'],
        '{}',
        {
            'FLEET_AGENT': 'a',
            'FLEET_STATE_DIR': str(tmp_path),
            'FLEET_SPEAK': '1',
            'PATH': '/nonexistent:/usr/bin:/bin',
        },
    )
    assert result.returncode == 0
    assert read_state(tmp_path, 'a')['state'] == 'idle'


@pytest.fixture
def announcers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Fake curl and powershell.exe. Returns the log of what they were told."""
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    log = tmp_path / 'announced'
    for name in ('curl', 'powershell.exe'):
        script = bin_dir / name
        script.write_text(
            f'#!/usr/bin/env bash\nprintf "%s\\n" "${{0##*/}} $*" >> {log}\n',
        )
        script.chmod(0o755)
    monkeypatch.setenv('PATH', str(bin_dir), prepend=':')
    monkeypatch.setenv('FLEET_STATE_DIR', str(tmp_path / 'state'))
    monkeypatch.setenv('FLEET_AGENT', 'fix-x')
    monkeypatch.setenv('FLEET_AUTOPILOT', '1')
    monkeypatch.setenv('FLEET_NTFY_TOPIC', 'topic-x')
    monkeypatch.delenv('FLEET_SPEAK', raising=False)
    return log


def wait_for_lines(log: Path, count: int) -> list[str]:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        lines = log.read_text().splitlines() if log.exists() else []
        if len(lines) >= count:
            return lines
        time.sleep(0.02)
    msg = f'expected {count} announcements in {log}'
    raise AssertionError(msg)


@pytest.mark.usefixtures('agent_parent')
def test_handle_pings_once_when_the_turn_ends(announcers: Path) -> None:
    hook.handle('claude', 'PostToolUse', '{}')
    hook.handle('claude', 'Stop', '{}')
    [line] = wait_for_lines(announcers, 1)
    assert line.startswith('curl ')
    assert 'fleet: fix-x your turn https://ntfy.sh/topic-x' in line


@pytest.mark.usefixtures('agent_parent')
def test_missing_announcer_does_not_stop_the_next_one(
    announcers: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (announcers.parent / 'bin' / 'curl').unlink()
    only_fakes = announcers.parent / 'bin'
    (only_fakes / 'bash').symlink_to(shutil.which('bash') or '/bin/bash')
    monkeypatch.setenv('PATH', str(only_fakes))
    monkeypatch.setenv('FLEET_SPEAK', '1')
    hook.handle('claude', 'Stop', '{}')
    [line] = wait_for_lines(announcers, 1)
    assert line.startswith('powershell.exe ')
    assert 'fix x your turn' in line


@pytest.mark.usefixtures('agent_parent')
@pytest.mark.parametrize('payload', ['not json', '[1, 2]', ''])
def test_waiting_with_an_unreadable_payload_keeps_the_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    payload: str,
) -> None:
    monkeypatch.setenv('FLEET_STATE_DIR', str(tmp_path))
    monkeypatch.delenv('FLEET_AGENT', raising=False)
    hook.handle('claude', 'Notification', payload)
    live = Store(tmp_path).read_session(AGENT_PID, AGENT_START)
    assert live is not None
    assert (live.state, live.message) == (AgentState.WAITING, '')


@pytest.mark.parametrize(
    ('env', 'expected'),
    [
        ({'FLEET_STATE_DIR': '/s', 'XDG_STATE_HOME': '/x'}, '/s'),
        ({'XDG_STATE_HOME': '/x'}, '/x/fleet'),
        ({}, '/home/u/.local/state/fleet'),
    ],
)
def test_hook_and_dashboard_agree_on_the_state_dir(
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
    expected: str,
) -> None:
    for name in ('FLEET_STATE_DIR', 'XDG_STATE_HOME'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('HOME', '/home/u')
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert hook.state_dir() == expected
    assert default_state_dir({'HOME': '/home/u', **env}) == Path(expected)


@pytest.mark.usefixtures('agent_parent')
@pytest.mark.parametrize(
    ('argv', 'expected'),
    [
        (['claude', 'UserPromptSubmit'], AgentState.WORKING),
        (['claude'], None),
        (['claude', 'Stop', 'extra'], None),
    ],
)
def test_main_records_only_a_kind_and_an_event(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    expected: AgentState | None,
) -> None:
    monkeypatch.setenv('FLEET_STATE_DIR', str(tmp_path))
    monkeypatch.delenv('FLEET_AGENT', raising=False)
    monkeypatch.setattr('sys.argv', ['hook', *argv])
    monkeypatch.setattr('sys.stdin', StringIO('{}'))
    hook.main()
    live = Store(tmp_path).read_session(AGENT_PID, AGENT_START)
    assert (live.state if live else None) == expected

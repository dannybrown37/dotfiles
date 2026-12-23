"""Tests for fleet.browser: which command opens a URL."""

from pathlib import Path

import pytest

from fleet.browser import browser_command, open_url

URL = 'https://example.test/a?b=1&c=2'


@pytest.mark.parametrize(
    ('env', 'is_wsl', 'expected'),
    [
        ({}, False, ['xdg-open', URL]),
        ({}, True, ['explorer.exe', URL]),
        ({'BROWSER': 'firefox'}, True, ['firefox', URL]),
        ({'BROWSER': 'wslview --x'}, False, ['wslview', '--x', URL]),
        ({'BROWSER': '  '}, False, ['xdg-open', URL]),
    ],
)
def test_browser_command(
    env: dict[str, str],
    is_wsl: bool,  # noqa: FBT001
    expected: list[str],
) -> None:
    assert browser_command(URL, env, is_wsl=is_wsl) == expected


@pytest.mark.parametrize(
    'url',
    ['http://example.test', 'javascript:alert(1)', 'file:///etc/passwd', '-x'],
)
def test_browser_command_only_opens_https(url: str) -> None:
    with pytest.raises(ValueError, match='https'):
        browser_command(url, {}, is_wsl=False)


@pytest.mark.parametrize(
    ('release', 'program'),
    [
        ('6.18.0-microsoft-standard-WSL2', 'explorer.exe'),
        ('6.18.0-generic', 'xdg-open'),
    ],
)
def test_open_url_runs_the_browser_for_this_machine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    release: str,
    program: str,
) -> None:
    log = tmp_path / 'opened'
    for name in ('explorer.exe', 'xdg-open'):
        script = tmp_path / name
        script.write_text(
            f'#!/usr/bin/env bash\necho "${{0##*/}} $*" >> {log}\n',
        )
        script.chmod(0o755)
    monkeypatch.setenv('PATH', str(tmp_path), prepend=':')
    monkeypatch.delenv('BROWSER', raising=False)
    monkeypatch.setattr('fleet.browser.platform.release', lambda: release)
    open_url(URL)
    assert log.read_text() == f'{program} {URL}\n'

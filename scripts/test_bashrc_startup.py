"""Tests for what config/.bashrc runs on every shell start.

HOME is a temp dir holding copies of the tracked files, so no test reads the
real config/.secrets. PATH leaves out /usr/local/bin, like a machine that has
run `just _ci` and nothing else.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).parent.parent
SYSTEM_PATH = '/usr/bin:/bin'


@pytest.fixture
def home(tmp_path: Path) -> Path:
    dotfiles = tmp_path / 'projects' / 'dotfiles'
    (dotfiles / 'config').mkdir(parents=True)
    shutil.copytree(REPO / 'bin', dotfiles / 'bin')
    for name in ('.bash_aliases', '.bash_preexec_hooks'):
        shutil.copy(REPO / 'config' / name, dotfiles / 'config' / name)
    shutil.copy(REPO / 'config' / '.bashrc', tmp_path / '.bashrc')
    shutil.copy(REPO / 'config' / '.inputrc', tmp_path / '.inputrc')
    return tmp_path


def start_shell(
    home: Path,
    command: str,
    path: str = SYSTEM_PATH,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        ['/bin/bash', '-ic', command],
        env={
            'HOME': str(home),
            'PATH': path,
            'TERM': 'dumb',
            'USER': 'tester',
        },
        capture_output=True,
        text=True,
        check=True,
        stdin=subprocess.DEVNULL,
    )


def test_startup_never_calls_a_missing_command(home: Path) -> None:
    """On Ubuntu each miss runs the slow command-not-found lookup."""
    assert 'not found' not in start_shell(home, 'exit 0').stderr.lower()


def test_path_is_deduplicated_in_order(home: Path) -> None:
    path = f'{SYSTEM_PATH}:/opt/my tools:/usr/bin'
    result = start_shell(home, 'printf %s "$PATH"', path=path)

    assert result.stdout.split(':') == [
        f'{home}/go/bin',
        '/usr/local/go/bin',
        f'{home}/projects/dotfiles/bin',
        f'{home}/.local/bin',
        '/usr/bin',
        '/bin',
        '/opt/my tools',
    ]


def test_eza_colors_are_colon_separated(home: Path) -> None:
    colors = start_shell(home, 'printf %s "$EZA_COLORS"').stdout

    assert colors.startswith('package.json=30;47:pyproject.toml=30;47:')
    assert colors.endswith(':*secrets*=30;40;1')
    assert ' ' not in colors

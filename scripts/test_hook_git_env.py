"""Tests that run git must not reach the real repo from inside a git hook.

githooks/pre-push runs this suite, and git exports GIT_DIR (and friends) to
hooks. A test that copies os.environ would then commit to, reconfigure, or
add worktrees to the dotfiles clone instead of its tmp repo.
"""

import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__)


def local_env_vars() -> list[str]:
    return subprocess.run(
        ['git', 'rev-parse', '--local-env-vars'],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()


def test_no_repo_env_reaches_tests() -> None:
    assert [v for v in local_env_vars() if v in os.environ] == []


def test_repo_env_from_a_hook_is_cleared(tmp_path: Path) -> None:
    sentinel = tmp_path / 'real-repo'
    leaked = {
        'GIT_DIR': str(sentinel / '.git'),
        'GIT_WORK_TREE': str(sentinel),
        'GIT_INDEX_FILE': str(sentinel / '.git' / 'index'),
    }
    result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            '-m',
            'pytest',
            f'{HERE}::test_no_repo_env_reaches_tests',
            '-q',
            '-p',
            'no:cacheprovider',
            '-n',
            '0',
        ],
        env={**os.environ, **leaked},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr

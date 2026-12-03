"""Tests for scripts/git-sync.sh (the `git sync` alias).

Every clone gets a bare origin under tmp_path. `gh` is stubbed on PATH and
reads each repo's merged PRs from a file, so tests never hit GitHub.
"""

import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).parent.parent
SCRIPT = REPO / 'scripts' / 'git-sync.sh'
GITCONFIG = REPO / 'config' / '.gitconfig'
GH_STUB = """#!/usr/bin/env bash
cat "$GH_STUB_DIR/${PWD##*/}" 2>/dev/null || true
"""


class World:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.projects = tmp_path / 'projects'
        self.origins = tmp_path / 'origins'
        self.merged = tmp_path / 'merged'
        for d in (self.projects, self.origins, self.merged, tmp_path / 'bin'):
            d.mkdir()
        gh = tmp_path / 'bin' / 'gh'
        gh.write_text(GH_STUB)
        gh.chmod(0o755)
        self.env = {
            **os.environ,
            'PATH': f'{tmp_path / "bin"}:{os.environ["PATH"]}',
            'GH_STUB_DIR': str(self.merged),
            'GIT_CONFIG_GLOBAL': '/dev/null',
            'GIT_CONFIG_NOSYSTEM': '1',
            'GIT_AUTHOR_NAME': 't',
            'GIT_AUTHOR_EMAIL': 't@t',
            'GIT_COMMITTER_NAME': 't',
            'GIT_COMMITTER_EMAIL': 't@t',
        }

    def git(self, cwd: Path, *args: str) -> str:
        return subprocess.run(  # noqa: S603
            ['git', *args],  # noqa: S607
            cwd=cwd,
            env=self.env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    def clone(self, name: str) -> Path:
        return self.projects / name

    def origin(self, name: str) -> Path:
        return self.origins / f'{name}.git'

    def commit(self, repo: Path, message: str) -> None:
        self.git(repo, 'commit', '-q', '--allow-empty', '-m', message)

    def make_repo(self, name: str) -> Path:
        origin = str(self.origin(name))
        self.git(self.tmp, 'init', '-q', '--bare', '-b', 'main', origin)
        self.git(self.tmp, 'clone', '-q', origin, str(self.clone(name)))
        self.commit(self.clone(name), 'init')
        self.git(self.clone(name), 'push', '-q', 'origin', 'main')
        return self.clone(name)

    def land_upstream(self, name: str, message: str) -> None:
        up = self.tmp / f'up-{name}'
        self.git(self.tmp, 'clone', '-q', str(self.origin(name)), str(up))
        self.commit(up, message)
        self.git(up, 'push', '-q', 'origin', 'main')
        subprocess.run(['rm', '-rf', str(up)], check=True)  # noqa: S603, S607

    def squash_merge(self, name: str, branch: str) -> None:
        repo = self.clone(name)
        self.git(repo, 'push', '-q', '-u', 'origin', branch)
        self.land_upstream(name, f'squash {branch}')
        self.git(self.origin(name), 'branch', '-q', '-D', branch)
        tip = self.git(repo, 'rev-parse', branch)
        with (self.merged / name).open('a') as f:
            f.write(f'{branch} {tip}\n')

    def feature(self, name: str, branch: str) -> None:
        self.git(self.clone(name), 'switch', '-q', '-c', branch)
        self.commit(self.clone(name), f'work on {branch}')

    def synced(self, name: str) -> bool:
        local = self.git(self.clone(name), 'rev-parse', 'main')
        return local == self.git(self.origin(name), 'rev-parse', 'main')

    def has_branch(self, name: str, branch: str) -> bool:
        fmt = '--format=%(refname:short)'
        return branch in self.git(self.clone(name), 'branch', fmt).split()

    def current(self, name: str) -> str:
        return self.git(self.clone(name), 'branch', '--show-current')


@pytest.fixture(scope='module')
def world(tmp_path_factory: pytest.TempPathFactory) -> tuple[World, str]:
    w = World(tmp_path_factory.mktemp('sync'))

    w.make_repo('idle')

    w.make_repo('clean')
    w.land_upstream('clean', 'merged pr')

    w.make_repo('dirty')
    w.land_upstream('dirty', 'merged pr')
    (w.clone('dirty') / 'scratch').touch()

    w.make_repo('finished')
    w.feature('finished', 'feat')
    w.squash_merge('finished', 'feat')

    w.make_repo('finished-dirty')
    w.feature('finished-dirty', 'feat')
    w.squash_merge('finished-dirty', 'feat')
    (w.clone('finished-dirty') / 'scratch').touch()

    w.make_repo('amended')
    w.feature('amended', 'feat')
    w.squash_merge('amended', 'feat')
    w.commit(w.clone('amended'), 'after merge')

    w.make_repo('stale')
    w.feature('stale', 'old')
    w.squash_merge('stale', 'old')
    w.git(w.clone('stale'), 'switch', '-q', 'main')

    w.make_repo('elsewhere')
    w.feature('elsewhere', 'wip')
    w.land_upstream('elsewhere', 'merged pr')

    w.make_repo('diverged')
    w.commit(w.clone('diverged'), 'local only')
    w.land_upstream('diverged', 'merged pr')

    w.make_repo('in-worktree')
    w.feature('in-worktree', 'agent')
    w.git(w.clone('in-worktree'), 'switch', '-q', 'main')
    w.squash_merge('in-worktree', 'agent')
    wt = str(w.tmp / 'wt-agent')
    w.git(w.clone('in-worktree'), 'worktree', 'add', '-q', wt, 'agent')

    (w.projects / 'local-only').mkdir()
    w.git(w.projects / 'local-only', 'init', '-q', '-b', 'main')
    (w.projects / 'not-a-repo').mkdir()

    out = subprocess.run(  # noqa: S603
        [str(SCRIPT), str(w.projects)],
        env=w.env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return w, out


@pytest.mark.parametrize(
    ('repo', 'want'),
    [
        ('clean', True),
        ('dirty', False),
        ('finished', True),
        ('finished-dirty', True),
        ('elsewhere', True),
        ('diverged', False),
    ],
)
def test_main_fast_forwards_only_when_safe(
    world: tuple[World, str],
    repo: str,
    want: bool,  # noqa: FBT001
) -> None:
    w, _ = world
    assert w.synced(repo) is want


@pytest.mark.parametrize(
    ('repo', 'branch'),
    [
        ('finished', 'main'),
        ('finished-dirty', 'feat'),
        ('elsewhere', 'wip'),
    ],
)
def test_switches_off_a_merged_branch_only_when_clean(
    world: tuple[World, str],
    repo: str,
    branch: str,
) -> None:
    w, _ = world
    assert w.current(repo) == branch


@pytest.mark.parametrize(
    ('repo', 'branch', 'kept'),
    [
        ('finished', 'feat', False),
        ('stale', 'old', False),
        ('amended', 'feat', True),
        ('in-worktree', 'agent', True),
    ],
)
def test_deletes_merged_branches_but_keeps_new_work_and_worktrees(
    world: tuple[World, str],
    repo: str,
    branch: str,
    kept: bool,  # noqa: FBT001
) -> None:
    w, _ = world
    assert w.has_branch(repo, branch) is kept


@pytest.mark.parametrize(
    'line',
    [
        'dirty: skipped, uncommitted changes',
        'stale: main +1; deleted old',
        'diverged: main has diverged from origin',
        '1 repos up to date',
    ],
)
def test_reports(world: tuple[World, str], line: str) -> None:
    _, out = world
    assert line in out


def test_skips_repo_without_origin(world: tuple[World, str]) -> None:
    _, out = world
    assert 'local-only' not in out


def test_version() -> None:
    result = subprocess.run(  # noqa: S603
        [str(SCRIPT), '--version'],
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.startswith('git-sync ')


def test_git_alias_points_at_script() -> None:
    target = '${DOTFILES_DIR:-$HOME/projects/dotfiles}/scripts/git-sync.sh'
    assert f'sync = "!\\"{target}\\""' in GITCONFIG.read_text()

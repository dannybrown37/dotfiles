"""Tests for fleet.gc: a pure pick rule, the rest on throwaway repos."""

import os
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from fleet import cli
from fleet.gc import (
    Decision,
    MergedPr,
    WorktreeFacts,
    agent_using,
    find_merged_pr,
    find_worktrees,
    format_table,
    pick_action,
    prune,
    read_facts,
    remove,
    stderr_of,
)
from fleet.store import AgentRecord, Store

GIT_ENV = {
    'GIT_CONFIG_GLOBAL': '/dev/null',
    'GIT_AUTHOR_NAME': 't',
    'GIT_AUTHOR_EMAIL': 't@t',
    'GIT_COMMITTER_NAME': 't',
    'GIT_COMMITTER_EMAIL': 't@t',
}


@pytest.fixture(autouse=True)
def isolated_git(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for key, value in GIT_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv('FLEET_STATE_DIR', str(tmp_path / 'state'))


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603
        ['git', *args],  # noqa: S607
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, **GIT_ENV},
    ).stdout


SOME_PR = MergedPr(number=1, head_sha='a' * 40)
MERGED = WorktreeFacts(
    path=Path('/p/proj-worktrees/feat'),
    repo='proj',
    branch='feat',
    pr=12,
)


def facts(**overrides: object) -> WorktreeFacts:
    return replace(MERGED, **overrides)


@pytest.mark.parametrize(
    ('overrides', 'expected'),
    [
        ({}, Decision('remove', 'PR merged')),
        ({'branch': None}, Decision('skip', 'detached HEAD')),
        ({'dirty': True}, Decision('skip', 'uncommitted or untracked files')),
        (
            {'agent': 'feat (working)'},
            Decision('skip', 'agent feat (working)'),
        ),
        ({'pr': None}, Decision('skip', 'no merged PR')),
        (
            {'newer_commits': 1},
            Decision('skip', '1 commit newer than PR #12'),
        ),
        (
            {'newer_commits': 3},
            Decision('skip', '3 commits newer than PR #12'),
        ),
        (
            {'error': 'not a git worktree'},
            Decision('skip', 'not a git worktree'),
        ),
        (
            {'dirty': True, 'agent': 'x (idle)', 'pr': None},
            Decision('skip', 'agent x (idle)'),
        ),
        (
            {'dirty': True, 'pr': None},
            Decision('skip', 'uncommitted or untracked files'),
        ),
        (
            {'agent': 'x (idle)', 'pr': None},
            Decision('skip', 'agent x (idle)'),
        ),
    ],
)
def test_pick_action(overrides: dict[str, object], expected: Decision) -> None:
    assert pick_action(facts(**overrides)) == expected


@pytest.fixture
def projects(tmp_path: Path) -> Path:
    root = tmp_path / 'projects'
    repo = root / 'proj'
    repo.mkdir(parents=True)
    git(repo, 'init', '-q', '-b', 'main')
    (repo / 'a.txt').write_text('one\n')
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', 'init')
    git(repo, 'update-ref', 'refs/remotes/origin/main', 'main')
    return root


def add_worktree(projects: Path, branch: str) -> Path:
    path = projects / 'proj-worktrees' / branch
    git(projects / 'proj', 'worktree', 'add', '-q', '-b', branch, str(path))
    return path


def commit_file(path: Path, name: str) -> None:
    (path / name).write_text('x\n')
    git(path, 'add', '.')
    git(path, 'commit', '-qm', name)


def test_find_worktrees_lists_dirs_under_every_worktrees_folder(
    projects: Path,
) -> None:
    add_worktree(projects, 'b')
    add_worktree(projects, 'a')
    (projects / 'proj-worktrees' / 'stray.txt').write_text('')
    (projects / 'other').mkdir()
    assert [p.name for p in find_worktrees(projects)] == ['a', 'b']


def test_read_facts_clean_branch_looks_up_its_pr(projects: Path) -> None:
    path = add_worktree(projects, 'feat')
    lookups: list[tuple[str, str]] = []

    def merged_pr(repo: str, branch: str) -> MergedPr | None:
        lookups.append((repo, branch))
        return MergedPr(number=7, head_sha='a' * 40)

    got = read_facts(path, {}, merged_pr)
    assert got == WorktreeFacts(
        path=path,
        repo='proj',
        branch='feat',
        head=git(path, 'rev-parse', 'HEAD').strip(),
        pr=7,
        pr_head='a' * 40,
    )
    assert lookups == [('proj', 'feat')]


@pytest.mark.parametrize('dirt', ['untracked', 'modified'])
def test_read_facts_sees_dirty_worktrees(projects: Path, dirt: str) -> None:
    path = add_worktree(projects, 'feat')
    target = path / ('new.txt' if dirt == 'untracked' else 'a.txt')
    target.write_text('changed\n')
    assert read_facts(path, {}, lambda _r, _b: None).dirty


def test_read_facts_detached_head_skips_the_lookup(projects: Path) -> None:
    path = add_worktree(projects, 'feat')
    git(path, 'checkout', '-q', '--detach')

    def merged_pr(_repo: str, _branch: str) -> MergedPr | None:
        raise AssertionError

    got = read_facts(path, {}, merged_pr)
    assert got.branch is None
    assert pick_action(got).reason == 'detached HEAD'


def test_read_facts_plain_dir_is_not_a_worktree(projects: Path) -> None:
    path = projects / 'proj-worktrees' / 'junk'
    path.mkdir(parents=True)
    got = read_facts(path, {}, lambda _r, _b: SOME_PR)
    assert got.error == 'not a git worktree'


def test_read_facts_gh_failure_is_a_skip_reason(projects: Path) -> None:
    path = add_worktree(projects, 'feat')

    def merged_pr(_repo: str, _branch: str) -> MergedPr | None:
        raise subprocess.CalledProcessError(1, ['gh'], stderr='not found\n')

    got = read_facts(path, {}, merged_pr)
    assert pick_action(got) == Decision('skip', 'gh failed: not found')


@pytest.mark.parametrize(
    ('stderr', 'expected'),
    [
        ('warn\nlast line\n', 'last line'),
        ('', 'no output'),
        (None, 'no output'),
        ('x' * 80, 'x' * 69 + '…'),
    ],
)
def test_stderr_of_keeps_one_short_line(
    stderr: str | None,
    expected: str,
) -> None:
    failure = subprocess.CalledProcessError(1, ['gh'], stderr=stderr)
    assert stderr_of(failure) == expected


def test_read_facts_marks_agent_in_a_subdir(projects: Path) -> None:
    path = add_worktree(projects, 'feat')
    agents = {path / 'src': 'feat (working)'}
    got = read_facts(path, agents, lambda _r, _b: SOME_PR)
    assert got.agent == 'feat (working)'


@pytest.mark.parametrize(
    ('cwd', 'expected'),
    [
        ('/p/w/feat', 'a'),
        ('/p/w/feat/src', 'a'),
        ('/p/w/feat-2', ''),
        ('/p/w', ''),
    ],
)
def test_agent_using(cwd: str, expected: str) -> None:
    assert agent_using(Path('/p/w/feat'), {Path(cwd): 'a'}) == expected


def test_remove_merged_branch_deletes_with_dash_d(projects: Path) -> None:
    path = add_worktree(projects, 'feat')
    commit_file(path, 'f.txt')
    git(projects / 'proj', 'merge', '-q', '--ff-only', 'feat')
    message = remove(facts(path=path, branch='feat'), force_branches=False)
    assert message == 'removed worktree and branch'
    assert not path.exists()
    assert git(projects / 'proj', 'branch', '--list', 'feat') == ''


@pytest.mark.parametrize(
    ('force_branches', 'pr_head_matches', 'message', 'branch_left'),
    [
        (
            False,
            True,
            (
                'removed worktree; kept branch: git branch -d refused '
                '(squash merge?), rerun with --force-branches'
            ),
            True,
        ),
        (True, True, 'removed worktree and branch (-D)', False),
        (
            True,
            False,
            (
                'removed worktree; kept branch: it has commits that are '
                'not in PR #12'
            ),
            True,
        ),
    ],
)
def test_remove_squash_merged_branch(
    projects: Path,
    *,
    force_branches: bool,
    pr_head_matches: bool,
    message: str,
    branch_left: bool,
) -> None:
    path = add_worktree(projects, 'feat')
    commit_file(path, 'f.txt')
    head = git(path, 'rev-parse', 'HEAD').strip()
    got = remove(
        facts(
            path=path,
            branch='feat',
            head=head,
            pr_head=head if pr_head_matches else 'older-sha',
        ),
        force_branches=force_branches,
    )
    assert got == message
    assert not path.exists()
    left = git(projects / 'proj', 'branch', '--list', 'feat') != ''
    assert left is branch_left


def test_prune_drops_empty_worktree_dirs_and_stale_entries(
    projects: Path,
) -> None:
    gone = add_worktree(projects, 'gone')
    shutil.rmtree(gone)
    other = projects / 'ghost-worktrees'
    other.mkdir()
    pruned = prune(projects)
    assert pruned == [
        projects / 'ghost-worktrees',
        projects / 'proj-worktrees',
    ]
    assert not (projects / 'proj-worktrees').exists()
    listing = git(projects / 'proj', 'worktree', 'list', '--porcelain')
    assert 'gone' not in listing


def test_prune_keeps_worktree_dirs_with_content(projects: Path) -> None:
    add_worktree(projects, 'keep')
    assert prune(projects) == []
    assert (projects / 'proj-worktrees' / 'keep').is_dir()


def test_gc_keeps_a_branch_reused_after_its_pr_merged(
    projects: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = add_worktree(projects, 'reused')
    commit_file(path, 'merged.txt')
    merged_head = git(path, 'rev-parse', 'HEAD').strip()
    commit_file(path, 'later.txt')
    monkeypatch.setattr('fleet.cli.gc_agent_cwds', dict)
    monkeypatch.setattr('fleet.cli.projects_dir', lambda: projects)
    monkeypatch.setattr(
        'fleet.cli.find_merged_pr',
        lambda _repo, _branch: MergedPr(5, merged_head),
    )
    assert cli.main(['gc', '--yes']) == 0
    assert '1 commit newer than PR #5' in capsys.readouterr().out
    assert path.is_dir()


@pytest.mark.parametrize(
    ('pr_head', 'expected'),
    [('HEAD', 0), ('HEAD~1', 1), ('0' * 40, 2)],
    ids=['squash-merged', 'one-later-commit', 'pr-head-not-fetched'],
)
def test_read_facts_counts_commits_the_pr_never_had(
    projects: Path,
    pr_head: str,
    expected: int,
) -> None:
    path = add_worktree(projects, 'feat')
    commit_file(path, 'one.txt')
    commit_file(path, 'two.txt')
    if pr_head.startswith('HEAD'):
        pr_head = git(path, 'rev-parse', pr_head).strip()
    got = read_facts(path, {}, lambda _repo, _branch: MergedPr(5, pr_head))
    assert got.newer_commits == expected


def test_read_facts_without_origin_main_is_never_removable(
    projects: Path,
) -> None:
    path = add_worktree(projects, 'feat')
    git(projects / 'proj', 'update-ref', '-d', 'refs/remotes/origin/main')
    got = read_facts(path, {}, lambda _repo, _branch: SOME_PR)
    assert pick_action(got).action == 'skip'


def test_format_table_aligns_columns() -> None:
    rows = [
        (facts(), Decision('remove', 'PR merged')),
        (
            facts(repo='dotfiles', branch=None, pr=None),
            Decision('skip', 'detached HEAD'),
        ),
    ]
    assert format_table(rows).splitlines() == [
        'REPO      BRANCH  PR   ACTION  REASON',
        'proj      feat    #12  remove  PR merged',
        'dotfiles  -       -    skip    detached HEAD',
    ]


@pytest.fixture
def cli_projects(
    projects: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    monkeypatch.setattr('fleet.cli.scan_agent_processes', list)
    monkeypatch.setattr('fleet.cli.gc_agent_cwds', dict)
    monkeypatch.setattr(
        'fleet.cli.find_merged_pr',
        lambda _r, b: MergedPr(5, 'a' * 40) if b == 'done' else None,
    )
    monkeypatch.setattr('fleet.cli.projects_dir', lambda: projects)
    return projects


def test_gc_dry_run_prints_table_and_changes_nothing(
    cli_projects: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    done = add_worktree(cli_projects, 'done')
    add_worktree(cli_projects, 'open')
    assert cli.main(['gc']) == 0
    out = capsys.readouterr().out
    assert 'proj  done    #5  remove  PR merged' in out
    assert 'proj  open    -   skip    no merged PR' in out
    assert 'dry run' in out
    assert done.is_dir()


def test_gc_yes_removes_merged_and_prunes(
    cli_projects: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    done = add_worktree(cli_projects, 'done')
    keep = add_worktree(cli_projects, 'open')
    assert cli.main(['gc', '--yes']) == 0
    out = capsys.readouterr().out
    assert 'proj/done: removed worktree and branch' in out
    assert not done.exists()
    assert keep.is_dir()


@pytest.mark.parametrize(
    ('gh_output', 'expected'),
    [
        ('[{"number": 5, "headRefOid": "abc"}]', MergedPr(5, 'abc')),
        ('[]', None),
        ('', None),
    ],
)
def test_find_merged_pr_reads_gh_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    gh_output: str,
    expected: MergedPr | None,
) -> None:
    gh = tmp_path / 'gh'
    gh.write_text(
        '#!/usr/bin/env bash\n'
        f'echo "$*" > \'{tmp_path}/args\'\n'
        f"printf '%s' '{gh_output}'\n",
    )
    gh.chmod(0o755)
    monkeypatch.setenv('PATH', str(tmp_path), prepend=':')
    assert find_merged_pr('proj', 'done') == expected
    args = (tmp_path / 'args').read_text()
    assert '-R dannybrown37/proj --head done --state merged' in args


@pytest.fixture
def no_live_agents(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('FLEET_TMUX_SOCKET', 'fleet-gc-test-no-server')
    monkeypatch.setattr('fleet.cli.scan_agent_processes', list)
    monkeypatch.setattr('fleet.ops.claude_hooks_installed', lambda: False)
    monkeypatch.setattr('fleet.ops.copilot_hooks_installed', lambda: False)
    monkeypatch.setattr(
        'fleet.cli.find_merged_pr',
        lambda _repo, _branch: MergedPr(5, 'a' * 40),
    )


@pytest.mark.usefixtures('no_live_agents')
def test_gc_keeps_a_merged_worktree_that_an_agent_still_uses(
    projects: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr('fleet.cli.projects_dir', lambda: projects)
    used = add_worktree(projects, 'used')
    free = add_worktree(projects, 'free')
    Store(tmp_path / 'state').save(
        AgentRecord(
            name='fix-x',
            kind='claude',
            repo=str(projects / 'proj'),
            worktree=str(used),
            branch='used',
            base='main',
            prompt='',
            created_at=1.0,
            window_id='@1',
        ),
    )
    assert cli.main(['gc', '--yes']) == 0
    assert 'agent fix-x (gone)' in capsys.readouterr().out
    assert used.is_dir()
    assert not free.exists()


def test_gc_reports_a_worktree_git_will_not_remove(
    cli_projects: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    done = add_worktree(cli_projects, 'done')
    git(cli_projects / 'proj', 'worktree', 'lock', str(done))
    (cli_projects / 'ghost-worktrees').mkdir()
    assert cli.main(['gc', '--yes']) == 1
    out = capsys.readouterr().out
    assert 'proj/done: failed: ' in out
    assert 'remove -f -f' in out
    assert f'removed empty {cli_projects / "ghost-worktrees"}' in out
    assert done.is_dir()


def test_gc_without_worktrees_says_where_it_looked(
    cli_projects: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(['gc']) == 0
    out = capsys.readouterr().out
    assert out == f'no worktrees under {cli_projects}/*-worktrees/\n'


def test_read_facts_of_a_broken_worktree_is_never_removable(
    projects: Path,
) -> None:
    path = add_worktree(projects, 'feat')
    (path / '.git').write_text('gitdir: /nowhere')
    got = read_facts(path, {}, lambda _repo, _branch: SOME_PR)
    assert got.error.startswith('git failed: ')
    assert pick_action(got).action == 'skip'


def test_remove_without_a_branch_touches_nothing(projects: Path) -> None:
    path = add_worktree(projects, 'feat')
    with pytest.raises(ValueError, match='has no branch'):
        remove(facts(path=path, branch=None), force_branches=True)
    assert path.is_dir()

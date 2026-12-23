"""Clean up worktrees whose branch already has a merged PR."""

import json
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from fleet.worktree import git

GITHUB_OWNER = 'dannybrown37'
WORKTREES_SUFFIX = '-worktrees'

REASON_WIDTH = 70


@dataclass(frozen=True)
class MergedPr:
    number: int
    head_sha: str


MergedPrLookup = Callable[[str, str], MergedPr | None]


@dataclass(frozen=True)
class WorktreeFacts:
    path: Path
    repo: str
    branch: str | None = None
    head: str = ''
    dirty: bool = False
    agent: str = ''
    pr: int | None = None
    pr_head: str = ''
    newer_commits: int = 0
    error: str = ''


@dataclass(frozen=True)
class Decision:
    action: str
    reason: str


def pick_action(facts: WorktreeFacts) -> Decision:
    if facts.error:
        return Decision('skip', facts.error)
    if facts.branch is None:
        return Decision('skip', 'detached HEAD')
    if facts.agent:
        return Decision('skip', f'agent {facts.agent}')
    if facts.dirty:
        return Decision('skip', 'uncommitted or untracked files')
    if facts.pr is None:
        return Decision('skip', 'no merged PR')
    return pick_merged(facts.pr, facts.newer_commits)


def pick_merged(pr: int, newer_commits: int) -> Decision:
    if not newer_commits:
        return Decision('remove', 'PR merged')
    plural = '' if newer_commits == 1 else 's'
    return Decision(
        'skip',
        f'{newer_commits} commit{plural} newer than PR #{pr}',
    )


def projects_dir() -> Path:
    return Path.home() / 'projects'


def find_worktrees(projects: Path) -> list[Path]:
    return sorted(
        path
        for path in projects.glob(f'*{WORKTREES_SUFFIX}/*')
        if path.is_dir()
    )


def agent_using(path: Path, agents: Mapping[Path, str]) -> str:
    for cwd, agent in agents.items():
        if cwd == path or path in cwd.parents:
            return agent
    return ''


def find_merged_pr(repo: str, branch: str) -> MergedPr | None:
    out = subprocess.run(  # noqa: S603
        [  # noqa: S607
            'gh',
            'pr',
            'list',
            '-R',
            f'{GITHUB_OWNER}/{repo}',
            '--head',
            branch,
            '--state',
            'merged',
            '--json',
            'number,headRefOid',
            '--limit',
            '1',
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    prs = json.loads(out or '[]')
    if not prs:
        return None
    return MergedPr(number=prs[0]['number'], head_sha=prs[0]['headRefOid'])


def count_newer_commits(path: Path, pr_head: str) -> int:
    """Commits in neither main nor the PR: the branch was used again."""
    revs = git(
        path,
        'rev-list',
        '--ignore-missing',
        '--count',
        'HEAD',
        '^origin/main',
        f'^{pr_head}',
    )
    return int(revs)


def read_facts(
    path: Path,
    agents: Mapping[Path, str],
    merged_pr: MergedPrLookup,
) -> WorktreeFacts:
    unknown = WorktreeFacts(
        path=path,
        repo=path.parent.name.removesuffix(WORKTREES_SUFFIX),
        agent=agent_using(path.resolve(), agents),
    )
    if not (path / '.git').exists():
        return replace(unknown, error='not a git worktree')
    try:
        branch = git(path, 'branch', '--show-current').strip() or None
        head = git(path, 'rev-parse', 'HEAD').strip()
        status = git(path, 'status', '--porcelain', '--untracked-files=normal')
    except subprocess.CalledProcessError as failure:
        return replace(unknown, error=f'git failed: {stderr_of(failure)}')
    known = replace(
        unknown,
        branch=branch,
        head=head,
        dirty=bool(status.strip()),
    )
    if branch is None:
        return known
    try:
        merged = merged_pr(known.repo, branch)
        if merged is None:
            return known
        newer_commits = count_newer_commits(path, merged.head_sha)
    except subprocess.CalledProcessError as failure:
        tool = failure.cmd[0]
        return replace(known, error=f'{tool} failed: {stderr_of(failure)}')
    return replace(
        known,
        pr=merged.number,
        pr_head=merged.head_sha,
        newer_commits=newer_commits,
    )


def stderr_of(failure: subprocess.CalledProcessError) -> str:
    raw: object = failure.stderr
    stderr = raw if isinstance(raw, str) else ''
    last_line = stderr.strip().splitlines()[-1] if stderr.strip() else ''
    last_line = last_line or 'no output'
    if len(last_line) <= REASON_WIDTH:
        return last_line
    return last_line[: REASON_WIDTH - 1] + '…'


def main_clone(path: Path) -> Path:
    common_dir = git(
        path,
        'rev-parse',
        '--path-format=absolute',
        '--git-common-dir',
    )
    return Path(common_dir.strip()).parent


def remove(facts: WorktreeFacts, *, force_branches: bool) -> str:
    if facts.branch is None:
        msg = f'{facts.path} has no branch'
        raise ValueError(msg)
    root = main_clone(facts.path)
    git(root, 'worktree', 'remove', str(facts.path))
    try:
        git(root, 'branch', '-d', facts.branch)
    except subprocess.CalledProcessError:
        if not force_branches:
            return (
                'removed worktree; kept branch: git branch -d refused '
                '(squash merge?), rerun with --force-branches'
            )
        if facts.head != facts.pr_head:
            return (
                'removed worktree; kept branch: it has commits that are '
                f'not in PR #{facts.pr}'
            )
        git(root, 'branch', '-D', facts.branch)
        return 'removed worktree and branch (-D)'
    return 'removed worktree and branch'


def prune(projects: Path) -> list[Path]:
    """`git worktree prune` each clone, then drop empty `*-worktrees` dirs."""
    removed = []
    for folder in sorted(projects.glob(f'*{WORKTREES_SUFFIX}')):
        clone = projects / folder.name.removesuffix(WORKTREES_SUFFIX)
        if (clone / '.git').exists():
            git(clone, 'worktree', 'prune')
        if folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()
            removed.append(folder)
    return removed


def format_table(rows: Sequence[tuple[WorktreeFacts, Decision]]) -> str:
    cells = [('REPO', 'BRANCH', 'PR', 'ACTION', 'REASON')]
    cells += [
        (
            facts.repo,
            facts.branch or '-',
            f'#{facts.pr}' if facts.pr is not None else '-',
            decision.action,
            decision.reason,
        )
        for facts, decision in rows
    ]
    widths = [max(len(row[i]) for row in cells) for i in range(4)]
    return '\n'.join(
        '  '.join(
            [
                *(
                    cell.ljust(width)
                    for cell, width in zip(row, widths, strict=False)
                ),
                row[4],
            ],
        )
        for row in cells
    )

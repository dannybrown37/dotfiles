#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Show which dotfiles commands get used, and which to trim."""

import argparse
import getpass
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

ALIAS = re.compile(r'^\s*alias\s+([\w.:-]+)=')
# Column 0 only: a function nested in a lazy loader is undefined until it runs.
FUNCTION = re.compile(r'^(?:function\s+)?([\w.:-]+)\s*\(\)')
RECIPE = re.compile(r'^@?([A-Za-z_][\w-]*)(?:\s[^:]*)?:(?!=)(.*)')
KEEP = re.compile(r'(?:^|\s)#+\s*@keep\b')
KEEP_LINE = re.compile(r'^#+\s*@keep\b', re.MULTILINE)

SHELL_FILES = re.compile(
    r'(?:config/\.(?:bash\w*|gnome)|(?:bin|wsl)/[^/]+\.sh)$',
)
SCRIPT_FILES = re.compile(r'scripts/(?!test_|conftest\.py|\.)[^/]+$')

# Tests and docs name scripts without running them for me.
NOT_CALLERS = re.compile(r'.*\.md$|.*\.dirdesc$|scripts/(?:test_|conftest)')

VERSION = '1.0.0'

DEFAULT_DAYS = 90
SECONDS_PER_DAY = 86_400
RARE_USES = 2


@dataclass(frozen=True)
class Item:
    """One thing the repo offers: an alias, fn, script or recipe."""

    kind: str
    name: str
    keep: bool = False


def parse_shell(text: str) -> list[Item]:
    """Public aliases and functions defined in sourced shell text."""
    found = []
    for line in text.splitlines():
        for kind, pattern in (('alias', ALIAS), ('fn', FUNCTION)):
            match = pattern.match(line)
            if match and not match[1].startswith('_'):
                found.append(Item(kind, match[1], bool(KEEP.search(line))))
    return found


def parse_script(name: str, text: str) -> Item:
    return Item('script', name, bool(KEEP_LINE.search(text)))


def parse_recipes(summary: str, justfile: str) -> list[Item]:
    """Recipes in `just --summary` output, with keep tags from the justfile."""
    kept = {
        match[1]
        for line in justfile.splitlines()
        if (match := RECIPE.match(line)) and KEEP.search(line)
    }
    return [Item('recipe', name, name in kept) for name in summary.split()]


def dedupe(items: Iterable[Item]) -> list[Item]:
    """One item per kind and name; a keep tag on any definition wins."""
    unique: dict[tuple[str, str], Item] = {}
    for item in items:
        key = (item.kind, item.name)
        seen = unique.get(key, item)
        unique[key] = replace(seen, keep=seen.keep or item.keep)
    return list(unique.values())


def run(command: list[str], root: Path) -> str:
    return subprocess.run(  # noqa: S603
        command,
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def tracked_files(root: Path) -> dict[str, str]:
    """Text of every tracked file. Untracked ones can hold secrets."""
    names = run(['git', 'ls-files', '-z'], root).split('\0')
    return {
        name: (root / name).read_text(errors='replace')
        for name in names
        if name and (root / name).is_file()
    }


def inventory(files: dict[str, str], recipe_summary: str) -> list[Item]:
    items: list[Item] = []
    for path, text in files.items():
        if SHELL_FILES.match(path):
            items += parse_shell(text)
        elif SCRIPT_FILES.match(path):
            items.append(parse_script(path.removeprefix('scripts/'), text))
    items += parse_recipes(recipe_summary, files.get('justfile', ''))
    return dedupe(items)


@dataclass
class History:
    """Names I typed. Arguments are dropped as each row is read."""

    uses: Counter[tuple[str, str]] = field(default_factory=Counter)
    last_used: dict[tuple[str, str], int] = field(default_factory=dict)
    oldest: int | None = None


def connect_read_only(db: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(f'{db.absolute().as_uri()}?mode=ro', uri=True)
    # The default decoder's error message quotes the whole command.
    connection.text_factory = lambda raw: raw.decode(errors='replace')
    return connection


def names_in(command: str, *, in_repo: bool) -> list[tuple[str, str]]:
    """The first word's basename, plus the recipe name for `just`."""
    words = command.split(maxsplit=2)[:2]
    if not words:
        return []
    names = [('word', words[0].rsplit('/', 1)[-1])]
    if words[0] == 'just' and in_repo:
        names.append(('recipe', words[1] if len(words) > 1 else 'default'))
    return names


def read_history(db: Path, author: str, repo: Path, since: float) -> History:
    """Count what `author` typed since `since`; last use covers all history.

    Rows from before atuin had authors carry the user in the hostname, which
    is also how `atuin history list` (and so `mystats`) fills the gap.
    """
    history = History()
    repo_dirs = (f'{repo}/', f'{repo}-worktrees/')
    with closing(connect_read_only(db)) as connection:
        rows = connection.execute(
            'select timestamp / 1000000000, command, cwd from history'
            ' where deleted_at is null and (author = :author or'
            " (author is null and hostname like '%:' || :author))"
            ' order by timestamp',
            {'author': author},
        )
        for timestamp, command, cwd in rows:
            if history.oldest is None:
                history.oldest = timestamp
            in_repo = f'{cwd}/'.startswith(repo_dirs)
            for name in names_in(command, in_repo=in_repo):
                history.last_used[name] = timestamp
                if timestamp >= since:
                    history.uses[name] += 1
    return history


def alias_target(line: str) -> str:
    """Basename of the command an alias line runs."""
    body = line.split('=', 1)[1].replace('"', ' ').replace("'", ' ').split()
    return body[0].rsplit('/', 1)[-1] if body else ''


def recipe_dependencies(line: str) -> list[str]:
    if not RECIPE.match(line):
        return []
    return RECIPE.sub(r'\2', line).split('#')[0].split()


@dataclass(frozen=True, order=True)
class Caller:
    """Lowest rank wins: aliases, then recipes, are names I can type."""

    rank: int
    name: str


def shell_mentions(path: str, line: str) -> tuple[Caller, list[str]]:
    """Who a shell line belongs to, and the alias target it runs."""
    alias = ALIAS.match(line) if SHELL_FILES.match(path) else None
    if alias is None:
        return Caller(2, path.rsplit('/', 1)[-1]), []
    return Caller(0, alias[1]), [alias_target(line)]


def mentions(
    path: str,
    text: str,
    script_name: re.Pattern[str],
) -> Iterator[tuple[str, str, Caller]]:
    """Each (kind, name, caller) that a file runs."""
    recipe = ''
    for line in text.splitlines():
        if line.lstrip().startswith('#'):
            continue
        if path == 'justfile':
            header = RECIPE.match(line)
            recipe = header[1] if header else recipe
            caller = Caller(1, f'just {recipe}')
            for name in recipe_dependencies(line):
                yield 'recipe', name, caller
        else:
            caller, targets = shell_mentions(path, line)
            for name in targets:
                yield 'alias', name, caller
                yield 'fn', name, caller
        for match in script_name.finditer(line):
            yield 'script', match.group(), caller


def find_callers(items: list[Item], files: dict[str, str]) -> dict[Item, str]:
    """What runs each item for me: an alias, a recipe, or another file."""
    by_name = {(item.kind, item.name): item for item in items}
    scripts = '|'.join(re.escape(i.name) for i in items if i.kind == 'script')
    # `(?!)` never matches: an empty alternation would match everywhere.
    script_name = re.compile(rf'(?<![\w.-])(?:{scripts or "(?!)"})(?![\w.-])')
    found: dict[Item, Caller] = {}
    for path, text in files.items():
        if NOT_CALLERS.match(path):
            continue
        for kind, name, caller in mentions(path, text, script_name):
            item = by_name.get((kind, name))
            if item is not None and name != caller.name:
                found[item] = min(found.get(item, caller), caller)
    return {item: caller.name for item, caller in found.items()}


@dataclass(frozen=True)
class Row:
    """One line of the report."""

    item: Item
    uses: int
    last_used: int | None
    via: str | None

    @property
    def flag(self) -> str:
        if self.uses > RARE_USES:
            return ''
        if self.item.keep:
            return 'keep'
        if self.uses:
            return 'rare'
        return 'trim?' if self.via is None else ''


def build_rows(
    items: list[Item],
    history: History,
    callers: dict[Item, str],
) -> list[Row]:
    """Join the inventory to the history, most used first."""
    rows = []
    for item in items:
        key = ('recipe' if item.kind == 'recipe' else 'word', item.name)
        rows.append(
            Row(
                item,
                history.uses[key],
                history.last_used.get(key),
                callers.get(item),
            ),
        )
    return sorted(rows, key=lambda r: (-r.uses, r.item.kind, r.item.name))


def day(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp).astimezone().date().isoformat()


def last_used_text(row: Row, today: str) -> str:
    parts = []
    if row.last_used is not None:
        date = day(row.last_used)
        parts.append('today' if date == today else date)
    if row.via is not None and not row.uses:
        parts.append(f'via {row.via}')
    return ', '.join(parts) or 'never'


def format_table(rows: list[Row], today: str) -> str:
    cells = [('kind', 'name', 'uses', 'last used', 'flag')] + [
        (
            row.item.kind,
            row.item.name,
            str(row.uses),
            last_used_text(row, today),
            row.flag,
        )
        for row in rows
    ]
    widths = [max(map(len, column)) for column in zip(*cells, strict=True)]
    lines = []
    for kind, name, uses, last, flag in cells:
        line = [
            kind.ljust(widths[0]),
            name.ljust(widths[1]),
            uses.rjust(widths[2]),
            last.ljust(widths[3]),
            flag,
        ]
        lines.append('  '.join(line).rstrip())
    return '\n'.join(lines)


def format_json(rows: list[Row], days: int, oldest: str | None) -> str:
    items = [
        {
            'kind': row.item.kind,
            'name': row.item.name,
            'uses': row.uses,
            'last_used': None if row.last_used is None else day(row.last_used),
            'via': row.via,
            'flag': row.flag,
        }
        for row in rows
    ]
    return json.dumps(
        {'days': days, 'oldest': oldest, 'items': items},
        indent=2,
    )


def positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        msg = 'must be 1 or more'
        raise argparse.ArgumentTypeError(msg)
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog='usage', description=__doc__)
    parser.add_argument(
        '--version',
        action='version',
        version=f'usage {VERSION}',
    )
    parser.add_argument(
        '--days',
        type=positive_int,
        default=DEFAULT_DAYS,
        metavar='N',
        help='count uses in the last N days (default: %(default)s)',
    )
    parser.add_argument(
        '--unused',
        action='store_true',
        help='only show things with 0 uses in that window',
    )
    parser.add_argument('--json', action='store_true', help='print JSON')
    return parser


def repo_root() -> Path:
    default = Path(__file__).resolve().parent.parent
    return Path(os.environ.get('DOTFILES_ROOT', default))


def main_clone(root: Path) -> Path:
    """The clone a worktree belongs to; `root` itself when it is the clone."""
    command = [
        'git',
        'rev-parse',
        '--path-format=absolute',
        '--git-common-dir',
    ]
    return Path(run(command, root).strip()).parent


def history_path() -> Path:
    default = Path.home() / '.local/share/atuin/history.db'
    return Path(os.environ.get('ATUIN_DB_PATH', default))


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    now = time.time()
    root = repo_root()
    try:
        files = tracked_files(root)
        items = inventory(files, run(['just', '--summary'], root))
        repo = main_clone(root)
    except (OSError, subprocess.CalledProcessError) as error:
        print(f'usage: could not read the repo: {error}', file=sys.stderr)
        return 1
    db = history_path()
    try:
        history = read_history(
            db,
            author=os.environ.get('USER') or getpass.getuser(),
            repo=repo,
            since=now - args.days * SECONDS_PER_DAY,
        )
    except sqlite3.Error as error:
        print(
            f'usage: could not read atuin history at {db}: {error}',
            file=sys.stderr,
        )
        return 1

    rows = build_rows(items, history, find_callers(items, files))
    if args.unused:
        rows = [row for row in rows if not row.uses]
    oldest = None if history.oldest is None else day(history.oldest)
    if args.json:
        print(format_json(rows, args.days, oldest))
    else:
        start = 'is empty' if oldest is None else f'starts {oldest}'
        print(f'last {args.days} days; atuin history {start}')
        print('counts the first word typed, so uses after a pipe are missed\n')
        print(format_table(rows, day(now)))
    return 0


if __name__ == '__main__':
    # Let `| head` end the report quietly.
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    sys.exit(main())

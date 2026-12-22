#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Show which dotfiles commands get used, and which to trim."""

import os
import re
import sqlite3
import subprocess
from collections import Counter
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass, field, replace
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


def repo_root() -> Path:
    default = Path(__file__).resolve().parent.parent
    return Path(os.environ.get('DOTFILES_ROOT', default))

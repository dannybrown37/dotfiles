"""Tests for scripts/usage.py, the `just usage` report."""

import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import pytest

import usage
from usage import Item


@pytest.mark.parametrize(
    ('line', 'expected'),
    [
        ("alias gs='git status'", [Item('alias', 'gs')]),
        ("    alias ll='eza -alh'  # @doc List", [Item('alias', 'll')]),
        (
            "alias lg='lazygit' # @keep # @doc Git",
            [Item('alias', 'lg', keep=True)],
        ),
        ("# alias tf='terraform'", []),
        ('unalias gp 2>/dev/null || true', []),
        ("alias _hidden='x'", []),
        ('clip() {  # @doc Copy', [Item('fn', 'clip')]),
        ('function mk() {', [Item('fn', 'mk')]),
        (
            'net-doctor() { # @keep # @doc Fix',
            [Item('fn', 'net-doctor', keep=True)],
        ),
        ('gem()                   { _load_gem; }', [Item('fn', 'gem')]),
        ('_helper() {', []),
        ('    nested_in_lazy_loader() {', []),
        ('echo "about @keep"', []),
    ],
)
def test_parse_shell(line: str, expected: list[Item]) -> None:
    assert usage.parse_shell(line) == expected


@pytest.mark.parametrize(
    ('text', 'keep'),
    [
        ('#!/usr/bin/env bash\n# @keep\necho hi\n', True),
        ('#!/usr/bin/env bash\n## @keep only for emergencies\n', True),
        ('#!/usr/bin/env bash\necho "# @keep"\n', False),
        ('#!/usr/bin/env bash\n', False),
    ],
)
def test_parse_script_keep_tag(text: str, keep: bool) -> None:  # noqa: FBT001
    assert usage.parse_script('x.sh', text) == Item('script', 'x.sh', keep)


@pytest.mark.parametrize(
    ('definition', 'keep'),
    [
        ('land:', False),
        ('land: check test # @keep', True),
        ("land runs='10': # @keep", True),
        ('land *names: # @keep', True),
    ],
)
def test_parse_recipes_keep_tag(definition: str, keep: bool) -> None:  # noqa: FBT001
    justfile = f'x := "1"\n\n{definition}\n    echo hi\n'
    assert usage.parse_recipes('land\n', justfile) == [
        Item('recipe', 'land', keep),
    ]


def test_dedupe_keeps_the_tag_from_any_definition() -> None:
    items = [Item('fn', 'x'), Item('fn', 'x', keep=True), Item('alias', 'x')]
    assert usage.dedupe(items) == [
        Item('fn', 'x', keep=True),
        Item('alias', 'x'),
    ]


def test_inventory_picks_the_right_files() -> None:
    files = {
        'config/.bash_aliases': "alias gs='git status'",
        'bin/clip.sh': 'clip() {',
        'wsl/cpw.sh': 'cpw() {',
        'install/apt.sh': 'not_sourced() {',
        'scripts/fleet.sh': 'not_a_function() {',
        'scripts/test_fleet.py': '',
        'scripts/conftest.py': '',
        'scripts/.dirdesc': '',
        'scripts/fleet/cli.py': '',
        'justfile': 'qa:\n',
    }
    names = {(i.kind, i.name) for i in usage.inventory(files, 'qa')}
    assert names == {
        ('alias', 'gs'),
        ('fn', 'clip'),
        ('fn', 'cpw'),
        ('script', 'fleet.sh'),
        ('recipe', 'qa'),
    }


def test_untracked_files_are_never_read(tmp_path: Path) -> None:
    subprocess.run(['git', 'init', '-q', str(tmp_path)], check=True)  # noqa: S603, S607
    (tmp_path / 'tracked').write_text('ok')
    (tmp_path / '.secrets').write_text('alias t=hunter2')
    subprocess.run(  # noqa: S603
        ['git', '-C', str(tmp_path), 'add', 'tracked'],  # noqa: S607
        check=True,
    )
    assert usage.tracked_files(tmp_path) == {'tracked': 'ok'}


SECRET = 'hunter2-fake-token'  # noqa: S105
DAY = 86_400
NOW = 1_800_000_000


def make_db(
    path: Path,
    rows: list[tuple[int, str | bytes, str, str | None]],
) -> Path:
    """An atuin history DB from (age in days, command, cwd, author) rows."""
    connection = sqlite3.connect(path)
    connection.execute(
        'create table history (timestamp integer, command text, cwd text,'
        ' hostname text, author text, deleted_at integer)',
    )
    connection.executemany(
        "insert into history values (?, cast(? as text), ?, 'pc:me', ?, null)",
        [
            ((NOW - age * DAY) * 1_000_000_000, command, cwd, author)
            for age, command, cwd, author in rows
        ],
    )
    connection.commit()
    connection.close()
    return path


def read(db: Path, days: int = 90) -> usage.History:
    return usage.read_history(
        db,
        author='me',
        repo=Path('/p/dotfiles'),
        since=NOW - days * DAY,
    )


@pytest.mark.parametrize(
    ('command', 'cwd', 'author', 'expected'),
    [
        ('gs', '/', 'me', {('word', 'gs'): 1}),
        ('gs --short', '/', 'me', {('word', 'gs'): 1}),
        ('  ~/p/scripts/fleet.sh ls', '/', 'me', {('word', 'fleet.sh'): 1}),
        ('gs', '/', 'claude-code', {}),
        ('gs', '/', None, {('word', 'gs'): 1}),
        ('', '/', 'me', {}),
        (
            'just qa x',
            '/p/dotfiles/scripts',
            'me',
            {('word', 'just'): 1, ('recipe', 'qa'): 1},
        ),
        (
            'just',
            '/p/dotfiles-worktrees/topic',
            'me',
            {('word', 'just'): 1, ('recipe', 'default'): 1},
        ),
        ('just qa', '/p/dotfiles-other', 'me', {('word', 'just'): 1}),
        ('just qa', '/p/tarn', 'me', {('word', 'just'): 1}),
    ],
)
def test_read_history_counts(
    tmp_path: Path,
    command: str,
    cwd: str,
    author: str | None,
    expected: dict[tuple[str, str], int],
) -> None:
    db = make_db(tmp_path / 'h.db', [(1, command, cwd, author)])
    assert read(db).uses == expected


def test_old_rows_set_last_used_but_not_uses(tmp_path: Path) -> None:
    db = make_db(
        tmp_path / 'h.db',
        [(200, 'gs', '/', 'me'), (100, 'gs', '/', 'me'), (2, 'ga', '/', 'me')],
    )
    history = read(db)
    assert history.uses == {('word', 'ga'): 1}
    assert history.last_used[('word', 'gs')] == NOW - 100 * DAY
    assert history.oldest == NOW - 200 * DAY


def test_history_drops_arguments(tmp_path: Path) -> None:
    db = make_db(
        tmp_path / 'h.db',
        [
            (1, f'curl -H {SECRET} https://x', '/', 'me'),
            (1, f'just qa {SECRET}', f'/p/dotfiles/{SECRET}', 'me'),
            (1, f'gs\n{SECRET}', '/', 'me'),
        ],
    )
    assert SECRET not in repr(read(db))


def test_undecodable_command_does_not_raise(tmp_path: Path) -> None:
    """sqlite3's own decode error quotes the whole command, arguments too."""
    row = (1, f'gs {SECRET} '.encode() + b'\xff', '/', 'me')
    assert read(make_db(tmp_path / 'h.db', [row])).uses == {('word', 'gs'): 1}


def test_history_is_opened_read_only(tmp_path: Path) -> None:
    db = make_db(tmp_path / 'h.db', [])
    with (
        closing(usage.connect_read_only(db)) as connection,
        pytest.raises(sqlite3.OperationalError, match='readonly'),
    ):
        connection.execute('delete from history')


def test_missing_history_is_not_created(tmp_path: Path) -> None:
    db = tmp_path / 'none.db'
    with pytest.raises(sqlite3.OperationalError):
        usage.connect_read_only(db).execute('select 1 from history')
    assert not db.exists()

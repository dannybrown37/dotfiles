"""Tests for scripts/usage.py, the `just usage` report."""

import json
import os
import re
import sqlite3
import subprocess
import time
from collections.abc import Sequence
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
USAGE_ERROR = 2


def make_db(
    path: Path,
    rows: Sequence[tuple[int, str | bytes, str, str | None]],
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


@pytest.mark.parametrize(
    ('path', 'text', 'item', 'expected'),
    [
        (
            'config/.bash_aliases',
            'alias fleet=\'"${DOTFILES_DIR}/scripts/x.sh"\'  # @doc Agents',
            Item('script', 'x.sh'),
            'fleet',
        ),
        (
            'config/.bash_aliases',
            "alias url='open_url --new'",
            Item('fn', 'open_url'),
            'url',
        ),
        (
            'config/.bash_aliases',
            "alias ls='ls'",
            Item('alias', 'ls'),
            None,
        ),
        (
            'bin/clip.sh',
            '    bash scripts/x.sh',
            Item('script', 'x.sh'),
            'clip.sh',
        ),
        ('bin/clip.sh', '# see scripts/x.sh', Item('script', 'x.sh'), None),
        (
            'bin/clip.sh',
            'run test_x.sh x.sh.bak',
            Item('script', 'x.sh'),
            None,
        ),
        ('scripts/x.sh', 'echo "x.sh 1.0"', Item('script', 'x.sh'), None),
        ('scripts/test_x.py', "run('x.sh')", Item('script', 'x.sh'), None),
        ('README.md', 'Run x.sh', Item('script', 'x.sh'), None),
        (
            'justfile',
            'audit *a:\n    bash "scripts/x.sh"',
            Item('script', 'x.sh'),
            'just audit',
        ),
        ('justfile', 'qa: check test', Item('recipe', 'test'), 'just qa'),
        ('justfile', 'qa: check # test', Item('recipe', 'test'), None),
    ],
)
def test_find_callers(
    path: str,
    text: str,
    item: Item,
    expected: str | None,
) -> None:
    assert usage.find_callers([item], {path: text}).get(item) == expected


def test_alias_caller_beats_file_caller() -> None:
    item = Item('script', 'x.sh')
    files = {'bin/a.sh': 'x.sh', 'config/.bash_aliases': "alias x='./x.sh'"}
    assert usage.find_callers([item], files) == {item: 'x'}


@pytest.mark.parametrize(
    ('uses', 'keep', 'via', 'expected'),
    [
        (0, False, None, 'trim?'),
        (0, False, 'fleet', ''),
        (0, True, None, 'keep'),
        (1, False, None, 'rare'),
        (2, True, None, 'keep'),
        (3, False, None, ''),
        (3, True, None, ''),
    ],
)
def test_flag(
    uses: int,
    keep: bool,  # noqa: FBT001
    via: str | None,
    expected: str,
) -> None:
    row = usage.Row(Item('fn', 'x', keep), uses, None, via)
    assert row.flag == expected


@pytest.mark.parametrize(
    ('uses', 'last_used', 'via', 'expected'),
    [
        (0, None, None, 'never'),
        (0, None, 'lg', 'via lg'),
        (0, NOW - DAY, 'lg', f'{usage.day(NOW - DAY)}, via lg'),
        (4, NOW, 'lg', 'today'),
    ],
)
def test_last_used_text(
    uses: int,
    last_used: int | None,
    via: str | None,
    expected: str,
) -> None:
    row = usage.Row(Item('fn', 'lazygit'), uses, last_used, via)
    assert usage.last_used_text(row, usage.day(NOW)) == expected


@pytest.fixture
def dotfiles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A small dotfiles repo, a history DB full of secrets, a stand-in just."""
    root = tmp_path / 'dotfiles'
    for name, text in {
        'config/.bash_aliases': "alias gs='git status'\nalias old='x'\n",
        'bin/net.sh': 'rescue() { # @keep # @doc Offline help\n',
        'scripts/lonely.sh': '#!/usr/bin/env bash\n',
        'justfile': 'qa:\n    true\n',
    }.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    for command in (['init', '-q'], ['add', '.']):
        subprocess.run(['git', '-C', str(root), *command], check=True)  # noqa: S603, S607

    fake_bin = tmp_path / 'bin'
    fake_bin.mkdir()
    just = fake_bin / 'just'
    just.write_text('#!/bin/sh\necho qa\n')
    just.chmod(0o755)

    db = make_db(
        tmp_path / 'h.db',
        [
            (200, f'old --token {SECRET}', '/', 'me'),
            (3, f'TOKEN={SECRET} gs', '/', 'me'),
            (2, f'gs {SECRET}', f'/{SECRET}', 'me'),
            (1, f'just qa {SECRET}', str(root), 'me'),
            (0, f'{SECRET} oops', '/', 'me'),
            (0, f'just {SECRET}', str(root), 'me'),
        ],
    )
    monkeypatch.setenv('DOTFILES_ROOT', str(root))
    monkeypatch.setenv('ATUIN_DB_PATH', str(db))
    monkeypatch.setenv('USER', 'me')
    monkeypatch.setenv('PATH', f'{fake_bin}:{os.environ["PATH"]}')
    monkeypatch.setattr(usage.time, 'time', lambda: float(NOW))
    return root


@pytest.mark.usefixtures('dotfiles')
@pytest.mark.parametrize(
    'args',
    [[], ['--json'], ['--unused'], ['--days', '365'], ['--json', '--unused']],
)
def test_secret_arguments_never_reach_the_output(
    args: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert usage.main(args) == 0
    captured = capsys.readouterr()
    assert 'rescue' in captured.out
    assert SECRET not in captured.out + captured.err


@pytest.mark.usefixtures('dotfiles')
def test_table_joins_counts_and_flags(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert usage.main([]) == 0
    lines = capsys.readouterr().out.splitlines()
    old = usage.day(NOW - 200 * DAY)
    assert old in lines[0]
    assert [line.split() for line in lines[3:]] == [
        ['kind', 'name', 'uses', 'last', 'used', 'flag'],
        ['alias', 'gs', '1', usage.day(NOW - 2 * DAY), 'rare'],
        ['recipe', 'qa', '1', usage.day(NOW - DAY), 'rare'],
        ['alias', 'old', '0', old, 'trim?'],
        ['fn', 'rescue', '0', 'never', 'keep'],
        ['script', 'lonely.sh', '0', 'never', 'trim?'],
    ]


@pytest.mark.usefixtures('dotfiles')
def test_json_unused(capsys: pytest.CaptureFixture[str]) -> None:
    days = '30'
    assert usage.main(['--json', '--unused', '--days', days]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report['days'] == int(days)
    assert report['oldest'] == usage.day(NOW - 200 * DAY)
    assert report['items'][0] == {
        'kind': 'alias',
        'name': 'old',
        'uses': 0,
        'last_used': usage.day(NOW - 200 * DAY),
        'via': None,
        'flag': 'trim?',
    }
    assert [i['name'] for i in report['items']] == [
        'old',
        'rescue',
        'lonely.sh',
    ]


@pytest.mark.usefixtures('dotfiles')
@pytest.mark.parametrize('days', ['0', '-1', 'x'])
def test_bad_days_is_a_usage_error(days: str) -> None:
    with pytest.raises(SystemExit) as error:
        usage.main(['--days', days])
    assert error.value.code == USAGE_ERROR


@pytest.mark.usefixtures('dotfiles')
def test_missing_history_is_a_plain_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv('ATUIN_DB_PATH', str(tmp_path / 'none.db'))
    assert usage.main([]) == 1
    assert 'atuin history' in capsys.readouterr().err


def report_cpu_seconds(folder: Path, size: int) -> float:
    """CPU time to report on `size` aliases and 200 history rows for each."""
    folder.mkdir()
    rows = [
        (n % 300, f'cmd{n % size} --flag {n}', '/', 'me')
        for n in range(200 * size)
    ]
    db = make_db(folder / 'h.db', rows)
    files = {
        'config/.bash_aliases': '\n'.join(
            f"alias cmd{n}='x'" for n in range(size)
        ),
    }

    def once() -> float:
        start = time.process_time()
        items = usage.inventory(files, '')
        report = usage.build_rows(
            items,
            read(db),
            usage.find_callers(items, files),
        )
        elapsed = time.process_time() - start
        assert len(report) == size
        return elapsed

    return min(once() for _ in range(3))


def test_report_time_grows_with_history_not_history_times_items(
    tmp_path: Path,
) -> None:
    # Ten times the input: about 10x for one pass, 100x for a scan per item.
    # A ratio, because a limit in seconds fails on a slow CI machine.
    small = report_cpu_seconds(tmp_path / 'small', 50)
    large = report_cpu_seconds(tmp_path / 'large', 500)
    assert large < 30 * small


@pytest.mark.parametrize(
    ('flag', 'expected'),
    [('--version', r'usage \d+\.\d+\.\d+\n'), ('--help', r'usage: usage .*')],
)
def test_info_flags_work_without_history_or_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flag: str,
    expected: str,
) -> None:
    monkeypatch.setenv('DOTFILES_ROOT', str(tmp_path / 'none'))
    monkeypatch.setenv('ATUIN_DB_PATH', str(tmp_path / 'none.db'))
    with pytest.raises(SystemExit) as stopped:
        usage.main([flag])
    assert stopped.value.code == 0
    assert re.fullmatch(expected, capsys.readouterr().out, re.DOTALL)

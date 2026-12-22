"""Tests for scripts/usage.py, the `just usage` report."""

import subprocess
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

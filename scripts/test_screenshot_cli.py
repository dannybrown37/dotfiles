"""Tests for screenshot_cli. Windows tools are stand-in scripts on PATH."""

import os
import subprocess
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from screenshot_cli import (
    IMAGE_SUFFIXES,
    NO_SCREENSHOTS_YET,
    SKIPPED_WINDOWS_USERS,
    ScreenshotError,
    candidate_dirs,
    capture_screen,
    display_path,
    free_destination,
    latest_screenshot,
    main,
    move_screenshots,
    newest_mtime,
    open_in_windows,
    powershell_string_literal,
    resolve_screenshot_dir,
    screenshot_paths,
    user_profiles,
)


# -- user_profiles --


def test_user_profiles_named_hit(tmp_path: Path) -> None:
    (tmp_path / 'danny').mkdir()
    assert user_profiles(tmp_path, 'danny') == [tmp_path / 'danny']


def test_user_profiles_named_miss(tmp_path: Path) -> None:
    assert user_profiles(tmp_path, 'ghost') == []


def test_user_profiles_scan_skips_system(tmp_path: Path) -> None:
    for name in ('danny', 'Public', 'Default'):
        (tmp_path / name).mkdir()
    result = user_profiles(tmp_path, None)
    assert result == [tmp_path / 'danny']


def test_user_profiles_nonexistent_root() -> None:
    assert user_profiles(Path('/no/such/root'), None) == []


# -- candidate_dirs --


def test_candidate_dirs_finds_both_subpaths(tmp_path: Path) -> None:
    pictures = tmp_path / 'user' / 'Pictures' / 'Screenshots'
    onedrive = tmp_path / 'user' / 'OneDrive' / 'Pictures' / 'Screenshots'
    pictures.mkdir(parents=True)
    onedrive.mkdir(parents=True)
    result = candidate_dirs(tmp_path, 'user')
    assert set(result) == {pictures, onedrive}


def test_candidate_dirs_empty_when_no_match(tmp_path: Path) -> None:
    (tmp_path / 'user').mkdir()
    assert candidate_dirs(tmp_path, 'user') == []


# -- screenshot_paths --


def test_screenshot_paths_sorted_newest_first(tmp_path: Path) -> None:
    names = ['old.png', 'mid.png', 'new.png']
    for i, name in enumerate(names):
        p = tmp_path / name
        p.write_bytes(b'x')
        os.utime(p, (i * 100, i * 100))
    result = screenshot_paths(tmp_path)
    assert [p.name for p in result] == ['new.png', 'mid.png', 'old.png']


def test_screenshot_paths_filters_non_images(tmp_path: Path) -> None:
    (tmp_path / 'readme.txt').write_text('hi')
    (tmp_path / 'shot.png').write_bytes(b'x')
    result = screenshot_paths(tmp_path)
    assert len(result) == 1
    assert result[0].name == 'shot.png'


def test_screenshot_paths_limit(tmp_path: Path) -> None:
    expected = 2
    for i in range(5):
        (tmp_path / f's{i}.png').write_bytes(b'x')
    assert len(screenshot_paths(tmp_path, limit=2)) == expected


@pytest.mark.parametrize('suffix', sorted(IMAGE_SUFFIXES))
def test_screenshot_paths_accepts_all_image_suffixes(
    tmp_path: Path,
    suffix: str,
) -> None:
    (tmp_path / f'img{suffix}').write_bytes(b'x')
    assert len(screenshot_paths(tmp_path)) == 1


# -- newest_mtime --


def test_newest_mtime_empty_dir(tmp_path: Path) -> None:
    assert newest_mtime(tmp_path) == NO_SCREENSHOTS_YET


def test_newest_mtime_returns_float(tmp_path: Path) -> None:
    (tmp_path / 'a.png').write_bytes(b'x')
    assert isinstance(newest_mtime(tmp_path), float)
    assert newest_mtime(tmp_path) != NO_SCREENSHOTS_YET


# -- latest_screenshot --


def test_latest_screenshot_raises_on_empty(tmp_path: Path) -> None:
    with pytest.raises(ScreenshotError, match='No screenshots found'):
        latest_screenshot(tmp_path)


def test_latest_screenshot_returns_newest(tmp_path: Path) -> None:
    for i, name in enumerate(['old.png', 'new.png']):
        p = tmp_path / name
        p.write_bytes(b'x')
        os.utime(p, (i * 100, i * 100))
    assert latest_screenshot(tmp_path).name == 'new.png'


# -- resolve_screenshot_dir --


def test_resolve_screenshot_dir_override(tmp_path: Path) -> None:
    result = resolve_screenshot_dir(str(tmp_path), Path('/unused'), None)
    assert result == tmp_path


def test_resolve_screenshot_dir_override_bad_path() -> None:
    with pytest.raises(ScreenshotError, match='Not a directory'):
        resolve_screenshot_dir('/no/such/dir', Path('/unused'), None)


def test_resolve_screenshot_dir_no_candidates(tmp_path: Path) -> None:
    with pytest.raises(ScreenshotError, match='No screenshots directory'):
        resolve_screenshot_dir(None, tmp_path, None)


def test_resolve_screenshot_dir_picks_newest(tmp_path: Path) -> None:
    user = tmp_path / 'user'
    pics = user / 'Pictures' / 'Screenshots'
    od = user / 'OneDrive' / 'Pictures' / 'Screenshots'
    pics.mkdir(parents=True)
    od.mkdir(parents=True)
    old = pics / 'old.png'
    old.write_bytes(b'x')
    os.utime(old, (100, 100))
    new = od / 'new.png'
    new.write_bytes(b'x')
    os.utime(new, (200, 200))
    result = resolve_screenshot_dir(None, tmp_path, 'user')
    assert result == od


# -- free_destination --


def test_free_destination_no_conflict(tmp_path: Path) -> None:
    target = tmp_path / 'shot.png'
    assert free_destination(target) == target


def test_free_destination_suffixes_on_conflict(tmp_path: Path) -> None:
    target = tmp_path / 'shot.png'
    target.write_bytes(b'x')
    result = free_destination(target)
    assert result == tmp_path / 'shot-1.png'


def test_free_destination_increments(tmp_path: Path) -> None:
    for name in ['shot.png', 'shot-1.png', 'shot-2.png']:
        (tmp_path / name).write_bytes(b'x')
    assert free_destination(tmp_path / 'shot.png') == tmp_path / 'shot-3.png'


# -- move_screenshots --


def test_move_screenshots_moves_files(tmp_path: Path) -> None:
    src = tmp_path / 'src'
    dst = tmp_path / 'dst'
    src.mkdir()
    (src / 'a.png').write_bytes(b'img')
    moved = move_screenshots([src / 'a.png'], dst)
    assert len(moved) == 1
    assert moved[0].is_file()
    assert not (src / 'a.png').exists()


def test_move_screenshots_creates_dest(tmp_path: Path) -> None:
    src = tmp_path / 'a.png'
    src.write_bytes(b'x')
    dst = tmp_path / 'new' / 'dir'
    move_screenshots([src], dst)
    assert (dst / 'a.png').is_file()


def test_move_screenshots_deconflicts(tmp_path: Path) -> None:
    src = tmp_path / 'src'
    dst = tmp_path / 'dst'
    src.mkdir()
    dst.mkdir()
    (dst / 'a.png').write_bytes(b'existing')
    (src / 'a.png').write_bytes(b'new')
    moved = move_screenshots([src / 'a.png'], dst)
    assert moved[0].name == 'a-1.png'


def test_move_screenshots_rejects_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ScreenshotError, match='No such file'):
        move_screenshots([tmp_path / 'gone.png'], tmp_path / 'dst')


def test_move_screenshots_rejects_file_as_dest(tmp_path: Path) -> None:
    src = tmp_path / 'a.png'
    src.write_bytes(b'x')
    dst = tmp_path / 'notadir'
    dst.write_bytes(b'x')
    with pytest.raises(ScreenshotError, match='Not a directory'):
        move_screenshots([src], dst)


# -- powershell_string_literal --


@pytest.mark.parametrize(
    ('value', 'expected'),
    [
        ('simple', "'simple'"),
        ("it's here", "'it''s here'"),
        ("a''b", "'a''''b'"),
        ('$var', "'$var'"),
    ],
)
def test_powershell_string_literal(value: str, expected: str) -> None:
    assert powershell_string_literal(value) == expected


# -- SKIPPED_WINDOWS_USERS is a frozenset --


def test_skipped_users_is_frozen() -> None:
    assert isinstance(SKIPPED_WINDOWS_USERS, frozenset)


# -- main() arg parsing --


def test_main_no_args_defaults_to_take() -> None:
    with (
        patch('screenshot_cli.capture_screen') as mock_capture,
        patch('screenshot_cli.resolve_screenshot_dir') as mock_resolve,
        patch('screenshot_cli.emit_path'),
        patch('sys.argv', ['screenshot_cli.py']),
    ):
        mock_resolve.return_value = Path('/fake')
        mock_capture.return_value = Path('/fake/shot.png')
        main()
        mock_capture.assert_called_once_with(Path('/fake'))


# -- Windows interop, with stand-ins for wslpath and powershell.exe --


TAKEN_AT = datetime(2026, 12, 1, 9, 30, 5, tzinfo=UTC)
Runner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]


@pytest.fixture
def windows_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A PATH holding only a fake wslpath and a powershell.exe."""
    tools = tmp_path / 'tools'
    tools.mkdir()
    scripts = {
        'wslpath': 'echo "C:${2//\\//\\\\}"',
        'powershell.exe': 'exit 0',
    }
    for name, body in scripts.items():
        (tools / name).write_text(f'#!/bin/bash\n{body}\n')
        (tools / name).chmod(0o755)
    monkeypatch.setenv('PATH', str(tools))
    return tools


def finished(
    returncode: int = 0,
    stderr: str = '',
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], returncode, '', stderr)


@pytest.mark.usefixtures('windows_tools')
def test_capture_screen_names_the_file_like_windows_does(
    tmp_path: Path,
) -> None:
    shots = tmp_path / 'shots'
    target = shots / 'Screenshot 2026-12-01 093005.png'
    commands: list[str] = []

    def runner(
        command: Sequence[str],
    ) -> subprocess.CompletedProcess[str]:
        commands.append(command[-1])
        target.write_bytes(b'png')
        return finished()

    assert capture_screen(shots, TAKEN_AT, runner) == target
    windows_target = 'C:' + str(target).replace('/', '\\')
    assert commands[0].startswith(f"$OutPath = '{windows_target}'")


@pytest.mark.usefixtures('windows_tools')
@pytest.mark.parametrize(
    ('result', 'message'),
    [
        (finished(1, 'access denied'), 'Capture failed: access denied'),
        (finished(1), 'Capture failed: no output'),
        (finished(), 'wrote nothing'),
    ],
)
def test_capture_screen_reports_failures(
    tmp_path: Path,
    result: subprocess.CompletedProcess[str],
    message: str,
) -> None:
    with pytest.raises(ScreenshotError, match=message):
        capture_screen(tmp_path, TAKEN_AT, lambda _command: result)


@pytest.mark.usefixtures('windows_tools')
def test_open_in_windows_reports_failure(tmp_path: Path) -> None:
    with pytest.raises(ScreenshotError, match=r'Could not open .*: no app'):
        open_in_windows(
            tmp_path / 'a.png',
            lambda _command: finished(1, 'no app'),
        )


@pytest.mark.parametrize('action', [capture_screen, open_in_windows])
def test_interop_needs_powershell(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    action: Callable[[Path], object],
) -> None:
    monkeypatch.setenv('PATH', str(tmp_path))
    with pytest.raises(ScreenshotError, match='only works from WSL'):
        action(tmp_path / 'a.png')


@pytest.mark.parametrize(
    ('translated', 'expected'),
    [
        ('C:\\My Shots\\a.png', 'file:///C:/My%20Shots/a.png'),
        ('\\\\wsl.localhost\\deb\\a.png', 'file://wsl.localhost/deb/a.png'),
    ],
)
@pytest.mark.usefixtures('windows_tools')
def test_display_path_is_a_clickable_url(
    monkeypatch: pytest.MonkeyPatch,
    translated: str,
    expected: str,
) -> None:
    monkeypatch.setattr('screenshot_cli.windows_path', lambda _p: translated)
    assert display_path(Path('/mnt/c/a.png')) == expected


def test_display_path_is_none_when_wslpath_fails(
    windows_tools: Path,
) -> None:
    (windows_tools / 'wslpath').write_text('#!/bin/bash\nexit 1\n')
    assert display_path(Path('/a.png')) is None


# -- main() actions --


@pytest.fixture
def shots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """SCREENSHOT_DIR with old.png and new.png, and no Windows tools."""
    directory = tmp_path / 'shots'
    directory.mkdir()
    for mtime, name in enumerate(['old.png', 'new.png']):
        (directory / name).write_bytes(b'x')
        os.utime(directory / name, (mtime * 100, mtime * 100))
    monkeypatch.setenv('SCREENSHOT_DIR', str(directory))
    monkeypatch.setenv('PATH', str(tmp_path / 'no-tools'))
    monkeypatch.chdir(tmp_path)
    return directory


def run_main(monkeypatch: pytest.MonkeyPatch, *argv: str) -> None:
    monkeypatch.setattr('sys.argv', ['screenshot_cli.py', *argv])
    main()


@pytest.mark.parametrize(
    ('argv', 'expected'),
    [
        (['latest'], ['new.png']),
        (['list'], ['new.png', 'old.png']),
        (['list', '-n', '1'], ['new.png']),
    ],
)
def test_main_prints_plain_paths_newest_first_when_piped(
    shots: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    expected: list[str],
) -> None:
    run_main(monkeypatch, *argv)
    printed = capsys.readouterr().out.splitlines()
    assert printed == [str(shots / name) for name in expected]


def test_main_dir_prints_the_screenshots_folder(
    shots: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_main(monkeypatch, 'dir')
    assert capsys.readouterr().out.strip() == str(shots)


@pytest.mark.usefixtures('shots')
def test_main_uri_falls_back_to_the_path_without_wslpath(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_main(monkeypatch, 'uri', 'a b.png')
    assert capsys.readouterr().out.strip() == 'a b.png'


def test_main_move_takes_files_to_dest(
    shots: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dest = tmp_path / 'kept'
    run_main(monkeypatch, 'move', str(shots / 'old.png'), '--dest', str(dest))
    assert capsys.readouterr().out.strip() == str(dest / 'old.png')
    assert (dest / 'old.png').is_file()
    assert not (shots / 'old.png').exists()


@pytest.mark.parametrize(
    ('argv', 'exit_code', 'message'),
    [
        (['move', 'a.png'], 2, 'move requires --dest'),
        (['move', '--dest', 'd'], 2, 'move requires at least one path'),
        (['uri'], 2, 'uri requires at least one path'),
        (['move', 'gone.png', '--dest', 'd'], 1, 'No such file: gone.png'),
        (['open'], 1, 'only works from WSL'),
        (['list', '-n', '0'], 1, 'No screenshots found'),
    ],
)
@pytest.mark.usefixtures('shots')
def test_main_errors_exit_non_zero_with_a_reason(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    exit_code: int,
    message: str,
) -> None:
    with pytest.raises(SystemExit) as error:
        run_main(monkeypatch, *argv)
    assert error.value.code == exit_code
    assert message in capsys.readouterr().err


def test_main_open_defaults_to_the_newest(
    shots: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened: list[Path] = []
    monkeypatch.setattr('screenshot_cli.open_in_windows', opened.append)
    run_main(monkeypatch, 'open')
    run_main(monkeypatch, 'open', str(shots / 'old.png'))
    assert opened == [shots / 'new.png', shots / 'old.png']


def test_main_at_a_terminal_links_the_path_and_copies_it(
    shots: Path,
    windows_tools: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    copied = tmp_path / 'clipboard'
    clip = windows_tools / 'clip.exe'
    clip.write_text(f'#!/bin/bash\nread -r line; echo "$line" > {copied}\n')
    clip.chmod(0o755)
    monkeypatch.setenv('PATH', str(windows_tools))
    monkeypatch.setattr('sys.stdout.isatty', lambda: True)
    run_main(monkeypatch, 'latest')
    newest = shots / 'new.png'
    assert capsys.readouterr().out.strip() == f'file:///C:{newest}'
    assert copied.read_text().strip() == str(newest)

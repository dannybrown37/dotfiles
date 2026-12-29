"""One-shot timers from Windows Task Scheduler, for WSL.

Windows holds the timer, so it outlives tmux and WSL, and starts WSL when it
fires. WSL here runs without systemd, and without a running cron.
"""

import os
import pwd
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol
from xml.sax.saxutils import escape

SCHTASKS = 'schtasks.exe'
SCHTASKS_PATH = '/mnt/c/Windows/System32/schtasks.exe'
TIMEOUT_SECONDS = 30
# conhost --headless: otherwise a console window pops up when it fires.
TASK_XML = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers>
    <TimeTrigger>
      <StartBoundary>{start}</StartBoundary>
      <Enabled>true</Enabled>
    </TimeTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
  </Settings>
  <Actions>
    <Exec>
      <Command>%SystemRoot%\\System32\\conhost.exe</Command>
      <Arguments>{arguments}</Arguments>
    </Exec>
  </Actions>
</Task>
"""


class Timer(Protocol):
    def check(self) -> None: ...

    def create(
        self,
        task: str,
        start_at: float,
        command: Sequence[str],
    ) -> None: ...

    def delete(self, task: str) -> bool: ...


def task_xml(
    start_at: float,
    distro: str,
    user: str,
    command: Sequence[str],
) -> str:
    start = datetime.fromtimestamp(start_at, UTC)
    arguments = subprocess.list2cmdline(
        [
            *('--headless', 'wsl.exe', '-d', distro, '-u', user),
            *('--cd', '/', '--exec', *command),
        ],
    )
    return TASK_XML.format(
        start=start.strftime('%Y-%m-%dT%H:%M:%SZ'),
        arguments=escape(arguments),
    )


class WindowsTimer:
    def __init__(self) -> None:
        self.schtasks = shutil.which(SCHTASKS) or shutil.which(SCHTASKS_PATH)
        self.distro = os.environ.get('WSL_DISTRO_NAME', '')

    def check(self) -> None:
        if self.schtasks is None or not self.distro:
            msg = (
                '--at needs WSL with Windows Task Scheduler '
                f'({SCHTASKS} and WSL_DISTRO_NAME not both found)'
            )
            raise ValueError(msg)

    def run(self, *args: str) -> str:
        """The error text, or '' when it worked."""
        try:
            result = subprocess.run(  # noqa: S603
                [self.schtasks or SCHTASKS, *args],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                errors='replace',
                check=False,
                timeout=TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            return str(error)
        if result.returncode == 0:
            return ''
        return (result.stderr or result.stdout).strip() or 'no output'

    def create(
        self,
        task: str,
        start_at: float,
        command: Sequence[str],
    ) -> None:
        self.check()
        user = pwd.getpwuid(os.getuid()).pw_name
        xml = task_xml(start_at, self.distro, user, command)
        with tempfile.TemporaryDirectory(prefix='fleet-timer-') as folder:
            path = Path(folder) / 'task.xml'
            path.write_text(xml, encoding='utf-16')
            windows_path = subprocess.run(  # noqa: S603
                ['wslpath', '-w', str(path)],  # noqa: S607
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            error = self.run('/Create', '/TN', task, '/XML', windows_path)
        if error:
            msg = f'Windows Task Scheduler refused the timer: {error}'
            raise ValueError(msg)

    def delete(self, task: str) -> bool:
        return not self.run('/Delete', '/F', '/TN', task)

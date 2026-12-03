"""Shared pytest setup for scripts/.

githooks/pre-push runs this suite with git's hook env. GIT_DIR and friends
would point every test's `git` at the real clone, so drop them before any
test or fixture copies os.environ.
"""

import os
import subprocess

for _var in subprocess.run(
    ['git', 'rev-parse', '--local-env-vars'],  # noqa: S607
    capture_output=True,
    text=True,
    check=True,
).stdout.split():
    os.environ.pop(_var, None)

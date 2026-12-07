"""The steps every model's own setup script shares to make its venv (#136).

Owner 2026-12-04: "All Venv ,model inference setup can only ever be auto setup via nunba" and "all
model inference via model management only ever, if we are manually creating then it;s not part of
product".  A model row's ``git_prepare`` script (servers/avatarforcing/setup_model.py,
servers/acestep_setup/setup_model.py) runs on the app's venv creator before the model's own Python
exists, so this module uses only the standard library and HARTOS's own core package (which that
interpreter already holds: python-embed has HARTOS in its site-packages), and is imported by those
scripts from the folder beside them.

The rule a venv must meet is the launcher's (core.venv_paths.venv_mismatch_at): made by the app's
venv creator, on this Python's minor version.  A venv any other Python made - a hand-built one -
is moved aside (never wiped, never used) and the model's own one is built.
"""
import os
import shutil
import subprocess
import time
from pathlib import Path
import sys


def python_in(venv: Path) -> Path:
    return venv / 'Scripts' / 'python.exe' if os.name == 'nt' else venv / 'bin' / 'python'


# The one venv rule is the launcher's (core.venv_paths).  The app's python-embed has HARTOS in its
# site-packages; a source run finds it at the checkout root, three folders up from this one.
sys.path.append(str(Path(__file__).resolve().parents[3]))
from core import venv_paths  # noqa: E402  (loads core/__init__ too: ~10 core modules, requests)


def creator_home() -> Path:
    """The home a venv made by this interpreter records (core.venv_paths._creator_home): the
    caller runs a setup script with the app's venv creator (venv_paths.venv_creator_python)."""
    return Path(venv_paths._creator_home()).resolve()


def made_by_this_python(venv: Path) -> bool:
    """The venv's python exists and the launcher would run it: core.venv_paths.venv_mismatch_at,
    the one rule (review rv_demo3: this was a second copy of it)."""
    return python_in(venv).is_file() and venv_paths.venv_mismatch_at(str(venv)) is None


def set_aside(venv: Path, say) -> None:
    """Move a venv this setup must not use out of the way: renamed, not deleted."""
    if venv.exists():
        aside = venv.with_name(f'{venv.name}.unmanaged-{time.strftime("%Y%m%d-%H%M%S")}')
        say(f'{venv} was not built by the app: moved to {aside.name}, not used')
        venv.rename(aside)


def existing(path: Path) -> Path:
    """The path, or its nearest existing parent (where its bytes will land), links resolved."""
    path = Path(path).resolve()
    while not path.exists() and path.parent != path:
        path = path.parent
    return path


def need_free(where: str, path, bytes_needed: int) -> None:
    """Stop, saying how much is free, when the drive holding ``path`` is short."""
    free = shutil.disk_usage(path).free
    if free < bytes_needed:
        raise SystemExit(f'needs {bytes_needed / 2**30:.0f} GB free on {where}; '
                         f'{free / 2**30:.1f} GB is free')


def run(cmd, timeout, say, quiet=False):
    """Run a step, its output streamed to the setup log unless quiet; its exit code."""
    if not quiet:
        say('$ ' + ' '.join(str(c) for c in cmd))
    return subprocess.run([str(c) for c in cmd], timeout=timeout, stdin=subprocess.DEVNULL,
                          capture_output=quiet).returncode

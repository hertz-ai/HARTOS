"""The steps every model's own setup script shares to make its venv (#136).

Owner 2026-12-04: "All Venv ,model inference setup can only ever be auto setup via nunba" and "all
model inference via model management only ever, if we are manually creating then it;s not part of
product".  A model row's ``git_prepare`` script (servers/avatarforcing/setup_model.py,
servers/acestep_setup/setup_model.py) runs on the app's venv creator before the model's own Python
exists, so this module is standard library only, and is imported by those scripts from the folder
beside them.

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


def creator_home() -> Path:
    """The home a venv made by this interpreter records: the caller runs a setup script with the
    app's venv creator (core.venv_paths.venv_creator_python)."""
    base = getattr(sys, '_base_executable', None) or sys.executable
    return Path(base).resolve().parent


def made_by_this_python(venv: Path) -> bool:
    """The venv's python exists and this interpreter's install made it, on its minor version."""
    cfg = venv / 'pyvenv.cfg'
    if not python_in(venv).is_file() or not cfg.is_file():
        return False
    values = {}
    for line in cfg.read_text(encoding='utf-8', errors='replace').splitlines():
        key, sep, value = line.partition('=')
        if sep:
            values[key.strip().lower()] = value.strip()
    home = values.get('home', '')
    version = values.get('version') or values.get('version_info') or ''
    return (bool(home) and Path(home).is_dir()
            and os.path.normcase(str(Path(home).resolve())) == os.path.normcase(str(creator_home()))
            and '.'.join(version.split('.')[:2]) == '%d.%d' % sys.version_info[:2])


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

"""Make an ACE-Step 1.5 checkout ready for HARTOS's singing sidecar (servers/acestep_server.py).

Owner 2026-12-04: "All Venv ,model inference setup can only ever be auto setup via nunba" and
"all model inference via model management only ever, if we are manually creating then it;s not
part of product".  Until this step existed, the row only cloned the repo; the only venv that ever
ran ACE-Step was built by hand.  RuntimeToolManager.setup_tool runs this once the checkout is
cloned (the row's ``git_prepare``), on its setup thread under the tool's setup lock, never on a
reply:

    <python> setup_model.py <model folder>

1. Disk: the venv (upstream's own CUDA torch ~2.6 GB, ~6 GB installed) and, when the main model is
   not there yet, its checkpoints need room on the model folder's drive, and pip unpacks wheels in
   the temp folder.  Short of room, it stops and says how much is free: it never fills a drive.
2. ``<model folder>/.venv``: made by the interpreter that creates venvs (the caller's: the app's
   python-embed in a frozen build), with upstream's own pip install - the checkout's
   requirements.txt, then its nano-vllm (acestep/third_parts/nano-vllm).  Nothing is chosen here:
   the torch/triton/flash-attn pins and their platform markers are upstream's.  A package
   requirements.txt names with no version at all is held to the range upstream's own
   pyproject.toml gives it, as pip constraints (#177: requirements.txt leaves torchao open, pip
   took 0.18.0, which needs torch >= 2.11, beside upstream's torch 2.7.1 on Windows; pyproject.toml
   says torchao>=0.16.0,<0.17.0).  The venv cannot see the app's packages, so it carries its own
   torch (hevolve-66e6 12-04).
3. A ``.venv`` that is not this step's own - no MARKER or BUILDING in it, or made by any other
   Python than the app's venv creator - is moved aside to ``.venv.unmanaged-<time>`` and never
   used: a venv built by hand must not stand in for setup.  Moved, never wiped (deletions here are
   unrecoverable), so a venv the app made from an earlier Python minor version is kept beside the
   new one until someone removes it.  The launcher's own rule is separate and does not read
   MARKER: RuntimeToolManager starts a tool's ``.venv`` only when the app's venv creator made it
   (core.venv_paths.venv_mismatch_at).
4. The main model: ACE-Step's own ``ensure_main_model`` into ``<model folder>/checkpoints`` (the
   directory acestep_server.py hands it as ACESTEP_CHECKPOINTS_DIR); a model already there is
   not fetched again.
5. Ready = MARKER of this RECIPE in a venv the app's venv creator made, and the main model
   present.  MARKER is written only after the venv imported what the sidecar imports
   (``acestep.api_server``) and what loading the model imports (``transformers.modeling_utils``,
   which imports torchao: #177's venv imported the first and failed on the second), so the venv
   half of a later check reads files only, with no heavy import on each setup run; the main-model
   half runs ACE-Step's ``check_main_model_exists`` in the venv's own Python.  Starting the
   sidecar runs neither.  A venv an older recipe marked is this step's own and is not ready: pip
   runs in it again (no rebuild, its packages stay), so a fix to the recipe reaches venvs already
   built.

Every step is skipped when its result is already there.  Exit code 0 = ready; otherwise the last
line says what failed.  Standard library only: it runs before the model's own Python exists.
"""
import re
import subprocess
import sys
import time
from pathlib import Path

# The steps every model's setup shares (servers/venv_setup_steps.py, beside this folder).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from venv_setup_steps import (  # noqa: E402
    creator_home, existing, made_by_this_python, need_free, python_in, run as _run, set_aside)

#: Written into the venv by this step, last, once the venv imports the sidecar's packages.
MARKER = 'hartos_setup.txt'
#: The build MARKER vouches for.  Raise it when venvs already built must get a change to the
#: build: 2 = open requirements held to upstream's pyproject.toml, model-load import checked (#177).
#: The first recipe's MARKER carried no number.
RECIPE = 2
#: The pip constraints file (upstream_pins), kept in the venv beside MARKER.
PINS = 'hartos_constraints.txt'
#: Written the moment this step creates the venv: an interrupted setup's venv is this step's own
#: and is finished in place next time, never moved aside (one ~5 GB copy per interruption).
BUILDING = 'hartos_setup.building'
#: The venv with upstream's CUDA torch + packages (~6 GB) and room to unpack; the main model
#: (~5 GB) is added to it when it still has to be fetched.
VENV_BYTES = 8 * 2**30
MODEL_BYTES = 6 * 2**30
MIN_FREE_TEMP_BYTES = 3 * 2**30
PIP = ['-m', 'pip', 'install', '--no-warn-script-location', '--no-cache-dir']
#: What acestep_server.py imports once the venv starts it (sys.path gets the checkout first), and
#: what loading the model imports (transformers.modeling_utils imports torchao).
PROBE = ('import sys; sys.path.insert(0, sys.argv[1]); import uvicorn; '
         'from acestep.api_server import app; import transformers.modeling_utils')
MAIN_MODEL = ('import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); '
              'from acestep.model_downloader import ensure_main_model, check_main_model_exists; '
              'ok, msg = ensure_main_model(Path(sys.argv[2])); print(msg); '
              'sys.exit(0 if ok and check_main_model_exists(Path(sys.argv[2])) else 1)')
HAS_MAIN_MODEL = ('import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); '
                  'from acestep.model_downloader import check_main_model_exists; '
                  'sys.exit(0 if check_main_model_exists(Path(sys.argv[2])) else 1)')



def say(msg):
    print(f'[acestep setup] {msg}', flush=True)


def run(cmd, timeout, quiet=False):
    return _run(cmd, timeout, say, quiet=quiet)


def marked(venv: Path) -> bool:
    """MARKER written by this RECIPE (an older one's, or none, is not ready)."""
    try:
        found = re.search(r'\brecipe (\d+)\b', (venv / MARKER).read_text(encoding='utf-8'))
    except OSError:
        return False
    return bool(found) and int(found.group(1)) == RECIPE


def write_marker(venv: Path) -> None:
    (venv / MARKER).write_text(f'built by HARTOS acestep setup, recipe {RECIPE}, '
                               f'{time.strftime("%Y-%m-%d %H:%M:%S")}\n', encoding='utf-8')


def _requirement(line: str):
    """(normalised name, its line with the extras dropped, whether it names a version or a URL)
    of one requirement, or None for a comment, a blank or a pip option."""
    line = line.split(' #', 1)[0].strip()
    m = re.match(r'([A-Za-z0-9][A-Za-z0-9._-]*)\s*(\[[^\]]*\])?(.*)$', line)
    if not m:  # a blank, a comment or an option (--extra-index-url ...)
        return None
    bare = line if m.group(2) is None else line[:m.start(2)] + line[m.end(2):]
    return (re.sub(r'[-_.]+', '-', m.group(1)).lower(), bare,
            bool(m.group(3).split(';', 1)[0].strip()))


def upstream_pins(model_dir: Path) -> list:
    """pyproject.toml's own versioned lines for the packages requirements.txt names with no
    version on any line: the pip constraints its install is held to.  Empty without pyproject.toml."""
    pyproject = model_dir / 'pyproject.toml'
    if not pyproject.is_file():
        return []
    import tomllib
    listed = {}
    for line in (model_dir / 'requirements.txt').read_text(encoding='utf-8').splitlines():
        req = _requirement(line)
        if req:
            listed[req[0]] = listed.get(req[0], False) or req[2]
    deps = tomllib.loads(pyproject.read_text(encoding='utf-8')).get('project', {}).get('dependencies', [])
    pins = []
    for dep in deps:
        req = _requirement(dep)
        if req and req[2] and listed.get(req[0]) is False:
            pins.append(req[1])
    return pins


def base_ok(venv: Path) -> bool:
    """Made by the app's venv creator (the launcher's rule, core.venv_paths.venv_mismatch_at):
    any other venv, a hand-built one included, is never used."""
    return made_by_this_python(venv)


def imports_ok(venv: Path, model_dir: Path) -> bool:
    return base_ok(venv) and run([python_in(venv), '-c', PROBE, model_dir], timeout=600,
                                 quiet=True) == 0


def has_main_model(venv: Path, model_dir: Path, ckpt: Path) -> bool:
    return run([python_in(venv), '-c', HAS_MAIN_MODEL, model_dir, ckpt], timeout=120, quiet=True) == 0


def venv_ready(venv: Path) -> bool:
    """Built by this step to the end (MARKER is written only once the import check passed), by
    the app's venv creator.  Files only: no heavy import on every start of the sidecar."""
    return marked(venv) and base_ok(venv)


def is_ready(venv: Path, model_dir: Path, ckpt: Path) -> bool:
    return venv_ready(venv) and has_main_model(venv, model_dir, ckpt)


def ours(venv: Path) -> bool:
    """Built, or being built, by this step (by any recipe) with the app's venv creator."""
    return ((venv / MARKER).is_file() or (venv / BUILDING).is_file()) and base_ok(venv)


def set_aside_unmanaged(venv: Path) -> None:
    """A .venv this step did not make is never used (a hand-built one hid that nothing built it)."""
    if not ours(venv):
        set_aside(venv, say)


def check_disk(venv: Path, need_model: bool = False, ckpt: Path = None) -> None:
    """Room for the venv (its drive and the temp folder's) and, when the main model has to be
    fetched, for it on the drive its checkpoints folder really lives on (it may be a link)."""
    import tempfile
    need_free("the model folder's drive", existing(venv.parent), VENV_BYTES)
    need_free("the temp folder's drive", tempfile.gettempdir(), MIN_FREE_TEMP_BYTES)
    if need_model and ckpt is not None:
        check_model_disk(ckpt)


def check_model_disk(ckpt: Path) -> None:
    need_free("the checkpoints folder's drive", existing(ckpt), MODEL_BYTES)


def make_venv(venv: Path, model_dir: Path) -> None:
    if venv_ready(venv):
        say('venv ready')
        return
    marker = venv / MARKER
    if marker.exists():
        marker.unlink()  # rebuilt below: not ready until it imports again
    if not base_ok(venv):
        if run([sys.executable, '-m', 'venv', '--clear', venv], timeout=600) != 0:
            raise SystemExit('could not create the venv')
    (venv / BUILDING).write_text('', encoding='utf-8')
    py = python_in(venv)
    run([py, *PIP, '--upgrade', 'pip'], timeout=600)
    pins = venv / PINS
    pins.write_text(''.join(f'{p}\n' for p in upstream_pins(model_dir)), encoding='utf-8')
    # Under the caller's own bound (runtime_manager GIT_PREPARE_TIMEOUT_S, 2 h), so a stuck step
    # is named here first.
    if run([py, *PIP, '-r', model_dir / 'requirements.txt', '-c', pins], timeout=3600) != 0:
        raise SystemExit("pip could not install ACE-Step's requirements.txt (see the lines above)")
    nano = model_dir / 'acestep' / 'third_parts' / 'nano-vllm'
    if nano.is_dir() and run([py, *PIP, nano], timeout=1800) != 0:
        raise SystemExit('pip could not install nano-vllm from the checkout')
    if not imports_ok(venv, model_dir):
        raise SystemExit('the venv was built but cannot import acestep.api_server and '
                         'transformers.modeling_utils (what loading the model needs)')
    write_marker(venv)
    (venv / BUILDING).unlink(missing_ok=True)
    say('venv ready')


def fetch_main_model(venv: Path, model_dir: Path, ckpt: Path) -> None:
    if has_main_model(venv, model_dir, ckpt):
        say('main model ready')
        return
    check_model_disk(ckpt)
    ckpt.mkdir(parents=True, exist_ok=True)
    if run([python_in(venv), '-c', MAIN_MODEL, model_dir, ckpt], timeout=3600) != 0:
        raise SystemExit("ACE-Step's ensure_main_model could not fetch the main model")
    say('main model ready')


def main(argv) -> int:
    if len(argv) not in (1, 2):
        print(__doc__)
        return 2
    model_dir = Path(argv[0]).resolve()
    # A second argument puts the venv elsewhere: only a test of this script uses it.
    venv = Path(argv[1]).resolve() if len(argv) == 2 else model_dir / '.venv'
    ckpt = model_dir / 'checkpoints'
    if not (model_dir / 'acestep' / 'api_server.py').is_file() \
            or not (model_dir / 'requirements.txt').is_file():
        say('the model folder is not an ACE-Step 1.5 checkout (no acestep/api_server.py)')
        return 2
    try:
        if is_ready(venv, model_dir, ckpt):
            say('ready')
            return 0
        if not venv_ready(venv):
            check_disk(venv)  # before anything is moved: a short drive changes nothing
        set_aside_unmanaged(venv)
        make_venv(venv, model_dir)
        fetch_main_model(venv, model_dir, ckpt)
    except SystemExit as e:
        say(f'FAILED: {e}')
        return 1
    except subprocess.TimeoutExpired as e:
        say(f'FAILED: {Path(str(e.cmd[0])).name} ran past {e.timeout:.0f} s')
        return 1
    except Exception as e:  # the last line is the reason the caller is given
        say(f'FAILED: {type(e).__name__}: {e}')
        return 1
    say('ready')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))

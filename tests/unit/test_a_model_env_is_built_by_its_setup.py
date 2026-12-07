"""A model's own Python is one the app built, never one built by hand (#136).

Owner 2026-12-04: "All Venv ,model inference setup can only ever be auto setup via nunba" and "all
model inference via model management only ever, if we are manually creating then it;s not part of
product and there is no point i doing that".  ACE-Step's row only cloned its repo; the only venv that
ever ran it was built by hand (CPython 3.11 from miniconda, 09-21), the face engine's venv here was
built from a miniconda Python too, and the launcher used any ``<tool>/.venv`` it found.  Now:

  * a tool's ``.venv`` is launched only when the app's venv creator built it - the one rule backend
    venvs already follow (core.venv_paths.venv_mismatch_at: pyvenv.cfg ``home`` and Python version);
  * ACE-Step's row has a setup step (servers/acestep_setup/setup_model.py) that builds its venv with
    upstream's own pip install, after moving aside a ``.venv`` it did not make.
"""
import importlib
import importlib.util
import os
import shutil
import sys
from pathlib import Path

import pytest

rm = importlib.import_module('integrations.service_tools.runtime_manager')
vp = importlib.import_module('core.venv_paths')

SETUP = Path(rm.SERVERS_DIR) / 'acestep_setup' / 'setup_model.py'
VERSION = '%d.%d.%d' % sys.version_info[:3]


def _setup_module():
    spec = importlib.util.spec_from_file_location('acestep_setup_model', SETUP)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _venv(venv: Path, home, version=VERSION) -> Path:
    """A venv folder as `python -m venv` leaves it: its python and pyvenv.cfg naming its maker."""
    py = venv / ('Scripts/python.exe' if sys.platform == 'win32' else 'bin/python')
    py.parent.mkdir(parents=True)
    py.write_text('')
    (venv / 'pyvenv.cfg').write_text(f'home = {home}\nversion = {version}\n', encoding='utf-8')
    return py


@pytest.fixture
def rtm(monkeypatch, tmp_path):
    mgr = rm.runtime_tool_manager
    monkeypatch.setattr(mgr.storage, 'get_tool_dir', lambda t: tmp_path / t)
    return mgr


def _host(mgr, tool):
    return os.path.normcase(mgr._resolve_python_for(tool))


def test_acestep_has_a_setup_step_that_builds_its_venv():
    cfg = rm.TOOL_CONFIGS['acestep']
    assert cfg.get('git_prepare') and Path(cfg['git_prepare']) == SETUP
    assert SETUP.is_file()


def test_a_venv_the_app_built_is_launched(rtm, tmp_path):
    py = _venv(tmp_path / 'acestep' / '.venv', vp._creator_home())
    assert _host(rtm, 'acestep') == os.path.normcase(str(py))


def test_a_hand_built_venv_is_never_launched(rtm, tmp_path):
    # ACE-Step's and the face's venvs on the owner's desktop: made from a miniconda Python.
    other = tmp_path / 'miniconda3'
    other.mkdir()
    py = _venv(tmp_path / 'acestep' / '.venv', other, version='3.11.4')
    assert _host(rtm, 'acestep') != os.path.normcase(str(py))


def test_the_rule_is_every_tools_not_one_rows(rtm, tmp_path):
    other = tmp_path / 'miniconda3' / 'envs' / 'ltx-cuda'
    other.mkdir(parents=True)
    face = _venv(tmp_path / 'avatarforcing' / '.venv', other, version='3.10.19')
    assert _host(rtm, 'avatarforcing') != os.path.normcase(str(face))
    built = _venv(tmp_path / 'wan2gp' / '.venv', vp._creator_home())
    assert _host(rtm, 'wan2gp') == os.path.normcase(str(built))


def test_a_venv_without_pyvenv_cfg_is_not_launched(rtm, tmp_path):
    py = tmp_path / 'acestep' / '.venv' / ('Scripts/python.exe' if sys.platform == 'win32' else 'bin/python')
    py.parent.mkdir(parents=True)
    py.write_text('')
    assert _host(rtm, 'acestep') != os.path.normcase(str(py))


# --- the setup step itself (its pure parts; its whole run was proven on the app's python-embed) ---

def test_setup_moves_a_venv_it_did_not_build_aside(tmp_path):
    mod = _setup_module()
    other = tmp_path / 'miniconda3'
    other.mkdir()
    venv = tmp_path / 'model' / '.venv'
    _venv(venv, other, version='3.11.4')
    (venv / mod.MARKER).write_text('a marker copied by hand does not make it ours')
    mod.set_aside_unmanaged(venv)
    assert not venv.exists()
    assert [p.name.startswith('.venv.unmanaged-') for p in venv.parent.iterdir()] == [True]


def test_setup_keeps_the_venv_it_built(tmp_path):
    mod = _setup_module()
    venv = tmp_path / '.venv'
    _venv(venv, mod.creator_home())
    mod.write_marker(venv)
    mod.set_aside_unmanaged(venv)
    assert (venv / mod.MARKER).is_file()
    assert mod.venv_ready(venv)


def test_an_interrupted_setups_own_venv_is_finished_not_moved_aside(tmp_path):
    mod = _setup_module()
    venv = tmp_path / '.venv'
    _venv(venv, mod.creator_home())
    (venv / mod.BUILDING).write_text('')
    mod.set_aside_unmanaged(venv)
    assert venv.is_dir() and [p.name for p in tmp_path.iterdir()] == ['.venv']
    assert not mod.venv_ready(venv)  # not ready until it finished


def test_setup_refuses_instead_of_filling_a_drive(tmp_path, monkeypatch):
    mod = _setup_module()

    class Usage:
        free = 2 * 2**30

    monkeypatch.setattr(shutil, 'disk_usage', lambda p: Usage())
    with pytest.raises(SystemExit) as e:
        mod.check_disk(tmp_path / '.venv')
    assert 'needs 8 GB free' in str(e.value) and '2.0 GB is free' in str(e.value)


def test_the_model_needs_room_where_its_checkpoints_really_live(tmp_path, monkeypatch):
    mod = _setup_module()
    seen = []

    class Usage:
        free = 1 * 2**30

    def usage(p):
        seen.append(os.path.normcase(str(p)))
        return Usage()

    monkeypatch.setattr(shutil, 'disk_usage', usage)
    ckpt = tmp_path / 'not' / 'yet' / 'checkpoints'
    with pytest.raises(SystemExit) as e:
        mod.check_model_disk(ckpt)
    assert "checkpoints folder's drive" in str(e.value)
    assert seen == [os.path.normcase(str(tmp_path.resolve()))]  # its nearest existing folder


def test_a_short_drive_moves_nothing(tmp_path, monkeypatch):
    mod = _setup_module()
    model = tmp_path / 'model'
    (model / 'acestep').mkdir(parents=True)
    (model / 'acestep' / 'api_server.py').write_text('')
    (model / 'requirements.txt').write_text('')
    other = tmp_path / 'miniconda3'
    other.mkdir()
    _venv(model / '.venv', other, version='3.11.4')

    class Usage:
        free = 1 * 2**30

    monkeypatch.setattr(shutil, 'disk_usage', lambda p: Usage())
    assert mod.main([str(model)]) == 1
    assert (model / '.venv').is_dir()  # the old venv stays where it was
    assert not [p for p in model.iterdir() if p.name.startswith('.venv.unmanaged-')]


def test_setup_says_so_when_the_folder_is_not_an_acestep_checkout(tmp_path):
    assert _setup_module().main([str(tmp_path)]) == 2


# --- forward fix of b3e398c77 (review rv_demo3): one venv rule, and a source run never moves ---
# --- the installed app's venv aside ---

def test_the_setup_step_asks_the_launchers_own_rule(tmp_path, monkeypatch):
    """made_by_this_python is core.venv_paths.venv_mismatch_at, not a second copy of it: what
    the launcher refuses, the setup step rebuilds, and the two can never disagree."""
    _setup_module()  # puts servers/ on sys.path and imports the shared steps, as the script does
    steps = sys.modules['venv_setup_steps']
    venv = tmp_path / '.venv'
    _venv(venv, steps.creator_home())
    asked = []
    monkeypatch.setattr(vp, 'venv_mismatch_at', lambda path, label='venv': asked.append(path) or 'no')
    assert steps.made_by_this_python(venv) is False
    assert asked == [str(venv)]
    monkeypatch.setattr(vp, 'venv_mismatch_at', lambda path, label='venv': None)
    assert steps.made_by_this_python(venv) is True


def test_a_source_run_never_sets_up_over_a_venv_it_did_not_build(tmp_path, monkeypatch):
    """A source run on a dev box shares the tool folder with the installed app: its setup step
    would move the app's venv aside.  It says why and does not run the step (the rule Nunba's
    tts/backend_venv.py keeps for its venvs)."""
    other = tmp_path / 'python-embed'
    other.mkdir()
    model = tmp_path / 'acestep'
    _venv(model / '.venv', other)
    ran = []
    monkeypatch.setattr(rm, 'run_bounded', lambda *a, **k: ran.append(a))
    monkeypatch.delattr(sys, 'frozen', raising=False)
    why = rm._git_prepare('acestep', str(SETUP), model)
    assert why and 'does not replace' in why
    assert ran == []
    assert (model / '.venv').is_dir()


# --- #177: singing dead since 12-05.  requirements.txt leaves torchao open, so pip took 0.18.0, ---
# --- which needs torch >= 2.11, into a venv with upstream's torch 2.7.1 (Windows); the check ---
# --- imported acestep.api_server only, which never imports torchao, so the venv was marked ---
# --- ready and every song failed when the model loaded. ---

def _checkout(model: Path, requirements: str, pyproject: str = None) -> Path:
    (model / 'acestep').mkdir(parents=True)
    (model / 'acestep' / 'api_server.py').write_text('')
    (model / 'requirements.txt').write_text(requirements, encoding='utf-8')
    if pyproject is not None:
        (model / 'pyproject.toml').write_text(pyproject, encoding='utf-8')
    return model


# Lines as ACE-Step 1.5's own two files carry them (97ac511).
REQUIREMENTS = """# PyTorch with CUDA 12.8 / 13.0
--extra-index-url https://download.pytorch.org/whl/cu128
torch==2.7.1+cu128; sys_platform == 'win32'
torchvision==0.22.1+cu128; sys_platform == 'win32'
torchvision; sys_platform == 'darwin' and platform_machine == 'arm64'
transformers>=4.51.0,<4.58.0
diffusers
uvicorn[standard]>=0.27.0
torchao
toml
Lycoris_Lora
flash-attn @ https://example.invalid/flash_attn-2.8.2-cp311-cp311-win_amd64.whl ; sys_platform == 'win32'
xxhash
"""
PYPROJECT = """[project]
name = "ace-step"
dependencies = [
    "torch==2.7.1+cu128; sys_platform == 'win32'",
    "torchvision==0.22.1+cu128; sys_platform == 'win32'",
    "transformers>=4.40.0",
    "diffusers>=0.37.0",
    "diskcache>=5.0",
    "torchao>=0.16.0,<0.17.0; platform_machine != 'aarch64'",
    "torchao; platform_machine == 'aarch64'",
    "toml",
    "lycoris-lora[extra]>=3.0",
]
"""


def test_what_requirements_txt_leaves_open_takes_upstreams_own_pin(tmp_path):
    """Only names requirements.txt never pins, held to pyproject.toml's range for them (extras
    dropped: a constraint cannot carry them).  What requirements.txt pins (transformers, torch) and
    what it does not install (diskcache) are left as they are."""
    mod = _setup_module()
    model = _checkout(tmp_path / 'model', REQUIREMENTS, PYPROJECT)
    assert mod.upstream_pins(model) == [
        'diffusers>=0.37.0',
        "torchao>=0.16.0,<0.17.0; platform_machine != 'aarch64'",
        'lycoris-lora>=3.0',
    ]


def test_a_checkout_without_pyproject_holds_nothing(tmp_path):
    mod = _setup_module()
    assert mod.upstream_pins(_checkout(tmp_path / 'model', REQUIREMENTS)) == []


def _build(mod, monkeypatch, venv, model):
    """make_venv with every step answered 0 and the import check passing; the commands it ran."""
    ran = []
    monkeypatch.setattr(mod, 'run', lambda cmd, timeout, quiet=False: ran.append([str(c) for c in cmd]) or 0)
    monkeypatch.setattr(mod, 'imports_ok', lambda v, m: True)
    mod.make_venv(venv, model)
    return ran


def test_the_requirements_install_is_held_to_those_pins(tmp_path, monkeypatch):
    mod = _setup_module()
    model = _checkout(tmp_path / 'model', REQUIREMENTS, PYPROJECT)
    venv = model / '.venv'
    _venv(venv, mod.creator_home())
    ran = _build(mod, monkeypatch, venv, model)
    install = [c for c in ran if '-r' in c]
    assert len(install) == 1
    pins = Path(install[0][install[0].index('-c') + 1])
    assert pins.read_text(encoding='utf-8').splitlines() == mod.upstream_pins(model)


def test_the_check_imports_what_loading_the_model_imports(tmp_path, monkeypatch):
    """The live venv: acestep.api_server imported, transformers.modeling_utils (the model's load)
    raised on torchao.  The check runs the venv's Python on the checkout, so a stand-in checkout
    whose transformers raises the same way is a venv that cannot load the model."""
    mod = _setup_module()
    model = _checkout(tmp_path / 'model', '')
    (model / 'acestep' / '__init__.py').write_text('')
    (model / 'acestep' / 'api_server.py').write_text('app = object()\n')
    (model / 'uvicorn').mkdir()
    (model / 'uvicorn' / '__init__.py').write_text('')
    (model / 'transformers').mkdir()
    (model / 'transformers' / '__init__.py').write_text('')
    broken = model / 'transformers' / 'modeling_utils.py'
    broken.write_text("raise ImportError(\"cannot import name 'ScalingType' from 'torch.nn.functional'\")\n")
    monkeypatch.setattr(mod, 'base_ok', lambda v: True)
    monkeypatch.setattr(mod, 'python_in', lambda v: Path(sys.executable))
    assert mod.imports_ok(tmp_path / '.venv', model) is False
    broken.write_text('')
    assert mod.imports_ok(tmp_path / '.venv', model) is True


def test_a_venv_an_older_setup_built_is_repaired_in_place(tmp_path, monkeypatch):
    """The owner's venv, marked ready by the 12-05 setup: not ready now, still this step's own (not
    moved aside, not rebuilt: its ~6 GB stay), and pip runs in it again under the pins."""
    mod = _setup_module()
    model = _checkout(tmp_path / 'model', REQUIREMENTS, PYPROJECT)
    venv = model / '.venv'
    _venv(venv, mod.creator_home())
    (venv / mod.MARKER).write_text('built by HARTOS acestep setup 2026-12-05 09:46:02\n', encoding='utf-8')
    assert not mod.venv_ready(venv)
    mod.set_aside_unmanaged(venv)
    assert [p.name for p in model.iterdir() if p.name.startswith('.venv')] == ['.venv']
    ran = _build(mod, monkeypatch, venv, model)
    assert not [c for c in ran if '--clear' in c]
    assert [c for c in ran if '-r' in c and '-c' in c]
    assert mod.venv_ready(venv)

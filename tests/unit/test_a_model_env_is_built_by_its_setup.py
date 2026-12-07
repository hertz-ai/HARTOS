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
    (venv / mod.MARKER).write_text('x')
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

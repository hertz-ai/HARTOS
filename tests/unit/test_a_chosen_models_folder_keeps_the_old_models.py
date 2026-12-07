"""A models folder the person chose takes every NEW download and venv; the models and venvs
already set up stay where they are and are used there, never fetched or built again (#149).

Owner 2026-12-05: "we shd be able to tell which disk to use as model download folder" and
"fix em all so that nothing is a constraint coz of storage".  Nunba's desktop/models_location.py
sets HEVOLVE_MODEL_DIR / NUNBA_VENV_ROOT_OVERRIDE to the chosen folder and names the roots in use
until then in HEVOLVE_MODEL_DIR_EARLIER / NUNBA_VENV_ROOT_EARLIER.  ACE-Step and the face engine
each took ~16 min to set up on 12-05: moving the folder must not cost that again.

Review rv_149 (round 1, REJECT) found the old roots must be asked FIRST (a face engine's output
written under the new root flipped the engine to an empty folder, C1), receipts must follow their
tool (M5), what was kept before a move must still be served (H1), an unplugged chosen drive must
not stop the voices (C2), and a test that inherits the app's variables must not reach the real
folders (M6).  Only a root named as earlier is ever read.
"""
import importlib
import os
import sys

import pytest

from core import platform_paths, spoken_media, venv_paths
from integrations.service_tools.model_storage import ModelStorageManager

# The module itself: integrations.service_tools re-exports the module's singleton under the same
# name, so `from integrations.service_tools import model_storage` is the store, not the module.
ms = importlib.import_module('integrations.service_tools.model_storage')


def _tool(root, name):
    d = root / name
    (d / 'weights').mkdir(parents=True, exist_ok=True)
    (d / 'weights' / 'model.bin').write_bytes(b'x')
    return d


@pytest.fixture
def roots(monkeypatch, tmp_path):
    old, new = tmp_path / 'old_models', tmp_path / 'chosen' / 'engines'
    monkeypatch.setenv('HEVOLVE_MODEL_DIR', str(new))
    monkeypatch.setenv('HEVOLVE_MODEL_DIR_EARLIER', str(old))
    return old, new


def test_the_root_is_read_when_used_not_when_the_store_was_built(monkeypatch, tmp_path):
    """The module singleton is built at import; the app sets the folder after."""
    monkeypatch.delenv('HEVOLVE_MODEL_DIR', raising=False)
    store = ModelStorageManager()
    assert store.base_dir == ms.DEFAULT_BASE_DIR
    monkeypatch.setenv('HEVOLVE_MODEL_DIR', str(tmp_path / 'chosen'))
    assert store.base_dir == tmp_path / 'chosen'
    assert store.manifest_file == tmp_path / 'chosen' / 'manifest.json'


def test_a_tool_set_up_before_the_move_is_used_where_it_is(roots):
    old, _new = roots
    earlier = _tool(old, 'acestep')
    store = ModelStorageManager()
    assert store.get_tool_dir('acestep') == earlier
    assert store.is_downloaded('acestep') is True


def test_a_tool_not_set_up_before_goes_to_the_chosen_folder(roots):
    old, new = roots
    _tool(old, 'acestep')
    store = ModelStorageManager()
    assert store.get_tool_dir('diffrhythm') == new / 'diffrhythm'
    assert store.is_downloaded('diffrhythm') is False


def test_an_empty_leftover_folder_under_the_old_root_is_not_a_tool(roots):
    old, new = roots
    (old / 'kokoro' / 'output').mkdir(parents=True)
    assert ModelStorageManager().get_tool_dir('kokoro') == new / 'kokoro'


def test_a_file_written_under_the_new_root_never_moves_an_old_tool(roots):
    """rv_149 C1: the face's owner record under the new root turned the engine's folder empty."""
    old, new = roots
    earlier = _tool(old, 'avatarforcing')
    (new / 'avatarforcing' / 'output').mkdir(parents=True)
    (new / 'avatarforcing' / 'output' / 'abc.owner').write_text('{}')
    assert ModelStorageManager().get_tool_dir('avatarforcing') == earlier


def test_the_face_output_folder_is_beside_the_face_engine(roots, monkeypatch):
    from integrations.service_tools import avatarforcing_tool
    old, _new = roots
    earlier = _tool(old, 'avatarforcing')
    monkeypatch.setattr(ms, 'model_storage', ModelStorageManager())
    assert avatarforcing_tool.face_output_dir() == earlier / 'output'


def test_no_earlier_root_named_means_no_other_folder_is_read(monkeypatch, tmp_path):
    old = tmp_path / 'old_models'
    _tool(old, 'acestep')
    monkeypatch.setenv('HEVOLVE_MODEL_DIR', str(tmp_path / 'chosen'))
    monkeypatch.delenv('HEVOLVE_MODEL_DIR_EARLIER', raising=False)
    assert ModelStorageManager().get_tool_dir('acestep') == tmp_path / 'chosen' / 'acestep'


def test_a_named_base_dir_never_looks_elsewhere(roots, tmp_path):
    old, _new = roots
    _tool(old, 'acestep')
    store = ModelStorageManager(base_dir=tmp_path / 'explicit')
    assert store.get_tool_dir('acestep') == tmp_path / 'explicit' / 'acestep'


def test_an_old_tools_receipt_stays_in_its_own_ledger(roots):
    """rv_149 M5: receipts in the old root's manifest are read and written there."""
    old, new = roots
    _tool(old, 'ltx2')
    store = ModelStorageManager()
    store.mark_downloaded('ltx2', 'hf://Lightricks/LTX-Video', size_bytes=1)
    assert 'ltx2' in store._read_manifest(old / 'manifest.json')['tools']
    assert not (new / 'manifest.json').exists()
    assert store.get_manifest()['tools']['ltx2']['source_url'] == 'hf://Lightricks/LTX-Video'
    assert store.hf_download_is_complete('ltx2') is True
    store.mark_downloaded('bg_remove', 'hf://x/y', size_bytes=0)
    assert 'bg_remove' in store._read_manifest(new / 'manifest.json')['tools']


def test_voices_and_faces_kept_before_the_move_are_still_served(roots):
    """rv_149 H1: what is served and pruned covers the old root too."""
    old, new = roots
    (old / 'luxtts' / 'output').mkdir(parents=True)
    dirs = spoken_media.spoken_media_dirs()
    assert old / 'luxtts' / 'output' in dirs
    assert new / 'avatarforcing' / 'output' in dirs
    assert old / 'avatarforcing' / 'output' in spoken_media.prunable_dirs()


def test_a_receipt_for_a_name_with_folders_is_kept_in_its_roots_ledger(roots):
    """rv_149 R2-B2: 'gguf/<repo>' (hf_model_resolver) wrote <root>/gguf/manifest.json, read by none."""
    _old, new = roots
    store = ModelStorageManager()
    store.mark_downloaded('gguf/org--repo', 'hf://org/repo', size_bytes=0)
    assert 'gguf/org--repo' in store._read_manifest(new / 'manifest.json')['tools']
    assert not (new / 'gguf' / 'manifest.json').exists()
    assert 'gguf/org--repo' in store.get_manifest()['tools']


def _remove_tree(path, ignore_errors=False):
    """shutil.rmtree without os._walk_symlinks_as_files, which this 3.12.3 venv's os lacks against the
    3.12.6 standard library it runs on (rmtree raises AttributeError here, in no shipped build)."""
    for root, dirs, files in os.walk(path, topdown=False):
        for name in files:
            os.remove(os.path.join(root, name))
        for name in dirs:
            os.rmdir(os.path.join(root, name))
    os.rmdir(path)


def test_removing_an_old_tool_clears_its_receipt_in_its_own_ledger(roots, monkeypatch):
    """rv_149 R2-B3: the ledger was picked after the folder was gone."""
    monkeypatch.setattr(ms.shutil, 'rmtree', _remove_tree)
    old, new = roots
    _tool(old, 'luxtts')
    store = ModelStorageManager()
    store.mark_downloaded('luxtts', 'hf://x/luxtts', size_bytes=1)
    store.remove_tool('luxtts')
    assert 'luxtts' not in store._read_manifest(old / 'manifest.json')['tools']
    assert not (new / 'manifest.json').exists()


def test_the_prune_cap_is_measured_on_the_fullest_drive(roots, monkeypatch, tmp_path):
    """rv_149 R2-B1: kept media on the old drive was capped by the new drive's room."""
    from pathlib import Path
    old, new = roots
    new.mkdir(parents=True)
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path / 'home'))
    kept = old / 'luxtts' / 'output' / 'a.wav'
    kept.parent.mkdir(parents=True)
    kept.write_bytes(b'x' * 1000)

    def free(path):  # the old drive nearly full, the new one roomy
        return 10 if str(old) in path else 10 ** 12
    counts = spoken_media.prune_spoken_media(pct_of_free=50, free_bytes=free)
    assert counts['files'] == 1
    assert not kept.exists()


def test_a_test_that_inherits_the_apps_earlier_root_never_reads_the_real_one(monkeypatch):
    """rv_149 M6: Nunba sets HEVOLVE_MODEL_DIR_EARLIER to the real ~/.hevolve/models in its own
    environment; a pytest started from inside the app inherits it."""
    monkeypatch.setenv('HEVOLVE_MODEL_DIR_EARLIER', platform_paths.default_models_root())
    got = ms.earlier_base_dirs()
    assert got and os.path.normcase(str(got[0])) != os.path.normcase(
        platform_paths.default_models_root())


def test_the_default_root_has_one_home():
    assert ms.DEFAULT_BASE_DIR == ms.Path(platform_paths.default_models_root())


# ── venvs ────────────────────────────────────────────────────────────


def _venv(root, backend):
    py = root / backend / ('Scripts/python.exe' if sys.platform == 'win32' else 'bin/python')
    py.parent.mkdir(parents=True, exist_ok=True)
    py.write_bytes(b'')
    return root / backend


@pytest.fixture
def venv_roots(monkeypatch, tmp_path):
    old, new = tmp_path / 'old_venvs', tmp_path / 'chosen' / 'venvs'
    monkeypatch.setenv('NUNBA_VENV_ROOT_OVERRIDE', str(new))
    monkeypatch.setenv('NUNBA_VENV_ROOT_EARLIER', str(old))
    return old, new


def test_a_venv_built_before_the_move_is_used_where_it_is(venv_roots):
    old, _new = venv_roots
    earlier = _venv(old, 'kokoro')
    assert venv_paths.venv_path('kokoro') == str(earlier)
    assert venv_paths.venv_python('kokoro').startswith(str(earlier))


def test_a_new_venv_goes_to_the_chosen_folder(venv_roots):
    _old, new = venv_roots
    assert venv_paths.venv_path('melotts') == str(new / 'melotts')


def test_the_chosen_venv_wins_once_it_exists(venv_roots):
    old, new = venv_roots
    _venv(old, 'f5_tts')
    _venv(new, 'f5_tts')
    assert venv_paths.venv_path('f5_tts') == str(new / 'f5_tts')


def test_an_unplugged_chosen_drive_does_not_stop_the_old_venvs(monkeypatch, tmp_path):
    """rv_149 C2: venv_root() created the override folder on every call, so a missing drive raised
    before a venv still under the old root was found."""
    old = tmp_path / 'old_venvs'
    earlier = _venv(old, 'kokoro')
    gone = tmp_path / 'not_a_file' / 'venvs'
    (tmp_path / 'not_a_file').write_text('a file where the drive should be')
    monkeypatch.setenv('NUNBA_VENV_ROOT_OVERRIDE', str(gone))
    monkeypatch.setenv('NUNBA_VENV_ROOT_EARLIER', str(old))
    assert venv_paths.venv_root() == str(gone)
    assert venv_paths.venv_path('kokoro') == str(earlier)
    assert not os.path.exists(str(gone))


def test_no_earlier_venv_root_named_means_no_other_folder_is_read(monkeypatch, tmp_path):
    _venv(tmp_path / 'old_venvs', 'kokoro')
    monkeypatch.setenv('NUNBA_VENV_ROOT_OVERRIDE', str(tmp_path / 'scratch'))
    monkeypatch.delenv('NUNBA_VENV_ROOT_EARLIER', raising=False)
    assert venv_paths.venv_path('kokoro') == str(tmp_path / 'scratch' / 'kokoro')


def test_the_default_venv_root_is_the_one_venv_root_uses(monkeypatch):
    monkeypatch.delenv('NUNBA_VENV_ROOT_OVERRIDE', raising=False)
    venv_paths.reset_venv_root_cache()
    try:
        assert venv_paths.venv_root() == venv_paths.default_venv_root()
    finally:
        venv_paths.reset_venv_root_cache()

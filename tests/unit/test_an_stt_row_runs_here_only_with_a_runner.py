"""A speech catalog row names the engine that runs it.

The rows whisper_tool writes (populate_stt_catalog) carry, as their backend, the
import name of the engine that decodes them: 'faster_whisper' for a
faster-whisper size and 'sherpa_onnx' for a sherpa-onnx model.  Both are in
STT_ENGINE_IMPORTS, whisper_tool's one public list of the engines it drives.
Nunba's STTLoader downloads and validates a row only when its backend is one of
them, so a row any other writer makes (a Hugging Face repo from Model
Management's hub/install says 'torch') has no runner here.

Until 2026-12-08 the rows said 'torch' and 'onnx', and the answer came from
stt_row_runs_here, a free function over whisper_tool's two id maps (owner on
HARTOS dcdf31b0a: "whisper is not the only STT", "do we have a interface
implements pattern?").  The answer now sits in the loader, read off the row.

    venv/Scripts/python.exe -m pytest tests/unit/test_an_stt_row_runs_here_only_with_a_runner.py -q
"""
import pytest

from integrations.service_tools import whisper_tool
from integrations.service_tools.model_catalog import (
    BACKENDS,
    ModelCatalog,
    ModelEntry,
    ModelType,
    backend_requires_torch,
)


@pytest.fixture
def catalog(tmp_path):
    cat = ModelCatalog(catalog_path=str(tmp_path / 'catalog.json'))
    whisper_tool.populate_stt_catalog(cat)
    return cat


def test_every_faster_whisper_row_names_its_engine(catalog):
    for row_id in whisper_tool._CATALOG_ID_TO_FASTER_WHISPER_SIZE:
        assert catalog.get(row_id).backend == 'faster_whisper', row_id


def test_every_sherpa_row_names_its_engine(catalog):
    for row_id in whisper_tool._CATALOG_ID_TO_SHERPA:
        assert catalog.get(row_id).backend == 'sherpa_onnx', row_id


def test_every_speech_row_names_an_engine_whisper_tool_runs(catalog):
    """In STT_ENGINE_IMPORTS, which STTLoader asks, and in BACKENDS, the
    catalog's one list of backend names."""
    rows = catalog.list_by_type(ModelType.STT)
    assert rows
    for row in rows:
        assert row.backend in whisper_tool.STT_ENGINE_IMPORTS, (row.id, row.backend)
        assert row.backend in BACKENDS, (row.id, row.backend)


def test_a_sherpa_row_needs_no_torch_and_a_faster_whisper_row_still_does(catalog):
    """R1 (model_catalog TORCHLESS_BACKENDS, measured 2026-08-11): Moonshine
    and the other sherpa-onnx rows run on ONNX Runtime, so their download
    installs no CUDA torch.  The faster-whisper rows get it as their 'torch'
    rows did."""
    for row_id in whisper_tool._CATALOG_ID_TO_SHERPA:
        assert backend_requires_torch(catalog.get(row_id).backend) is False, row_id
    for row_id in whisper_tool._CATALOG_ID_TO_FASTER_WHISPER_SIZE:
        assert backend_requires_torch(catalog.get(row_id).backend) is True, row_id


def test_a_row_saved_before_this_change_is_given_its_engine_name_at_boot(tmp_path):
    """An install saved its speech rows with 'torch' and 'onnx'.  The next
    boot's populate brings each saved row up to today's definition
    (update_seeded), so no saved row keeps a name STTLoader refuses."""
    path = str(tmp_path / 'catalog.json')
    before = ModelCatalog(catalog_path=path)
    before.register(ModelEntry(id='stt-faster-whisper-small', name='saved',
                               model_type=ModelType.STT, backend='torch'))
    before.register(ModelEntry(id='stt-sherpa-moonshine-tiny', name='saved',
                               model_type=ModelType.STT, backend='onnx'))
    booted = ModelCatalog(catalog_path=path)     # reads the saved file
    whisper_tool.populate_stt_catalog(booted)
    assert booted.get('stt-faster-whisper-small').backend == 'faster_whisper'
    assert booted.get('stt-sherpa-moonshine-tiny').backend == 'sherpa_onnx'


def test_a_hugging_face_repo_row_names_no_engine_here():
    """hub/install writes 'torch' (Nunba main.py admin_models_hub_install), a
    runtime family, never one of whisper_tool's engines."""
    assert 'torch' not in whisper_tool.STT_ENGINE_IMPORTS
    assert 'onnx' not in whisper_tool.STT_ENGINE_IMPORTS

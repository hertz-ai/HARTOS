"""A main model's image projector has a size in the catalog, so a missing one
is asked about, not refused.

The room check before a model download (Nunba's llama/llama_config.py, the
setup-card ask) sums model_catalog.model_weight_bytes over the files that are
missing.  When any of them has no size it asks nobody and refuses: "its size
is not in the model catalog, so whether it fits cannot be told".
MODEL_WEIGHT_BYTES had the 0.8B's projector and no main model's, so a machine
missing the 4B's weights and projector would never have been asked
(impl_323n, 2 Dec 2026).

The sizes are byte-exact measurements of files on the author's machine.  Each
file was checked whole: its GGUF tensor table ends at its last byte, the same
check that agrees with the 0.8B projector's earlier measured row.
"""
import pytest

from integrations.service_tools.model_catalog import (
    MODEL_WEIGHT_BYTES, ModelCatalog, model_weight_bytes)


def _the_room_check_needs(names):
    """The room check's own rule: the bytes to find free when every size is
    known, else 0, which it answers with a refusal and no question."""
    sizes = [model_weight_bytes(name) for name in names]
    return sum(sizes) if all(sizes) else 0


@pytest.fixture
def catalog(tmp_path):
    seeded = ModelCatalog(str(tmp_path / 'model_catalog.json'))
    seeded._populate_llm_models()          # what get_catalog() does every boot
    return seeded


@pytest.mark.parametrize('row', ['llm-qwen3.5-4b', 'llm-qwen3.5-2b'])
def test_a_missing_main_model_and_its_projector_are_asked_about(catalog, row):
    files = catalog.get(row).files
    missing = [files['model'], files['mmproj']]

    assert _the_room_check_needs(missing) > 0, (
        f'{missing}: a size is missing, so the room check refuses without asking')
    assert _the_room_check_needs(missing) == sum(
        MODEL_WEIGHT_BYTES[name][0] for name in missing)


def test_a_missing_4b_projector_alone_is_asked_about(catalog):
    """The 4B's weights on disk and its projector not: the ask is for the
    projector's own bytes."""
    projector = catalog.get('llm-qwen3.5-4b').files['mmproj']

    assert _the_room_check_needs([projector]) == 672_423_616


@pytest.mark.parametrize('projector, size', [
    ('mmproj-Qwen3.5-4B-F16.gguf', 672_423_616),
    ('mmproj-Qwen3.5-2B-F16.gguf', 668_227_264),
    ('mmproj-Qwen3-VL-2B-F16.gguf', 819_395_232),
])
def test_a_main_models_projector_on_this_machine_has_its_measured_size(projector, size):
    assert model_weight_bytes(projector) == size
    assert MODEL_WEIGHT_BYTES[projector][1].startswith('measured')

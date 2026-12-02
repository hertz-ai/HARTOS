"""Each main model's image projector on this machine has its measured size in
the catalog.

The room check before a model download (Nunba's llama/llama_config.py
_fetch_missing_caption_files) sums model_catalog.model_weight_bytes over the
files that are missing, and refuses without asking when one of them has no
size.  The ask for a main model's missing files, and its proof through that
real room check, belong with the #323 change that routes the chosen preset's
files there (Nunba); this file pins only the sizes it will read.

The sizes are byte-exact measurements of files on the author's machine, each
taken through any link to the file itself.  Each file was checked whole: its
GGUF tensor table ends at its last byte, the same check that agrees with the
0.8B projector's earlier measured row.
"""
import pytest

from integrations.service_tools.model_catalog import MODEL_WEIGHT_BYTES, model_weight_bytes


@pytest.mark.parametrize('projector, size', [
    ('mmproj-Qwen3.5-4B-F16.gguf', 672_423_616),
    ('mmproj-Qwen3.5-2B-F16.gguf', 668_227_264),
    ('mmproj-Qwen3-VL-2B-F16.gguf', 819_395_232),
    ('mmproj-Tiel-Coder-35B-A3B-MTP-BF16.gguf', 902_822_016),
])
def test_a_main_models_projector_on_this_machine_has_its_measured_size(projector, size):
    assert model_weight_bytes(projector) == size
    assert MODEL_WEIGHT_BYTES[projector][1].startswith('measured')

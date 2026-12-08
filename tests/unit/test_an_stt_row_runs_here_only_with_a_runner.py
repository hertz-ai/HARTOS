"""whisper_tool answers whether this computer can run a speech catalog row.

The live speech path picks and loads a model by two id maps only, the
faster-whisper sizes and the sherpa-onnx models (select_whisper_model, the
engine chain).  A row in neither map, such as a Hugging Face repo added from
Model Management (Nunba's hub/install), has nothing here that runs it.

Nunba's STTLoader asks this before it downloads or validates a row.  It used to
import the two private maps itself (review rv_ear E2 on Nunba 3a453233c), so a
rename here would have made every speech download answer False with nothing in
HARTOS knowing why.  The answer now lives with the maps.
"""
from integrations.service_tools import whisper_tool
from integrations.service_tools.whisper_tool import stt_row_runs_here


def test_every_faster_whisper_size_runs_here():
    for row_id in whisper_tool._CATALOG_ID_TO_FASTER_WHISPER_SIZE:
        assert stt_row_runs_here(row_id), row_id


def test_every_sherpa_model_runs_here():
    for row_id in whisper_tool._CATALOG_ID_TO_SHERPA:
        assert stt_row_runs_here(row_id), row_id


def test_a_hugging_face_repo_row_has_no_runner_here():
    assert not stt_row_runs_here('stt-indic-conformer-600m-multilingual')


def test_no_row_has_no_runner():
    assert not stt_row_runs_here(None)
    assert not stt_row_runs_here('')

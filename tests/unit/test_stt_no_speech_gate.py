"""STT anti-hallucination gates (#159, #604, #661).

Three layered gates answer one question — "did a human actually speak?" — and
they live together because touching one without seeing the others is how the
later ones got missed for months.

GATE 1, probabilistic (#159).  A noise/silence window must NOT surface as a
(hallucinated) phrase, and its auto-detected language must NOT leak to the
caller as if a human had spoken it (the live "さて、さて、もみ" → Japanese reply
incident).  When this was written vad_filter=True stripped silent audio
regions, but a short noise burst still decoded to a hallucinated segment; the
post-decode no_speech_prob/avg_logprob gate was what caught it (the detector
is off since 12-04 and the gate is retired since 12-17, see below).

GATE 2, textual (#604).  Whisper is TRAINED to emit bracketed annotations for
non-speech audio — "[Music]", "(applause)" — and it emits them confidently, so
no_speech_prob stays low, avg_logprob stays high, and gate 1 passes them
straight through.  Live 2026-08-04 on the shipped build: the composer held
"(sad music)" and the assistant answered a turn whose entire content was
"(audience laughing)".  Auto-send fires 1s after a final transcript, so an
annotation becomes a user message with no human involved.

GATE 3, energy (#661).  Gates 1 and 2 both ask "does this look like a
caption?".  Whisper also fabricates fluent, grammatical PROSE from silence and
emits it confidently, so it has no bracket to match and no bad score to fail
on.  Live 2026-08-17, conv 730fa326 (media_mode=audio, casual=True) answered
four phantom utterances — "I'm really happy with the reaction.", "I don't think
we're here." and two more.  Nobody said them.  The real STT inputs from that
window measured 0-173 peak RMS against a threshold of 400.  The question that
separates these cases is "was anyone speaking?", which is energy, not text.

Diarization would answer it too, but whisperx and pyannote.audio were never
installed, so the pyannote sidecar never started (it is deleted since 12-02).
A gate built on it could not fire.  Energy needs no dependency.

Gates 2 and 3 sat at `_transcribe_impl`, the one point every engine returns
through, because gate 1 is applied INSIDE two of the three engines and
`_sherpa_transcribe` has never had it — exactly the bypass this placement makes
impossible.

Gates 2 and 3 are gone: their decisions on 2026-11-30 (owner: "remove all the
frigging hand crafted filters which fails"; they dropped real speech), their
code on 2026-12-01.  Gate 1 went on 2026-12-02, came back on 2026-12-04
(room sound had become turns) and is RETIRED since 2026-12-17: on installed
build #53 it dropped real words wholesale (53 of 61 finals kept nothing) and
the owner ruled that every decoded word is transcribed ("the cuyrrent whisper
is discarding lots of real speech words decoded").  A segment with text is
kept whatever its no_speech_prob and avg_logprob, on both engines, and its
language is reported; only a segment that looped (Whisper's own repetition
line) is dropped.  The two scores still exist at Whisper's defaults: they say
whether a decode got the words (the one more decode in the person's next
language) and travel with each kept word.  Deliberately retired with gate 1:
"room sound scored no speech is dropped" and "language unknown" for it.
Whisper's built-in speech detector (vad_filter) stays OFF: owner 2026-12-04
~22:35 IST, after a bench of the real decode where the detector lost 14 of 48
words on the room clips.  Gates 2 and 3 (ours) stay out;
on an open mic the speaker-turns labels decide which words are speech
(whisper_tool _HeardSpeech,
test_a_final_keeps_whispers_words_inside_labelled_speech.py).  The cases of
the retired line itself: test_whisper_keeps_every_word_it_decodes.py.

Behavioural: real _segments_text / _faster_whisper_transcribe /
_legacy_transcribe / _transcribe_impl; mock ONLY the model boundary; assert
observable text + language.

    python -m pytest tests/unit/test_stt_no_speech_gate.py --noconftest -q
"""
import array
import ast
import inspect
import json
import math
import tempfile
import textwrap
import wave
from types import SimpleNamespace
from unittest.mock import patch


import integrations.service_tools.whisper_tool as wt


def _seg(text, no_speech_prob, avg_logprob):
    return SimpleNamespace(text=text, no_speech_prob=no_speech_prob,
                           avg_logprob=avg_logprob)


# ── the join: the texts it is handed ─────────────────────────────────────────
def test_the_join_keeps_every_text_it_is_handed():
    # A looped segment is dropped before the join (_segment_is_speech).
    assert wt._segments_text(["hello there", " Mama ", "garbled"]) == \
        "hello there Mama garbled"


def test_empty_segments_add_nothing():
    assert wt._segments_text(["", "  ", "hi"]) == "hi"
    assert wt._segments_text([]) == ""


# ── Whisper's two scores, at its own defaults, no longer drop text ─────────
def test_whispers_scores_keep_their_defaults_and_drop_no_text():
    # Owner 2026-12-17: the line that dropped a segment over either score is
    # retired.  RED before that day on the three segments over a line.  The
    # thresholds stay Whisper's own: they are the verdict on a decode.
    assert wt.NO_SPEECH_PROB_MAX == 0.6
    assert wt.AVG_LOGPROB_MIN == -1.0
    assert wt._segment_is_speech(0.6, -1.0)
    assert wt._segment_is_speech(0.05, -0.4)
    assert wt._segment_is_speech(0.61, -0.3)
    assert wt._segment_is_speech(0.85, -0.15)
    assert wt._segment_is_speech(0.2, -1.01)
    assert wt._segment_is_speech(None, None)
    assert not wt._segment_passed_whispers_checks(0.61, -0.3)
    assert not wt._segment_passed_whispers_checks(0.85, -0.15)
    assert not wt._segment_passed_whispers_checks(0.2, -1.01)


# ── faster-whisper path: every segment with text is kept ───────────────────
def test_faster_whisper_keeps_a_segment_over_whispers_no_speech_line():
    # Owner 2026-12-17: build #20's "Mama" at 0.75 is kept, and so is its
    # language.  RED before that day: '' and 'unknown'.  Room sound Whisper
    # writes text for at the same score is kept with it.
    fake_model = SimpleNamespace(transcribe=lambda path, **kw: (
        [_seg("Mama", 0.75, -0.3)],
        SimpleNamespace(language="en", language_probability=0.4),
    ))
    with patch.object(wt, '_whisper_load_breaker', None), \
         patch.object(wt, '_get_faster_whisper_model', return_value=fake_model), \
         patch.object(wt, '_record_whisper_success'):
        out = json.loads(wt._faster_whisper_transcribe("/tmp/x.wav"))
    assert out["text"] == "Mama"
    assert out["language"] == "en"


def test_faster_whisper_leaves_whispers_built_in_detector_off():
    # RED on a055b18a1 (it turned the detector on, and the bench lost 14 of 48
    # words); owner 12-04 picked "Line only".
    seen = {}

    def _transcribe(path, **kw):
        seen.update(kw)
        return [_seg("hello", 0.05, -0.4)], SimpleNamespace(language="en")
    fake_model = SimpleNamespace(transcribe=_transcribe)
    with patch.object(wt, '_whisper_load_breaker', None), \
         patch.object(wt, '_get_faster_whisper_model', return_value=fake_model), \
         patch.object(wt, '_record_whisper_success'):
        wt._faster_whisper_transcribe("/tmp/x.wav")
    assert seen.get("vad_filter") is False


def test_faster_whisper_no_segments_returns_empty_unknown():
    # Whisper dropped everything (its own both-signals rule): no words, and
    # NOT the language it detected in a window with nothing said.
    fake_model = SimpleNamespace(transcribe=lambda path, **kw: (
        [], SimpleNamespace(language="ja", language_probability=0.4)))
    with patch.object(wt, '_whisper_load_breaker', None), \
         patch.object(wt, '_get_faster_whisper_model', return_value=fake_model), \
         patch.object(wt, '_record_whisper_success'):
        out = json.loads(wt._faster_whisper_transcribe("/tmp/x.wav"))
    assert out["text"] == ""
    assert out["language"] == "unknown"


def test_faster_whisper_speech_returns_text_and_language():
    fake_model = SimpleNamespace(transcribe=lambda path, **kw: (
        [_seg("hello", 0.05, -0.4)],
        SimpleNamespace(language="en", language_probability=0.98),
    ))
    with patch.object(wt, '_whisper_load_breaker', None), \
         patch.object(wt, '_get_faster_whisper_model', return_value=fake_model), \
         patch.object(wt, '_record_whisper_success'):
        out = json.loads(wt._faster_whisper_transcribe("/tmp/x.wav"))
    assert out["text"] == "hello"
    assert out["language"] == "en"


# ── legacy openai-whisper path: the SAME keep (no parallel rule) ───────────
def test_legacy_keeps_a_segment_over_whispers_no_speech_line():
    # Owner 2026-12-17: one keep for both engines.  RED before: '' and
    # 'unknown'.
    fake_model = SimpleNamespace(transcribe=lambda path, **kw: {
        "text": "Thank you",
        "language": "en",
        "segments": [{"text": "Thank you",
                      "no_speech_prob": 0.90, "avg_logprob": -0.3}],
    })
    with patch.object(wt, '_select_legacy_model', return_value='base'), \
         patch.object(wt, '_get_whisper_model', return_value=fake_model):
        out = json.loads(wt._legacy_transcribe("/tmp/x.wav"))
    assert out["text"] == "Thank you"
    assert out["language"] == "en"


def test_legacy_no_words_returns_empty_unknown():
    fake_model = SimpleNamespace(transcribe=lambda path, **kw: {
        "text": "", "language": "ja", "segments": []})
    with patch.object(wt, '_select_legacy_model', return_value='base'), \
         patch.object(wt, '_get_whisper_model', return_value=fake_model):
        out = json.loads(wt._legacy_transcribe("/tmp/x.wav"))
    assert out["text"] == ""
    assert out["language"] == "unknown"


def test_legacy_speech_returns_text_and_language():
    fake_model = SimpleNamespace(transcribe=lambda path, **kw: {
        "text": "good morning",
        "language": "en",
        "segments": [{"text": "good morning",
                      "no_speech_prob": 0.08, "avg_logprob": -0.5}],
    })
    with patch.object(wt, '_select_legacy_model', return_value='base'), \
         patch.object(wt, '_get_whisper_model', return_value=fake_model):
        out = json.loads(wt._legacy_transcribe("/tmp/x.wav"))
    assert out["text"] == "good morning"
    assert out["language"] == "en"


# A line that is only a sound tag is the model's text like any other: nothing
# strips it after the decode (owner 2026-11-30: "ingest each seperated source
# so that the agent decides what to respond to vs what not to respond to").
def test_a_sound_tag_is_handed_on_as_the_model_wrote_it():
    with patch.object(wt, '_run_engine_chain',
                      return_value=json.dumps({"text": "(sad music)",
                                               "language": "en"})):
        out = json.loads(wt._transcribe_impl("/tmp/x.wav"))
    assert out["text"] == "(sad music)"
    assert out["language"] == "en"


def test_chokepoint_passes_real_speech_through_unchanged():
    with patch.object(wt, '_run_engine_chain',
                      return_value=json.dumps({"text": "hello there",
                                               "language": "en"})):
        out = json.loads(wt._transcribe_impl("/tmp/x.wav"))
    assert out["text"] == "hello there"
    assert out["language"] == "en"


def test_chokepoint_passes_engine_errors_through_verbatim():
    err = json.dumps({"error": "No STT engine available (install faster-whisper)"})
    with patch.object(wt, '_run_engine_chain', return_value=err):
        assert wt._transcribe_impl("/tmp/x.wav") == err


def test_no_engine_can_bypass_the_gate():
    """THE structural point of #604.

    Gate 1 is applied inside _faster_whisper_transcribe and _legacy_transcribe
    but NOT _sherpa_transcribe — a per-engine gate that one engine silently
    skips.  Gate 2 must never repeat that: if engine dispatch moves back into
    _transcribe_impl, a later `return result` can sidestep the filter again.

    Matches CALL expressions via AST rather than substrings, because
    _transcribe_impl's docstring names _sherpa_transcribe to explain exactly
    this — a text scan flags that prose and fails on the fix it is guarding.
    """
    tree = ast.parse(textwrap.dedent(inspect.getsource(wt._transcribe_impl)))
    called = {n.func.id for n in ast.walk(tree)
              if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    for engine in ('_faster_whisper_transcribe', '_sherpa_transcribe',
                   '_legacy_transcribe'):
        assert engine not in called, (
            f'{engine} is called inside _transcribe_impl. Engine selection '
            f'belongs in _run_engine_chain so every result passes the '
            f'annotation gate on the way out.')
    assert '_run_engine_chain' in called, (
        '_transcribe_impl no longer delegates to _run_engine_chain — the gate '
        'is only meaningful if it wraps the whole engine ladder')


# ── real speech in a real WAV passes the way out untouched ───────────────

def _wav_path(samples, rate=16000, channels=1):
    with tempfile.NamedTemporaryFile(suffix='.wav', delete=False) as f:
        p = f.name
    with wave.open(p, 'wb') as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(array.array('h', samples).tobytes())
    return p


def _tone(n, amp):
    return [int(amp * math.sin(2 * math.pi * 440 * i / 16000)) for i in range(n)]


def test_transcribe_impl_keeps_text_from_real_speech():
    """Zero-regression: real speech passes through untouched."""
    p = _wav_path(_tone(16000 * 2, 6000))
    with patch.object(wt, '_run_engine_chain',
                      return_value=json.dumps(
                          {'text': 'turn on the kitchen light',
                           'language': 'en'})):
        out = json.loads(wt._transcribe_impl(p))
    assert out['text'] == 'turn on the kitchen light'
    assert out['language'] == 'en'


def test_a_quiet_word_is_kept():
    # Review of Nunba 713d4658 (rv_stt1, C2): "ball" said at RMS about 297
    # came back '' from a loudness line; later a VAD read it.  Neither is
    # asked now: the model's words leave as written.
    quiet = _wav_path(_tone(16000 * 2, 297))
    with patch.object(wt, '_run_engine_chain',
                      return_value=json.dumps({'text': 'ball', 'language': 'en'})):
        out = json.loads(wt._transcribe_impl(quiet))
    assert out == {'text': 'ball', 'language': 'en'}


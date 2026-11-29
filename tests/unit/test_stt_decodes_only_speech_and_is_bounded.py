"""Speech to text decodes only speech, and every decode is bounded (D22).

Live on the installed build, 2026-11-27 12:51-12:56 IST, the always-on mic
during the demo: windows of room noise were decoded with a guessed language
('ko' 0.16, 'nn' 0.47, 'jw' 0.22, 'ml' 0.79) and a decode after a wrong,
low-confidence guess ran 21 and 27 s; one worker decodes every window in
turn, so each runaway held every window behind it (transcription stopped
for 20-70 s).  Owner, the same evening, on a fix that pinned a language:
"multilanguage lang agnostic".

So, in integrations/service_tools/whisper_tool._faster_whisper_transcribe:
  * the bundled Silero VAD runs FIRST; a window it hears no speech in is
    answered '' with no model load, no decode and no language;
  * a window with speech is decoded with max_new_tokens that grows with its
    speech seconds, from MEASURED Whisper tokens per second (Tamil 18.6 at
    most, English 6.1, Tamil-then-English 7.7; the bound is twice the
    fastest), never above Whisper's own window;
  * no language is pinned: each window detects its own (multilingual).

Real: _faster_whisper_transcribe, _decode_token_bound, _speech_in.  Faked:
the model boundary (_get_faster_whisper_model) and the VAD's answer at the
_speech_in seam, since faster-whisper is not installed in this venv; one test
drives _speech_in itself over stand-in faster_whisper modules.

    python -m pytest tests/unit/test_stt_decodes_only_speech_and_is_bounded.py -q
"""
import json
import math
import sys
import types
from types import SimpleNamespace
from unittest.mock import patch

import integrations.service_tools.whisper_tool as wt


class _Model:
    """A faster-whisper model that records every decode it is asked for."""

    def __init__(self, text='hello', language='en', windows=((0, 3),)):
        self.calls = []
        self._text = text
        self._language = language
        # (seek, tokens emitted) per segment, as faster-whisper 1.2.1 hands
        # them back: every segment carries its window's seek and its tokens.
        self._windows = windows

    def transcribe(self, source, **kw):
        self.calls.append((source, kw))
        return ([SimpleNamespace(text=self._text, no_speech_prob=0.05,
                                 avg_logprob=-0.3, seek=seek,
                                 tokens=list(range(count)))
                 for seek, count in self._windows],
                SimpleNamespace(language=self._language,
                                language_probability=0.95))


def _run(model, speech=None, language=None):
    """_faster_whisper_transcribe on '/tmp/x.wav' with ``model`` loaded and
    the VAD answering ``speech`` ((audio, seconds), or an exception)."""
    if isinstance(speech, Exception):
        vad = patch.object(wt, '_speech_in', side_effect=speech)
    else:
        vad = patch.object(wt, '_speech_in', return_value=speech)
    loads = []

    def load(size):
        loads.append(size)
        return model

    with patch.object(wt, '_whisper_load_breaker', None), \
            patch.object(wt, '_get_faster_whisper_model', side_effect=load), \
            patch.object(wt, '_record_whisper_success'), vad:
        out = wt._faster_whisper_transcribe('/tmp/x.wav', language=language,
                                            model_size='small')
    return json.loads(out), loads


def test_a_window_with_no_speech_is_never_decoded():
    model = _Model(text='Nobody said this.', language='ml')
    out, loads = _run(model, speech=('AUDIO', 0.0))
    assert out == {'text': '', 'language': 'unknown'}
    assert model.calls == []
    assert loads == []          # the model is not even loaded


def test_a_window_with_speech_is_decoded_once_with_a_bound_from_its_speech():
    model = _Model()
    out, _ = _run(model, speech=('AUDIO', 3.0))
    assert out == {'text': 'hello', 'language': 'en'}
    assert len(model.calls) == 1
    source, kw = model.calls[0]
    assert source == 'AUDIO'            # the audio the VAD already read
    # What the window may really emit is the tokens 3 s of speech may take.
    assert wt._decode_emit_cap(kw['max_new_tokens']) == math.ceil(
        3.0 * wt._DECODE_TOKENS_PER_SPEECH_SECOND)
    assert kw['beam_size'] == 5


def test_a_window_the_vad_hears_speech_in_is_decoded_whole():
    """Measured 2026-11-29 on build #12's own model (Whisper small), 15 room
    clips the VAD accepts: decoding the VAD's cut gave 6 word errors of 35
    ("Hello! Can you hear me?" lost its "Hello" for both voices, "Zoey"
    came back "Zoe"), decoding the whole window gave 3.  The 8 Windows
    rings and alarms the VAD wrongly accepts gave no words either way."""
    model = _Model()
    window = [0.0] * 16000 * 5          # 5 s at the rate _speech_in reads
    _run(model, speech=(window, 2.0))
    source, kw = model.calls[0]
    assert source is window
    assert kw['vad_filter'] is False
    # The bound still comes from the speech the VAD measured, not the window.
    assert wt._decode_emit_cap(kw['max_new_tokens']) == math.ceil(
        2.0 * wt._DECODE_TOKENS_PER_SPEECH_SECOND)


def test_audio_longer_than_one_window_keeps_the_vads_cut():
    """A second window may hold no speech at all, and that is where the
    speech model invents text."""
    model = _Model()
    class _Long:
        def __len__(self):
            return wt._DECODE_WINDOW_SAMPLES + 1

    _run(model, speech=(_Long(), 12.0))
    _, kw = model.calls[0]
    assert kw['vad_filter'] is True


def test_one_window_exactly_is_decoded_whole():
    class _Full:
        def __len__(self):
            return wt._DECODE_WINDOW_SAMPLES

    model = _Model()
    _run(model, speech=(_Full(), 12.0))
    assert model.calls[0][1]['vad_filter'] is False


def test_audio_whose_length_cannot_be_read_keeps_the_vads_cut():
    model = _Model()
    _run(model, speech=(object(), 2.0))
    assert model.calls[0][1]['vad_filter'] is True


def test_a_vad_that_cannot_run_leaves_the_cut_on():
    model = _Model()
    _run(model, speech=RuntimeError('no onnxruntime'))
    assert model.calls[0][1]['vad_filter'] is True


def test_no_language_is_pinned():
    model = _Model()
    _run(model, speech=('AUDIO', 2.0))
    _, kw = model.calls[0]
    assert 'language' not in kw
    assert kw['multilingual'] is True


def test_a_language_the_caller_names_is_kept():
    model = _Model(language='ta')
    _run(model, speech=('AUDIO', 2.0), language='ta')
    _, kw = model.calls[0]
    assert kw['language'] == 'ta'
    assert 'multilingual' not in kw


def test_the_bound_grows_with_speech_and_stays_inside_whispers_window():
    bounds = [wt._decode_token_bound(s) for s in (0.01, 0.5, 1, 2, 5, 10, 60)]
    assert bounds == sorted(bounds)
    # The shortest word still gets its few tokens: that is what the window
    # really emits, not the larger figure the library has to be asked for.
    assert wt._decode_emit_cap(bounds[0]) == wt._DECODE_TOKENS_MIN
    assert bounds[-1] == wt._DECODE_TOKENS_MAX
    assert wt._DECODE_TOKENS_MAX + wt._DECODE_PROMPT_TOKENS < 448


def test_the_real_cap_is_what_the_library_was_measured_to_emit():
    """rv_fwd on ctranslate2 4.7.1 and 4.9.1: a window stopped by the bound
    emitted 221 tokens at max_length 443 and 107 at 214, never the figure
    passed as max_new_tokens."""
    assert wt._decode_emit_cap(440) == 221
    assert wt._decode_emit_cap(211) == 107
    assert wt._decode_emit_cap(15) == 9 and wt._decode_emit_cap(16) == 9


def test_the_bound_asks_for_the_figure_whose_real_cap_is_the_tokens_wanted():
    for seconds in (0.5, 1.94, 3.79, 5.0):
        wanted = max(wt._DECODE_TOKENS_MIN, math.ceil(
            seconds * wt._DECODE_TOKENS_PER_SPEECH_SECOND))
        assert wt._decode_emit_cap(wt._decode_token_bound(seconds)) == wanted


# The fastest clips measured 2026-11-27 (tokens Whisper emitted, seconds of
# speech after the VAD), synthetic voices only: Tamil at a fast and a normal
# rate, English, and Tamil-then-English.
_MEASURED = [(36, 1.94), (40, 2.35), (63, 3.79), (37, 2.26), (49, 3.36),
             (43, 3.01), (20, 3.28), (31, 4.03)]


def test_a_fast_tamil_sentence_is_never_cut():
    for emitted, seconds in _MEASURED:
        cap = wt._decode_emit_cap(wt._decode_token_bound(seconds))
        assert cap >= 1.5 * emitted, (emitted, seconds, cap)


def test_a_vad_that_cannot_run_leaves_the_decode_as_it_was():
    model = _Model()
    out, _ = _run(model, speech=RuntimeError('no onnxruntime'))
    assert out == {'text': 'hello', 'language': 'en'}
    source, kw = model.calls[0]
    assert source == '/tmp/x.wav'
    assert 'max_new_tokens' not in kw


def test_a_vad_that_cannot_run_is_said_once_not_on_every_window(caplog):
    """Review of 2dc827841 (rv_d22, 2026-11-28): the VAD failure was logged
    at debug, so a node whose VAD cannot run decodes every window of room
    noise unbounded and nothing in the log says why."""
    with patch.object(wt, '_vad_failure_warned', False), \
            caplog.at_level('WARNING', logger=wt.logger.name):
        for _ in range(3):
            _run(_Model(), speech=RuntimeError('no onnxruntime'))
    said = [r.getMessage() for r in caplog.records if 'VAD' in r.getMessage()]
    assert len(said) == 1, said
    assert 'no onnxruntime' in said[0]


def _bound_warnings(caplog):
    return [r.getMessage() for r in caplog.records
            if 'reached its token bound' in r.getMessage()]


def test_a_window_cut_at_the_real_cap_says_so_with_the_numbers(caplog):
    """rv_d22: a sentence cut at the bound came back as a normal transcript
    ("The cat climbed up the tree and") with 0 log lines.  rv_fwd: the first
    warning compared against max_new_tokens, which no window ever reaches,
    and fired 0 times in 30 cut windows.  A cut window carries the real cap,
    about half of max_new_tokens."""
    bound = wt._decode_token_bound(2.0)
    cap = wt._decode_emit_cap(bound)
    assert cap < bound
    before = wt.decode_cuts()
    with caplog.at_level('WARNING', logger=wt.logger.name):
        out, _ = _run(_Model(windows=((0, cap),)), speech=('AUDIO', 2.0))
    assert out['text'] == 'hello'           # what was heard is still returned
    said = _bound_warnings(caplog)
    assert len(said) == 1, said
    assert '2.00 s' in said[0] and f'bound {bound}' in said[0]
    assert f'real cap {cap}' in said[0] and f'emitted {cap}' in said[0]
    assert wt.decode_cuts() == before + 1


def test_a_window_under_the_real_cap_says_nothing(caplog):
    cap = wt._decode_emit_cap(wt._decode_token_bound(2.0))
    before = wt.decode_cuts()
    with caplog.at_level('WARNING', logger=wt.logger.name):
        _run(_Model(windows=((0, cap - 1),)), speech=('AUDIO', 2.0))
    assert _bound_warnings(caplog) == []
    assert wt.decode_cuts() == before


def test_the_cap_is_per_window_so_a_long_clip_is_not_called_cut(caplog):
    """max_new_tokens is per window of a long clip: two windows that each
    stay under the cap are not a cut, though together they pass it."""
    cap = wt._decode_emit_cap(wt._decode_token_bound(40.0))
    windows = ((0, cap - 5), (0, 2), (3000, cap - 5))
    with caplog.at_level('WARNING', logger=wt.logger.name):
        _run(_Model(windows=windows), speech=('AUDIO', 40.0))
    assert _bound_warnings(caplog) == []


def test_a_cut_window_beside_whole_windows_is_counted_alone(caplog):
    """A long clip: good speech, one window stopped at the cap, good speech.
    One window is counted, and the words of all three come back."""
    cap = wt._decode_emit_cap(wt._decode_token_bound(70.0))
    windows = ((0, 40), (3000, cap), (6000, 40))
    before = wt.decode_cuts()
    with caplog.at_level('WARNING', logger=wt.logger.name):
        out, _ = _run(_Model(windows=windows), speech=('AUDIO', 70.0))
    assert out['text'] == 'hello hello hello'
    said = _bound_warnings(caplog)
    assert len(said) == 1 and 'windows cut 1' in said[0], said
    assert wt.decode_cuts() == before + 1


def test_a_single_short_syllable_is_decoded():
    """rv_d22 R4: 0.3 s of speech is decoded, never dropped as too short
    (on the real small model it decoded with room to spare)."""
    model = _Model(text='pa')
    out, _ = _run(model, speech=('AUDIO', 0.3))
    assert out == {'text': 'pa', 'language': 'en'}
    _, kw = model.calls[0]
    assert kw['max_new_tokens'] == wt._decode_token_bound(0.3) >= wt._DECODE_TOKENS_MIN


def test_speech_in_asks_faster_whispers_own_vad():
    audio_mod = types.ModuleType('faster_whisper.audio')
    vad_mod = types.ModuleType('faster_whisper.vad')
    audio_mod.decode_audio = lambda path, sampling_rate: ('PCM', path, sampling_rate)
    vad_mod.get_speech_timestamps = lambda audio, options=None: [
        {'start': 0, 'end': 16000}, {'start': 32000, 'end': 40000}]
    pkg = types.ModuleType('faster_whisper')
    with patch.dict(sys.modules, {'faster_whisper': pkg,
                                  'faster_whisper.audio': audio_mod,
                                  'faster_whisper.vad': vad_mod}):
        audio, seconds = wt._speech_in('/tmp/y.wav')
    assert audio == ('PCM', '/tmp/y.wav', 16000)
    assert seconds == 1.5


# ── the second look ─────────────────────────────────────────────────────
# Measured on build #14: five of twenty room clips were refused before any
# decode (13 of the 17 wrong words); their VAD probability peaked at
# 0.25-0.50, under the 0.5 start threshold.  The pre-check now asks the VAD
# once more at its own lower threshold before it calls a window empty.

def _speech_in_with(vad, neg_threshold=None):
    """wt._speech_in on a fake faster_whisper whose VAD is ``vad(audio,
    options)``; returns (seconds, the thresholds it was asked at)."""
    asked = []

    class VadOptions:
        def __init__(self, threshold=0.5):
            self.threshold, self.neg_threshold = threshold, neg_threshold

    def get_speech_timestamps(audio, options=None):
        asked.append(None if options is None else options.threshold)
        return vad(None if options is None else options.threshold)
    audio_mod = types.ModuleType('faster_whisper.audio')
    vad_mod = types.ModuleType('faster_whisper.vad')
    audio_mod.decode_audio = lambda path, sampling_rate: 'PCM'
    vad_mod.get_speech_timestamps = get_speech_timestamps
    vad_mod.VadOptions = VadOptions
    with patch.dict(sys.modules, {'faster_whisper': types.ModuleType('faster_whisper'),
                                  'faster_whisper.audio': audio_mod,
                                  'faster_whisper.vad': vad_mod}):
        return wt._speech_in('/tmp/y.wav')[1], asked


def test_speech_heard_at_the_first_look_is_not_looked_at_twice():
    seconds, asked = _speech_in_with(lambda thr: [{'start': 0, 'end': 16000}])
    assert seconds == 1.0 and asked == [None]


def test_quiet_speech_under_the_start_threshold_is_heard_at_the_second_look():
    seconds, asked = _speech_in_with(
        lambda thr: [] if thr is None else [{'start': 0, 'end': 32000}])
    assert seconds == 2.0
    assert asked == [None, 0.5 - wt._VAD_END_GAP]


def test_a_window_empty_at_both_looks_is_still_empty():
    seconds, asked = _speech_in_with(lambda thr: [])
    assert seconds == 0.0 and len(asked) == 2


def test_the_second_look_uses_the_vads_own_lower_threshold_where_it_names_one():
    seconds, asked = _speech_in_with(lambda thr: [], neg_threshold=0.3)
    assert asked == [None, 0.3]


# ── long audio heard only at the second look (rv_stt3, F3) ──────────────

class _LongAudio:
    def __len__(self):
        return wt._DECODE_WINDOW_SAMPLES + 1


def test_speech_in_remembers_which_look_heard_the_speech(monkeypatch):
    monkeypatch.setattr(wt, '_vad_heard_with', 'stale')
    _speech_in_with(lambda thr: [{'start': 0, 'end': 16000}])
    assert wt._vad_heard_with is None, 'first look: the library defaults'
    _speech_in_with(lambda thr: [] if thr is None else [{'start': 0, 'end': 16000}])
    assert wt._vad_heard_with.threshold == 0.5 - wt._VAD_END_GAP
    _speech_in_with(lambda thr: [])
    assert wt._vad_heard_with is None, 'nothing heard: nothing to cut with'


def test_long_audio_heard_only_at_the_second_look_is_cut_with_those_options(monkeypatch):
    """The decode's own cut at the default threshold found nothing in audio
    the pre-check had let through: a model pass for an empty answer."""
    looked = SimpleNamespace(threshold=0.35)
    monkeypatch.setattr(wt, '_vad_heard_with', looked)
    model = _Model()
    _run(model, speech=(_LongAudio(), 4.0))
    _, kw = model.calls[0]
    assert kw['vad_filter'] is True and kw['vad_parameters'] is looked


def test_long_audio_heard_at_the_first_look_keeps_the_librarys_cut(monkeypatch):
    monkeypatch.setattr(wt, '_vad_heard_with', None)
    model = _Model()
    _run(model, speech=(_LongAudio(), 12.0))
    _, kw = model.calls[0]
    assert kw['vad_filter'] is True and 'vad_parameters' not in kw


def test_a_window_decoded_whole_is_given_no_cut_options(monkeypatch):
    monkeypatch.setattr(wt, '_vad_heard_with', SimpleNamespace(threshold=0.35))
    model = _Model()
    _run(model, speech=([0.0] * 16000, 1.0))
    _, kw = model.calls[0]
    assert kw['vad_filter'] is False and 'vad_parameters' not in kw

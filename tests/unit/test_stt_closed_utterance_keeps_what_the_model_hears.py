"""A finished utterance keeps what the speech model hears (owner 2026-11-29).

Owner, verbatim: "all audio shd be understood, nothing shd be missed neither
by pohonetic model nor by whisper or any model we have as ASR, out filtering
shd not make em worser than what the model allows".

Measured on the installed build's own model the same day (small, int8, CPU,
this module's decode; 20 room clips, 70 Windows sounds;
D:/claude_scratch/66e67cad/build16_1129/stt_no_precheck.json): the Silero
pre-check refused the clips of "dog" and "mama", so the model was never
asked.  The model alone hears "Dog." at no_speech_prob 0.121 (right) and
"Amen." for "mama" at 0.133 (wrong: the sure line keeps it, so that clip
goes from empty to misheard).  Without the refusal the model wrote text
for two alarms ("You", no_speech_prob 0.546 and 0.592).

So in _faster_whisper_transcribe a CLOSED utterance (a stream's final, an
uploaded clip) the VAD hears no speech in is still put to the model, and a
segment is kept only when the model is sure (NO_SPEECH_PROB_SURE).  Live
interims keep the refusal (a final decides; a quiet room is not decoded
every 2 s), and so does audio longer than one window (the library's own VAD
cut keeps cutting there).  Text kept this way carries a mark the
post-filter in _transcribe_impl reads, so the VAD's word does not drop it a
second time; sherpa-onnx and openai-whisper carry no mark and stay filtered.

Real: _faster_whisper_transcribe, _filter_speech_text, _transcribe_impl,
_synthesize, whisper_transcribe, _transcribe_buffer.  Faked: the model
boundary, the VAD's answer at _speech_in, and the worker at _stt_call.

    python -m pytest tests/unit/test_stt_closed_utterance_keeps_what_the_model_hears.py -q --noconftest
"""
import io
import json
from types import SimpleNamespace
from unittest.mock import patch

import integrations.service_tools.whisper_tool as wt


class _Model:
    """A faster-whisper model that answers one segment at the given
    no_speech_prob and records every decode."""

    def __init__(self, text, no_speech_prob, language='en'):
        self.calls = []
        self._seg = SimpleNamespace(text=text, no_speech_prob=no_speech_prob,
                                    avg_logprob=-0.3, seek=0, tokens=[1, 2])
        self._language = language

    def transcribe(self, source, **kw):
        self.calls.append((source, kw))
        return ([self._seg],
                SimpleNamespace(language=self._language,
                                language_probability=0.9))


def _decode(model, speech, closed, audio='AUDIO'):
    loads = []

    def load(size):
        loads.append(size)
        return model

    with patch.object(wt, '_whisper_load_breaker', None), \
            patch.object(wt, '_get_faster_whisper_model', side_effect=load), \
            patch.object(wt, '_record_whisper_success'), \
            patch.object(wt, '_speech_in', return_value=(audio, speech)):
        out = wt._faster_whisper_transcribe('/tmp/x.wav', model_size='small',
                                            closed=closed)
    return json.loads(out), loads


# ── the decode ────────────────────────────────────────────────────────────
def test_a_finished_utterance_the_vad_missed_keeps_a_word_the_model_is_sure_of():
    model = _Model('Dog.', 0.121)
    out, loads = _decode(model, speech=0.0, closed=True)
    assert out['text'] == 'Dog.'
    assert out['language'] == 'en'
    assert out[wt._MODEL_HEARD_SPEECH] is True
    assert len(model.calls) == 1
    source, kw = model.calls[0]
    assert source == 'AUDIO'
    assert kw['vad_filter'] is False            # the whole window
    # An unheard window may add only a few words, never an invented sentence.
    assert kw['max_new_tokens'] == wt._decode_token_bound(0.0)
    assert wt._decode_emit_cap(kw['max_new_tokens']) == wt._DECODE_TOKENS_MIN


def test_a_finished_utterance_the_model_is_unsure_of_stays_empty():
    model = _Model('You', 0.546)                # the alarm, measured
    out, _ = _decode(model, speech=0.0, closed=True)
    assert out == {'text': '', 'language': 'unknown'}


def test_a_live_interim_on_a_quiet_window_is_never_decoded():
    model = _Model('Dog.', 0.121)
    out, loads = _decode(model, speech=0.0, closed=False)
    assert out == {'text': '', 'language': 'unknown'}
    assert model.calls == [] and loads == []


def test_audio_longer_than_one_window_keeps_the_refusal():
    model = _Model('Dog.', 0.121)
    long_audio = [0.0] * (wt._DECODE_WINDOW_SAMPLES + 1)
    out, loads = _decode(model, speech=0.0, closed=True, audio=long_audio)
    assert out == {'text': '', 'language': 'unknown'}
    assert model.calls == [] and loads == []


def test_a_window_the_vad_hears_speech_in_keeps_the_usual_gate():
    # 0.5 is under the usual 0.6 line, over the sure line: the VAD heard
    # speech here, so the sure line does not apply and nothing is marked.
    model = _Model('Can we play again?', 0.5)
    out, _ = _decode(model, speech=2.0, closed=True)
    assert out == {'text': 'Can we play again?', 'language': 'en'}


def _cut_model(text, no_speech_prob):
    """A model whose one window runs to the cap of an unheard window."""
    m = _Model(text, no_speech_prob)
    m._seg.tokens = list(range(wt._decode_emit_cap(wt._decode_token_bound(0.0))))
    return m


def _cut_warnings(caplog):
    return [r.getMessage() for r in caplog.records
            if 'reached its token bound' in r.getMessage()]


def test_noise_that_ran_to_the_cap_and_kept_nothing_says_nothing(caplog):
    """Measured on 10 noise windows: each ran to the 8-token cap, none kept a
    word, and each logged "words may be missing" when none were."""
    with caplog.at_level('WARNING', logger=wt.logger.name):
        out, _ = _decode(_cut_model('You', 0.55), speech=0.0, closed=True)
    assert out['text'] == ''
    assert _cut_warnings(caplog) == []


def test_a_kept_word_cut_at_the_cap_still_says_so(caplog):
    with caplog.at_level('WARNING', logger=wt.logger.name):
        out, _ = _decode(_cut_model('Dog and a cat and', 0.1), speech=0.0,
                         closed=True)
    assert out['text'] == 'Dog and a cat and'
    assert len(_cut_warnings(caplog)) == 1


# ── the post-filter ───────────────────────────────────────────────────────
def _impl(engine_answer, vad_empty=True, closed=True):
    with patch.object(wt, '_run_engine_chain',
                      return_value=json.dumps(engine_answer)) as chain, \
            patch.object(wt, '_no_speech_in', return_value=vad_empty):
        out = json.loads(wt._transcribe_impl('/tmp/x.wav', closed=closed))
    return out, chain


def test_the_post_filter_keeps_what_the_model_was_sure_of_and_drops_the_mark():
    out, chain = _impl({'text': 'Dog.', 'language': 'en',
                        wt._MODEL_HEARD_SPEECH: True})
    assert out == {'text': 'Dog.', 'language': 'en'}
    assert chain.call_args.kwargs['closed'] is True


def test_text_with_no_mark_on_a_window_the_vad_calls_empty_is_dropped():
    # sherpa-onnx / openai-whisper: no no-speech estimate, no mark.
    out, _ = _impl({'text': "I'm really happy with the reaction.",
                    'language': 'en'})
    assert out == {'text': '', 'language': 'unknown'}


def test_a_marked_annotation_is_still_dropped():
    out, _ = _impl({'text': '(music)', 'language': 'en',
                    wt._MODEL_HEARD_SPEECH: True})
    assert out['text'] == ''


# ── who says "closed" ─────────────────────────────────────────────────────
def test_the_worker_passes_closed_from_the_request():
    seen = {}

    def impl(path, language, model_size, closed=False):
        seen['closed'] = closed
        return json.dumps({'text': '', 'language': 'unknown'})

    with patch.object(wt, '_transcribe_impl', side_effect=impl):
        wt._synthesize(None, {'op': 'transcribe', 'audio_path': 'a.wav',
                              'closed': True})
        assert seen['closed'] is True
        wt._synthesize(None, {'op': 'transcribe', 'audio_path': 'a.wav'})
        assert seen['closed'] is False


def test_an_uploaded_clip_is_a_closed_utterance():
    sent = []
    with patch.object(wt, '_stt_call',
                      side_effect=lambda req: sent.append(req) or {
                          'raw_json': '{"text": "", "language": "unknown"}'}), \
            patch.object(wt, '_audit_transcript'):
        wt.whisper_transcribe('/tmp/clip.wav')
    assert sent[0]['closed'] == 'upload'


def test_a_stream_final_is_closed_and_an_interim_is_not():
    sent = []

    def call(req):
        sent.append(req)
        return {'raw_json': '{"text": "", "language": "unknown"}'}

    one_second = b'\0' * (wt.STREAM_SAMPLE_RATE * 2)
    with patch.object(wt, '_stt_call', side_effect=call):
        wt._transcribe_buffer(io.BytesIO(one_second), keep_buffer=True)
        wt._transcribe_buffer(io.BytesIO(one_second), keep_buffer=False,
                              kind='pause')
    assert [r['closed'] for r in sent] == [False, 'pause']


def test_a_final_carries_how_it_ended_to_the_decode():
    """The stream's three finals ('client', 'pause', 'flush') reach the
    decode named, so the log line counts each kind."""
    import asyncio
    kinds = []

    def buffer(audio_buffer, keep_buffer=False, language=None, kind='final'):
        kinds.append(kind)
        return ('', 'unknown')

    class _WS:
        async def send(self, data):
            pass

    with patch.object(wt, '_transcribe_buffer', side_effect=buffer):
        for kind in ('client', 'pause', 'flush'):
            asyncio.run(wt._emit_final(_WS(), io.BytesIO(b'\0' * 64000), None,
                                       None, None, kind=kind))
    assert kinds == ['client', 'pause', 'flush']


def test_an_unheard_utterance_logs_its_kind_cost_and_outcome(caplog):
    with caplog.at_level('INFO', logger=wt.logger.name):
        _decode(_Model('Dog.', 0.121), speech=0.0, closed='client')
        _decode(_Model('You', 0.546), speech=0.0, closed='pause')
    lines = [r.getMessage() for r in caplog.records
             if r.getMessage().startswith('STT unheard utterance')]
    assert len(lines) == 2
    assert lines[0].startswith('STT unheard utterance (client): decoded in ')
    assert lines[0].endswith('kept 1 word(s)')
    assert lines[1].startswith('STT unheard utterance (pause): decoded in ')
    assert lines[1].endswith('nothing kept')


def test_an_upload_named_upload_takes_the_unheard_branch_end_to_end(caplog):
    """'closed' is a kind string or False, never compared `is True`: an
    upload request carrying 'upload' goes worker -> engine chain -> decode,
    keeps the word the model is sure of, passes the post-filter, and logs
    its kind."""
    import sys
    import types
    model = _Model('Dog.', 0.121)
    with patch.dict(sys.modules, {'faster_whisper': types.ModuleType('faster_whisper')}), \
            patch.object(wt, '_whisper_load_breaker', None), \
            patch.object(wt, '_get_faster_whisper_model', return_value=model), \
            patch.object(wt, '_record_whisper_success'), \
            patch.object(wt, '_speech_in', return_value=('AUDIO', 0.0)), \
            patch.object(wt, '_no_speech_in', return_value=True), \
            caplog.at_level('INFO', logger=wt.logger.name):
        out = wt._synthesize(None, {'op': 'transcribe', 'audio_path': '/tmp/x.wav',
                                    'closed': 'upload', 'model_size': 'small'})
    assert out['text'] == 'Dog.'
    assert wt._MODEL_HEARD_SPEECH not in out
    assert len(model.calls) == 1
    assert any(r.getMessage().startswith('STT unheard utterance (upload)')
               for r in caplog.records)


def test_a_heard_utterance_logs_no_unheard_line(caplog):
    with caplog.at_level('INFO', logger=wt.logger.name):
        _decode(_Model('Can we play again?', 0.1), speech=2.0, closed='pause')
    assert not [r for r in caplog.records
                if r.getMessage().startswith('STT unheard utterance')]

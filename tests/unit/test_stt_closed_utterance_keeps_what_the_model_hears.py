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

That day a CLOSED utterance (a stream's final, an uploaded clip) the VAD
heard no speech in was put to the model under a stricter "sure" line, and
its text carried a mark the post-filter read.  On 2026-11-30 the VAD, the
sure line and the post-filter went (owner: "remove all the frigging hand
crafted filters which fails"), and their code on 2026-12-01.  On 2026-12-04
Whisper's own segment line came back (no_speech_prob <= 0.6 and avg_logprob
>= -1.0; owner: "on Nov 30th I meant we remove our loudness filter etc"),
and its built-in detector stays off (owner 12-04 "Line only": it lost 14 of
48 words on the room clips).  On 2026-12-17 that segment line stopped
dropping text (owner: "transcribing the room word for word"; only a looped
segment is dropped now, see test_whisper_keeps_every_word_it_decodes.py).
Our pre-check, the sure line and the
post-filter stay out.
What this file still pins is that every caller says whether an utterance is closed,
and how it ended, all the way to the decode (the decode answers the
stream's 60 s ceiling final, 'flush', with the model's kept words; that is
pinned in test_the_long_cut_never_splits_a_sentence.py).

Real: _transcribe_impl, _synthesize, whisper_transcribe,
_transcribe_buffer, _emit_final.  Faked: the engine ladder at
_run_engine_chain and the worker at _stt_call.

    python -m pytest tests/unit/test_stt_closed_utterance_keeps_what_the_model_hears.py -q --noconftest
"""
import io
import json
from unittest.mock import patch

import integrations.service_tools.whisper_tool as wt


# ── the way out of the worker ─────────────────────────────────────────────
def test_the_engines_are_told_the_utterance_is_closed_and_their_text_is_kept():
    answer = json.dumps({'text': 'Dog.', 'language': 'en'})
    with patch.object(wt, '_run_engine_chain', return_value=answer) as chain:
        out = wt._transcribe_impl('/tmp/x.wav', closed=True)
    assert out == answer
    assert chain.call_args.kwargs['closed'] is True


# ── who says "closed" ─────────────────────────────────────────────────────
def test_the_worker_passes_closed_from_the_request():
    seen = {}

    def impl(path, language, model_size, closed=False, languages=None):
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

    def buffer(audio_buffer, keep_buffer=False, language=None, kind='final', languages=None):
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

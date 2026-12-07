"""A voiced send that cannot be said is told to the page, sentence by sentence
(hevolve-66e6, 12-03).

Live 12-03 on build aefb0bfc0/421aff1a9: HARTOS marked an agent's send
'voiced' (crossbar_publish.publish_agent_message) before any synthesis, and
nothing ever told the page that a voiced send would not be voiced.  So the
page waited a fixed 5 s, said the text itself and dropped every clip and face
that came later.  On a loaded CPU sentence 0 took 5515 ms and sentence 1
12375 ms, so both faces were dropped ("[TTS] Face after the page said it,
not played", gui_app.log 08:10:54 and 08:11:07); a Tamil sentence took
25859 ms.  Slow synthesis looked the same as failed synthesis.

Now each part of a voiced send has one outcome: its clip, or one small
message saying that part will not be said, under the send's request id and
in the clip's place (its sentence index; the last carries the final mark).
A send spoken whole that gives no audio, a node with no engine, or an engine
that cannot be had for any error (rv_1c2f F1), tells the whole send.  A send
that was said tells nothing, and speech that was not announced as voiced (the
turn's reply) tells nothing, as before.

The message goes where the page hears clips (the SSE broadcast, which on the
desktop also feeds the local WAMP clip topic) and not to the phone or central:
the phone never waits on 'voiced' (it plays only clips the server makes), and
its pupit handler fell over on a payload with no video in it
(_probe_fcm_full.py, onEventPupitVideo).

A hung engine needs no clock here: a worker engine's call ends at the
worker's own request bound (gpu_worker.GPUWorker.call, request_timeout) and
comes back as no audio, which is told like any other.

Real: publish_agent_message, _send_voice, _speak_send,
_tts_synthesize_and_publish, _speak_by_sentence, the normalizer.
Faked: the Nunba engine module (absent from this repo), as in
test_a_reply_is_spoken_sentence_by_sentence: synthesize_text writes a short
WAV, raises, or gives no audio, per sentence; SentencePipeline is a double of
Nunba's contract.  Both legs are recorded: publish_async (bus, phone,
central) and the SSE broadcast (the page).

    python -m pytest tests/unit/test_a_voiced_send_that_cannot_be_said_is_told.py -q
"""
import json
import os
import sys
import tempfile
import types
import wave
from concurrent.futures import ThreadPoolExecutor

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

TURN = '9a7c3e1f-2b4d-4c6e-8f0a-1b2c3d4e5f60'
SEND = f'{TURN}-intermediate-1'
ONE = 'What is her name?'
THREE = ('Einstein was born in Ulm. He loved to play the violin. '
         'Light bends near the sun.')


class _Pipeline:
    """Nunba tts.tts_engine.SentencePipeline's contract: fed runs, a sentence
    ends after a run ending in . ! or ?, one of two characters or fewer is
    dropped, one worker makes the sentences in order and on_audio_ready
    follows each one that gave a path."""

    def __init__(self, synth_fn, on_audio_ready=None):
        self._synth, self._ready = synth_fn, on_audio_ready
        self._buffer = ''
        self._pool = ThreadPoolExecutor(max_workers=1)
        self._futures = []

    def feed(self, token):
        self._buffer += token
        said = self._buffer.strip()
        if said and said[-1] in '.!?':
            self._buffer = ''
            if len(said) > 2:
                self._submit(said)

    def flush(self):
        said, self._buffer = self._buffer.strip(), ''
        if len(said) > 2:
            self._submit(said)

    def _submit(self, sentence):
        def _do():
            fd, scratch = tempfile.mkstemp(suffix='.wav')
            os.close(fd)
            path = self._synth(sentence, scratch)
            if path and self._ready:
                self._ready(path, sentence)
        self._futures.append(self._pool.submit(_do))

    def wait(self):
        for f in self._futures:
            f.result()

    def shutdown(self):
        self._pool.shutdown(wait=False)


def _wav(path, seconds):
    with wave.open(str(path), 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b'\0\0' * int(16000 * seconds))
    return str(path)


@pytest.fixture
def node(monkeypatch, tmp_path):
    """A node whose engine says, raises or stays silent per sentence, with
    both legs recorded."""
    monkeypatch.setenv('HEVOLVE_CACHE_DIR', str(tmp_path / 'cache'))
    import hart_intelligence_entry as hie
    from core.peer_link import crossbar_publish as cp
    from hartos.threadlocal import thread_local_data

    class _Inline:
        def submit(self, fn, *a, **k):
            fn(*a, **k)
    monkeypatch.setattr(hie, '_tts_executor', _Inline())
    seen = {'said': [], 'bus': [], 'page': []}

    def _publish_async(topic, payload, **flags):
        body = json.loads(payload) if isinstance(payload, str) else dict(payload)
        seen['bus'].append((topic, body))
    monkeypatch.setattr(hie, 'publish_async', _publish_async)
    monkeypatch.setattr('core.platform.events.broadcast_sse_safe',
                        lambda event, data, user_id=None:
                        seen['page'].append((event, dict(data), user_id)) or True)
    monkeypatch.setattr('core.safe_hartos_attr.safe_hartos_attr',
                        lambda name, default=None: getattr(hie, name, default))
    monkeypatch.setattr(cp, '_turn_spoken', {})
    monkeypatch.setattr(cp, '_turn_cut', {})

    def engine(fails=None, silent=None, pipeline=True, none=False, raises=None):
        def synthesize_text(t, language=None, **kw):
            n = len(seen['said'])
            seen['said'].append(t)
            if fails and fails(t):
                raise TimeoutError('tts worker: no response within its request_timeout')
            if silent and silent(t):
                return ''
            return _wav(tmp_path / f'clip{n}.wav', 0.25)

        def get_tts_engine():
            if raises is not None:
                raise raises  # the engine cannot be had (rv_1c2f F1)
            return None if none else types.SimpleNamespace(backend_name='stub')
        fake = types.ModuleType('tts.tts_engine')
        fake.get_tts_engine = get_tts_engine
        fake.synthesize_text = synthesize_text
        if pipeline:
            fake.SentencePipeline = _Pipeline
        monkeypatch.setitem(sys.modules, 'tts', types.ModuleType('tts'))
        monkeypatch.setitem(sys.modules, 'tts.tts_engine', fake)

    def send(text, body=None, **engine_kw):
        """The agent sends ``text`` during a turn whose /chat handler kept
        its voice on the thread (or none, body False)."""
        engine(**engine_kw)
        if body is not False:
            thread_local_data.set_turn_voice(cp.turn_voice(
                body or {'media_mode': 'audio', 'preferred_lang': 'en'}, TURN))
        try:
            ok = cp.publish_agent_message(text=text, user_id='u1', prompt_id=7,
                                          request_id=SEND)
        finally:
            thread_local_data.set_turn_voice(None)
        return ok

    def reply(text, **engine_kw):
        """The turn's reply, spoken by _chat_reply: never announced voiced."""
        engine(**engine_kw)
        hie._tts_synthesize_and_publish(text, 'u1', TURN, language='en',
                                        media_mode='audio')

    return types.SimpleNamespace(seen=seen, send=send, reply=reply)


def _told(seen):
    return [d for _e, d, _u in seen['page'] if d.get('voice_failed')]


def _clips(seen):
    return [d for _e, d, _u in seen['page'] if d.get('generated_audio_url')]


def _in_order(seen):
    """What the page got for the send, in order: ('clip'|'told', index, final)."""
    return [('told' if d.get('voice_failed') else 'clip',
             d.get('sentence_index'), d.get('sentence_final'))
            for _e, d, _u in seen['page']
            if d.get('voice_failed') or d.get('generated_audio_url')]


# ── one outcome per voiced send ────────────────────────────────────────

def test_a_voiced_send_whose_synthesis_raises_is_told_once(node):
    assert node.send(ONE, fails=lambda t: True)
    seen = node.seen
    assert seen['said'], 'the engine was asked'
    assert _clips(seen) == []
    told = _told(seen)
    assert len(told) == 1, seen['page']
    assert told[0]['request_id'] == SEND
    assert told[0]['action'] == 'TTS'


def test_a_voiced_send_spoken_whole_whose_synthesis_raises_is_told_once(node):
    node.send(ONE, fails=lambda t: True, pipeline=False)
    told = _told(node.seen)
    assert len(told) == 1, node.seen['page']
    assert told[0]['request_id'] == SEND
    assert 'sentence_index' not in told[0], 'the whole send, not one sentence'


def test_a_voiced_send_that_gives_no_audio_is_told_once(node):
    node.send(ONE, silent=lambda t: True)
    told = _told(node.seen)
    assert [t['request_id'] for t in told] == [SEND], node.seen['page']


def test_a_node_with_no_engine_tells_the_whole_send(node):
    node.send(ONE, none=True)
    assert node.seen['said'] == []
    told = _told(node.seen)
    assert len(told) == 1, node.seen['page']
    assert told[0]['request_id'] == SEND
    assert 'sentence_index' not in told[0]


@pytest.mark.parametrize('error', [
    RuntimeError('CUDA error: out of memory'),
    OSError('[WinError 126] The specified module could not be found'),
    ValueError('unknown TTS backend'),
    ImportError('import of tts.tts_engine halted'),
], ids=lambda e: type(e).__name__)
def test_an_engine_that_cannot_be_had_tells_the_whole_send_once(node, error):
    """rv_1c2f F1: only an ImportError from get_tts_engine told the page.  Any
    other error left the speech call before the tell, _speak_send only logged
    it, and the page waited for a voice that never came, on no clock.  Now
    every error there tells the whole send, once."""
    assert node.send(ONE, raises=error)
    seen = node.seen
    texts = [b for _t, b in seen['bus'] if b.get('text') == [ONE]]
    assert texts and texts[0].get('voiced'), 'the text went out marked voiced'
    assert seen['said'] == [], 'nothing was synthesized'
    assert _clips(seen) == []
    told = _told(seen)
    assert len(told) == 1, seen['page']
    assert told[0]['request_id'] == SEND
    assert 'sentence_index' not in told[0], 'the whole send, not one sentence'


def test_a_voiced_send_that_is_said_tells_nothing(node):
    node.send(THREE)
    assert len(_clips(node.seen)) == 3
    assert _told(node.seen) == []


def test_a_send_that_is_not_voiced_tells_nothing(node):
    # No turn on the thread: the send is shown, never marked voiced, and the
    # turn's end says it.
    node.send(ONE, body=False, fails=lambda t: True)
    texts = [b for _t, b in node.seen['bus'] if b.get('text') == [ONE]]
    assert texts and not texts[0].get('voiced')
    assert _told(node.seen) == []
    # A turn whose person chose text: nothing is spoken, nothing is told.
    node.send(ONE, body={'media_mode': 'text'}, fails=lambda t: True)
    assert _told(node.seen) == []


def test_the_turns_reply_whose_synthesis_raises_tells_nothing(node):
    node.reply(ONE, fails=lambda t: True)
    node.reply(ONE, fails=lambda t: True, pipeline=False)
    assert node.seen['said'], 'the engine was asked'
    assert _told(node.seen) == []


# ── sentence by sentence ───────────────────────────────────────────────

def test_a_sentence_that_fails_after_a_said_one_is_told_in_its_place(node):
    """hartos-84's review: the page waits per sentence, so a sentence-1
    failure after sentence 0's clip is told with sentence 1's index, and the
    sentence after it still comes as its own clip."""
    node.send(THREE, fails=lambda t: 'violin' in t)
    seen = node.seen
    assert _in_order(seen) == [('clip', 0, False), ('told', 1, False),
                               ('clip', 2, True)], seen['page']
    told = _told(seen)[0]
    assert told['request_id'] == SEND
    # The words of that sentence, so the page can say them in its place.
    assert told['words'] == seen['said'][1]
    ids = [d['msg_id'] for _e, d, _u in seen['page']]
    assert len(set(ids)) == len(ids) == 3, ids


def test_a_last_sentence_that_fails_is_told_with_the_final_mark(node):
    node.send(THREE, silent=lambda t: 'sun' in t)
    assert _in_order(node.seen) == [('clip', 0, False), ('clip', 1, False),
                                    ('told', 2, True)], node.seen['page']


def test_every_sentence_failing_is_told_once_each_in_order(node):
    node.send(THREE, fails=lambda t: True)
    assert _in_order(node.seen) == [('told', 0, False), ('told', 1, False),
                                    ('told', 2, True)], node.seen['page']
    assert [t['words'] for t in _told(node.seen)] == node.seen['said']


def test_the_reply_keeps_leaving_out_a_sentence_with_no_audio(node):
    """Speech not announced voiced is as before: a failed sentence takes no
    place, the next clip takes its index (rv_a36d)."""
    node.reply(THREE, fails=lambda t: 'violin' in t)
    assert _in_order(node.seen) == [('clip', 0, False), ('clip', 1, True)]


# ── where it goes and what it carries ──────────────────────────────────

def test_the_tell_goes_where_the_page_hears_clips_and_not_to_the_phone(node):
    node.send(THREE, fails=lambda t: 'violin' in t)
    seen = node.seen
    clip_events = {(e, u) for e, d, u in seen['page'] if d.get('generated_audio_url')}
    told_events = {(e, u) for e, d, u in seen['page'] if d.get('voice_failed')}
    assert told_events == clip_events == {('message', 'u1')}
    pupit = [b for t, b in seen['bus'] if t == 'com.hertzai.pupit.u1']
    assert len(pupit) == 2, 'the two clips still reach the phone and central'
    assert not any(b.get('voice_failed') for _t, b in seen['bus']), \
        'the phone never waits on voiced; its pupit handler takes video payloads only'


def test_the_tell_is_never_drawn_as_a_bubble_or_played(node):
    node.send(THREE, fails=lambda t: 'violin' in t)
    node.send(ONE, none=True)
    for told in _told(node.seen):
        assert 'text' not in told, told
        assert 'generated_audio_url' not in told and 'video_link' not in told, told
        assert 'priority' not in told, told

"""A reply is spoken sentence by sentence: the first sentence's clip is out
while the rest are still being made (hevolve-66e6 #121).

Live 2026-12-02 23:01 IST: an Einstein reply of 708 characters spent 21.4 s
in "STAGE: tts.synthesize" and went out as ONE file, after the page had said
the text, so his face was dropped ("Face after the page said it, not
played").  The TTS _bg path now feeds the reply to the engine's
SentencePipeline and publishes each sentence's clip through the same publish
as before, with its index and, on the last one, the final marker.

Real: _tts_synthesize_and_publish, the text normalizer, speech_runs.
Faked: the Nunba engine module (absent from this repo): synthesize_text is a
timed double that writes a short WAV, and SentencePipeline is a double of
Nunba's contract (fed runs; a sentence ends after a run ending in . ! or ?;
one of two characters or fewer is dropped; one worker synthesizes the
sentences in order and on_audio_ready(path, sentence) follows each).  Nunba
tests/test_a_reply_is_spoken_sentence_by_sentence.py runs the real one on
speech_runs.  The publisher and the SSE leg are recorded.

    python -m pytest tests/unit/test_a_reply_is_spoken_sentence_by_sentence.py -q
"""
import json
import os
import re
import sys
import tempfile
import time
import types
import wave
from concurrent.futures import ThreadPoolExecutor

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

TURN = '5d1c9a2e-3b4f-4e6a-9c8d-7e6f5a4b3c2d'
THREE = ('Einstein was born in Ulm. He loved to play the violin. '
         'Light bends near the sun.')
SYNTH_S = 0.03   # what the synth double takes per sentence


class _Pipeline:
    """Nunba tts.tts_engine.SentencePipeline's contract (see the docstring)."""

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
def speak(monkeypatch, tmp_path):
    """speak(text, pipeline=True, silent=None) -> what the engine was asked
    to say, the bundles published (WAMP and SSE) and the timeline."""
    monkeypatch.setenv('HEVOLVE_CACHE_DIR', str(tmp_path / 'cache'))
    import hart_intelligence_entry as hie

    class _Inline:
        def submit(self, fn, *a, **k):
            fn(*a, **k)
    monkeypatch.setattr(hie, '_tts_executor', _Inline())
    seen = {'said': [], 'wamp': [], 'sse': [], 'timeline': []}

    def _wamp(topic, payload, **k):
        bundle = json.loads(payload)
        seen['wamp'].append(bundle)
        seen['timeline'].append(('publish', bundle.get('sentence_index'),
                                 time.perf_counter()))
    monkeypatch.setattr(hie, 'publish_async', _wamp)

    # Speech events only.  Importing hart_intelligence_entry starts the
    # vision service on a thread; when it comes up during a test, the model
    # orchestrator's sync broadcasts a 'capability_update' with no turn
    # (model_orchestrator.py, broadcast_sse_safe), which this capture took
    # as a clip (12-09: the three-sentence test, between clips 1 and 2).
    def _sse(event, data, user_id=None):
        if dict(data).get('action') == 'TTS':
            seen['sse'].append(dict(data))
        return True
    monkeypatch.setattr('core.platform.events.broadcast_sse_safe', _sse)

    def run(text, pipeline=True, silent=None, same_words_same_file=False,
            avatar_id=None):
        def synthesize_text(t, language=None, **kw):
            n = len(seen['said'])
            if same_words_same_file and t in seen['said']:
                n = seen['said'].index(t)   # Piper hands back the file it made
            seen['said'].append(t)
            seen['timeline'].append(('synth', n, time.perf_counter()))
            time.sleep(SYNTH_S)
            seen['timeline'].append(('synth_end', n, time.perf_counter()))
            if silent and silent(t):
                return ''
            return _wav(tmp_path / f'clip{n}.wav', 0.25)
        fake = types.ModuleType('tts.tts_engine')
        fake.get_tts_engine = lambda: types.SimpleNamespace(backend_name='stub')
        fake.synthesize_text = synthesize_text
        if pipeline:
            fake.SentencePipeline = _Pipeline
        monkeypatch.setitem(sys.modules, 'tts', types.ModuleType('tts'))
        monkeypatch.setitem(sys.modules, 'tts.tts_engine', fake)
        hie._tts_synthesize_and_publish(text, 'u1', TURN, language='en',
                                        llm_rewrite=False, avatar_id=avatar_id)
        return seen
    return run


@pytest.fixture
def recorded_voice(monkeypatch, tmp_path):
    """An avatar with a recorded voice: voiced(gives=True) -> the calls the
    recorded voice was asked for; gives=False is a cloner that gives no audio
    (none running, or warming)."""
    monkeypatch.setattr('core.teacher_avatar.voice_reference',
                        lambda avatar_id: 'ref.wav')
    monkeypatch.setattr('core.teacher_avatar.lookup_avatar',
                        lambda avatar_id: {})

    def voiced(gives=True):
        calls = []

        def speak_in_voice(text, language, voice, realtime=False):
            calls.append((text, voice))
            if not gives:
                return None
            return _wav(tmp_path / f'voiced{len(calls) - 1}.wav', 0.25)
        monkeypatch.setattr('hart_intelligence_entry._speak_in_voice',
                            speak_in_voice)
        return calls
    return voiced


def test_a_reply_in_a_recorded_voice_is_said_one_clip_at_a_time(
        speak, recorded_voice):
    """#386 (rv_386d M4): a reply in an avatar's recorded voice was one
    whole-text cloner call, so a long one held the one worker up to the
    cloner's request timeout and then was said in the default voice.  It is
    said by the same pipeline as the default voice, each clip in the
    recorded voice, in order, with one final mark."""
    calls = recorded_voice(gives=True)
    seen = speak(THREE, avatar_id=7)
    assert len(calls) == 3, calls
    assert all(voice == 'ref.wav' for _, voice in calls)
    assert seen['said'] == [], 'the default voice was not asked'
    bundles = seen['wamp']
    assert [b.get('sentence_index') for b in bundles] == [0, 1, 2], bundles
    assert [b.get('sentence_final') for b in bundles] == [False, False, True]
    assert [b['text'][0] for b in bundles] == [c[0] for c in calls]


def test_once_the_recorded_voice_gives_no_audio_the_reply_keeps_the_default(
        speak, recorded_voice):
    """No cloner running: the recorded voice is asked once, and the reply is
    said in the default voice from its first clip, so it never switches
    voices back and forth."""
    calls = recorded_voice(gives=False)
    seen = speak(THREE, avatar_id=7)
    assert len(calls) == 1, calls
    assert len(seen['said']) == 3, seen['said']
    assert [b.get('sentence_index') for b in seen['wamp']] == [0, 1, 2]


# A sentence ends after any word ending in '.', so a reply split before it
# is normalized can end a clip at "Rs." (rv_386e M1).
PRICE = 'It costs Rs. 200 for 2 kg today. Pay at the desk.'


def test_a_price_in_a_recorded_voice_is_said_as_the_default_voice_says_it(
        speak, recorded_voice):
    """#386 rv_386e M1: a reply in a recorded voice was split into clips
    before it was normalized, so one clip ended at "Rs." and the person heard
    "R s, two hundred".  The whole reply is normalized once, before the split,
    as a reply in the default voice always was."""
    calls = recorded_voice(gives=True)
    speak(PRICE, avatar_id=7)
    said = ' '.join(' '.join(words for words, _ in calls).split())
    assert said == _spoken(PRICE), calls


def test_once_the_recorded_voice_gives_no_audio_the_default_voice_says_the_price(
        speak, recorded_voice):
    """rv_386e m3: the fallback test above counts clips only.  This one checks
    what the default voice said: every word once, in order, as the whole
    reply normalized ("two hundred rupees", not "Rs." then "two hundred")."""
    calls = recorded_voice(gives=False)
    seen = speak(PRICE, avatar_id=7)
    assert len(calls) == 1, calls
    assert ' '.join(' '.join(seen['said']).split()) == _spoken(PRICE), seen['said']


def _spoken(text):
    from integrations.channels.media import tts_text_normalizer as tn
    return ' '.join(tn.normalize_for_tts(
        text, 'en', use_llm=False, source=tn.CHAT_REPLY_SOURCE).split())


def test_a_three_sentence_reply_is_three_clips_in_index_order(speak):
    seen = speak(THREE)
    assert len(seen['said']) == 3, seen['said']
    bundles = seen['wamp']
    assert [b.get('sentence_index') for b in bundles] == [0, 1, 2], bundles
    assert {b['request_id'] for b in bundles} == {TURN}
    urls = [b['generated_audio_url'] for b in bundles]
    assert urls == [f'/tts/audio/clip{n}.wav?s={n}' for n in range(3)], urls
    # One id per clip (the page dedups on msg_id before request_id), the
    # same id on both transports so a clip heard over WAMP and SSE is one.
    ids = [b.get('msg_id') for b in bundles]
    assert len(set(ids)) == 3 and all(ids), ids
    assert [b.get('msg_id') for b in seen['sse']] == ids
    assert [b['video_link'].get('sentence_index') for b in bundles] == [0, 1, 2]
    # Each clip's text is its own sentence.
    assert [b['text'][0] for b in bundles] == seen['said']


def test_the_first_clip_is_out_before_the_second_sentence_is_made(speak):
    timeline = speak(THREE)['timeline']
    order = [(kind, n) for kind, n, _ in timeline]
    assert order.index(('publish', 0)) < order.index(('synth', 1)), order
    at = {(kind, n): t for kind, n, t in timeline}
    assert at[('publish', 0)] < at[('synth', 1)]
    assert at[('publish', 0)] < at[('synth_end', 2)], 'out before the reply was made'


def test_only_the_last_clip_carries_the_final_marker(speak):
    bundles = speak(THREE)['wamp']
    assert [b.get('sentence_final') for b in bundles] == [False, False, True]
    assert [b['video_link'].get('sentence_final') for b in bundles] == [
        False, False, True]


def test_a_sung_part_and_a_marked_language_reach_the_engine_whole(speak):
    text = ('Listen to this. <sing>Twinkle twinkle. Little star.</sing> '
            'Now in Spanish. <lang es>Hola. ¿Cómo estás?</lang> Good.')
    said = speak(text)['said']
    cleaned = _spoken(text)
    sung = re.search(r'<sing>.*?</sing>', cleaned).group(0)
    marked = re.search(r'<lang es>.*?</lang>', cleaned).group(0)
    flat = [' '.join(s.split()) for s in said]
    assert any(sung in s for s in flat), (sung, said)
    assert any(marked in s for s in flat), (marked, said)
    for s in said:
        assert s.count('<sing>') == s.count('</sing>'), s
        assert s.count('<lang') == s.count('</lang>'), s
    assert len(said) > 1, 'still spoken sentence by sentence'
    assert ' '.join(' '.join(said).split()) == _spoken(text), 'every word, once, in order'


def test_no_word_is_lost_to_a_sentence_too_short_to_say(speak):
    text = 'I agree with you. No'
    said = speak(text)['said']
    assert ' '.join(' '.join(said).split()) == _spoken(text), said


def test_a_one_word_reply_is_spoken_whole_as_before(speak):
    seen = speak('No')
    assert [' '.join(s.split()) for s in seen['said']] == [_spoken('No')]
    assert len(seen['wamp']) == 1
    assert 'sentence_index' not in seen['wamp'][0]


def test_a_clip_is_never_published_twice_when_the_last_sentence_gives_no_audio(speak):
    """The page plays every bundle whose msg_id it has not seen, and does not
    dedupe by sentence_index: a clip sent again, under any id, is heard twice
    and opens a second face.  With no audio for the last sentence, the clips
    before it go out once each and nothing more is published."""
    seen = speak(THREE, silent=lambda t: 'sun' in t)
    bundles = seen['wamp']
    assert [b.get('sentence_index') for b in bundles] == [0, 1], bundles
    urls = [b['generated_audio_url'] for b in bundles]
    assert len(urls) == len(set(urls)), urls
    assert [b.get('msg_id') for b in seen['sse']] == [b['msg_id'] for b in bundles]


def _faces(monkeypatch):
    """What the reply's clips hand the face (avatarforcing_tool), recorded."""
    from integrations.service_tools import avatarforcing_tool as af
    seen = {'calls': [], 'closed': []}
    monkeypatch.setattr(af, 'add_live_avatar', lambda payload, **kw: seen['calls'].append(
        (kw.get('face'), kw.get('part'))) and False)
    monkeypatch.setattr(af, 'close_live_avatar', lambda face: seen['closed'].append(face))
    return seen


def test_every_clip_of_a_reply_hands_the_face_the_replys_one_handle(speak, monkeypatch):
    """#121 face half: one face per reply.  Every clip goes to add_live_avatar with the reply's
    ONE face handle and its (index, final), so the sidecar opens one session and appends the
    rest; the reply's end closes it -- here the last sentence gives no audio, so no clip is
    marked final and only the close ends the face (review C1)."""
    faces = _faces(monkeypatch)
    speak(THREE, silent=lambda t: 'sun' in t)
    calls = faces['calls']
    assert [part for _, part in calls] == [(0, False), (1, False)]
    handle = calls[0][0]
    assert isinstance(handle, dict) and all(face is handle for face, _ in calls)
    assert len(faces['closed']) == 1 and faces['closed'][0] is handle


def test_a_reply_spoken_whole_keeps_its_one_session_as_before(speak, monkeypatch):
    faces = _faces(monkeypatch)
    speak(THREE, pipeline=False)
    assert faces['calls'] == [(None, None)]


def test_a_repeated_sentence_is_a_clip_of_its_own_each_time(speak):
    """rv_a36d F1: Piper hands back the same file for the same words
    (tts/piper_tts.py), and the page plays a turn's clip once per url
    (ttsClipPlayer.playTtsClip keys on request id + url), so 'Say ball.
    Say ball.' was heard once.  Each sentence's clip has a url of its own,
    for the page and for the phone; the file is the one the engine made."""
    seen = speak('Say ball. Say ball. Say ball.', same_words_same_file=True)
    bundles = seen['wamp']
    assert [b.get('sentence_index') for b in bundles] == [0, 1, 2], bundles
    page = [b['generated_audio_url'] for b in bundles]
    phone = [b['video_link']['aud_url'] for b in bundles]
    assert len(set(page)) == 3, page
    assert len(set(phone)) == 3, phone
    assert {u.split('?')[0] for u in page} == {'/tts/audio/clip0.wav'}, page


def test_without_a_pipeline_the_reply_is_spoken_whole_as_before(speak):
    seen = speak(THREE, pipeline=False)
    assert [' '.join(s.split()) for s in seen['said']] == [_spoken(THREE)]
    assert len(seen['wamp']) == 1
    bundle = seen['wamp'][0]
    assert set(bundle) == {'text', 'generated_audio_url', 'request_id',
                           'action', 'video_link'}, bundle
    assert set(bundle['video_link']) == {'aud_url', 'request_id', 'action',
                                         'is_cartoon', 'priority'}


# ── speech_runs: what the splitter is fed ──────────────────────────────

def test_runs_join_back_to_the_text():
    from integrations.channels.media.tts_text_normalizer import speech_runs
    text = '  Hi there. <sing>la. la.</sing> Ok? <lang es>Hola.</lang> Done'
    assert ''.join(speech_runs(text)) == text.lstrip()


def test_a_marked_part_is_one_run_and_an_open_mark_runs_to_the_end():
    from integrations.channels.media.tts_text_normalizer import speech_runs
    runs = speech_runs('Sing it. <sing>Row. Row. Row.</sing> Now.')
    assert any(r.startswith('<sing>Row. Row. Row.</sing>') for r in runs), runs
    runs = speech_runs('Say it. <lang es>Uno. Dos. Tres.')
    assert runs[-1].startswith('<lang es>') and runs[-1].endswith('Tres.'), runs


def test_a_sentence_of_one_word_is_fed_with_a_neighbour():
    from integrations.channels.media.tts_text_normalizer import speech_runs
    assert speech_runs('Yes. I agree.') == ['Yes. I ', 'agree.']
    assert speech_runs('I agree. No') == ['I ', 'agree. No']
    assert speech_runs('No') == ['No']

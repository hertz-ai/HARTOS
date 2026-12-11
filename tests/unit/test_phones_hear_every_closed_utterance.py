"""The phonetic model hears every finished utterance of a speech agent's person.

Owner 2026-11-29, verbatim: "all audio shd be understood, nothing shd be
missed neither by pohonetic model nor by whisper or any model we have as ASR,
out filtering shd not make em worser than what the model allows".

Design asr_nothing_missed v3, change B (hartos-91's review folded in):
  B1  on a speech agent's turn (phonetic_tool.phones_wanted: the agent works on
      speech AND the model is loaded) a finished utterance goes to phones()
      even when Whisper wrote no words; a line with no words is kept only when
      phones() returned sounds;
  B2  phones() runs before the speaker part's early returns (speaker model not
      loaded, a clip under MIN_SECONDS, no voiceprint); a voice it cannot
      place is written '?', and hear() still answers None for it;
  B3  the phone's transcribe route reads the same check; since 2026-12-05 it
      IS the same check: the route is a door, and the phone's clip goes
      through the desktop mic's own speech loop (whisper_tool.transcribe_clip,
      owner: "why did we bypass the phone's path");
  B4  a line with no words never moves a voiceprint (may name a known voice,
      never adds or averages one); the open-mic judge's window (no sounds)
      skips lines with no words and '?' lines, and '?' is never counted as a
      voice; the speech agent's window says what '?' means;
  B5  one public check, phonetic_tool.phones_wanted.

Real: voiceprint.hear and voice_window, phonetic_tool.phones and
phones_wanted, whisper_tool._emit_final, the /api/voice/transcribe route.
Faked: the speaker model and the phonetic worker at their boundaries, the
decode at _transcribe_buffer, the token lookup.

    venv/Scripts/python.exe -m pytest tests/unit/test_phones_hear_every_closed_utterance.py -q -p no:cacheprovider --no-header --noconftest
"""
import asyncio
import io
import json
import time
from types import SimpleNamespace

import pytest

PERSON = 'phones_every_utterance_test'


class _Worker:
    """The phonetic tool's worker at its boundary."""

    def __init__(self, alive=True, said='m a m a'):
        self.alive, self.said, self.calls = alive, said, []

    def is_alive(self):
        return self.alive

    def call(self, request):
        self.calls.append(request)
        return {'phones': self.said}


@pytest.fixture
def phon(monkeypatch):
    """The phonetic model loaded (answers 'm a m a'); nobody wants phones yet."""
    from integrations.service_tools import phonetic_tool
    worker = _Worker()
    monkeypatch.setattr(phonetic_tool, '_tool', worker)
    monkeypatch.setattr(phonetic_tool, '_wanted', {}, raising=False)
    return worker


def _want(person=PERSON):
    from integrations.service_tools import phonetic_tool
    phonetic_tool.want_phones(person, True)


@pytest.fixture
def vp(monkeypatch):
    """The speaker model at its boundary: a clip named short.wav is 0.2 s,
    any other one second; the voice is whichever ``vp.current`` names."""
    from integrations.audio import voiceprint
    import numpy as np
    voices = {'child': [1.0, 0.0, 0.0], 'parent': [0.0, 1.0, 0.0]}
    state = {'current': 'child', 'reads': 0}

    def read(path):
        state['reads'] += 1
        n = int(0.2 * voiceprint.SAMPLE_RATE) if 'short' in str(path) else voiceprint.SAMPLE_RATE
        return np.full(n, 0.1, dtype='float32')
    monkeypatch.setattr(voiceprint, '_extractor', object())
    monkeypatch.setattr(voiceprint, 'read_audio', read)
    monkeypatch.setattr(voiceprint, '_embed_samples',
                        lambda ex, samples: list(voices[state['current']]))
    voiceprint.forget(PERSON)
    voiceprint.state = state
    yield voiceprint
    voiceprint.forget(PERSON)


def _hear(vp, who, words, path='clip.wav'):
    vp.state['current'] = who
    return vp.hear(PERSON, path, words)


# -- B5 -----------------------------------------------------------------------
def test_phones_are_wanted_only_for_a_speech_agent_with_the_model_loaded(phon):
    from integrations.service_tools.phonetic_tool import phones_wanted
    assert phones_wanted(PERSON) is False            # no speech agent
    _want()
    assert phones_wanted(PERSON) is True
    phon.alive = False
    assert phones_wanted(PERSON) is False            # model not loaded


# -- B2 -----------------------------------------------------------------------
def test_a_short_sound_still_reaches_the_window_as_unplaced(vp, phon):
    _want()
    assert _hear(vp, 'child', 'ma', path='short.wav') is None
    window = vp.voice_window(PERSON, phones=True)
    assert 'voice ?: "ma" [m a m a]' in window
    assert vp.VOICE_WINDOW_UNPLACED in window
    assert vp._voices.get(PERSON, []) == []          # no voice added


def test_sounds_reach_the_window_while_the_speaker_model_is_not_loaded(
        vp, phon, monkeypatch):
    monkeypatch.setattr(vp, 'ready', lambda: False)
    _want()
    assert _hear(vp, 'child', 'Amen.') is None
    assert 'voice ?: "Amen." [m a m a]' in vp.voice_window(PERSON, phones=True)


def test_without_phones_a_missing_speaker_model_reads_nothing(vp, phon, monkeypatch):
    monkeypatch.setattr(vp, 'ready', lambda: False)
    assert _hear(vp, 'child', 'ball') is None
    assert vp.state['reads'] == 0                    # as before: no audio read
    assert vp.voice_window(PERSON, phones=True) == ''


def test_a_short_clip_with_no_phones_wanted_is_not_heard_as_before(vp, phon):
    assert _hear(vp, 'child', 'a', path='short.wav') is None
    assert vp.voice_window(PERSON, phones=True) == ''
    assert phon.calls == []


# -- B1 / B4 ------------------------------------------------------------------
def test_a_line_with_no_words_names_a_known_voice_and_moves_nothing(vp, phon):
    _want()
    assert _hear(vp, 'child', 'ball')['voice'] == 'A'
    before = [dict(v) for v in vp._voices[PERSON]]
    got = _hear(vp, 'child', '')
    assert got == {'voice': 'A', 'score': 1.0, 'new': False}
    assert vp._voices[PERSON] == before              # no averaging, no clock
    assert 'voice A: "" [m a m a]' in vp.voice_window(PERSON, phones=True)


def test_a_line_with_no_words_from_an_unknown_voice_adds_no_voice(vp, phon):
    _want()
    _hear(vp, 'child', 'ball')
    assert _hear(vp, 'parent', '') is None
    assert [v['letter'] for v in vp._voices[PERSON]] == ['A']
    assert 'voice ?: "" [m a m a]' in vp.voice_window(PERSON, phones=True)


def test_a_line_with_no_words_and_no_sounds_is_not_kept(vp, phon):
    _want()
    phon.said = ''
    assert _hear(vp, 'child', '') is None
    assert not vp._heard.get(PERSON)


def test_the_open_mic_judge_sees_only_placed_voices_with_words(vp, phon):
    _want()
    _hear(vp, 'child', 'ball')
    _hear(vp, 'child', '')                           # sounds only, voice A
    _hear(vp, 'parent', '')                          # sounds only, '?'
    # One placed voice with words: the judge gets nothing, as before.
    assert vp.voice_window(PERSON) == ''
    _hear(vp, 'parent', 'wait one minute')           # voice B with words
    judge = vp.voice_window(PERSON)
    assert 'voice A: "ball"' in judge and 'voice B: "wait one minute"' in judge
    assert 'voice ?' not in judge and 'voice A: ""' not in judge
    assert '[' not in judge


def test_an_unplaced_line_is_not_counted_as_a_second_voice(vp, phon, monkeypatch):
    _want()
    _hear(vp, 'child', 'ball')
    monkeypatch.setattr(vp, 'ready', lambda: False)
    _hear(vp, 'parent', 'yes')                       # '?' with words
    assert vp.voice_window(PERSON) == ''             # one placed voice


# -- B1: the stream's final ---------------------------------------------------
class _WS:
    def __init__(self):
        self.sent = []

    async def send(self, data):
        self.sent.append(json.loads(data))


def _final(monkeypatch, wanted, call_id=None, notice=None):
    import integrations.service_tools.whisper_tool as wt
    heard = []
    monkeypatch.setattr(wt, '_transcribe_buffer',
                        lambda buf, keep_buffer=False, language=None, kind='final', languages=None: ('', 'unknown'))
    monkeypatch.setattr(wt, '_phones_wanted', lambda uid: wanted)
    monkeypatch.setattr(wt, '_hear_voice', lambda uid, pcm, words: heard.append((uid, words)))
    monkeypatch.setattr(wt, '_stt_last_notice', notice)
    ws = _WS()
    sent = asyncio.run(wt._emit_final(ws, io.BytesIO(b'\0' * 32000), None, call_id,
                                      'u7', kind='pause'))
    return sent, heard, ws.sent


def test_a_final_with_no_words_is_heard_for_a_speech_agent(monkeypatch):
    sent, heard, msgs = _final(monkeypatch, wanted=True)
    assert sent is False and msgs == []              # nothing reaches the page
    assert heard == [('u7', '')]


def test_a_final_with_no_words_is_not_heard_without_a_speech_agent(monkeypatch):
    _, heard, _ = _final(monkeypatch, wanted=False)
    assert heard == []


def test_a_call_final_with_no_words_is_not_heard(monkeypatch):
    _, heard, _ = _final(monkeypatch, wanted=True, call_id='c1')
    assert heard == []


def test_the_notice_still_reaches_the_page_when_phones_are_wanted(monkeypatch):
    _, heard, msgs = _final(monkeypatch, wanted=True, notice='the voice model is downloading')
    assert msgs == [{'notice': 'the voice model is downloading'}]
    assert heard == [('u7', '')]


class _Lane:
    """An open mic's lane with one voice in the final: no who-spoke-when."""
    sight = None

    def diarize(self, pcm, ask=False):
        return None


class _Record:
    def __init__(self):
        self.finals = []

    def final(self, audio, end, kept, speech, spans, voices=(), **counts):
        self.finals.append(counts)


def test_the_record_keeps_each_prints_score_and_whether_it_was_new(monkeypatch):
    """Owner 2026-12-11: "there are only 2 ppl at home how come we are at
    voice F".  The recorded sessions showed the letters but not why: the
    print's score against the known voices was nowhere, so the same-voice
    line could not be tuned from real clips.  The final's row keeps, for each
    voice heard, its tag, its score and whether it founded a new voice:
    numbers only, never words.  RED on 0e2353c11: no 'prints' in the row."""
    import integrations.service_tools.whisper_tool as wt
    monkeypatch.setattr(wt, '_transcribe_buffer',
                        lambda buf, keep_buffer=False, language=None, kind='final',
                        languages=None: ('hello there', 'en'))
    monkeypatch.setattr(wt, '_phones_wanted', lambda uid: False)
    monkeypatch.setattr(wt, '_maybe_ingest_audio_sensor', lambda *a, **k: None)
    monkeypatch.setattr(wt, '_hear_voice', lambda uid, pcm, words, voiced=None:
                        {'voice': 'B', 'score': 0.44, 'new': True})
    record = _Record()
    asyncio.run(wt._emit_final(_WS(), io.BytesIO(b'\0' * 32000), None, None, 'u7',
                               kind='pause', lane=_Lane(), record=record))
    assert len(record.finals) == 1
    assert record.finals[0].get('prints') == [{'tag': 'B', 'score': 0.44, 'new': True}]
    assert record.finals[0]['tags'] == ['B']


def test_a_clips_final_waits_for_its_voice_and_the_pages_does_not(monkeypatch):
    """Of the finals with no speech labels, a clip's returns after its voice
    is heard (``clip``): the phone sends its words as a turn the moment
    they come back.  The page's push-to-talk final does not wait: the page
    acts on the final itself.  (A labelled final already waited, and a
    call's is not heard here.)  Counted inside the coroutine, before
    asyncio.run waits for the executor."""
    import integrations.service_tools.whisper_tool as wt
    heard = []
    monkeypatch.setattr(wt, '_transcribe_buffer',
                        lambda buf, keep_buffer=False, language=None, kind='final', languages=None: ('ball', 'en'))
    monkeypatch.setattr(wt, '_narrowing_languages', lambda person, language=None: None)
    monkeypatch.setattr(wt, '_maybe_ingest_audio_sensor', lambda *a: None)

    def _slow(uid, pcm, words, voiced=None):
        time.sleep(0.2)
        heard.append((uid, words))
    monkeypatch.setattr(wt, '_hear_voice', _slow)

    async def _heard_by_return(clip):
        before = len(heard)
        await wt._emit_final(_WS(), io.BytesIO(b'\0' * 32000), None, None, 'u7',
                             kind='client', clip=clip)
        return len(heard) - before

    assert asyncio.run(_heard_by_return(False)) == 0     # the desktop's final goes first
    assert asyncio.run(_heard_by_return(True)) == 1      # a clip's voice lands first
    assert heard == [('u7', 'ball'), ('u7', 'ball')]


# -- B3: the phone's transcribe route ----------------------------------------
class TestThePhoneRouteReadsTheSameCheck:

    @pytest.fixture
    def client(self):
        from hart_intelligence_entry import app
        if not any(r.rule == '/chat' for r in app.url_map.iter_rules()):
            pytest.skip("Flask app has no routes (partial import)")
        app.config['TESTING'] = True
        with app.test_client() as c:
            yield c

    def _post(self, client, monkeypatch, text, wanted, error=None, user=42, decoded_for=None,
              source=None, clips=None):
        """The route is the door (owner 2026-12-05 ~22:50 IST: the phone's
        speech meets the desktop mic's at ONE place).  ``decoded_for`` gets the
        person each clip is handed to the speech loop as
        (whisper_tool.transcribe_clip); ``heard`` stays empty unless the
        route hears a voice by itself, which it no longer does."""
        from integrations.service_tools import whisper_tool, phonetic_tool
        from integrations.social import auth
        from core.resonance_identifier import ResonanceIdentifier
        closed, heard = [], []
        decoded_for = [] if decoded_for is None else decoded_for
        clips = [] if clips is None else clips

        class _Db:
            def close(self):
                closed.append(True)
        body = {'text': text, 'language': 'ta'}
        if error:
            body['error'] = error

        def _clip(path, lang, person=None, mic=None):
            decoded_for.append(person)
            clips.append({'lang': lang, 'mic': mic})
            return json.dumps(body)

        def _not_the_door(*a, **k):
            raise AssertionError('the route decoded the clip outside the speech loop')
        monkeypatch.setattr(whisper_tool, 'transcribe_clip', _clip)
        monkeypatch.setattr(whisper_tool, 'whisper_transcribe', _not_the_door)
        monkeypatch.setattr(auth, '_get_user_from_token', lambda token: (
            SimpleNamespace(id=user) if user is not None else None, _Db()))
        monkeypatch.setattr(phonetic_tool, 'phones_wanted', lambda uid: wanted)
        monkeypatch.setattr(ResonanceIdentifier, 'hear_voice',
                            lambda self, uid, path, words: heard.append((uid, words)))
        data = {'audio': (io.BytesIO(b'RIFF....WAVE'), 'clip.wav')}
        if source:
            data['source'] = source
        resp = client.post('/api/voice/transcribe', data=data,
                           content_type='multipart/form-data',
                           headers={'Authorization': 'Bearer t'})
        return resp, heard, closed

    def test_the_clip_is_decoded_for_the_person_who_sent_it(self, client, monkeypatch):
        # Owner 2026-12-05: the child speaks on the phone, Tamil and English.
        # The phone's clip goes to the speech loop as its signed-in person's
        # own mic, so an unsure clip is heard in their languages; the token
        # is read before the clip is heard.
        decoded_for = []
        resp, heard, closed = self._post(client, monkeypatch, 'ball', wanted=False,
                                         decoded_for=decoded_for)
        assert resp.status_code == 200
        assert resp.get_json() == {'text': 'ball', 'language': 'ta'}
        assert decoded_for == ['42'] and closed == [True]

    def test_a_clip_whose_token_names_nobody_is_decoded_as_before(self, client, monkeypatch):
        # (A POST with no token at all never reaches the route: the CSRF
        # check refuses it, 403, as before this change.)
        decoded_for = []
        resp, heard, closed = self._post(client, monkeypatch, 'ball', wanted=False,
                                         user=None, decoded_for=decoded_for)
        assert resp.status_code == 200
        assert decoded_for == [None] and heard == [] and closed == [True]

    def _phone(self, client, monkeypatch, verdict):
        """A phone on this desktop's LAN: its device token names no user for
        the user lookup, and the gate's own check (verify_device_jwt)
        answers ``verdict`` against the desktop owner's grants."""
        from integrations.agent_engine import capability_setup
        from integrations.social import auth
        monkeypatch.setattr(capability_setup, 'setup_owner', lambda: 'owner-1')
        monkeypatch.setattr(auth, 'verify_device_jwt', lambda db, token, owner: verdict)
        decoded_for = []
        resp, heard, _ = self._post(client, monkeypatch, 'pandhu', wanted=True,
                                    user=None, decoded_for=decoded_for)
        return resp, decoded_for, heard

    def test_a_phone_the_owner_allowed_is_decoded_for_the_account_it_was_allowed_as(
            self, client, monkeypatch):
        # Review rv_hear2 F1: on a desktop the phone signs with its own device
        # key, which the user lookup cannot read, so the clip was decoded for
        # nobody.  The account the owner allowed the phone as names it, and
        # the speech loop hears the clip as that account's own mic, voice and
        # sounds included (owner 2026-12-05 ~22:50 IST: "why did we bypass the
        # phone's path").  The route itself hears nothing.
        resp, decoded_for, heard = self._phone(client, monkeypatch, {
            'status': 'ok', 'payload': {'user_id': '10202'}, 'public_key': 'ab' * 32})
        assert resp.status_code == 200
        assert decoded_for == ['10202'] and heard == []

    def test_a_phone_the_owner_did_not_allow_is_decoded_as_before(self, client, monkeypatch):
        resp, decoded_for, heard = self._phone(client, monkeypatch, {
            'status': 'denied', 'reason': 'not_allowed'})
        assert resp.status_code == 200
        assert decoded_for == [None] and heard == []

    def test_nothing_said_is_a_200_with_empty_text(self, client, monkeypatch):
        # The phone sends "nothing said" nowhere else (DesktopTranscriber
        # reads the text); the sounds of a clip Whisper wrote no words for are
        # the speech loop's to hear (TestAClipGoesThroughTheSpeechLoop).
        resp, heard, closed = self._post(client, monkeypatch, '', wanted=True)
        assert resp.status_code == 200 and resp.get_json()['text'] == ''
        assert 'speaker' not in resp.get_json()
        assert heard == [] and closed == [True]

    def test_the_route_hears_no_voice_by_itself(self, client, monkeypatch):
        # The voice is heard once, in the speech loop's final, never a second
        # time here (it was, with the reply's 'speaker' that nothing read).
        resp, heard, closed = self._post(client, monkeypatch, 'ball', wanted=True)
        assert heard == [] and 'speaker' not in resp.get_json() and closed == [True]

    def test_a_clip_that_was_not_heard_is_a_503(self, client, monkeypatch):
        # A failure, said as one: the phone falls back as before, instead of
        # reading "nothing said" and dropping the child's words.
        resp, heard, _ = self._post(client, monkeypatch, '', wanted=True,
                                    error='the speech worker crashed')
        assert resp.status_code == 503
        assert resp.get_json()['success'] is False and heard == []

    def test_the_device_names_its_mic_for_the_record(self, client, monkeypatch):
        clips = []
        self._post(client, monkeypatch, 'ball', wanted=False, source='phone', clips=clips)
        assert clips == [{'lang': None, 'mic': 'phone'}]


# -- the phone's clip is decoded in its person's languages -------------------
class TestAnUploadIsDecodedInItsPersonsLanguages:
    """whisper_transcribe hands the worker the same language set the person's
    own mic stream is decoded in (_narrowing_languages): their agent's saved
    languages, their preferred language and English.  The worker's decode
    reads 'languages' for an upload as for a stream's final."""

    @pytest.fixture
    def sent(self, monkeypatch):
        from integrations.service_tools import whisper_tool, phonetic_tool
        import core.user_lang as user_lang
        requests, asked = [], []

        def _stt_call(req):
            requests.append(req)
            return {'raw_json': json.dumps({'text': 'pandhu', 'language': 'ta'})}

        def _stt_languages(person, agent=None):
            asked.append((person, agent))
            return ('ta', 'en')
        monkeypatch.setattr(whisper_tool, '_stt_call', _stt_call)
        monkeypatch.setattr(whisper_tool, '_audit_transcript', lambda *a: None)
        monkeypatch.setattr(user_lang, 'stt_languages', _stt_languages)
        monkeypatch.setattr(phonetic_tool, 'current_agent', lambda person: '9301')
        return SimpleNamespace(requests=requests, asked=asked)

    def test_a_persons_clip_is_decoded_in_their_languages(self, sent):
        from integrations.service_tools import whisper_tool
        out = json.loads(whisper_tool.whisper_transcribe('clip.wav', None, person='42'))
        assert out['text'] == 'pandhu'
        (req,) = sent.requests
        assert req['languages'] == ['ta', 'en'] and req['closed'] == 'upload'
        assert sent.asked == [('42', '9301')]

    def test_a_clip_with_no_person_is_decoded_as_before(self, sent):
        from integrations.service_tools import whisper_tool
        whisper_tool.whisper_transcribe('clip.wav', None)
        (req,) = sent.requests
        assert req['languages'] is None and sent.asked == []

    def test_a_forced_language_decides_alone(self, sent):
        from integrations.service_tools import whisper_tool
        whisper_tool.whisper_transcribe('clip.wav', 'ta', person='42')
        (req,) = sent.requests
        assert req['languages'] is None and req['language'] == 'ta'
        assert sent.asked == []

    def test_a_store_that_cannot_be_read_decodes_as_before(self, sent, monkeypatch):
        import core.user_lang as user_lang
        from integrations.service_tools import whisper_tool

        def _broken(person, agent=None):
            raise OSError('the store is locked')
        monkeypatch.setattr(user_lang, 'stt_languages', _broken)
        out = json.loads(whisper_tool.whisper_transcribe('clip.wav', None, person='42'))
        (req,) = sent.requests
        assert req['languages'] is None and out['text'] == 'pandhu'


# -- the phone's clip goes through the desktop mic's own speech loop ---------
def _wav(seconds, rate=16000):
    import wave
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b'\x10\x00' * int(rate * seconds))
    return buf.getvalue()


@pytest.fixture(scope='module')
def stream_port():
    """The speech loop's own server, on a free port of this test process,
    never the running app's."""
    import socket
    from integrations.service_tools import whisper_tool as wt
    if wt.get_stt_stream_port() is None:
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            free = s.getsockname()[1]
        assert wt.start_stt_stream_server(free) == free
    return wt.get_stt_stream_port()


@pytest.fixture
def speech_loop(stream_port, monkeypatch, tmp_path):
    """The speech loop a phone's clip goes through (transcribe_clip), on
    this test process's own port, touching nothing outside the test: the
    person's languages, the learner's post, the audit trail and the hearing
    record are stood in for.  The decode and the voice are each test's own.
    Every test that sends a clip through the phone's route uses this, so no
    test reaches the running app's speech loop or starts one on its port."""
    from integrations.service_tools import whisper_tool as wt
    from integrations.audio import hearing_record
    monkeypatch.setattr(wt, '_narrowing_languages', lambda person, language=None: None)
    monkeypatch.setattr(wt, '_maybe_ingest_audio_sensor', lambda *a: None)
    monkeypatch.setattr(wt, '_audit_transcript', lambda *a: None)
    monkeypatch.setattr(hearing_record, 'root', lambda: str(tmp_path))
    yield stream_port
    # The learner runs off the final's path, and so does the voice of a
    # clip with no words: let them land while the stand-ins are still in
    # place.
    time.sleep(0.3)


class TestAClipGoesThroughTheSpeechLoop:
    """Owner 2026-12-05 ~22:50 IST: "the line of code where the two streams
    from desktop and phone ... shd be the same place where all our
    enhancements shd be".  transcribe_clip hands the phone's clip to the
    desktop mic's own stream handler on its own server, so the clip's final
    is _emit_final's.  Faked: the worker's decode (_stt_call), the voice
    model (_hear_voice), the learner's post, ffmpeg."""

    @pytest.fixture
    def loop(self, speech_loop, monkeypatch):
        from integrations.service_tools import whisper_tool as wt
        seen = SimpleNamespace(decodes=[], heard=[], learned=[], narrowed=[],
                               converted=[], answer={'text': 'pandhu', 'language': 'ta'})

        def _stt_call(req):
            # _synthesize's real shape for every answer, a failure's too
            # ({'raw_json': raw, **parsed}).  The old stub left raw_json off
            # a failure and so hid rv_5f61 F1.
            seen.decodes.append(req)
            return {'raw_json': json.dumps(seen.answer), **seen.answer}

        def _narrowing(person, language=None):
            seen.narrowed.append(person)
            return None
        monkeypatch.setattr(wt, '_stt_call', _stt_call)
        monkeypatch.setattr(wt, '_narrowing_languages', _narrowing)
        monkeypatch.setattr(wt, '_hear_voice', lambda uid, pcm, words, voiced=None:
                            seen.heard.append((uid, len(pcm), words)))
        monkeypatch.setattr(wt, '_phones_wanted', lambda uid: True)
        monkeypatch.setattr(wt, '_maybe_ingest_audio_sensor', lambda *a: seen.learned.append(a[1]))
        monkeypatch.setattr(wt, '_container_to_pcm',
                            lambda data: seen.converted.append(len(data)) or b'\x10\x00' * 16000)
        return seen

    @staticmethod
    def _clip(tmp_path, data, person='10202', **kw):
        from integrations.service_tools import whisper_tool as wt
        path = tmp_path / 'clip.wav'
        path.write_bytes(data)
        return json.loads(wt.transcribe_clip(str(path), person=person, **kw))

    @staticmethod
    def _settle(items, n=1):
        deadline = time.monotonic() + 5
        while len(items) < n and time.monotonic() < deadline:
            time.sleep(0.02)

    def test_a_phone_clip_is_heard_by_the_desktop_mics_own_final(self, loop, tmp_path):
        out = self._clip(tmp_path, _wav(2.0))
        assert out == {'text': 'pandhu', 'language': 'ta'}
        self._settle(loop.heard)
        self._settle(loop.learned)
        assert loop.heard == [('10202', 64000, 'pandhu')]   # its voice, as the person's own mic
        assert loop.narrowed == ['10202']                    # decoded in the person's languages
        assert loop.learned == ['10202']                     # the learner, under the person's consent
        assert loop.converted == []                          # a WAV in the stream's format goes in as it is

    def test_a_clips_voice_lands_before_its_words_come_back(self, loop, tmp_path, monkeypatch):
        """The phone sends a clip's words as a turn at once, and that turn
        reads the voice window then: the clip's voice is in it already, as
        the phone's route heard a clip before it answered (no settling)."""
        from integrations.service_tools import whisper_tool as wt

        def _slow(uid, pcm, words, voiced=None):
            time.sleep(0.2)
            loop.heard.append((uid, len(pcm), words))
        monkeypatch.setattr(wt, '_hear_voice', _slow)
        assert self._clip(tmp_path, _wav(2.0))['text'] == 'pandhu'
        assert loop.heard == [('10202', 64000, 'pandhu')]

    def test_a_clip_is_decoded_once_with_no_live_words(self, loop, tmp_path):
        # Two seconds start an interim decode on a live stream, and the final
        # waits behind it (review P1).  A clip says what it is and gets one.
        self._clip(tmp_path, _wav(2.0))
        assert [d['closed'] for d in loop.decodes] == ['client']

    def test_a_clip_with_no_words_still_reaches_the_sounds(self, loop, tmp_path):
        loop.answer = {'text': '', 'language': 'ta'}
        out = self._clip(tmp_path, _wav(1.5))
        assert out == {'text': '', 'language': 'unknown'}
        self._settle(loop.heard)
        assert loop.heard == [('10202', 48000, '')]

    def test_a_decode_that_failed_says_so(self, loop, tmp_path):
        """RED on 5f610cb00 (rv_5f61 F1): an engine's error comes back
        through _synthesize with raw_json, and was taken as nothing said."""
        loop.answer = {'error': 'the speech worker crashed'}
        out = self._clip(tmp_path, _wav(1.5))
        assert out['text'] == '' and out['error'] == 'the speech worker crashed'
        self._settle(loop.heard)

    def test_a_node_with_no_speech_engine_says_so(self, loop, tmp_path, monkeypatch):
        """rv_5f61 F1 through the producer itself: the engine chain's
        no-engine answer, wrapped by the real _synthesize, is a failure, so
        the phone's route answers 503 and the phone falls back."""
        from integrations.service_tools import whisper_tool as wt
        no_engine = json.dumps({"error": "No STT engine available (install faster-whisper)"})
        monkeypatch.setattr(wt, '_transcribe_impl', lambda *a, **k: no_engine)
        monkeypatch.setattr(wt, '_stt_call', lambda req: wt._synthesize(None, req))
        out = self._clip(tmp_path, _wav(1.5))
        assert out['text'] == ''
        assert out['error'].startswith('No STT engine available')

    def test_a_worker_that_failed_says_so(self, loop, tmp_path, monkeypatch):
        """The worker client's own failure (a crash or a timeout before an
        engine answered) carries no raw_json: a failure too."""
        from integrations.service_tools import whisper_tool as wt
        monkeypatch.setattr(wt, '_stt_call',
                            lambda req: {'error': 'whisper worker error: timed out'})
        out = self._clip(tmp_path, _wav(1.5))
        assert out['text'] == '' and out['error'] == 'whisper worker error: timed out'

    def test_a_notice_is_not_a_failure(self, loop, tmp_path):
        """A notice (the voice model is still downloading) carries no error:
        it comes back as a notice, never as a failure."""
        loop.answer = {'text': '', 'language': 'unknown',
                       'notice': 'the voice model is downloading'}
        out = self._clip(tmp_path, _wav(1.5))
        assert 'error' not in out
        assert out.get('notice') == 'the voice model is downloading'

    def test_a_clip_that_is_not_audio_is_not_heard(self, loop, tmp_path, monkeypatch):
        from integrations.service_tools import whisper_tool as wt
        monkeypatch.setattr(wt, '_container_to_pcm', lambda data: None)
        out = self._clip(tmp_path, b'not audio at all')
        assert out['error'] == 'the clip could not be read as audio'
        assert loop.decodes == []

    def test_another_format_goes_through_the_streams_converter(self, loop, tmp_path):
        out = self._clip(tmp_path, _wav(1.0, rate=44100))
        assert len(loop.converted) == 1 and out['text'] == 'pandhu'
        self._settle(loop.heard)

    def test_a_clip_with_no_person_hears_no_voice(self, loop, tmp_path):
        out = self._clip(tmp_path, _wav(1.5), person=None)
        assert out['text'] == 'pandhu'
        self._settle(loop.learned)
        assert loop.heard == [] and loop.narrowed == [None]


# -- the stream server starts once (rv_5f61 P1) ---------------------------------
class TestTheStreamServerStartsOnce:
    """transcribe_clip starts the speech loop's server from request threads
    on a node where nothing else did.  Two starts at once raced for the one
    port, and the start that lost the bind set _stt_ws_port to None, wiping
    the winner's: every later clip found no server (rv_5f61 P1, 4 of 8
    trials).  No real port is bound here: websockets.serve is stood in for."""

    @pytest.fixture
    def no_server(self, monkeypatch):
        from integrations.service_tools import whisper_tool as wt
        monkeypatch.setattr(wt, '_stt_ws_port', None)
        monkeypatch.setattr(wt, '_stt_ws_server', None)
        return wt

    def test_a_start_that_lost_the_bind_never_clears_the_winners_port(self, no_server, monkeypatch):
        """RED on 5f610cb00: the losing start cleared the port the winner set."""
        import threading
        import websockets
        wt = no_server
        entered, release, logged = threading.Event(), threading.Event(), threading.Event()

        async def _lost_the_bind(*a, **k):
            entered.set()
            release.wait(5)
            raise OSError(10048, 'only one usage of each socket address')
        monkeypatch.setattr(websockets, 'serve', _lost_the_bind)
        real_error = wt.logger.error
        monkeypatch.setattr(wt.logger, 'error',
                            lambda *a, **k: (real_error(*a, **k), logged.set()))
        got = []
        caller = threading.Thread(target=lambda: got.append(wt.start_stt_stream_server(54321)))
        caller.start()
        assert entered.wait(5)
        wt._stt_ws_port = 54999          # the winning start's server bound meanwhile
        caller.join(5)
        release.set()
        assert logged.wait(5)
        time.sleep(0.2)                  # the failed start's except runs on past its log line
        assert got == [54999]
        assert wt._stt_ws_port == 54999

    def test_two_starts_at_once_bind_once(self, no_server, monkeypatch):
        """RED on 5f610cb00: both starts saw no port and each bound a server."""
        import threading
        import websockets
        wt = no_server
        binds = []

        async def _bind(handler, host, port, **k):
            binds.append(port)
            await asyncio.sleep(0.3)     # a bind takes a moment
            return SimpleNamespace(sockets=[])
        monkeypatch.setattr(websockets, 'serve', _bind)
        got = []
        go = threading.Barrier(2)

        def _start():
            go.wait()
            got.append(wt.start_stt_stream_server(54322))
        starts = [threading.Thread(target=_start) for _ in range(2)]
        for t in starts:
            t.start()
        for t in starts:
            t.join(10)
        assert binds == [54322]
        assert got == [54322, 54322]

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
  B3  the phone's transcribe route reads the same check;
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

    def _post(self, client, monkeypatch, text, wanted, error=None, user=42, decoded_for=None):
        from integrations.service_tools import whisper_tool, phonetic_tool
        from integrations.social import auth
        from core.resonance_identifier import ResonanceIdentifier
        closed, heard = [], []
        decoded_for = [] if decoded_for is None else decoded_for

        class _Db:
            def close(self):
                closed.append(True)
        body = {'text': text}
        if error:
            body['error'] = error

        def _transcribe(path, lang, person=None):
            decoded_for.append(person)
            return json.dumps(body)
        monkeypatch.setattr(whisper_tool, 'whisper_transcribe', _transcribe)
        monkeypatch.setattr(auth, '_get_user_from_token', lambda token: (
            SimpleNamespace(id=user) if user is not None else None, _Db()))
        monkeypatch.setattr(phonetic_tool, 'phones_wanted', lambda uid: wanted)
        monkeypatch.setattr(ResonanceIdentifier, 'hear_voice',
                            lambda self, uid, path, words: heard.append((uid, words)))
        resp = client.post('/api/voice/transcribe', data={
            'audio': (io.BytesIO(b'RIFF....WAVE'), 'clip.wav')},
            content_type='multipart/form-data', headers={'Authorization': 'Bearer t'})
        return resp, heard, closed

    def test_the_clip_is_decoded_for_the_person_who_sent_it(self, client, monkeypatch):
        # Owner 2026-12-05: the child speaks on the phone, Tamil and English.
        # The phone's clip is decoded for its signed-in person, so an unsure
        # clip is heard in their languages (whisper_transcribe's person), as
        # their own mic's stream is; the token is read before the decode.
        decoded_for = []
        resp, heard, closed = self._post(client, monkeypatch, 'ball', wanted=False,
                                         decoded_for=decoded_for)
        assert resp.status_code == 200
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
        # nobody.  The account the owner allowed the phone as names it.  Its
        # voice is not heard from that account (the owner's call).
        resp, decoded_for, heard = self._phone(client, monkeypatch, {
            'status': 'ok', 'payload': {'user_id': '10202'}, 'public_key': 'ab' * 32})
        assert resp.status_code == 200
        assert decoded_for == ['10202'] and heard == []

    def test_a_phone_the_owner_did_not_allow_is_decoded_as_before(self, client, monkeypatch):
        resp, decoded_for, heard = self._phone(client, monkeypatch, {
            'status': 'denied', 'reason': 'not_allowed'})
        assert resp.status_code == 200
        assert decoded_for == [None] and heard == []

    def test_a_clip_with_no_words_is_heard_for_a_speech_agent(self, client, monkeypatch):
        resp, heard, closed = self._post(client, monkeypatch, '', wanted=True)
        assert resp.status_code == 200 and 'speaker' not in resp.get_json()
        assert heard == [('42', '')] and closed == [True]

    def test_a_clip_with_no_words_is_not_heard_otherwise(self, client, monkeypatch):
        resp, heard, closed = self._post(client, monkeypatch, '', wanted=False)
        assert resp.status_code == 200
        assert heard == [] and closed == [True]

    def test_a_clip_with_words_is_heard_as_before(self, client, monkeypatch):
        _, heard, closed = self._post(client, monkeypatch, 'ball', wanted=False)
        assert heard == [('42', 'ball')] and closed == [True]

    def test_a_failed_decode_with_no_words_is_not_heard(self, client, monkeypatch):
        _, heard, _ = self._post(client, monkeypatch, '', wanted=True,
                                 error='the speech worker crashed')
        assert heard == []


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

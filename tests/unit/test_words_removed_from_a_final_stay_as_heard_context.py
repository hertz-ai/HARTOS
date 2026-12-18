"""Words an open mic's final does not send stay in the voice window as heard
context, on a '?' line (hevolve-66e6, 2026-12-17).

Owner 2026-12-17: the room is transcribed word for word, and a filter that
drops decoded real words is the defect.  Owner 2026-12-07: other speech is
kept and tagged as context.  Live on build #54, 11:02 to 11:30 IST: four
finals with decoded words sent nothing and the words were kept nowhere.

The existing carrier of "what was said near this device" is the voice window
(voiceprint._heard, voice_window).  It missed these words because the final
handed it only the words it sent, and voiceprint.hear returns before any row
with no speaker model and no phones.

What is pinned here, through the real stream handler, the real _SpeechLabels,
the real _emit_final and the real voiceprint, with NO speaker model and NO
phones (the default agent):
  * the words a final does not send are never the person's turn (the finals
    are what they were), and reach the person's voice window once, on a '?'
    line, with one sentence saying they were not sent as the person's
    message;
  * the words a final does send are not on such a line;
  * no voice is added and nothing of it is logged;
  * a window with no such line reads byte for byte as before;
  * what the labels teach speech_confidence is what it was.

Faked: the speaker-turns labeller and Whisper's decode, at the seams the
stream tests use (_open_mic_with_a_blip); the person's languages and the
hearing record's folder, so nothing outside the test is read or written.
"""
import asyncio
import functools
import io
import json
import logging
import time
from unittest import mock

import pytest

from integrations.audio import voiceprint
from integrations.service_tools import whisper_tool as wt
from tests.unit import test_a_final_keeps_whispers_words_inside_labelled_speech as labelled
from tests.unit.test_a_final_keeps_whispers_words_inside_labelled_speech import (
    _far, _inside, _open_mic_with_a_blip)
from tests.unit.test_phones_hear_every_closed_utterance import (  # noqa: F401  (fixtures)
    PERSON as TWO_VOICES, _hear, phon, vp)
from tests.unit.test_words_where_nemo_heard_nobody_are_judged_by_cross_modal_confidence import (  # noqa: F401,E501
    _nemo_teaches_once, _taught, fresh, hevolveai)

PERSON = 'heard_context_test'
UNSENT_LINE = 'voice ?: "Hello"'
FACT = ("A ? line with no sounds in [brackets] holds words the microphone heard "
        "that were not sent to you as the person's message.")


@pytest.fixture
def room(monkeypatch, tmp_path):
    """A signed-in person's open desktop mic with no speaker model and no
    phones.  The person's languages and the hearing record's folder are
    stood in for, so the test reads and writes nothing of the device's."""
    from integrations.audio import hearing_record
    from integrations.service_tools import phonetic_tool
    monkeypatch.setattr(voiceprint, 'ready', lambda: False)
    monkeypatch.setattr(phonetic_tool, '_wanted', {}, raising=False)
    monkeypatch.setattr(wt, '_narrowing_languages', lambda person, language=None: None)
    monkeypatch.setattr(hearing_record, 'root', lambda: str(tmp_path))
    voiceprint.forget(PERSON)
    yield voiceprint
    voiceprint.forget(PERSON)


def _signed_in(serve, *args):
    """``serve(*args)`` with the fixture's mic named as PERSON's own."""
    with mock.patch.object(labelled, '_Mic',
                           functools.partial(labelled._Mic, path=f'/?user_id={PERSON}')):
        return serve(*args)


def _settled(read, seconds=5.0):
    """``read()`` once it answers something: the unsent words are kept off
    the final's path, so they may land a moment after the stream ends."""
    deadline = time.monotonic() + seconds
    got = read()
    while not got and time.monotonic() < deadline:
        time.sleep(0.02)
        got = read()
    return got


def _final_lines(caplog):
    return [r.getMessage() for r in caplog.records
            if r.name == wt.logger.name and r.getMessage().startswith('STT final')]


class TestWordsAFinalDoesNotSendStayAsContext:

    def test_a_removed_word_is_on_one_unplaced_line_and_is_never_sent(self, room, caplog):
        """THE EXACT CASE.  RED before 2026-12-17: the window was empty."""
        caplog.set_level(logging.DEBUG)
        assert _signed_in(_open_mic_with_a_blip, _far) == []
        window = _settled(lambda: room.voice_window(PERSON))
        assert window, 'no row was written for the words the final did not send'
        assert window.splitlines().count(UNSENT_LINE) == 1
        assert window.count('Hello') == 1
        assert window.startswith(room.VOICE_WINDOW_HEADER)
        assert room.VOICE_WINDOW_UNPLACED in window
        assert window.count(FACT) == 1
        # A speech agent's reader gets the same lines.
        assert room.voice_window(PERSON, phones=True) == window
        # The '?' is the window's own: no final's tags hold it.
        lines = _final_lines(caplog)
        assert lines and all(' voices=0 tags=- ' in line for line in lines), lines

    def test_only_the_removed_word_is_on_the_line(self, room, caplog):
        """RED before 2026-12-17: the window was empty."""
        caplog.set_level(logging.DEBUG)
        before = [dict(v) for v in room._voices.get(PERSON, [])]
        finals = _signed_in(_open_mic_with_a_blip, lambda s, e: _far(s, e) + _inside(s, e))
        assert finals == ['Mama']
        window = _settled(lambda: room.voice_window(PERSON))
        assert window, 'no row was written for the word the final did not send'
        assert window.splitlines().count(UNSENT_LINE) == 1
        assert window.count('Hello') == 1
        assert 'Mama' not in window
        assert [dict(v) for v in room._voices.get(PERSON, [])] == before
        assert PERSON not in room._last_seen
        assert 'Hello' not in caplog.text and 'Mama' not in caplog.text

    def test_a_failure_to_keep_them_is_logged_by_its_class_alone(self, room, monkeypatch,
                                                                 caplog):
        """The final is what it was, and the log names the error's class,
        never its text."""
        def _broken(person, words):
            raise RuntimeError(words)
        monkeypatch.setattr(voiceprint, 'heard_unsent', _broken)
        caplog.set_level(logging.DEBUG)
        assert _signed_in(_open_mic_with_a_blip, _far) == []
        assert _settled(lambda: 'RuntimeError' in caplog.text)
        assert 'Hello' not in caplog.text
        assert room.voice_window(PERSON) == ''


class TestAWindowWithNoSuchLineReadsAsBefore:

    def test_two_voices_read_byte_for_byte_as_before(self, vp, phon):
        """GUARD: the string test_the_agent_does_not_read_out_the_apps_notes
        pins for two voices (its header, then its two lines)."""
        _hear(vp, 'child', 'my name is Arun')
        _hear(vp, 'parent', 'wait, one minute')
        assert vp.voice_window(TWO_VOICES) == (
            vp.VOICE_WINDOW_HEADER + '\nvoice A: "my name is Arun"\nvoice B: "wait, one minute"')

    def test_the_lines_shown_today_stay_beside_an_unsent_one(self, vp, phon):
        """Two voices are shown as today; the unsent words come after them,
        in the order heard, and are counted as no voice."""
        _hear(vp, 'child', 'my name is Arun')
        _hear(vp, 'parent', 'wait, one minute')
        vp.heard_unsent(TWO_VOICES, 'Hello')
        assert vp.voice_window(TWO_VOICES) == '\n'.join((
            vp.VOICE_WINDOW_HEADER, vp.VOICE_WINDOW_UNPLACED, FACT,
            'voice A: "my name is Arun"', 'voice B: "wait, one minute"', UNSENT_LINE))
        assert [v['letter'] for v in vp._voices[TWO_VOICES]] == ['A', 'B']

    def test_one_voice_stays_hidden_beside_an_unsent_line(self, vp, phon):
        """The person's own sent words are in their turn already (the "Yeah"
        recital of 2026-11-28): only the unsent line is shown."""
        _hear(vp, 'child', 'my name is Arun')
        vp.heard_unsent(TWO_VOICES, 'Hello')
        assert vp.voice_window(TWO_VOICES) == '\n'.join((
            vp.VOICE_WINDOW_HEADER, vp.VOICE_WINDOW_UNPLACED, FACT, UNSENT_LINE))


class TestTheLessonsAreWhatTheyWere:

    def test_the_labels_teach_the_same_for_a_signed_in_person(self, room, hevolveai):
        """GUARD: one REAL and one GENERATED lesson, as
        test_nemos_verdict_teaches_it pins with nobody signed in."""
        assert _signed_in(_nemo_teaches_once) == ['Mama']
        assert _taught(hevolveai.module) == (1, 1)
        assert _settled(lambda: room.voice_window(PERSON)).splitlines().count(UNSENT_LINE) == 1


class _Labels:
    """Speech labels that place no word in speech; ``near`` says whether
    labelled speech is near it (the word is then left undecided)."""

    def __init__(self, near):
        self._near = near

    def in_speech(self, s, e):
        return False

    def keeps(self, s, e):
        return self._near

    def speech_of(self, start_s, pcm):
        return b''

    def spans_in(self, s, e):
        return []

    def two_voices(self, s, e):
        return False


class _Page:
    def __init__(self):
        self.sent = []

    async def send(self, data):
        self.sent.append(json.loads(data))


@pytest.fixture
def kept(monkeypatch):
    """One final of two decoded words, none in labelled speech; what the
    final hands to be kept is captured as (person, words)."""
    from integrations.audio import speech_confidence
    rows = []
    monkeypatch.setattr(speech_confidence, 'signals', lambda w: (0.1,))
    monkeypatch.setattr(speech_confidence, 'teach', lambda lessons: None)
    monkeypatch.setattr(speech_confidence, 'state', lambda: 'none')
    monkeypatch.setattr(wt, '_transcribe_final',
                        lambda buf, language=None, kind=None, person=None:
                        ('Hello there', 'en',
                         [[0.2, 0.6, ' Hello'], [0.7, 0.9, ' there']], None))
    monkeypatch.setattr(wt, '_phones_wanted', lambda uid: False)
    monkeypatch.setattr(wt, '_heard_unsent', lambda uid, words: rows.append((uid, words)))
    return rows


def _one_final(call_id, user_id, near=False):
    page, n = _Page(), 32000 * 2
    sent = asyncio.run(wt._emit_final(page, io.BytesIO(b'\0' * n), None, call_id, user_id,
                                      kind='pause', heard=_Labels(near), end=n))
    return sent, page.sent


class TestWhoseWordsAreKeptAndWhich:
    """rv_heardctx_code must-fix 2: the two guarantees a mutant survived."""

    def test_a_calls_words_and_a_nameless_mics_are_not_kept(self, kept):
        """Only a signed-in person's own mic keeps them: a call's speaker is
        someone else, and a mic with nobody signed in has no window."""
        assert _one_final(None, PERSON) == (False, [])
        assert kept == [(PERSON, ' Hello there')]       # once, both words, in order
        del kept[:]
        assert _one_final('call_1', PERSON) == (False, [])
        assert _one_final(None, None) == (False, [])
        assert _one_final(None, '') == (False, [])
        assert kept == []

    def test_a_word_the_discriminator_judges_out_is_kept_too(self, kept, monkeypatch):
        """The second way a word is not sent (near labelled speech, read as
        generated) keeps it as the first does."""
        from integrations.audio import speech_confidence
        monkeypatch.setattr(speech_confidence, 'judge', lambda x: False)
        said, _undecided, dropped, unsent = wt._speech_or_not(
            _Labels(near=True), 0.0, [[0.2, 0.6, ' Hello']])
        assert (said, dropped) == ([], 1)
        assert [w[2] for w in unsent] == [' Hello']
        assert _one_final(None, PERSON, near=True) == (False, [])
        assert kept == [(PERSON, ' Hello there')]


class TestTheStoreDoesNotGrowWithEveryName:
    """rv_heardctx_code nit 3."""

    def test_lines_the_window_no_longer_reads_are_cleared_for_people_never_placed(
            self, room, monkeypatch):
        names = [f'{PERSON}_{i}' for i in range(5)]
        clock = [1000.0]
        monkeypatch.setattr(voiceprint.time, 'time', lambda: clock[0])
        try:
            for name in names:
                room.heard_unsent(name, 'Hello')
            assert all(name in room._heard for name in names)
            clock[0] += room.WINDOW_S + 1
            room.heard_unsent(PERSON, 'Hello')
            assert not any(name in room._heard for name in names)
            assert room.voice_window(PERSON).splitlines().count(UNSENT_LINE) == 1
        finally:
            for name in names:
                voiceprint.forget(name)

    def test_a_placed_persons_lines_are_left_to_hear(self, room, monkeypatch):
        """hear() owns the clock of anyone it placed a voice for."""
        other = f'{PERSON}_placed'
        clock = [1000.0]
        monkeypatch.setattr(voiceprint.time, 'time', lambda: clock[0])
        try:
            room.heard_unsent(other, 'Hello')
            room._last_seen[other] = clock[0]
            clock[0] += room.WINDOW_S + 1
            room.heard_unsent(PERSON, 'Hello')
            assert other in room._heard
        finally:
            voiceprint.forget(other)

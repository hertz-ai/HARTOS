"""A one-voice final whose labelled speech is shorter than voiceprint's
MIN_SECONDS is heard whole, as before C8, so a short answer ("Ball!") still
gets a voiceprint (C8b, approved by hartos-84 12-03).

C8 (4ee63b5b7) took the voiceprint from the final's labelled speech alone.
A one-word answer of under half a second (MIN_SECONDS, the existing floor)
then gave CAM++ too little audio and got no voiceprint at all: a regression
against before C8 for a child's one-word answers (pipeline plan 12-03, open
point (a)).  The fix is no new number and no new rule: below the floor the
final is heard whole, exactly as a final with no labels is.  A final with no
labelled speech in it still gets none (C8).

Through the real stream handler, the real ResonanceIdentifier and the real
voiceprint.hear, with C8's recorders standing in for CAM++ and the phonetic
model (test_a_voice_is_heard_from_its_labelled_speech_only).
"""
from integrations.audio import voiceprint
from tests.unit.test_a_voice_is_heard_from_its_labelled_speech_only import (  # noqa: F401
    PERSON, _final_audio, models)
from tests.unit.test_the_desktop_mic_stream_stays_alive import (
    CONTINUOUS, ROOM, SAID, VOICE, _frames)
from tests.unit.test_the_open_mic_keeps_what_the_labels_call_speech import (
    _labeller, _Mic, _serve_labelled, _transcriber)

#: 2 s of room, a 0.3 s answer, then room until the labelled pause ends it.
A_SHORT_ANSWER = [CONTINUOUS, *_frames(2.0, ROOM), *_frames(0.3, VOICE), *_frames(2.0, ROOM)]


def test_a_short_answer_is_heard_whole_and_gets_a_voiceprint(models):
    """RED on C11's HEAD: CAM++ was handed nothing (0.3 s of labelled speech
    is under MIN_SECONDS), so the answer got no voiceprint."""
    assert 0.3 < voiceprint.MIN_SECONDS
    decodes = []
    socket = _serve_labelled(_Mic(A_SHORT_ANSWER, path=f'/?user_id={PERSON}'),
                             _labeller(), _transcriber(decodes))
    assert socket.finals() == [SAID]
    (final,) = _final_audio(decodes)
    assert models.embedded == [len(final) // 2], 'the short answer was not heard whole'
    assert [row[1] for row in voiceprint._heard.get(PERSON, ())] == ['A'], (
        'the short answer got no voice')

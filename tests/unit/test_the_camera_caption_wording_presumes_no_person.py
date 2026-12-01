"""The camera caption is asked for what is seen, not for what a person does.

Measured 2026-11-29 on the installed build's caption model (0.8B, the frame
the app sends: 512x288, quality 40), same pictures under each wording:

  26 pictures that show nobody (shapes, lakes, glows)
    "describe what the user is doing in 20 words"   21 right, 12 with an
        invented person ("The user is creating a 3D sculpture ...")
    "describe what you see in 20 words"             24 right, 0 invented
    "... and what the person is doing if a person is visible ..."
                                                    15 right, 13 invented
  9 portraits of an adult
    "what the user is doing"   5 of 9 "taking a selfie" that nobody was
    "what you see"             9 of 9 name the person, 0 invented actions

So any mention of a person in the question makes this model supply one.
The agent reads these lines as what the camera shows; an invented person is
a wrong fact handed to it.  What the model answers is its own; this pins
only that the question the service asks by default presumes nobody.
"""
import re
from unittest.mock import MagicMock

from integrations.vision.vision_service import VisionService

_PRESUMES = re.compile(r'\b(user|person|people|someone|child|man|woman)\b', re.I)


def _asked(**kw):
    svc = VisionService.__new__(VisionService)
    svc._circuit_open = False
    svc._vision_backend = MagicMock()
    svc._vision_backend.describe.return_value = 'a lake at sunset'
    svc._describe_frame('u1', b'jpeg', **kw)
    return svc._vision_backend.describe.call_args[0][1]


def test_the_default_camera_question_names_no_person():
    asked = _asked()
    assert not _PRESUMES.search(asked), asked


def test_the_default_camera_question_still_asks_for_a_short_line():
    assert '20 words' in _asked()


def test_a_callers_own_question_is_still_sent_as_written():
    mine = 'describe what is on the computer screen in 20 words'
    assert _asked(prompt=mine) == mine

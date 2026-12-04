"""A caption's prompt is the app's own words, never taken in as the
person's (F-cam, 12-03).

VisionService._record_to_world_model records each camera and screen caption
through WorldModelBridge.record_interaction with the app's own prompt,
"[camera] describe what you see" (or "[screen] ...").  record_interaction
takes a prompt in as the person's own utterance unless told not to
(ingest_user_utterance, world_model_bridge.py ~1069): a text sensor reading
HevolveAI learns from as the person's words.  The caption call now passes
ingest_user_utterance=False.  The caption itself is still recorded, and the
raw frame still goes to the visual learner (owner 12-03: whole frames keep
going); neither is touched.

Not changed here: record_interaction's persist_conversation still writes the
prompt as a 'user' row beside the caption's 'assistant' row in
conversation_entries (hartos-84 counted 656 camera and 13,571 screen prompt
rows).  Whether a caption keeps a paired user row at all is the owner's open
call (a).

One real tick of VisionService._description_loop and one screen caption,
through the stand-ins of test_a_camera_caption_stores_no_face (3b4092ea9):
the real bridge, its utterance ingest and conversation rows recorded.
"""
from tests.unit.test_a_camera_caption_stores_no_face import (  # noqa: F401 (tick: fixture)
    CAPTION, USER, tick)


def test_a_caption_prompt_is_not_taken_in_as_the_persons_words(tick):
    """RED on HEAD: the camera prompt went in as the person's words."""
    tick.svc._record_to_world_model(USER, 'a code editor', 'screen')
    assert tick.heard == [], "a caption prompt was taken in as the person's words"
    captions = [(kw.get('prompt_id'), kw['response'], kw.get('ingest_user_utterance'))
                for kw in tick.records]
    assert captions == [('vision_camera', CAPTION, False),
                        ('vision_screen', 'a code editor', False)], captions
    # The captions themselves are still kept.
    assert [r.content for r in tick.rows if r.role == 'assistant'] == [CAPTION, 'a code editor']

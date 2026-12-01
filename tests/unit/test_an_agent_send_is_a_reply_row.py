"""An agent's message to the person during a turn carries the reply-row
priority, so no client copy of it is left without one.

#339 (avatar-lowvram, 2026-11-30, measured on the owner's tablet): a send
from publish_agent_message carried no `priority`.  The phone gives such a
message priority 0 where it first draws it (AbstractChatActivity
.addNewMessage, owner 2026-10-20), but a row kept by another path stayed at
null, and the chat list's bind (RevisionChatRecyclerAdapter) set a row's
text and reply look only inside its priority branch, so a recycled view kept
the thinking row's card and text.  The phone lane's client fix gives a null
row the same look; the owner, reviewing it: "instead of fixing the server
side which sets the priority we fixed client side?"  With a priority on the
wire every copy of the row takes the branch live rows already take (0: the
timer stopped, the reply card, its text), on a build with or without the
client fix.

The value is the one the phone already gives a message with none (0), read
against every client (2026-11-30): Android treats 49 as thinking and 99 as
the turn's final reply (it captures the request id as the person's turn),
anything else as a reply row; Nunba web keys only 48, 49 and 50 and draws
any other value exactly as it draws none; the iOS companion and the RN
screens read no priority.  So a send at 0 is drawn as it is today on every
client, and every copy of it carries a priority.

Real function; the boundary (the hart_intelligence publish_async) mocked.

    python -m pytest tests/unit/test_an_agent_send_is_a_reply_row.py -q
"""
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)


@pytest.fixture()
def publisher(monkeypatch):
    pub = MagicMock(name='publish_async')
    monkeypatch.setitem(sys.modules, 'hart_intelligence',
                        SimpleNamespace(publish_async=pub))
    return pub


def _payload(pub):
    assert pub.call_count == 1, pub.call_args_list
    payload = pub.call_args[0][1]
    return json.loads(payload) if isinstance(payload, str) else payload


def test_a_send_carries_the_reply_row_priority(publisher):
    from core.constants import CHAT_REPLY_PRIORITY
    from core.peer_link.crossbar_publish import publish_agent_message
    assert publish_agent_message(text='Say ball slowly.', user_id='u7',
                                 request_id='t1-intermediate-5', prompt_id='42')
    assert _payload(publisher).get('priority') == CHAT_REPLY_PRIORITY == 0


def test_the_send_priority_is_neither_thinking_nor_the_final_reply(publisher):
    """The phone keys thinking on 49 and the turn's final reply on 99 (which
    it takes as the person's own turn id); a mid-turn send must be neither."""
    from core.constants import CHAT_BUBBLE_PRIORITY
    from core.peer_link.crossbar_publish import publish_agent_message
    publish_agent_message(text='Here is your story.', user_id='u7',
                          request_id='t2-intermediate-9', prompt_id='42')
    priority = _payload(publisher).get('priority')
    assert priority is not None
    assert priority not in (CHAT_BUBBLE_PRIORITY, 99)


@pytest.mark.parametrize('text', ['<music>soft piano</music>', '   '])
def test_a_send_with_no_words_to_show_carries_no_priority(publisher, text):
    """rv_0ff2 F1: a music-only send is published with its tags stripped
    (text ['']), a blank one as blanks.  The phone drops a message with no
    priority and nothing to show (AbstractChatActivity.addNewMessage); with
    a priority it would draw an empty bubble.  So such a send keeps no
    priority and stays off the screen, as before."""
    from core.peer_link.crossbar_publish import publish_agent_message
    publish_agent_message(text=text, user_id='u7',
                          request_id='t4-intermediate-2', prompt_id='42')
    assert 'priority' not in _payload(publisher)


def test_a_send_with_media_keeps_the_priority(publisher):
    """The media branch builds on the same envelope."""
    from core.constants import CHAT_REPLY_PRIORITY
    from core.peer_link.crossbar_publish import publish_agent_message
    publish_agent_message(text='Your reel', user_id='u7',
                          request_id='t3-intermediate-1', prompt_id='42',
                          media=[{'kind': 'video', 'url': '/media/r.mp4'}])
    payload = _payload(publisher)
    assert payload['priority'] == CHAT_REPLY_PRIORITY
    assert payload['media'][0]['kind'] == 'video'

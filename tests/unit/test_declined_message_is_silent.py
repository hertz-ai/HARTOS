"""ChannelRegistry._route_to_agent: reply, declined, and failed are distinct.

An agent handler returns one of three things, and the channel must treat each
differently:

  * a real reply       -> sent back to the chat
  * ``None`` (declined) -> nothing sent; e.g. a group message with no bot
                           mention under require_mention_in_groups
  * ``''`` (failed)     -> a short fallback, so the user is never left in
                           silence

The 2026-08-10 empty-reply fix collapsed the last two into "falsy", so the bot
replied "I wasn't able to put together a reply for that one." to every
unmentioned group message -- it spoke on exactly the messages it was configured
to ignore (seen on a real Discord channel 2026-08-12).

These drive the REAL registry on a real event loop with a started adapter;
only the adapter's wire is faked.
"""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))

from integrations.channels.base import (  # noqa: E402
    ChannelAdapter, ChannelConfig, ChannelStatus, Message, SendResult)
from integrations.channels.registry import ChannelRegistry  # noqa: E402


class _Adapter(ChannelAdapter):
    """Records what, if anything, the registry sent back to the chat."""

    def __init__(self):
        super().__init__(ChannelConfig(token='t'))
        self.sent = []

    @property
    def name(self):
        return 'discord'

    async def connect(self):
        return True

    async def disconnect(self):
        return None

    async def send_message(self, chat_id, text, reply_to=None, media=None,
                           buttons=None):
        self.sent.append(text)
        return SendResult(success=True, message_id=str(len(self.sent)))

    async def edit_message(self, *a, **k):
        return SendResult(success=True)

    async def delete_message(self, *a, **k):
        return True

    async def send_typing(self, chat_id):
        return None

    async def get_chat_info(self, chat_id):
        return {}


def _route(handler_result):
    return _route_to(lambda message: handler_result)


def _route_to(handler):
    registry = ChannelRegistry()
    adapter = _Adapter()
    registry.register(adapter)
    registry.set_agent_handler(handler)

    async def _run():
        await adapter.start()
        assert adapter.get_status() == ChannelStatus.CONNECTED
        await registry._route_to_agent(Message(
            id='m1', channel='discord', sender_id='s1', chat_id='c1',
            text='hello'))

    asyncio.run(_run())
    return adapter.sent


def test_real_reply_is_sent_once():
    assert _route('pong') == ['pong']


def test_declined_message_stays_silent():
    assert _route(None) == []


def test_empty_reply_gets_a_fallback_not_silence():
    from core.agent_tools import is_user_facing_error
    sent = _route('')
    assert len(sent) == 1
    # The canonical failure sentence, so hive callers never count it as work.
    assert is_user_facing_error(sent[0])


@pytest.mark.parametrize('blank', ['   ', '\n'])
def test_whitespace_reply_counts_as_empty(blank):
    assert len(_route(blank)) == 1


# -- a message kept for the agent's running turn -----------------------------
#
# Owner 2026-12-15: a message that arrives while the agent is still answering
# an earlier one is kept and answered with that turn, and nothing is said for
# it.  /chat answers it with no words and `kept` true.  Review rv_kept F1: the
# channel handler read that as "the agent produced nothing", so the person on
# WhatsApp, Telegram or Discord was sent the failure sentence asking them to
# try again.  These drive the REAL handler (FlaskChannelIntegration
# ._handle_message, its /chat post faked) into the REAL registry.

def _route_a_chat_answer(body, status=200):
    from unittest.mock import Mock, patch
    from tests.unit.test_channel_inbound_contract import _bare_integration
    fi = _bare_integration()
    with patch('integrations.channels.flask_integration.pooled_post',
               lambda *a, **k: Mock(status_code=status, json=lambda: body, text='')):
        sent = _route_to(fi._handle_message)
    return sent, fi


def test_a_message_kept_for_the_running_turn_sends_nothing_to_the_channel():
    sent, fi = _route_a_chat_answer(
        {'text': '', 'response': '', 'kept': True, 'request_id': 'r1'})
    assert sent == [], 'the person was sent a line for a message that was kept'
    # No reply was made, so none is fanned out to their other channels.
    fi._response_router.route_response.assert_not_called()


def test_a_kept_message_is_still_on_the_persons_record():
    """Review rv_e55a N2: the person's message is logged and their channel
    binding kept exactly as for a message that got a reply (once each), while
    still nothing is sent.  The kept branch had returned before both."""
    sent, fi = _route_a_chat_answer(
        {'text': '', 'response': '', 'kept': True, 'request_id': 'r1'})
    replied_sent, replied = _route_a_chat_answer({'response': 'pong'})
    assert sent == [] and replied_sent == ['pong']
    for call in ('log_user_message', 'upsert_binding'):
        kept_calls = getattr(fi._response_router, call).call_args_list
        assert len(kept_calls) == 1, f'{call}: {len(kept_calls)} for a kept message'
        assert kept_calls == getattr(replied._response_router, call).call_args_list
    # Under the agent the message was for, so that agent's history holds the
    # person's side too (#342, rv_342c F3).
    fi._response_router.log_user_message.assert_called_once_with(
        1, 'discord', 'hello', prompt_id=fi.default_prompt_id)


def test_a_chat_answer_with_no_words_that_is_not_kept_still_gets_the_fallback():
    """ANTI-VACUITY: only the kept mark makes an empty answer a silent one."""
    from core.agent_tools import is_user_facing_error
    sent, _fi = _route_a_chat_answer({'text': '', 'response': ''})
    assert len(sent) == 1 and is_user_facing_error(sent[0])


def test_a_chat_answer_with_words_is_sent_once():
    sent, _fi = _route_a_chat_answer({'response': 'pong'})
    assert sent == ['pong']

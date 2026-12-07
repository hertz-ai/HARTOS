"""The LangChain requests path cuts a body only when it goes to the node's
own llama-server (D6 round 2, commit a: W10 gets the target check).

hart_intelligence_entry._pooled_post_with_refusal_check posts through the
requests pool, which no httpx hook sees, so it fits its own body.  It called
ContextFit.trim_to_budget on every body with no target check, so a call to a
hosted GPT_API was cut to the LOCAL llama-server's window
(_get_budget_per_slot), a window that is not the hosted model's.  The httpx
hooks never cut a hosted call: _is_target_request gates both of them.  W10
now asks that same rule, through ContextFit.fit_for_url.

The real ContextFit and the real wrapper, mocked only at their boundaries:
the window (_get_budget_per_slot), the server's own count
(_server_prompt_tokens, None, so the fixed margin), the elided store
(_save_elided) and the POST (pooled_post).

    python -m pytest tests/unit/test_the_langchain_trim_cuts_only_local_bodies.py -q
"""
import copy
from unittest.mock import MagicMock, patch

import pytest

import core.llm_outbound_logger as lol
from core.constants import WIRE_TRIM_SAFETY_MARGIN_TOKENS
from core.port_registry import get_port

_HOSTED = 'https://api.openai.com/v1/chat/completions'
_MAX_TOKENS = 200
# The window whose split leaves the messages 900 tokens.
_PER_SLOT = 900 + _MAX_TOKENS + WIRE_TRIM_SAFETY_MARGIN_TOKENS


def _local_url():
    """The node's own llama-server: the llm port is one of the wire's target
    ports by construction (_target_ports adds get_port('llm')), whatever is
    listening on this machine."""
    return 'http://127.0.0.1:%d/v1/chat/completions' % get_port('llm')


def _body():
    """One person's turn far over the 900-token budget, max_tokens set: the
    shape every LangChain wrapper caller of W10 sends."""
    return {'model': 'llama', 'max_tokens': _MAX_TOKENS, 'temperature': 0.7,
            'messages': [{'role': 'user', 'content':
                          'What is the weather in Chennai? HEAD'
                          + ' word' * 3000 + ' TAIL'}]}


@pytest.fixture
def boundaries(monkeypatch):
    monkeypatch.setattr(lol, '_get_budget_per_slot', lambda: _PER_SLOT)
    monkeypatch.setattr(lol, '_server_prompt_tokens', lambda body: None)
    monkeypatch.setattr(lol, '_save_elided', lambda records, scope=None: True)
    monkeypatch.setenv('HEVOLVE_LANGCHAIN_REFUSAL_OVERRIDE', '1')


def _sent_through_w10(url, body):
    """The body W10 hands to pooled_post for ``url``."""
    import hart_intelligence_entry as hie
    reply = MagicMock()
    reply.json.return_value = {
        'choices': [{'message': {'content': 'Here is the forecast.'}}]}
    pooled = MagicMock(return_value=reply)
    with patch.object(hie, 'pooled_post', pooled):
        hie._pooled_post_with_refusal_check(url, json=body, app_logger=MagicMock())
    assert pooled.call_count == 1  # a plain reply: no refusal retry
    assert pooled.call_args.args[0] == url
    return pooled.call_args.kwargs['json']


def test_a_call_to_a_hosted_api_is_sent_as_its_caller_built_it(boundaries):
    body = _body()
    # Precondition: the local window's trim would cut this body, so an
    # unchanged body below is the target check's doing, not a body that fit.
    _cut, n_dropped, n_cut_chars = lol.ContextFit.trim_to_budget(
        copy.deepcopy(body))[:3]
    assert n_dropped + n_cut_chars > 0
    assert _sent_through_w10(_HOSTED, copy.deepcopy(body)) == body


def test_a_call_to_the_local_server_is_cut_exactly_as_before(boundaries):
    body = _body()
    expected = lol.ContextFit.trim_to_budget(copy.deepcopy(body))[0]
    assert expected != body  # precondition: the trim does cut it
    assert _sent_through_w10(_local_url(), copy.deepcopy(body)) == expected

"""The draft dispatch never posts a chat to :8081, the 0.8B caption server (owner design, restated
2026-11-29: under 10 GB of VRAM the draft IS the main model, and the 0.8B only captions).

core.port_registry.get_local_draft_url already answers the main URL unless HEVOLVE_DRAFT_LLM_URL names a
separate draft; but when that lookup raised, SpeculativeDispatcher._dispatch_to_model fell back to port
8081 ("draft default"), which on an 8 GB box is the caption server, listening.  A failed lookup now falls
back to the main LLM port.
"""
import importlib
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

sd = importlib.import_module('integrations.agent_engine.speculative_dispatcher')
pr = importlib.import_module('core.port_registry')
ac = importlib.import_module('core.autogen_config')
hp = importlib.import_module('core.http_pool')


class _Reply:
    status_code = 200

    def json(self):
        return {'choices': [{'message': {'content': 'hello'}}]}


@pytest.fixture
def posted(monkeypatch):
    urls = []
    monkeypatch.setenv('NUNBA_BUNDLED', '1')
    monkeypatch.setattr(ac, 'resolve_llm_backend', lambda *a, **k: ('local', None))
    monkeypatch.setattr(ac, 'llm_http_target', lambda *a, **k: ('', {}, 'local'))
    monkeypatch.setattr(pr, 'get_port', lambda service, override=None: 8082 if service == 'llm' else 1)
    monkeypatch.setattr(hp, 'pooled_post', lambda url, **k: urls.append(url) or _Reply())
    return urls


def _dispatcher():
    # Built BEFORE the lookup is patched: building it imports the model registry, whose defaults read
    # the draft URL once at import.
    d = sd.SpeculativeDispatcher(model_registry=MagicMock())
    d._build_dispatch_payload = lambda *a, **k: {}
    return d


def _dispatch(d):
    model = SimpleNamespace(model_id='main-4b', port=None)
    return d._dispatch_to_model(model, 'hi there', 'u1', None, 'chat')


def test_a_failed_draft_lookup_falls_back_to_the_main_model_not_the_caption_server(posted, monkeypatch):
    d = _dispatcher()

    def boom():
        raise RuntimeError('port registry unreadable')
    monkeypatch.setattr(pr, 'get_local_draft_url', boom)
    assert _dispatch(d) == 'hello'
    assert posted == ['http://127.0.0.1:8082/v1/chat/completions']


def test_the_draft_is_the_main_model_when_no_separate_draft_is_configured(posted, monkeypatch):
    d = _dispatcher()
    monkeypatch.setattr(pr, 'get_local_draft_url', lambda: 'http://127.0.0.1:8082/v1')
    _dispatch(d)
    assert posted and not [u for u in posted if ':8081/' in u]

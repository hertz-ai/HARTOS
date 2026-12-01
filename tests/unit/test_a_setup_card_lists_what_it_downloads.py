"""A setup ask lists what it downloads (#44 P1a).

Owner 2026-11-28: "Ask but do let user know what are all needed to setup so that user is aware of
what gets downloaded and setup, this shd be model agnostic for any model that gets set up".

Before this, the capability_setup card carried a free-text reason alone ("a few hundred MB",
runtime_manager consent_reason), and only Nunba's small vision model ask worked out a size.
model_catalog.setup_plan builds the list for any catalog model or runtime tool row from what the
rows already hold; the consent ask carries it as ``items`` (display only, never the ``fields``
input form) to the card.
"""
import importlib

import pytest

mc = importlib.import_module('integrations.service_tools.model_catalog')
cs = importlib.import_module('integrations.social.consent_service')
setup = importlib.import_module('integrations.agent_engine.capability_setup')


class _Catalog:
    def __init__(self, entries):
        self.entries = entries

    def get(self, model_id):
        return self.entries.get(model_id)


def _entry(**kw):
    base = dict(id='x', name='X', model_type='tts')
    base.update(kw)
    return mc.ModelEntry(**base)


@pytest.fixture
def catalog(monkeypatch):
    entries = {
        'llm-qwen35-4b': _entry(id='llm-qwen35-4b', name='Qwen3.5-4B', model_type='llm',
                                files={'model': 'Qwen3.5-4B-UD-Q4_K_XL.gguf',
                                       'mmproj': 'mmproj-not-registered.gguf'}),
        'tts-f5-tts': _entry(id='tts-f5-tts', name='F5-TTS', source='local', disk_gb=2.5),
        'video_gen-avatarforcing': _entry(id='video_gen-avatarforcing', name='AvatarForcing',
                                          model_type='video_gen', disk_gb=2.0),
    }
    monkeypatch.setattr(mc, 'get_catalog', lambda: _Catalog(entries))
    return entries


def test_a_models_files_are_listed_with_their_recorded_sizes(catalog):
    plan = mc.setup_plan('llm-qwen35-4b')
    assert plan == [
        {'what': 'Qwen3.5-4B-UD-Q4_K_XL.gguf', 'bytes': 2_912_109_728, 'measured': True},
        {'what': 'mmproj-not-registered.gguf', 'bytes': None, 'measured': False},  # never guessed
    ]


def test_a_model_with_no_files_on_record_shows_its_catalog_size_as_not_measured(catalog):
    assert mc.setup_plan('tts-f5-tts') == [
        {'what': 'F5-TTS model files', 'bytes': int(2.5 * 1024 ** 3), 'measured': False}]


def test_a_tool_row_adds_what_its_setup_fetches(catalog):
    plan = mc.setup_plan('avatarforcing')  # the row names its catalog entry
    whats = [i['what'] for i in plan]
    assert whats[0] == 'AvatarForcing model files (HuggingFace Hub)'
    assert 'Program code from https://github.com/TaekyungKi/AvatarForcing' in whats
    assert any(w.startswith('Its own Python environment') for w in whats)
    crawl = [i['what'] for i in mc.setup_plan('crawl4ai')]  # a pip row with no catalog entry
    assert crawl == ['Python package crawl4ai', 'Then: playwright install chromium']


def test_an_unknown_name_gives_an_empty_plan(catalog):
    assert mc.setup_plan('no-such-model') == []


def test_the_ask_keeps_only_the_cards_shape():
    items = [{'what': 'a.gguf', 'bytes': 10, 'measured': 1, 'secret': 'x'},
             {'what': '  ', 'bytes': 5}, 'not a dict', {'what': 'b', 'bytes': -3},
             {'what': 'c' * 500, 'bytes': 2.5}]
    assert cs._setup_items(items) == [
        {'what': 'a.gguf', 'bytes': 10, 'measured': True},
        {'what': 'b', 'bytes': None, 'measured': False},
        {'what': 'c' * 200, 'bytes': 2, 'measured': False}]
    assert len(cs._setup_items([{'what': str(i)} for i in range(50)])) == cs._MAX_SETUP_ITEMS
    assert cs._setup_items(None) == []


@pytest.fixture
def consent_db(monkeypatch):
    from integrations.social.models import Base, UserConsent, db_session, get_engine
    Base.metadata.create_all(get_engine())
    with db_session(commit=True) as db:
        db.query(UserConsent).delete()
    sent = []
    monkeypatch.setattr(cs, '_emit', lambda topic, data, **k: sent.append((topic, dict(data))))
    monkeypatch.setattr(cs, '_audit', lambda *a, **k: None)
    yield sent
    with db_session(commit=True) as db:
        db.query(UserConsent).delete()


def test_the_setup_ask_carries_its_list_to_the_card(consent_db, monkeypatch):
    monkeypatch.setenv('HEVOLVE_OWNER_USER_ID', 'owner-setup')
    plan = [{'what': 'Qwen3.5-4B-UD-Q4_K_XL.gguf', 'bytes': 2_912_109_728, 'measured': True}]
    assert setup.ask_owner_for_setup('tts:f5_tts', reason='Set F5 up?', items=plan) == 'asked'
    asks = [d for t, d in consent_db if t == 'consent.request']
    assert asks and asks[-1]['items'] == plan and asks[-1]['reason'] == 'Set F5 up?'
    assert 'fields' not in asks[-1]  # a list to read, not a form to fill


def test_an_ask_with_nothing_on_record_is_as_before(consent_db, monkeypatch):
    monkeypatch.setenv('HEVOLVE_OWNER_USER_ID', 'owner-setup')
    setup.ask_owner_for_setup('trends:no-such-venv', reason='Set trends up?')
    asks = [d for t, d in consent_db if t == 'consent.request']
    assert asks and 'items' not in asks[-1]


def test_a_caller_that_names_no_list_gets_its_capabilitys_plan(consent_db, monkeypatch, catalog):
    """Review of P1a: five callers (gpu_worker's missing voice, backend_repair_tools, agent_tools'
    music offer, ...) passed no list, so their cards were the reason alone."""
    monkeypatch.setenv('HEVOLVE_OWNER_USER_ID', 'owner-setup')
    setup.request_capability_setup('tts:f5_tts', reason='Set F5 up?', category='tts.probe')
    asks = [d for t, d in consent_db if t == 'consent.request']
    whats = [i['what'] for i in asks[-1]['items']]
    assert whats[0] == 'F5-TTS model files'
    # the voice's own environment, which its weights alone under-told
    assert whats[-1] == 'Its own Python environment with torchaudio, f5-tts'
    assert asks[-1]['items'][-1]['bytes'] is None


def test_a_capabilitys_plan_by_family(catalog):
    music = setup._plan_for_capability('music:acestep')  # agent_tools' music offer
    assert music and music == mc.setup_plan('acestep')
    assert setup._plan_for_capability('crawl:crawl4ai') == mc.setup_plan('crawl4ai')
    assert setup._plan_for_capability('nothing') == []


def test_a_tool_rows_consent_sends_its_plan(monkeypatch, catalog):
    told = []
    monkeypatch.setattr(setup, 'ask_owner_for_setup',
                        lambda cap, reason, items=None: told.append((cap, items)) or 'asked')
    rm = importlib.import_module('integrations.service_tools.runtime_manager')
    assert rm.RuntimeToolManager().ask_tool_consent('crawl4ai') == 'asked'
    assert told[-1] == ('crawl:crawl4ai', mc.setup_plan('crawl4ai'))

"""A person asks the casual chat to talk in another language, and it switches.

Review of HARTOS #165 (Sathish, 22 Dec): under 10 GB there is no draft call,
so a turn reaches the casual chat without the draft's language_change, and
the casual chat had tools for creating an agent and connecting a channel but
none for changing language.  Change_Language (hart_intelligence_entry) answers
with core.user_lang.switch_in_chat, which saves the switch the way the draft's
language_change is saved: set_preferred_lang with the turn's person and agent
and if_unset (#348).

Real functions on real stores in a temp data dir: core.user_lang, and the
tool's wrapper and the casual tool set in the real hart_intelligence_entry
(imported as tests/unit/test_get_tools_agent_work_flag.py does).
"""
import json
import os
import tempfile

os.environ['HEVOLVE_DB_PATH'] = ':memory:'
os.environ.setdefault('HEVOLVE_CACHE_DIR', tempfile.mkdtemp())

import pytest

from core import cache_loaders, user_lang


@pytest.fixture
def stores(tmp_path, monkeypatch):
    """The device file, the person stores and the onboarding answer, all empty
    and in tmp_path; HART_USER_LANGUAGE unset; listener calls recorded."""
    lang_file = tmp_path / 'hart_language.json'
    monkeypatch.setattr(user_lang, '_HART_LANG_PATH', str(lang_file))
    monkeypatch.setattr(user_lang, '_legacy_checked', True)
    monkeypatch.setitem(user_lang._cache, 'value', None)
    monkeypatch.setitem(user_lang._cache, 'mtime', 0)
    monkeypatch.delenv('HART_USER_LANGUAGE', raising=False)
    monkeypatch.setattr(user_lang, '_load_from_node_identity', lambda: None)
    monkeypatch.setattr(cache_loaders, 'AGENT_DATA_DIR', str(tmp_path / 'agent_data'))
    fired = []
    monkeypatch.setattr(user_lang, '_fire_listeners', lambda old, new: fired.append((old, new)))
    return lang_file, fired


def _device(lang_file):
    return json.loads(lang_file.read_text(encoding='utf-8'))['language'] if lang_file.exists() else None


def _person(user_id, prompt_id):
    from core.agent_tools import person_store_for
    return cache_loaders.load_agent_data(person_store_for(user_id, prompt_id)) or {}


def test_in_an_agent_the_switch_stays_with_the_person_and_the_next_turn_reads_it(stores):
    lang_file, _ = stores
    user_lang.set_preferred_lang('en')
    said = user_lang.switch_in_chat('Tamil', user_id='u1', prompt_id='p1')
    assert _person('u1', 'p1').get('preferred_language') == 'ta'
    assert _device(lang_file) == 'en'
    assert user_lang.get_preferred_lang('en', user_id='u1', prompt_id='p1') == 'ta'
    assert 'Switched to Tamil' in said and 'the ones after it' in said


@pytest.mark.parametrize('said', ['ta', 'TAMIL', 'தமிழ்', 'tamil.'])
def test_a_code_or_a_native_name_names_the_language(stores, said):
    user_lang.switch_in_chat(said, user_id='u1', prompt_id='p1')
    assert _person('u1', 'p1').get('preferred_language') == 'ta'


def test_with_no_agent_and_no_device_language_the_device_takes_it(stores):
    lang_file, fired = stores
    said = user_lang.switch_in_chat('Hindi')
    assert _device(lang_file) == 'hi'
    assert fired == [(None, 'hi')]
    assert 'the ones after it' in said


def test_with_no_agent_and_a_device_language_nothing_is_saved_and_the_model_is_told(stores):
    lang_file, fired = stores
    user_lang.set_preferred_lang('en')
    fired.clear()
    said = user_lang.switch_in_chat('Hindi')
    assert _device(lang_file) == 'en'
    assert fired == []
    assert 'Write this reply in Hindi' in said
    assert 'not saved for later replies' in said


def test_with_no_agent_and_the_device_already_in_that_language_it_holds(stores):
    """A reply drifted into English and the person asks for Tamil again: the
    device is Tamil already, so later replies are Tamil too (review of
    c59d787c, B2: the model was told to send them to the setting)."""
    lang_file, fired = stores
    user_lang.set_preferred_lang('ta')
    fired.clear()
    said = user_lang.switch_in_chat('Tamil')
    assert _device(lang_file) == 'ta'
    assert fired == []
    assert 'the ones after it' in said


@pytest.mark.parametrize('said', ['', 'Tamil and Hindi', 'something nice', None])
def test_no_single_language_changes_nothing(stores, said):
    lang_file, fired = stores
    answer = user_lang.switch_in_chat(said, user_id='u1', prompt_id='p1')
    assert answer.startswith('No language was changed')
    assert _person('u1', 'p1') == {}
    assert _device(lang_file) is None
    assert fired == []


def test_a_switch_that_cannot_be_saved_says_so(stores, monkeypatch):
    monkeypatch.setattr(user_lang, '_save_person_lang', lambda *a: False)
    said = user_lang.switch_in_chat('Tamil', user_id='u1', prompt_id='p1')
    assert said.startswith('The switch to Tamil could not be saved')


# ── The tool in the casual chat ────────────────────────────────────────────

@pytest.fixture(scope='module')
def hie():
    import hart_intelligence_entry  # noqa: TID251 (the tool under test)
    return hart_intelligence_entry


@pytest.fixture
def turn(hie):
    """This turn's person and agent on the request thread-local, as /chat sets
    them before get_ans; put back afterwards."""
    tld = hie.thread_local_data
    before = (tld.get_user_id(), tld.get_prompt_id())

    def _set(user_id, prompt_id):
        tld.set_user_id(user_id=user_id)
        tld.set_prompt_id(prompt_id)
    yield _set
    _set(*before)


def test_in_a_system_agent_turn_the_tool_switches_this_person_in_this_agent(hie, stores, turn):
    lang_file, _ = stores
    user_lang.set_preferred_lang('en')
    turn('u1', 'sysagent1')
    said = hie._handle_change_language_tool('Tamil')
    assert _person('u1', 'sysagent1').get('preferred_language') == 'ta'
    assert user_lang.get_preferred_lang('en', user_id='u1', prompt_id='sysagent1') == 'ta'
    assert _device(lang_file) == 'en'
    assert 'the ones after it' in said


@pytest.mark.parametrize('prompt_id', [0, None])
def test_in_a_turn_with_no_agent_nothing_is_scoped_to_an_agent(hie, stores, turn, prompt_id):
    """The default chat's turn carries prompt_id 0: no agent to save under."""
    lang_file, _ = stores
    user_lang.set_preferred_lang('en')
    turn('u1', prompt_id)
    said = hie._handle_change_language_tool('Tamil')
    assert _device(lang_file) == 'en'
    assert 'not saved for later replies' in said


def test_the_casual_tool_set_offers_it(hie, turn):
    turn('u-casual-tools', 'p-casual-tools')
    names = [getattr(t, 'name', None) for t in hie.get_tools(None, is_first=True)]
    assert 'Change_Language' in names
    assert 'Connect_Channel' in names

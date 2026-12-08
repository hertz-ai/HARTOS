"""A language preference cascades like CSS: the person in the agent first, the device only when unset (#348).

Owner 2026-12-06 ~16:30 IST: "you know how css rules work in html, similar prioroity and scoping
shd apply for agents for these preferences but if something is not a default that exists in
global scope we can set it globally when nothing was set earlier / this applies not just for
language".

* A turn writes the narrowest scope: the person's store for that agent (person_store_for), under
  preferred_language.  The device-wide hart_language.json is written only when no global value
  exists at all (the file, HART_USER_LANGUAGE, the onboarding answer).  Its listeners fire only
  on that write.
* A reply reads narrowest first: the person in the agent, then the client's language, then the
  global, then 'en'.  stt_languages still reads every language the agent saved.
* A write with no ids (the settings page, onboarding) writes the device as before.
Live 12-05 22:06-22:09 IST: a draft read Tamil-script turns as "switch to Tamil" and rewrote the
desktop's language three times; the desktop page also sends its language on every turn, and
/chat wrote that over the global every time (review of #348, F3).

Real functions on real stores in a temp data dir.
"""
import ast
import functools
import json
import logging
import os
from unittest.mock import MagicMock

import pytest

from core import cache_loaders, user_lang


@pytest.fixture
def stores(tmp_path, monkeypatch):
    """The device file, the person stores and the onboarding answer, all empty and in tmp_path;
    HART_USER_LANGUAGE unset; listener calls recorded."""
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


def test_a_switch_with_the_device_set_stays_with_the_person_in_the_agent(stores):
    lang_file, fired = stores
    assert user_lang.set_preferred_lang('en')
    fired.clear()
    stamp = lang_file.stat().st_mtime_ns
    assert user_lang.set_preferred_lang('ta', user_id='u1', prompt_id='p1')
    assert _person('u1', 'p1').get('preferred_language') == 'ta'
    assert _device(lang_file) == 'en'
    assert lang_file.stat().st_mtime_ns == stamp
    assert fired == []


def test_a_switch_with_nothing_set_also_sets_the_device_once(stores):
    lang_file, fired = stores
    assert user_lang.set_preferred_lang('ta', user_id='u1', prompt_id='p1')
    assert _person('u1', 'p1').get('preferred_language') == 'ta'
    assert _device(lang_file) == 'ta'
    assert fired == [(None, 'ta')]


def test_the_next_turn_of_that_person_in_that_agent_reads_the_switch_and_no_one_else_does(stores):
    user_lang.set_preferred_lang('en')
    user_lang.set_preferred_lang('ta', user_id='u1', prompt_id='p1')
    assert user_lang.get_preferred_lang(user_id='u1', prompt_id='p1') == 'ta'
    # The desktop page sends its language on every turn: the person in the agent still wins.
    assert user_lang.get_preferred_lang('en', user_id='u1', prompt_id='p1') == 'ta'
    assert user_lang.get_preferred_lang(user_id='u2', prompt_id='p1') == 'en'
    assert user_lang.get_preferred_lang(user_id='u1', prompt_id='p2') == 'en'
    assert user_lang.get_preferred_lang() == 'en'


def test_the_reply_reads_preferred_language_not_another_language_key(stores):
    """F2: a learner's target language, or a home language saved earlier, is not the reply
    language; preferred_language is."""
    from core.agent_tools import person_store_for
    user_lang.set_preferred_lang('en')
    cache_loaders.save_agent_data(person_store_for('u1', 'p1'),
                                  {'learning_language': 'ta', 'preferred_language': 'hi'})
    assert user_lang.get_preferred_lang('en', user_id='u1', prompt_id='p1') == 'hi'


def test_the_reply_reads_the_persons_memory_as_the_agent_does(stores):
    """Review rv_back F3: a preferred_language the agent keeps for everyone (its own store, a
    creator's for_everyone save) is what the agent reads for a person with none of their own
    (core.agent_tools.memory_view), so the reply reads it too; the person's own value still
    wins."""
    from core.agent_tools import person_store_for
    user_lang.set_preferred_lang('en')
    cache_loaders.save_agent_data('p1', {'preferred_language': 'hi'})
    cache_loaders.save_agent_data(person_store_for('u2', 'p1'), {'preferred_language': 'ta'})
    assert user_lang.get_preferred_lang('en', user_id='u1', prompt_id='p1') == 'hi'
    assert user_lang.get_preferred_lang('en', user_id='u2', prompt_id='p1') == 'ta'


def test_the_person_in_the_agent_is_heard_in_the_switched_language(stores, monkeypatch):
    # No agent definition: the real prompts/ folder is not read (rv_langcode F1).
    monkeypatch.setattr(cache_loaders, 'load_agent_config', lambda pid: None)
    user_lang.set_preferred_lang('en')
    user_lang.set_preferred_lang('ta', user_id='u1', prompt_id='p1')
    assert user_lang.stt_languages('u1', 'p1') == ['ta', 'en']


def test_the_settings_page_still_sets_the_device(stores):
    lang_file, fired = stores
    user_lang.set_preferred_lang('en')
    fired.clear()
    assert user_lang.set_preferred_lang('ta')
    assert _device(lang_file) == 'ta'
    assert fired == [('en', 'ta')]


def test_a_device_language_from_the_environment_counts_as_set(stores, monkeypatch):
    """F1: no file, HART_USER_LANGUAGE=ta: a switch to hi writes the person's store only."""
    lang_file, fired = stores
    monkeypatch.setenv('HART_USER_LANGUAGE', 'ta')
    assert user_lang.set_preferred_lang('hi', user_id='u1', prompt_id='p1')
    assert _person('u1', 'p1').get('preferred_language') == 'hi'
    assert not lang_file.exists()
    assert fired == []


def test_a_language_the_client_sends_never_overwrites_a_set_device(stores):
    """F3: the body carries preferred_lang='en' on every turn while the device holds 'ta'."""
    lang_file, fired = stores
    user_lang.set_preferred_lang('ta')
    fired.clear()
    assert user_lang.set_preferred_lang('en', if_unset=True)
    assert _device(lang_file) == 'ta'
    assert fired == []


def test_a_language_the_client_sends_on_a_fresh_device_sets_it(stores):
    lang_file, _fired = stores
    assert user_lang.set_preferred_lang('ta', if_unset=True)
    assert _device(lang_file) == 'ta'


def test_a_store_that_cannot_be_read_is_left_alone(stores, caplog):
    """Review of #348, F-C: load_agent_data answers None for a store that is missing AND for one
    it could not read; saving {'preferred_language': ...} over the second would replace every
    other key the person had in that agent.  Such a store stays as it is, and it is said."""
    from core.agent_tools import person_store_for
    user_lang.set_preferred_lang('en')
    store = os.path.join(cache_loaders.AGENT_DATA_DIR,
                         f"{person_store_for('u1', 'p1')}_agent_data.json")
    os.makedirs(os.path.dirname(store), exist_ok=True)
    with open(store, 'wb') as f:
        f.write(b'\x00 half-written, not a store')
    with caplog.at_level(logging.DEBUG):
        user_lang.set_preferred_lang('ta', user_id='u1', prompt_id='p1')
    with open(store, 'rb') as f:
        assert f.read() == b'\x00 half-written, not a store'
    # The store's own writer says it (cache_loaders.set_agent_data_key), not any warning
    # from elsewhere in the switch (review of #348, N1).
    assert [r for r in caplog.records
            if r.levelno >= logging.WARNING and r.name == cache_loaders.logger.name]


def test_every_supported_language_saved_for_the_person_is_read(stores):
    """Review of #348, F-F: language_codes gives base codes; 'mai' (and 'doi', 'mni', 'brx') are
    supported codes of three letters, not prefixes of a two-letter one."""
    from core.agent_tools import person_store_for
    user_lang.set_preferred_lang('en')
    cache_loaders.save_agent_data(person_store_for('u1', 'p1'), {'preferred_language': 'mai'})
    assert user_lang.get_preferred_lang(user_id='u1', prompt_id='p1') == 'mai'


# ---- /chat's own blocks, cut from the source and run on the real shim and stores ----------
# Running the whole /chat turn takes the stub set test_gather_turn_mirrors_user_side.py
# builds; here the language switch and the language read are cut from
# hart_intelligence_entry.py and run as they are, the way
# test_an_unfinished_agent_never_takes_the_persons_words.py runs its block (review of #348,
# F-A: a source-shape check passed with the wrong id).

_ENTRY = os.path.join(os.path.dirname(__file__), '..', '..', 'hart_intelligence_entry.py')
# A system agent (is_system_agent, a persona such as 'Spider-Man'): /chat keeps its id in
# _system_agent_pid and sets prompt_id to None, so its turns reach the draft.  An agent with
# recipes (the speech agent 95568353503) keeps its prompt_id and never reaches the draft
# switch.  /chat's read below takes its person's saved language first, but that agent's
# turns run REUSE, which takes no language from /chat (review of #348, N2; owner
# question O2).
SYSTEM_AGENT = '1794540972299'


@functools.lru_cache(maxsize=1)
def _entry_tree():
    with open(_ENTRY, encoding='utf-8', errors='replace') as f:
        return ast.parse(f.read())


def _chat_view_node():
    return next(n for n in _entry_tree().body
                if isinstance(n, ast.FunctionDef) and n.name == '_chat_view')


def _compiled(nodes):
    module = ast.Module(body=list(nodes), type_ignores=[])
    ast.fix_missing_locations(module)
    return compile(module, _ENTRY, 'exec')


def _the_switch_block():
    """The REAL `if _lang_change:` block of _chat_view: the draft heard "talk to me in Tamil"."""
    blocks = [n for n in ast.walk(_chat_view_node()) if isinstance(n, ast.If)
              and isinstance(n.test, ast.Name) and n.test.id == '_lang_change']
    assert len(blocks) == 1, len(blocks)
    return _compiled(blocks)


def _the_read_block():
    """The REAL try block of _chat_view that reads the turn's language from core.user_lang."""
    blocks = [n for n in ast.walk(_chat_view_node()) if isinstance(n, ast.Try)
              and any(isinstance(s, ast.ImportFrom) and s.module == 'core.user_lang'
                      and any(a.name == 'get_preferred_lang' for a in s.names) for s in n.body)]
    assert len(blocks) == 1, len(blocks)
    return _compiled(blocks)


def _the_shim():
    """The REAL module-level _persist_language of hart_intelligence_entry."""
    return _compiled(n for n in _entry_tree().body
                     if isinstance(n, ast.FunctionDef) and n.name == '_persist_language')


def _switch(lang, system_agent_pid):
    """Run the switch block for person u1 on a draft-first turn, where /chat's prompt_id is
    always None (the draft branch runs only without one; a system agent's id is kept aside in
    _system_agent_pid).  Returns the turn's language."""
    ns = {'app': MagicMock(), 'user_id': 'u1', 'prompt_id': None,
          '_system_agent_pid': system_agent_pid, 'preferred_lang': 'en', '_lang_change': lang}
    exec(_the_shim(), ns)
    exec(_the_switch_block(), ns)
    return ns['preferred_lang']


def test_a_switch_heard_by_the_draft_stays_with_the_person_in_the_system_agent(stores):
    lang_file, fired = stores
    user_lang.set_preferred_lang('en')
    fired.clear()
    assert _switch('ta', SYSTEM_AGENT) == 'ta'
    assert _person('u1', SYSTEM_AGENT).get('preferred_language') == 'ta'
    assert _device(lang_file) == 'en'
    assert fired == []
    assert user_lang.get_preferred_lang('en', user_id='u1', prompt_id=SYSTEM_AGENT) == 'ta'


def test_the_first_switch_on_a_fresh_device_also_sets_the_device(stores):
    lang_file, _fired = stores
    _switch('ta', SYSTEM_AGENT)
    assert _person('u1', SYSTEM_AGENT).get('preferred_language') == 'ta'
    assert _device(lang_file) == 'ta'


def test_a_switch_on_a_casual_turn_keeps_the_set_device(stores):
    """No agent: there is no person-in-agent scope, and the device's language was set on
    purpose, so the switch holds for this turn only."""
    lang_file, _fired = stores
    user_lang.set_preferred_lang('en')
    assert _switch('ta', None) == 'ta'
    assert _device(lang_file) == 'en'


def test_a_failed_language_read_on_chat_is_said(stores, monkeypatch):
    """Review of #348, F-E (owner rule 07-15): the read's except no longer swallows silently."""
    def _broken(*a, **k):
        raise RuntimeError('store unreadable')
    monkeypatch.setattr(user_lang, 'get_preferred_lang', _broken)
    app = MagicMock()
    ns = {'app': app, 'user_id': 'u1', 'data': {'prompt_id': SYSTEM_AGENT},
          '_req_lang': '', 'preferred_lang': None}
    exec(_the_read_block(), ns)
    assert ns['preferred_lang'] == 'en'
    assert app.logger.warning.called
    assert app.logger.warning.call_args.kwargs.get('exc_info') is True


# ---- A client's language is not a language speech is heard in --------------------------------
# Owner 2026-12-08 ~20:05 IST, "browser language isn't a speech pref": the language a client
# sends (the desktop page's localStorage hart_language, as /chat's preferred_lang and as Nunba's
# /api/ai/bootstrap language) only fills an empty device file, marked as the client's
# (set_preferred_lang from_client).  It stays the reply and voice language; stt_languages hears a
# device language only when it was chosen on purpose (review rv_langc B1, B2).

def _the_client_fill_block():
    """The REAL `if _req_lang:` block of _chat_view: the client's language fills an empty
    device."""
    blocks = [n for n in ast.walk(_chat_view_node()) if isinstance(n, ast.If)
              and isinstance(n.test, ast.Name) and n.test.id == '_req_lang']
    assert len(blocks) == 1, len(blocks)
    return _compiled(blocks)


def _client_turn(lang):
    ns = {'_req_lang': lang}
    exec(_the_shim(), ns)
    exec(_the_client_fill_block(), ns)


def test_a_clients_language_on_chat_fills_an_empty_device_but_is_not_heard(stores):
    lang_file, _fired = stores
    _client_turn('hi')
    assert _device(lang_file) == 'hi'
    assert user_lang.get_preferred_lang() == 'hi'
    assert user_lang.stt_languages('u1', None) == ['en']


def test_a_clients_english_adds_no_english_beyond_the_default(stores):
    _client_turn('en')
    assert user_lang.stt_languages('u1', None) == ['en']


def test_a_clients_language_never_replaces_a_device_language(stores):
    """Nunba's bootstrap shape: no if_unset, and from the client all the same."""
    lang_file, fired = stores
    user_lang.set_preferred_lang('ta')
    fired.clear()
    assert user_lang.set_preferred_lang('hi', from_client=True)
    assert _device(lang_file) == 'ta'
    assert fired == []
    assert user_lang.stt_languages('u1', None) == ['ta', 'en']


def test_choosing_on_purpose_the_language_the_client_sent_makes_it_heard(stores):
    lang_file, fired = stores
    _client_turn('hi')
    fired.clear()
    user_lang.set_preferred_lang('hi')
    assert json.loads(lang_file.read_text(encoding='utf-8')) == {'language': 'hi'}
    assert fired == []
    assert user_lang.stt_languages('u1', None) == ['hi', 'en']


def test_a_switch_heard_by_the_draft_on_a_fresh_device_stays_heard(stores):
    """rv_langc B1.2: /chat's own switch on a casual turn runs unscoped with if_unset (no
    agent id); it is the person's choice, not the client's."""
    lang_file, _fired = stores
    assert _switch('ta', None) == 'ta'
    assert _device(lang_file) == 'ta'
    assert user_lang.stt_languages('u1', None) == ['ta', 'en']


def test_only_a_true_mark_is_the_clients(stores):
    """rv_langc N3: a hand-edited "false" is no mark."""
    lang_file, _fired = stores
    lang_file.write_text(json.dumps({'language': 'hi', 'from_client': 'false'}), encoding='utf-8')
    assert user_lang.stt_languages('u1', None) == ['hi', 'en']

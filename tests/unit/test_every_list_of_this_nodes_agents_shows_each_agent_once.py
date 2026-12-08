"""Every list of this node's agents shows each agent once (#346 forward fix, review rv_346).

An agent made on this desktop (DESKTOP_ID) is listed by central under a row of its own
(CENTRAL_COPY), and that row, pulled back, sits beside the original as ``355.json``.  Once sync
has recorded the row as the agent's central copy (core.recipe_sync.recorded_central_ids), the
two files are one agent.  The page's /prompts already lists it once
(integrations.social.sync_engine.one_card_per_agent).  These are the other readers of the agent
folder that a person or an agent picks from:

- the agents an agent may ask (agentic_router._agents_a_person_may_ask): it offered the copy
  first, as the newest file, and the asking agent picked it (rv_346, all 9 agents);
- the router's agent catalogue (agentic_router._build_agent_catalog);
- MCP list_agents' agents of this node (mcp._tool_impls.list_agents, ``dynamic``).

Plus the two review nits on the same lines: a failed link lookup in phone_reads_big_ids and a
push cache that cannot be written are real failures, so they log at WARNING (rv_346 F1, F3).
"""
import json
import logging
import os

import pytest

from core import recipe_sync

DESKTOP_ID = '95568353503'   # the speech agent made on the desktop
CENTRAL_COPY = 355           # central's row for it (int, as central numbers it)
OTHER = '342'                # an agent central made, with no original here
ASKER = '1794540972213'      # the agent that asks (not in the folder)
PERSON = '10202'


class _Answer:
    status_code = 200


@pytest.fixture(autouse=True)
def _phone_link_lookup_starts_fresh():
    """phone_reads_big_ids paces its failure line under one key for the whole process (rv_346b
    Finding A), so each test starts as if the lookup had never failed."""
    from core import failure_log_pace
    failure_log_pace.failure_cleared(('phone_link_lookup',))
    yield
    failure_log_pace.failure_cleared(('phone_link_lookup',))


@pytest.fixture
def agents_here(tmp_path, monkeypatch):
    """This node's agent folder: an unrelated agent, the desktop agent, then central's copy of it
    (written last, so the newest), the folder every reader reads; the push cache in a temp file
    and the parent answering every push 2xx, so push_recipe runs for real up to the wire."""
    from core import http_pool
    import core.platform_paths as platform_paths
    from integrations.mcp import _tool_impls
    folder = tmp_path / 'prompts'
    folder.mkdir()
    rows = [(OTHER, {'prompt_id': int(OTHER), 'name': 'Comedian'}),
            (DESKTOP_ID, {'prompt_id': DESKTOP_ID, 'name': 'Speech therapy'}),
            (str(CENTRAL_COPY), {'prompt_id': CENTRAL_COPY, 'name': 'Speech therapy'})]
    for age, (stem, record) in enumerate(rows):
        path = folder / f'{stem}.json'
        path.write_text(json.dumps(dict(record, goal='Help with speech')), encoding='utf-8')
        os.utime(path, (1_000_000 + age, 1_000_000 + age))
    monkeypatch.setattr(platform_paths, 'get_recipe_prompts_dir', lambda: str(folder))
    monkeypatch.setattr(_tool_impls, 'get_recipe_prompts_dir', lambda: str(folder))
    monkeypatch.setattr(recipe_sync, '_PUSH_CACHE_FILE', str(tmp_path / 'recipe_sync_state.json'))
    monkeypatch.setattr(recipe_sync, 'build_envelope', lambda d, pid, *a, **k: {
        'checksum': f'files-of-{pid}', 'files': [], 'uploaded_at': 't'})
    monkeypatch.setattr(recipe_sync, 'rekey_envelope',
                        lambda env, as_id: {**env, 'checksum': f"{env['checksum']}-as-{as_id}"})
    monkeypatch.setattr(http_pool, 'pooled_post', lambda *a, **k: _Answer())
    return folder


def _record_central_copy():
    """Sync sent the desktop agent to central as row CENTRAL_COPY and it settled there: the two
    calls sync_agent_to_parent makes (push_recipe under that id, then note_settled)."""
    assert recipe_sync.push_recipe('unused', DESKTOP_ID, central_url='https://hub.test',
                                   bearer='login', force=True, as_prompt_id=CENTRAL_COPY)
    recipe_sync.note_settled(DESKTOP_ID)
    assert recipe_sync.recorded_central_ids() == {DESKTOP_ID: str(CENTRAL_COPY)}


def _may_ask():
    from integrations.agentic_router import _agents_a_person_may_ask
    return [pid for pid, _name in _agents_a_person_may_ask(PERSON, ASKER)]


def test_an_agent_is_offered_the_desktop_agent_and_not_its_central_copy(agents_here):
    _record_central_copy()
    assert _may_ask() == [DESKTOP_ID, OTHER]   # newest first; the copy is the same agent


def test_the_router_catalogue_lists_the_desktop_agent_once(agents_here, monkeypatch):
    import sys
    from integrations.agentic_router import _build_agent_catalog
    # The catalogue's other sources stay out, as in test_prompts_list_excludes_proposed_plans.
    for other_source in ('integrations.expert_agents.registry',
                         'integrations.agent_engine.federated_aggregator',
                         'integrations.google_a2a.dynamic_agent_registry'):
        monkeypatch.setitem(sys.modules, other_source, None)
    _record_central_copy()
    recipes = [e['id'] for e in _build_agent_catalog(str(agents_here)) if e['source'] == 'recipe']
    assert sorted(recipes) == sorted([DESKTOP_ID, OTHER])


def test_mcp_list_agents_lists_the_desktop_agent_once(agents_here, monkeypatch):
    from integrations.mcp import _tool_impls

    class _NoExperts:
        agents = {}

    def _no_db():
        raise RuntimeError('no social DB in this test')
    monkeypatch.setattr(_tool_impls, '_get_registry', lambda: _NoExperts())
    monkeypatch.setattr(_tool_impls, '_get_db', _no_db)
    _record_central_copy()
    listed = json.loads(_tool_impls.list_agents())['dynamic']
    assert sorted(str(a['agent_id']) for a in listed) == sorted([DESKTOP_ID, OTHER])


def test_with_no_copy_recorded_both_cards_stay(agents_here):
    """Nothing recorded (an agent pushed before #346, or never pushed): the copy is not known to
    be one, so it stays, as on /prompts."""
    assert _may_ask() == [str(CENTRAL_COPY), DESKTOP_ID, OTHER]


def test_the_page_list_keeps_its_dict_rows(agents_here):
    """The rows the page's /prompts passes (dicts with a prompt_id) keep working unchanged."""
    from integrations.social.sync_engine import one_card_per_agent
    _record_central_copy()
    rows = [{'prompt_id': DESKTOP_ID}, {'prompt_id': CENTRAL_COPY}, {'prompt_id': int(OTHER)}]
    assert one_card_per_agent(rows) == [{'prompt_id': DESKTOP_ID}, {'prompt_id': int(OTHER)}]


def test_a_failed_link_lookup_for_a_phone_is_a_warning(monkeypatch, caplog):
    import core.peer_link.link_manager as link_manager
    from integrations.social import sync_engine

    def _down():
        raise RuntimeError('link manager down')
    monkeypatch.setattr(link_manager, 'get_link_manager', _down)
    with caplog.at_level(logging.DEBUG, logger=sync_engine.logger.name):
        assert sync_engine.phone_reads_big_ids('a-device-key') is False
    assert [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_a_push_cache_that_cannot_be_read_is_a_warning(tmp_path, monkeypatch, caplog):
    """A corrupt cache loses every recorded central id, so every list shows those agents twice."""
    broken = tmp_path / 'recipe_sync_state.json'
    broken.write_text('{not json', encoding='utf-8')
    monkeypatch.setattr(recipe_sync, '_PUSH_CACHE_FILE', str(broken))
    with caplog.at_level(logging.DEBUG, logger=recipe_sync.logger.name):
        assert recipe_sync.recorded_central_ids() == {}
    assert [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_no_push_cache_yet_is_no_warning(tmp_path, monkeypatch, caplog):
    """A node that has pushed nothing has no cache: an expected miss, not a failure."""
    monkeypatch.setattr(recipe_sync, '_PUSH_CACHE_FILE', str(tmp_path / 'none_yet.json'))
    with caplog.at_level(logging.DEBUG, logger=recipe_sync.logger.name):
        assert recipe_sync.recorded_central_ids() == {}
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_a_push_cache_that_cannot_be_written_is_a_warning(tmp_path, monkeypatch, caplog):
    """The cache now keeps each agent's central id (recorded_central_ids), so a lost write shows
    the agent twice until its next push: not an optimisation that may quietly fail."""
    not_a_folder = tmp_path / 'a_file'
    not_a_folder.write_text('x', encoding='utf-8')
    monkeypatch.setattr(recipe_sync, '_PUSH_CACHE_FILE', str(not_a_folder / 'state.json'))
    with caplog.at_level(logging.DEBUG, logger=recipe_sync.logger.name):
        recipe_sync._store_push_cache({DESKTOP_ID: {'central_id': str(CENTRAL_COPY)}})
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert warnings
    assert warnings[0].exc_info, 'the failed write carries its traceback (rv_346b Finding A)'


def test_an_unreadable_push_cache_is_warned_once_then_counted(tmp_path, monkeypatch, caplog):
    """rv_346b Finding A: every agent list, ask, catalogue build and MCP list_agents reads the
    push cache, so while it could not be read each of them wrote one more WARNING, without a
    traceback, and the line did not say what follows.  Now the first is warned in full and says
    what follows, the rest in the same five minutes are counted, and a good read clears it."""
    cache = tmp_path / 'recipe_sync_state.json'
    cache.write_text('{not json', encoding='utf-8')
    monkeypatch.setattr(recipe_sync, '_PUSH_CACHE_FILE', str(cache))

    def _warnings():
        return [r for r in caplog.records
                if r.levelno >= logging.WARNING and r.name == recipe_sync.logger.name]

    with caplog.at_level(logging.DEBUG, logger=recipe_sync.logger.name):
        for _ in range(3):
            assert recipe_sync.recorded_central_ids() == {}
    first = _warnings()
    assert len(first) == 1, [r.getMessage() for r in first]
    assert first[0].exc_info, 'the first failed read carries its traceback'
    assert 'listed twice' in first[0].getMessage()

    cache.write_text('{}', encoding='utf-8')
    assert recipe_sync.recorded_central_ids() == {}
    cache.write_text('{not json', encoding='utf-8')
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger=recipe_sync.logger.name):
        assert recipe_sync.recorded_central_ids() == {}
    assert len(_warnings()) == 1, 'after a good read the next failure is warned in full again'


def test_a_push_cache_whose_bytes_are_not_text_reads_as_no_cache(tmp_path, monkeypatch):
    """rv_346b's note: bytes that are not UTF-8 raised past _load_push_cache into the ask list
    and MCP list_agents, which do not catch it; such a cache reads as no cache."""
    cache = tmp_path / 'recipe_sync_state.json'
    cache.write_bytes(b'\xff\xfe\x00{')
    monkeypatch.setattr(recipe_sync, '_PUSH_CACHE_FILE', str(cache))
    assert recipe_sync.recorded_central_ids() == {}


def test_a_phone_link_lookup_that_keeps_failing_is_warned_once(monkeypatch, caplog):
    """rv_346b Finding A: phones list 55-93 times an hour (gui_app.log) and every failed lookup
    wrote a WARNING with a traceback.  The first is warned in full; the rest are counted."""
    import core.peer_link.link_manager as link_manager
    from integrations.social import sync_engine

    def _down():
        raise RuntimeError('link manager down')
    monkeypatch.setattr(link_manager, 'get_link_manager', _down)
    with caplog.at_level(logging.DEBUG, logger=sync_engine.logger.name):
        for _ in range(3):
            assert sync_engine.phone_reads_big_ids('a-device-key') is False
    warnings = [r for r in caplog.records
                if r.levelno >= logging.WARNING and r.name == sync_engine.logger.name]
    assert len(warnings) == 1, [r.getMessage() for r in warnings]
    assert warnings[0].exc_info
    assert '32-bit' in warnings[0].getMessage()

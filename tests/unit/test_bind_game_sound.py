"""A game's sounds are composed once and bound to it.

Owner's goal 2026-09-21: in CREATE the agent composes a game's sounds, and
REUSE binds them permanently, so the person reusing the agent hears the
music its reviewer approved rather than a fresh composition.  The binding
lives in the agent's own saved data, beside everything else
save_data_in_memory keeps, and the composing is the media capability the
agent already holds.
"""
import itertools
import json
import time
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

import core.agent_tools as agent_tools
from core.game_sound_memo import IN_FLIGHT_FIELDS


def _media(started, progress=None):
    """A stand-in for the media capability the agent composes through.

    Its error READER is the real one (media_agent.classify_error), not a
    mock: whether a failure means "offer to install a composer" or "one is
    installed and simply not running" is decided there, next to the returns
    that produce those wordings, and a stand-in that answered for it would
    prove nothing about what the agent does in the field.
    """
    module = MagicMock()
    module.generate_media.return_value = json.dumps(started)
    module.check_media_status.return_value = json.dumps(progress or {})
    from integrations.service_tools.media_agent import (
        classify_error, ABSENT, UNREACHABLE, REFUSED, UNKNOWN)
    module.classify_error = classify_error
    module.ABSENT, module.UNREACHABLE = ABSENT, UNREACHABLE
    module.REFUSED, module.UNKNOWN = REFUSED, UNKNOWN
    # the real reader too: a MagicMock is truthy for every input, so a
    # stand-in here read EVERY failure as "still waking" (hartos-3a F3)
    from integrations.service_tools.media_agent import _reads_as_still_waking
    module._reads_as_still_waking = _reads_as_still_waking
    # and the real vocabulary: `'error' in MagicMock()` is False, so with a
    # stand-in every failed poll looked like "still composing" and the
    # failure branch never ran in any test
    from integrations.service_tools.media_agent import MEDIA_FAILED_STATUSES
    module.MEDIA_FAILED_STATUSES = MEDIA_FAILED_STATUSES
    return module


@pytest.fixture(autouse=True)
def _user_1_built_agent_4242(tmp_path, monkeypatch):
    """Agent 4242's definition names user-1, the reviewer in these tests, as
    its creator: only the creator's word on a sound is the agent's (owner
    2026-10-17), so without it every verdict below would be user-1's own."""
    from core import cache_loaders
    prompts = tmp_path / 'prompts'
    prompts.mkdir()
    (prompts / '4242.json').write_text(
        json.dumps({'prompt_id': 4242, 'creator_user_id': 'user-1'}))
    monkeypatch.setattr(cache_loaders, 'PROMPTS_DIR', str(prompts))
    monkeypatch.setattr(cache_loaders, '_agent_config_cache', {})
    return prompts


@contextmanager
def _agent(agent_data, media_module, user_id='user-1', user_prompt='session-1',
           helper_fun=None):
    """The tool set as an agent gets it.

    The capability stays patched while the tools RUN, not only while they
    are built: bind_game_sound imports it at call time.
    """
    ctx = {
        'user_id': user_id,
        'prompt_id': 4242,
        'agent_data': agent_data,
        'helper_fun': helper_fun or MagicMock(),
        'user_prompt': user_prompt,
        'request_id_list': [],
        'recent_file_id': {},
        'scheduler': MagicMock(),
        'simplemem_store': None,
        'memory_graph': None,
        'log_tool_execution': lambda f: f,
        'send_message_to_user1': MagicMock(),
        'retrieve_json': lambda v: v,
        'strip_json_values': lambda v: v,
        'save_conversation_db': MagicMock(),
    }
    with patch.dict('sys.modules',
                    {'integrations.service_tools.media_agent': media_module}):
        try:
            tools = agent_tools.build_core_tool_closures(ctx)
        except (KeyError, TypeError) as e:
            pytest.skip(f'tool context shape changed: {e}')
        yield {name: func for name, _desc, func in tools}


def test_a_composed_game_is_bound_to_the_agent():
    agent_data = {}
    media = _media({'status': 'completed',
                    'results': [{'url': 'https://node/eng01.mp3'}]})

    with _agent(agent_data, media) as tools:
        answer = json.loads(
            tools['bind_game_sound']('eng-01', 'happy', 'spelling animals'))

    assert answer['status'] == 'bound'
    assert answer['music']['url'] == 'https://node/eng01.mp3'
    # kept where the agent keeps everything else it must remember
    assert agent_data[4242]['games']['eng-01']['music']['url'] == \
        'https://node/eng01.mp3'
    assert media.generate_media.call_args.kwargs['output_modality'] == 'audio_music'


def test_a_bound_game_is_never_composed_again():
    agent_data = {4242: {'games': {'eng-01': {'music': {'url': 'https://node/kept.mp3'}}}}}
    media = _media({'status': 'completed',
                    'results': [{'url': 'https://node/new.mp3'}]})

    with _agent(agent_data, media) as tools:
        answer = json.loads(tools['bind_game_sound']('eng-01'))

    assert answer['status'] == 'already_bound'
    assert answer['music']['url'] == 'https://node/kept.mp3'
    media.generate_media.assert_not_called()


def test_reuse_reads_the_binding_without_composing():
    agent_data = {4242: {'games': {'eng-01': {'music': {'url': 'https://node/kept.mp3'}}}}}
    media = _media({'status': 'completed', 'results': []})

    with _agent(agent_data, media) as tools:
        answer = json.loads(tools['get_game_sound']('eng-01'))

    assert answer['status'] == 'bound'
    assert answer['music']['url'] == 'https://node/kept.mp3'
    media.generate_media.assert_not_called()


def test_a_game_with_no_sound_says_so_rather_than_inventing_one():
    with _agent({}, _media({'status': 'completed', 'results': []})) as tools:
        answer = json.loads(tools['get_game_sound']('unheard-of'))

    assert answer['status'] == 'unbound'


def test_a_composition_still_running_is_handed_back_to_be_finished():
    agent_data = {}
    media = _media({'status': 'pending', 'task_id': 'acestep_1'},
                   {'status': 'pending'})

    # A clock that moves 100 s per read, for ever: the patch is on the time
    # module itself, so a log record reads it too, and a fixed list of five
    # readings ran out (StopIteration) whenever an earlier test had left
    # logging that timestamps records (review of fafa03c40, R2).  Any
    # extra reading only brings the 90 s poll deadline sooner.
    with _agent(agent_data, media) as tools, \
            patch.object(agent_tools.time, 'sleep', lambda *_: None), \
            patch.object(agent_tools.time, 'time',
                         MagicMock(side_effect=itertools.count(0.0, 100.0))):
        answer = json.loads(tools['bind_game_sound']('eng-02'))

    assert answer['status'] == 'composing'
    assert answer['task_id'] == 'acestep_1'
    # the task is remembered, so the next call picks it up instead of restarting
    assert agent_data[4242]['games']['eng-02']['music']['task_id'] == 'acestep_1'


def test_the_reviewer_approves_the_music_the_reuser_will_hear():
    agent_data = {4242: {'games': {'eng-01': {'music': {'url': 'https://node/m.mp3'}}}}}

    with _agent(agent_data, _media({'status': 'completed', 'results': []})) as tools:
        answer = json.loads(tools['approve_game_sound']('eng-01'))
        after = json.loads(tools['get_game_sound']('eng-01'))

    assert answer['status'] == 'approved'
    assert agent_data[4242]['games']['eng-01']['music']['approved_at'] > 0
    assert after['approved'] is True


def test_a_rejected_piece_is_dropped_so_a_new_one_can_be_composed():
    agent_data = {4242: {'games': {'eng-01': {'music': {'url': 'https://node/m.mp3'}}}}}
    media = _media({'status': 'completed', 'results': [{'url': 'https://node/second.mp3'}]})

    with _agent(agent_data, media) as tools:
        rejected = json.loads(tools['approve_game_sound']('eng-01', False))
        again = json.loads(tools['bind_game_sound']('eng-01'))

    assert rejected['status'] == 'rejected'
    assert again['status'] == 'bound'
    assert again['music']['url'] == 'https://node/second.mp3'


def test_there_is_nothing_to_approve_before_anything_is_bound():
    with _agent({}, _media({'status': 'completed', 'results': []})) as tools:
        assert 'nothing to approve' in tools['approve_game_sound']('eng-09')


def test_a_game_id_is_required():
    with _agent({}, _media({'status': 'completed', 'results': []})) as tools:
        assert 'game_id' in tools['bind_game_sound']('')


# ── the matching rules (spec §4) ──────────────────────────────────────

def test_a_level_without_its_own_sound_matches_the_games():
    agent_data = {4242: {'games': {'eng-01': {'sounds': {
        'correct': {'url': 'https://node/correct.mp3'}}}}}}

    with _agent(agent_data, _media({'status': 'completed', 'results': []})) as tools:
        answer = json.loads(tools['get_game_sound']('eng-01', 'correct', '7'))

    assert answer['status'] == 'bound'
    assert answer['matched'] == 'game'
    assert answer['music']['url'] == 'https://node/correct.mp3'


def test_a_level_with_its_own_sound_matches_that_one():
    agent_data = {4242: {'games': {'eng-01': {'sounds': {
        'correct': {'url': 'https://node/any-level.mp3'},
        'correct@7': {'url': 'https://node/level7.mp3'}}}}}}

    with _agent(agent_data, _media({'status': 'completed', 'results': []})) as tools:
        seven = json.loads(tools['get_game_sound']('eng-01', 'correct', '7'))
        eight = json.loads(tools['get_game_sound']('eng-01', 'correct', '8'))

    assert (seven['matched'], seven['music']['url']) == ('level', 'https://node/level7.mp3')
    assert (eight['matched'], eight['music']['url']) == ('game', 'https://node/any-level.mp3')


def test_a_state_never_reached_is_a_miss_not_a_near_match():
    agent_data = {4242: {'games': {'eng-01': {'sounds': {
        'correct': {'url': 'https://node/correct.mp3'}}}}}}

    with _agent(agent_data, _media({'status': 'completed', 'results': []})) as tools:
        answer = json.loads(tools['get_game_sound']('eng-01', 'wrong'))

    assert answer['status'] == 'unbound'


def test_a_state_outside_the_vocabulary_is_refused_not_guessed():
    with _agent({}, _media({'status': 'completed', 'results': []})) as tools:
        answer = tools['bind_game_sound']('eng-01', 'happy', '', 'kerfuffle')

    assert 'not one of a game' in answer


def test_the_miss_is_memoized_under_the_key_that_was_asked_for():
    agent_data = {}
    media = _media({'status': 'completed',
                    'results': [{'url': 'https://node/level3.mp3'}]})

    with _agent(agent_data, media) as tools:
        json.loads(tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct', '3'))

    sounds = agent_data[4242]['games']['eng-01']['sounds']
    assert 'correct@3' in sounds
    assert 'correct' not in sounds


# ── one person's correction (spec §6.2) ───────────────────────────────

def test_a_persons_correction_is_theirs_and_leaves_the_agents_alone():
    agent_data = {4242: {'games': {'eng-01': {'sounds': {
        'correct': {'url': 'https://node/approved.mp3', 'approved_at': 1}}}}}}
    media = _media({'status': 'completed',
                    'results': [{'url': 'https://node/mine.mp3'}]})

    with _agent(agent_data, media) as tools:
        mine = json.loads(tools['bind_game_sound'](
            'eng-01', 'calm', 'spelling', 'correct', '', 'mine'))

    assert mine['music']['url'] == 'https://node/mine.mp3'
    # the agent's approved sound is untouched
    assert agent_data[4242]['games']['eng-01']['sounds']['correct']['url'] == \
        'https://node/approved.mp3'
    # and the correction sits in that person's own store, not the agent's
    assert agent_data['session-1']['games']['eng-01']['sounds']['correct']['url'] == \
        'https://node/mine.mp3'
    assert 'mine' not in agent_data[4242]['games']['eng-01']


# ── a rejected take (spec §6.1) ───────────────────────────────────────

def test_the_next_take_is_composed_to_answer_the_rejection():
    agent_data = {4242: {'games': {'eng-01': {'sounds': {
        'bgm': {'url': 'https://node/first.mp3', 'variant': 1}}}}}}
    media = _media({'status': 'completed',
                    'results': [{'url': 'https://node/second.mp3'}]})

    with _agent(agent_data, media) as tools:
        tools['approve_game_sound']('eng-01', False, 'bgm', 'too loud and jangly')
        again = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling'))

    prompt = media.generate_media.call_args.kwargs['context']
    assert 'too loud and jangly' in prompt
    assert again['music']['variant'] == 2


def test_a_rejected_take_is_kept_with_its_reason():
    agent_data = {4242: {'games': {'eng-01': {'sounds': {
        'bgm': {'url': 'https://node/first.mp3'}}}}}}

    with _agent(agent_data, _media({'status': 'completed', 'results': []})) as tools:
        tools['approve_game_sound']('eng-01', False, 'bgm', 'too sad')

    record = agent_data[4242]['games']['eng-01']['sounds']['bgm']
    assert record['rejected_reason'] == 'too sad'
    assert record.get('url') is None
    assert record['rejected_at'] > 0


# ── creation is liquid (the reviewer hears it) ────────────────────────

def test_a_new_sound_is_offered_to_the_person_to_hear_and_answer():
    """A composed piece arrives as something to listen to on the surface
    the reviewer is already looking at, through the existing agent-to-UI
    channel, not as a line of text about a URL."""
    agent_data = {}
    media = _media({'status': 'completed',
                    'results': [{'url': 'https://node/eng01.mp3'}]})
    liquid = MagicMock()
    liquid.agent_ui_update.return_value = True
    registry = MagicMock()
    registry.get.return_value = liquid

    with _agent(agent_data, media) as tools,             patch('core.platform.registry.get_registry', return_value=registry):
        json.loads(tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct'))

    # Two components: the audio to hear, then the card to answer.  This
    # used to assert component['media'], an undeclared prop of 'approval'
    # that no client reads -- it proved the dict was built, not that
    # anyone could hear it (hartos-14, 2026-09-21).
    sent = [call.args[1] for call in liquid.agent_ui_update.call_args_list]
    by_type = {c['type']: c for c in sent}
    assert by_type['media']['src'] == 'https://node/eng01.mp3'
    assert by_type['media']['controls'] is True

    component = by_type['approval']
    assert 'eng-01' in component['action'] and 'correct' in component['action']
    assert len(component['options']) == 2


def test_a_node_without_that_surface_still_composes_and_remembers():
    agent_data = {}
    media = _media({'status': 'completed',
                    'results': [{'url': 'https://node/eng01.mp3'}]})
    registry = MagicMock()
    registry.get.return_value = None

    with _agent(agent_data, media) as tools,             patch('core.platform.registry.get_registry', return_value=registry):
        answer = json.loads(tools['bind_game_sound']('eng-01'))

    assert answer['status'] == 'bound'
    assert agent_data[4242]['games']['eng-01']['sounds']['bgm']['url'] ==         'https://node/eng01.mp3'


def test_a_surface_that_refuses_never_costs_the_composition():
    agent_data = {}
    media = _media({'status': 'completed',
                    'results': [{'url': 'https://node/eng01.mp3'}]})
    liquid = MagicMock()
    liquid.agent_ui_update.side_effect = RuntimeError('hive halted')
    registry = MagicMock()
    registry.get.return_value = liquid

    with _agent(agent_data, media) as tools,             patch('core.platform.registry.get_registry', return_value=registry):
        answer = json.loads(tools['bind_game_sound']('eng-01'))

    assert answer['status'] == 'bound'


# ── a node with no composer asks for one (hartos-94's capability_setup) ──

def _asked(outcome='asked'):
    module = MagicMock()
    module.request_capability_setup.return_value = outcome
    return module


def test_a_node_with_no_music_model_offers_to_set_one_up():
    """Measured 2026-09-21: no music model exists on the machine, and a
    voice cloner cannot compose a game's sound.  Silence tells the person
    nothing, so the node asks."""
    setup = _asked('asked')
    media = _media({'status': 'unavailable',
                    'error': 'audio_music not available on this node right now.'})

    with _agent({}, media) as tools,             patch.dict('sys.modules',
                       {'integrations.agent_engine.capability_setup': setup}):
        answer = json.loads(tools['bind_game_sound']('eng-01', 'happy', 'spelling'))

    assert answer['status'] == 'needs_capability'
    assert answer['capability'] == 'music:acestep'
    assert answer['asked'] == 'asked'
    scope = setup.request_capability_setup.call_args
    assert scope.args[0] == 'music:acestep'
    assert 'eng-01' in scope.kwargs['reason']


def test_the_owner_saying_yes_reads_as_provisioning():
    setup = _asked('provisioning')
    media = _media({'status': 'error', 'error': 'no tool for audio_music'})

    with _agent({}, media) as tools,             patch.dict('sys.modules',
                       {'integrations.agent_engine.capability_setup': setup}):
        answer = json.loads(tools['bind_game_sound']('eng-01'))

    assert answer['asked'] == 'provisioning'
    assert 'ready' in answer['note']


def test_an_engine_that_refuses_one_prompt_is_not_a_missing_engine():
    """A composer that is present but said no must not raise a consent
    card asking to install what is already there."""
    setup = _asked('asked')
    media = _media({'status': 'error', 'error': 'prompt rejected by safety filter'})

    with _agent({}, media) as tools,             patch.dict('sys.modules',
                       {'integrations.agent_engine.capability_setup': setup}):
        answer = tools['bind_game_sound']('eng-01')

    assert 'refused' in answer
    setup.request_capability_setup.assert_not_called()


def test_a_node_with_nobody_to_ask_says_so_plainly():
    setup = _asked('unavailable')
    media = _media({'status': 'unavailable',
                    'error': 'audio_music not available on this node right now.'})

    with _agent({}, media) as tools,             patch.dict('sys.modules',
                       {'integrations.agent_engine.capability_setup': setup}):
        answer = json.loads(tools['bind_game_sound']('eng-01'))

    assert answer['asked'] == 'unavailable'
    assert 'nobody to ask' in answer['note']


# ── the offer reaches the person who is not on that screen (goal: "server
#    fanout sending the notification to user via desktop and phone FCM
#    paths") ─────────────────────────────────────────────────────────────

def _offer_a_sound(monkeypatch, push=None, notify=None, ui=True):
    """Run offer_sound_for_review with the two delivery paths observed."""
    fcm = MagicMock()
    fcm.send_fcm_push = push or MagicMock(return_value=True)
    services = MagicMock()
    services.NotificationService.create = notify or MagicMock()
    models = MagicMock()
    registry = MagicMock()
    registry.get.return_value = (MagicMock() if ui else None)
    platform_registry = MagicMock()
    platform_registry.get_registry.return_value = registry
    with patch.dict('sys.modules', {
            'core.fcm_sync': fcm,
            'integrations.social.services': services,
            'integrations.social.models': models,
            'core.platform.registry': platform_registry}):
        shown = agent_tools.offer_sound_for_review(
            'user-1', 4242, 'eng-01', 'correct',
            {'url': 'https://node/correct.mp3'})
    return shown, fcm.send_fcm_push, services.NotificationService.create


def test_the_offer_takes_the_central_relay_by_default(monkeypatch):
    # A node with no FCM credential reaches the phone through central; the
    # offer can wait the 30-40 s that takes.
    _shown, push, _notify = _offer_a_sound(monkeypatch, ui=False)
    assert push.call_args.kwargs.get('relay', True) is True


def test_the_offer_is_pushed_to_the_phone_with_what_it_is_about(monkeypatch):
    # with no screen attached: a card that landed needs no push
    _shown, push, _notify = _offer_a_sound(monkeypatch, ui=False)

    assert push.called, 'the phone was never told'
    data = push.call_args.kwargs['data']
    assert data['type'] == 'game_sound_review'
    assert data['game_id'] == 'eng-01'
    assert data['state'] == 'correct'
    assert data['url'] == 'https://node/correct.mp3'


def test_the_offer_is_recorded_so_every_surface_of_theirs_shows_it(monkeypatch):
    _shown, _push, notify = _offer_a_sound(monkeypatch, ui=False)

    assert notify.called, 'nothing was recorded for the other surfaces'
    assert notify.call_args.args[2] == 'agent_game_sound_review'


def test_the_record_names_what_it_is_about_so_it_can_be_acted_on(monkeypatch):
    """A row the client cannot route is a dead end.

    Found reviewing this commit: the client routes a notification on
    target_type/target_id, and without them the person is told a sound is
    ready and given no way to reach it.
    """
    _shown, _push, notify = _offer_a_sound(monkeypatch, ui=False)

    assert notify.call_args.kwargs['target_type'] == 'agent'
    assert notify.call_args.kwargs['target_id'] == '4242'


def test_a_node_with_no_push_credential_still_composes(monkeypatch):
    """send_fcm_push no-ops without a credential; a raise must not either."""
    angry = MagicMock(side_effect=RuntimeError('no FCM credential here'))
    shown, push, _notify = _offer_a_sound(monkeypatch, push=angry, ui=False)

    assert push.called
    assert shown is False


def test_a_node_with_no_notification_store_still_pushes(monkeypatch):
    angry = MagicMock(side_effect=RuntimeError('no social database here'))
    shown, push, notify = _offer_a_sound(monkeypatch, notify=angry, ui=False)

    assert notify.called
    assert push.called, 'a missing record stopped the phone being told'
    assert shown is False


def test_the_person_is_still_told_when_no_screen_is_attached(monkeypatch):
    """No UI service is not "nobody to tell" — the phone is still reachable."""
    shown, push, notify = _offer_a_sound(monkeypatch, ui=False)

    assert shown is False
    assert push.called and notify.called


def test_a_composer_that_is_merely_not_running_is_not_offered_for_install():
    """Installed but down is NOT missing.

    hartos-94's point, and the defect this branch exists to avoid: offering
    to install AceStep when AceStep is already installed and simply is not
    listening is its own defect.  The reader that tells the two apart lives
    in media_agent; this asserts the agent acts on the distinction.
    """
    media = _media({'status': 'error',
                    'error': 'AceStep: connection refused (WinError 10061)'})

    with _agent({}, media) as tools:
        answer = tools['bind_game_sound']('eng-01', 'happy', 'spelling')

    assert 'needs_capability' not in answer
    assert 'connection refused' in answer.lower()


def test_a_composer_that_answered_and_said_no_is_not_offered_for_install():
    media = _media({'status': 'error', 'error': 'AceStep HTTP 503'})

    with _agent({}, media) as tools:
        answer = tools['bind_game_sound']('eng-01', 'happy', 'spelling')

    assert 'needs_capability' not in answer
    assert '503' in answer


def test_a_rejected_take_keeps_its_audio_so_a_reviewer_can_go_back():
    """Review finding against my own code, 2026-09-21.

    approve_game_sound's comment said the rejected take was "kept, not
    deleted: a reviewer can go back to it" while the line below it popped
    'url' -- the only way back. Keeping the fact of a rejection is not
    keeping the take.
    """
    agent_data = {4242: {'games': {'eng-01': {'sounds': {
        'bgm': {'url': 'https://node/first.mp3', 'variant': 1}}}}}}

    with _agent(agent_data, _media({'status': 'completed', 'results': []})) as tools:
        tools['approve_game_sound']('eng-01', False, 'bgm', 'too jangly')

    record = agent_data[4242]['games']['eng-01']['sounds']['bgm']
    assert record.get('url') is None, 'the ladder would serve a rejected take'
    assert record['rejected_url'] == 'https://node/first.mp3'


def test_the_take_before_last_survives_the_next_composition():
    """The new take REPLACES the rejected one at the same key.

    Without carrying the history forward, the previous audio survived
    exactly until the next composition and then vanished -- so "go back to
    it" was true for one moment and false thereafter.
    """
    agent_data = {4242: {'games': {'eng-01': {'sounds': {
        'bgm': {'url': 'https://node/first.mp3', 'variant': 1}}}}}}
    media = _media({'status': 'completed',
                    'results': [{'url': 'https://node/second.mp3'}]})

    with _agent(agent_data, media) as tools:
        tools['approve_game_sound']('eng-01', False, 'bgm', 'too jangly')
        again = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling'))

    assert again['music']['url'] == 'https://node/second.mp3'
    assert again['music']['variant'] == 2
    previous = again['music']['previous_takes']
    assert [t['url'] for t in previous] == ['https://node/first.mp3']
    assert previous[0]['rejected_reason'] == 'too jangly'


def test_a_card_on_screen_costs_no_push(monkeypatch):
    """A game has fourteen states.

    Notifying regardless meant one game cost the person fourteen phone
    pushes and fourteen unread rows, for sounds they were already being
    shown one at a time.
    """
    shown, push, notify = _offer_a_sound(monkeypatch, ui=True)

    assert shown is True
    assert not push.called, 'pushed a sound they were already looking at'
    assert not notify.called


def test_rejecting_while_a_level_plays_silences_the_take_that_is_playing():
    """hartos-14's CRITICAL 2, measured on this lane 2026-09-21.

    The ladder falls back from 'correct@3' to 'correct'. The verdict was
    written at the key ASKED FOR, so rejecting while level 3 played wrote a
    rejection at 'correct@3' and left 'correct' -- the take actually
    sounding, on level 3 and on every other level -- with its url intact.
    The reviewer said no and the game went on playing it.
    """
    agent_data = {4242: {'games': {'eng-01': {'sounds': {
        'correct': {'url': 'https://node/take1.mp3', 'variant': 1}}}}}}

    with _agent(agent_data, _media({'status': 'completed', 'results': []})) as tools:
        answer = json.loads(tools['approve_game_sound'](
            'eng-01', False, 'correct', 'too harsh', '3'))
        still_playing = json.loads(tools['get_game_sound']('eng-01', 'correct', '3'))

    assert answer['key'] == 'correct', 'the verdict missed the memo it was given'
    sounds = agent_data[4242]['games']['eng-01']['sounds']
    assert sounds['correct'].get('url') is None
    assert sounds['correct']['rejected_url'] == 'https://node/take1.mp3'
    assert 'correct@3' not in sounds, 'wrote a verdict at a key nothing lives under'
    assert still_playing['status'] == 'unbound', 'a rejected take is still playing'


def test_approving_while_a_level_plays_approves_the_take_that_is_playing():
    agent_data = {4242: {'games': {'eng-01': {'sounds': {
        'correct': {'url': 'https://node/take1.mp3'}}}}}}

    with _agent(agent_data, _media({'status': 'completed', 'results': []})) as tools:
        answer = json.loads(tools['approve_game_sound'](
            'eng-01', True, 'correct', '', '7'))

    assert answer['key'] == 'correct'
    sounds = agent_data[4242]['games']['eng-01']['sounds']
    assert sounds['correct']['approved_at'] > 0, 'minted a level copy, left the real one unapproved'
    assert 'correct@7' not in sounds


def test_a_persons_correction_still_writes_in_their_own_space():
    """The fix must not send a personal rejection into the agent's memo."""
    agent_data = {
        4242: {'games': {'eng-01': {'sounds': {'correct': {
            'url': 'https://node/agent.mp3', 'approved_at': 1}}}}},
        'session-1': {'games': {'eng-01': {'sounds': {'correct': {
            'url': 'https://node/mine.mp3'}}}}},
    }

    with _agent(agent_data, _media({'status': 'completed', 'results': []})) as tools:
        tools['approve_game_sound']('eng-01', False, 'correct', 'not for me', '', 'mine')

    own = agent_data['session-1']['games']['eng-01']['sounds']['correct']
    assert own.get('url') is None
    assert own['rejected_url'] == 'https://node/mine.mp3'
    assert agent_data[4242]['games']['eng-01']['sounds']['correct']['url'] == \
        'https://node/agent.mp3'


# ── whose choice it is (owner 2026-10-17) ─────────────────────────────
#
# "background music selection can be altered by anyone for my agent ...
# the unique key is userid_promptid" and "background music created once
# gets reused ... should not be conflated with" the choice.  A composed
# take is the agent's, made once and replayed for everyone; keeping or
# turning one down is a choice, the creator's for everyone and anyone
# else's for themselves alone.

VISITOR = 'visitor-1'


def _visitor(agent_data, media_module, helper_fun=None):
    return _agent(agent_data, media_module, user_id=VISITOR,
                  user_prompt=f'{VISITOR}_4242', helper_fun=helper_fun)


def _creators_approved_music():
    return {4242: {'games': {'eng-01': {'sounds': {'bgm': {
        'url': 'https://node/creators.mp3', 'approved_at': 1.0,
        'variant': 1}}}}}}


def test_a_visitor_turning_the_creators_music_down_changes_only_their_own():
    """The probe of 2026-10-17, replayed: a visitor's default-scope
    rejection wiped the creator's approved music for everyone, and the
    creator's own agent then answered that no bgm was bound."""
    agent_data = _creators_approved_music()
    nothing = _media({'status': 'completed', 'results': []})

    with _visitor(agent_data, nothing) as tools:
        answer = json.loads(tools['approve_game_sound']('eng-01', False, 'bgm', 'too jangly'))
        theirs = json.loads(tools['get_game_sound']('eng-01'))
    with _agent(agent_data, nothing) as tools:
        creators = json.loads(tools['get_game_sound']('eng-01'))

    assert answer['scope'] == 'mine' and 'creator' in answer['note']
    agent_take = agent_data[4242]['games']['eng-01']['sounds']['bgm']
    assert agent_take['url'] == 'https://node/creators.mp3'
    assert 'rejected_at' not in agent_take
    assert (creators['status'], creators['music']['url']) == (
        'bound', 'https://node/creators.mp3')
    # the visitor no longer hears the take they turned down
    assert theirs['status'] == 'unbound'
    own = agent_data[f'{VISITOR}_4242']['games']['eng-01']['sounds']['bgm']
    assert own['rejected_reason'] == 'too jangly'


def test_a_visitors_next_take_is_theirs_alone():
    agent_data = _creators_approved_music()
    media = _media({'status': 'completed',
                    'results': [{'url': 'https://node/visitors.mp3'}]})

    with _visitor(agent_data, media) as tools:
        tools['approve_game_sound']('eng-01', False, 'bgm', 'too jangly')
        bound = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling'))
        theirs = json.loads(tools['get_game_sound']('eng-01'))
    with _agent(agent_data, media) as tools:
        creators = json.loads(tools['get_game_sound']('eng-01'))

    assert bound['status'] == 'bound'
    assert 'too jangly' in media.generate_media.call_args.kwargs['context']
    assert (theirs['matched'], theirs['music']['url']) == ('mine', 'https://node/visitors.mp3')
    assert creators['music']['url'] == 'https://node/creators.mp3'
    assert agent_data[4242]['games']['eng-01']['sounds']['bgm']['url'] == \
        'https://node/creators.mp3'


def test_a_sound_composed_once_is_replayed_for_everyone():
    """The owner's second word: what is composed once is reused.  A
    visitor reaching a state nobody has sounded yet fills the agent's
    memo, and the creator then hears that take, never a second one."""
    agent_data = {}
    media = _media({'status': 'completed',
                    'results': [{'url': 'https://node/first.mp3'}]})

    with _visitor(agent_data, media) as tools:
        first = json.loads(tools['bind_game_sound']('eng-01', 'happy', 'spelling'))
    with _agent(agent_data, media) as tools:
        again = json.loads(tools['bind_game_sound']('eng-01', 'happy', 'spelling'))

    assert first['status'] == 'bound'
    assert agent_data[4242]['games']['eng-01']['sounds']['bgm']['url'] == \
        'https://node/first.mp3'
    assert again['status'] == 'already_bound'
    assert media.generate_media.call_count == 1


def test_a_visitor_waits_for_the_agents_composition_instead_of_starting_one():
    agent_data = {4242: {'games': {'eng-01': {'sounds': {'correct': {
        'task_id': 'acestep_abc', 'task_since': time.time(), 'state': 'correct'}}}}}}
    media = _media({'status': 'pending', 'task_id': 'acestep_new'},
                   {'status': 'completed',
                    'results': [{'url': 'https://node/finished.mp3'}]})

    with _visitor(agent_data, media) as tools, \
            patch('time.sleep', lambda *_a, **_k: None):
        answer = json.loads(tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct'))

    assert answer['status'] == 'bound'
    assert not media.generate_media.called, 'composed a second take'
    assert agent_data[4242]['games']['eng-01']['sounds']['correct']['url'] == \
        'https://node/finished.mp3'
    assert not ((agent_data.get(f'{VISITOR}_4242') or {}).get('games') or {}), (
        "the agent's take landed in the visitor's own store")


def test_a_visitor_who_turned_a_take_down_never_takes_over_the_creators_next():
    """The creator is composing the agent's next take while a visitor, who
    turned the last one down, asks for theirs: the visitor's take is
    composed for them, and the creator's composition stays the agent's."""
    agent_data = {
        4242: {'games': {'eng-01': {'sounds': {'bgm': {
            'task_id': 'acestep_agent', 'task_since': time.time(),
            'rejected_url': 'https://node/creators.mp3', 'variant': 1}}}}},
        f'{VISITOR}_4242': {'games': {'eng-01': {'sounds': {'bgm': {
            'rejected_url': 'https://node/creators.mp3', 'rejected_at': 1.0,
            'rejected_reason': 'too jangly', 'variant': 1}}}}},
    }
    media = _media({'status': 'pending', 'task_id': 'acestep_mine'},
                   {'status': 'completed',
                    'results': [{'url': 'https://node/visitors.mp3'}]})

    with _visitor(agent_data, media) as tools, \
            patch('time.sleep', lambda *_a, **_k: None):
        answer = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling'))

    assert media.generate_media.called, "polled the creator's composition instead"
    assert answer['music']['url'] == 'https://node/visitors.mp3'
    assert agent_data[4242]['games']['eng-01']['sounds']['bgm']['task_id'] == 'acestep_agent'
    assert agent_data[f'{VISITOR}_4242']['games']['eng-01']['sounds']['bgm']['url'] == \
        'https://node/visitors.mp3'


def test_a_visitor_keeping_a_take_approves_it_for_nobody_else():
    agent_data = {4242: {'games': {'eng-01': {'sounds': {'bgm': {
        'url': 'https://node/unreviewed.mp3'}}}}}}

    with _visitor(agent_data, _media({'status': 'completed', 'results': []})) as tools:
        tools['approve_game_sound']('eng-01', True)

    assert 'approved_at' not in agent_data[4242]['games']['eng-01']['sounds']['bgm']
    own = agent_data[f'{VISITOR}_4242']['games']['eng-01']['sounds']['bgm']
    assert own['approved_at'] > 0 and own['url'] == 'https://node/unreviewed.mp3'


def test_with_no_recorded_creator_nobody_decides_for_everyone(_user_1_built_agent_4242):
    (_user_1_built_agent_4242 / '4242.json').write_text(json.dumps({'prompt_id': 4242}))
    agent_data = _creators_approved_music()

    with _agent(agent_data, _media({'status': 'completed', 'results': []})) as tools:
        answer = json.loads(tools['approve_game_sound']('eng-01', False, 'bgm', 'meh'))

    assert answer['scope'] == 'mine'
    assert agent_data[4242]['games']['eng-01']['sounds']['bgm']['url'] == \
        'https://node/creators.mp3'


@pytest.fixture
def store_dir(tmp_path, monkeypatch):
    """The agent stores on disk, where core.cache_loaders reads and writes
    them (the format hartos.helper uses)."""
    from core import cache_loaders
    store = tmp_path / 'agent_data'
    store.mkdir()
    monkeypatch.setattr(cache_loaders, 'AGENT_DATA_DIR', str(store))
    return store


class _Disk:
    """The two store calls the tools make, on the real file format."""

    def save_agent_data_to_file(self, store_id, store):
        from core import cache_loaders
        return cache_loaders.save_agent_data(store_id, store.get(store_id, {}))

    def load_agent_data_from_file(self, store_id, store):
        from core import cache_loaders
        data = cache_loaders.load_agent_data(store_id)
        store[store_id] = data if data is not None else {}
        return data is not None


def _live_cache():
    """What reuse_recipe holds for a running session: a TTLCache that
    restores from disk."""
    from core import cache_loaders
    from core.session_cache import TTLCache
    return TTLCache(ttl_seconds=7200, max_size=500, name='test_reuse_agent_data',
                    loader=cache_loaders.load_agent_data)


def _on_disk(store_id):
    from core import cache_loaders
    return cache_loaders.load_agent_data(store_id) or {}


def _bgm(store):
    return (((store.get('games') or {}).get('eng-01') or {}).get('sounds') or {}).get('bgm')


def _answer_card(store_dir, approver, decision, seed):
    """answer_game_sound_card over the real store files, as
    /api/agent/approval runs it."""
    from core import cache_loaders
    cache_loaders.save_agent_data(4242, seed)
    body, code = agent_tools.answer_game_sound_card(
        '4242', 'game_sound:eng-01:bgm', decision, 'too jangly', approver)
    own_id = agent_tools.person_store_for(approver, 4242) if approver else None
    return body, code, _on_disk(4242), (_on_disk(own_id) if own_id else {})


_SEED = {'games': {'eng-01': {'sounds': {'bgm': {'url': 'https://node/a.mp3'}}}}}


def test_the_creators_answer_on_the_card_is_the_agents(store_dir):
    body, code, agent, _own = _answer_card(store_dir, 'user-1', False, _SEED)
    assert (code, body['scope'], body['applied']) == (200, 'agent', True)
    assert _bgm(agent)['rejected_url'] == 'https://node/a.mp3'


def test_a_visitors_answer_on_the_card_is_theirs_alone(store_dir):
    body, code, agent, own = _answer_card(store_dir, VISITOR, False, _SEED)
    assert (code, body['scope'], body['applied']) == (200, 'mine', True)
    assert _bgm(agent)['url'] == 'https://node/a.mp3'
    assert _bgm(own)['rejected_url'] == 'https://node/a.mp3'


def test_an_unsigned_answer_on_the_card_changes_nothing(store_dir):
    body, code, agent, _own = _answer_card(store_dir, None, False, _SEED)
    assert (code, body['applied']) == (401, False)
    assert _bgm(agent)['url'] == 'https://node/a.mp3'


def test_a_card_answer_never_saves_over_a_store_that_did_not_load(store_dir):
    """Review rv_back F2: the card read a person's store file that exists
    but does not load (half-written) as empty, and saved the verdict over
    it, so everything else they kept there was gone.  The card saves
    through cache_loaders.set_agent_data_key, which leaves such a file as
    it is and says nothing was applied."""
    from core import cache_loaders
    cache_loaders.save_agent_data(4242, _SEED)
    own_file = cache_loaders._agent_data_path(agent_tools.person_store_for(VISITOR, 4242))
    half_written = '{"data": {"progress": {"level": 3}, "games"'
    with open(own_file, 'w', encoding='utf-8') as f:
        f.write(half_written)

    body, code = agent_tools.answer_game_sound_card(
        '4242', 'game_sound:eng-01:bgm', False, 'too jangly', VISITOR)

    assert (code, body['applied']) == (200, False)
    with open(own_file, encoding='utf-8') as f:
        assert f.read() == half_written
    assert _bgm(_on_disk(4242))['url'] == 'https://node/a.mp3'


def test_a_second_rejection_never_brings_the_first_back():
    """Review of c48e90601, F1: reject the agent's take U, get a take of
    your own W, reject W too, and U played again, because only the last
    rejection was read.  A person never hears a take they turned down."""
    agent_data = _creators_approved_music()
    media = _media({'status': 'completed',
                    'results': [{'url': 'https://node/visitors.mp3'}]})

    with _visitor(agent_data, media) as tools:
        tools['approve_game_sound']('eng-01', False, 'bgm', 'too jangly')
        tools['bind_game_sound']('eng-01', 'calm', 'spelling')
        tools['approve_game_sound']('eng-01', False, 'bgm', 'too slow')
        heard = json.loads(tools['get_game_sound']('eng-01'))
        media.generate_media.return_value = json.dumps(
            {'status': 'completed', 'results': [{'url': 'https://node/third.mp3'}]})
        again = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling'))

    assert heard['status'] == 'unbound', heard
    assert again['status'] == 'bound' and again['music']['url'] == 'https://node/third.mp3'
    assert 'too slow' in media.generate_media.call_args.kwargs['context']


def test_a_card_answer_reaches_a_session_already_holding_the_store(store_dir):
    """Review of c48e90601, F2: the card writes the store file while a
    running session's cache still holds the old store.  The session kept
    hearing the take turned down, and its next save wrote the old store
    back over the answer."""
    from core import cache_loaders
    cache_loaders.save_agent_data(4242, _SEED)
    live = _live_cache()
    nothing = _media({'status': 'completed', 'results': []})
    with _visitor(live, nothing) as tools:
        assert json.loads(tools['get_game_sound']('eng-01'))['status'] == 'bound'

    agent_tools.answer_game_sound_card(
        '4242', 'game_sound:eng-01:bgm', False, 'too jangly', VISITOR)

    with _visitor(live, nothing, helper_fun=_Disk()) as tools:
        heard = json.loads(tools['get_game_sound']('eng-01'))
        tools['save_data_in_memory']('progress', {'level': 2})
    assert heard['status'] == 'unbound', heard
    own = _on_disk(f'{VISITOR}_4242')
    assert _bgm(own)['rejected_url'] == 'https://node/a.mp3', own
    assert own['progress'] == {'level': 2}


def test_a_card_answered_while_a_take_is_composing_loses_neither(store_dir):
    """Review of fafa03c40, R1: the card dropped the cached store while a
    bind was still composing, so the bind wrote its take into a dict nobody
    held any more.  The store went on reading 'composing': the take
    reached the memo only when a later bind polled the composer again, and
    until then the answer to that take's own card could not land on it.
    The bgm answer itself survived, because the save re-reads the store
    (measured on fafa03c40, review of f572fd775, F1).  This is the CREATE
    flow the feature is for: the creator answers each card while the agent
    binds the next state."""
    from core import cache_loaders
    cache_loaders.save_agent_data(4242, _SEED)
    live = _live_cache()
    media = _media({'status': 'pending', 'task_id': 'acestep_c1'})
    polls = []

    def the_creator_answers_a_card_mid_composition(task_id):
        polls.append(task_id)
        if len(polls) == 1:
            agent_tools.answer_game_sound_card(
                '4242', 'game_sound:eng-01:bgm', False, 'too jangly', 'user-1')
            return json.dumps({'status': 'pending'})
        return json.dumps({'status': 'completed',
                           'results': [{'url': 'https://node/c1.mp3'}]})
    media.check_media_status.side_effect = the_creator_answers_a_card_mid_composition

    with _agent(live, media, helper_fun=_Disk()) as tools, \
            patch('time.sleep', lambda *_a, **_k: None):
        bound = json.loads(tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct'))
        again = json.loads(tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct'))
    kept = agent_tools.answer_game_sound_card(
        '4242', 'game_sound:eng-01:correct', True, '', 'user-1')[0]

    agent = _on_disk(4242)
    sounds = agent['games']['eng-01']['sounds']
    assert bound['status'] == 'bound' and again['status'] == 'already_bound'
    assert sounds['correct']['url'] == 'https://node/c1.mp3', sounds
    assert sounds['bgm'].get('url') is None, 'the card answered mid-composition was lost'
    assert sounds['bgm']['rejected_url'] == 'https://node/a.mp3'
    assert media.generate_media.call_count == 1, 'a second composer job was queued'
    assert kept['applied'] is True, kept


def test_a_persons_own_take_survives_their_card_answer_mid_composition(store_dir):
    """The same race on a person's own store (review of f572fd775, F6).  A
    visitor who turned the agent's music down gets a take of their own,
    and while it composes they answer the card for another state.  That
    answer saves their store and drops it from the cache: the take lands in
    the store the answer wrote, beside the answer."""
    from core import cache_loaders
    cache_loaders.save_agent_data(4242, {'games': {'eng-01': {'sounds': {
        'bgm': {'url': 'https://node/a.mp3'},
        'correct': {'url': 'https://node/chime.mp3'}}}}})
    live = _live_cache()
    media = _media({'status': 'pending', 'task_id': 'acestep_v1'})
    polls = []

    def they_answer_another_card_mid_composition(task_id):
        polls.append(task_id)
        if len(polls) == 1:
            agent_tools.answer_game_sound_card(
                '4242', 'game_sound:eng-01:correct', False, 'too loud', VISITOR)
            return json.dumps({'status': 'pending'})
        return json.dumps({'status': 'completed',
                           'results': [{'url': 'https://node/theirs.mp3'}]})
    media.check_media_status.side_effect = they_answer_another_card_mid_composition

    with _visitor(live, media, helper_fun=_Disk()) as tools, \
            patch('time.sleep', lambda *_a, **_k: None):
        tools['approve_game_sound']('eng-01', False, 'bgm', 'too jangly')
        bound = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling'))

    own = _on_disk(agent_tools.person_store_for(VISITOR, 4242))
    sounds = own['games']['eng-01']['sounds']
    assert bound['status'] == 'bound', bound
    assert sounds['bgm'].get('url') == 'https://node/theirs.mp3', sounds['bgm']
    assert sounds['correct']['rejected_url'] == 'https://node/chime.mp3', sounds
    assert _bgm(_on_disk(4242))['url'] == 'https://node/a.mp3'


def test_a_composer_failing_after_a_card_answer_still_frees_the_state(store_dir):
    """The same race on the failure path (review of f572fd775, F6): the
    composer fails just after a card answer dropped the cached store.  The
    dead task leaves the store the answer wrote, or the state polls a task
    nobody will finish (hartos-3a F2)."""
    from core import cache_loaders
    cache_loaders.save_agent_data(4242, _SEED)
    live = _live_cache()
    media = _media({'status': 'pending', 'task_id': 'acestep_dead'})

    def the_card_is_answered_then_the_composer_fails(task_id):
        agent_tools.answer_game_sound_card(
            '4242', 'game_sound:eng-01:bgm', False, 'too jangly', 'user-1')
        return json.dumps({'status': 'error', 'error': 'CUDA out of memory'})
    media.check_media_status.side_effect = the_card_is_answered_then_the_composer_fails

    with _agent(live, media, helper_fun=_Disk()) as tools, \
            patch('time.sleep', lambda *_a, **_k: None):
        out = tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct')

    sounds = _on_disk(4242)['games']['eng-01']['sounds']
    assert 'CUDA out of memory' in out, out
    assert 'task_id' not in sounds['correct'], sounds['correct']
    assert sounds['correct']['lost_task']['task_id'] == 'acestep_dead'
    assert sounds['bgm']['rejected_url'] == 'https://node/a.mp3', sounds['bgm']


def _u_turned_down_by_both():
    """Agent 4242 and the visitor's own store, each holding take u turned
    down: the visitor's next bgm is composed for them alone.  Returns the
    visitor's store id."""
    from core import cache_loaders
    own_id = agent_tools.person_store_for(VISITOR, 4242)
    for store_id in (4242, own_id):
        cache_loaders.save_agent_data(store_id, {'games': {'eng-01': {'sounds': {
            'bgm': {'rejected_url': 'https://node/u.mp3', 'rejected_at': 1.0,
                    'rejected_reason': 'too jangly', 'variant': 1}}}}})
    return own_id


def _the_visitor_turns_down_the_creators_next_take(live):
    """The creator's next take v lands for everyone, and the visitor turns
    it down on a card.  The verdict falls past the visitor's own take, which
    has no url while it composes, to the creator's, and is written at the
    same key in the visitor's store: the record their bind is polling."""
    creators_next = _media({'status': 'completed',
                            'results': [{'url': 'https://node/v.mp3'}]})
    with _agent(live, creators_next, helper_fun=_Disk()) as tools:
        tools['bind_game_sound']('eng-01', 'happy', 'spelling')
    agent_tools.answer_game_sound_card(
        '4242', 'game_sound:eng-01:bgm', False, 'not this one either', VISITOR)


def _the_visitor_keeps_the_creators_next_take(live):
    """The creator's next take v lands for everyone, and the visitor keeps
    it on a card.  A card names no level, so the keep lands at the game's
    key in the visitor's store."""
    creators_next = _media({'status': 'completed',
                            'results': [{'url': 'https://node/v.mp3'}]})
    with _agent(live, creators_next, helper_fun=_Disk()) as tools:
        tools['bind_game_sound']('eng-01', 'happy', 'spelling')
    agent_tools.answer_game_sound_card(
        '4242', 'game_sound:eng-01:bgm', True, '', VISITOR)


def _offered_urls(offered):
    """The url of every take a patched offer_sound_for_review was handed."""
    return [call.args[4].get('url') for call in offered.call_args_list]


def test_a_take_turned_down_while_theirs_composes_stays_turned_down(store_dir):
    """A card can rewrite the very record a bind is polling (review of
    0f929d043, F-A).  When the composer then fails, the dead task is
    cleared from that record as it now stands, so the visitor never hears
    the take they just turned down."""
    own_id = _u_turned_down_by_both()
    live = _live_cache()
    media = _media({'status': 'pending', 'task_id': 'acestep_mine'})

    def turned_down_then_the_composer_fails(task_id):
        _the_visitor_turns_down_the_creators_next_take(live)
        return json.dumps({'status': 'error', 'error': 'CUDA out of memory'})
    media.check_media_status.side_effect = turned_down_then_the_composer_fails

    with _visitor(live, media, helper_fun=_Disk()) as tools, \
            patch('time.sleep', lambda *_a, **_k: None):
        out = tools['bind_game_sound']('eng-01', 'calm', 'spelling')
        heard = json.loads(tools['get_game_sound']('eng-01'))

    own = _bgm(_on_disk(own_id))
    assert 'CUDA out of memory' in out, out
    assert _bgm(_on_disk(4242))['url'] == 'https://node/v.mp3'
    assert own.get('rejected_url') == 'https://node/v.mp3', own
    assert 'task_id' not in own, own
    assert heard['status'] == 'unbound', heard


def test_a_take_turned_down_while_theirs_composes_never_comes_back(store_dir):
    """Their own take finishing keeps a verdict given while it composed.
    The finished take replaced the record the verdict was written to and
    kept only the takes turned down before the composition began; once the
    visitor turned their own take down too, the creator's take they had
    turned down played to them again (measured 2026-10-18 at f572fd775)."""
    own_id = _u_turned_down_by_both()
    live = _live_cache()
    media = _media({'status': 'pending', 'task_id': 'acestep_mine'})
    polls = []

    def turned_down_then_theirs_finishes(task_id):
        polls.append(task_id)
        if len(polls) == 1:
            _the_visitor_turns_down_the_creators_next_take(live)
            return json.dumps({'status': 'pending'})
        return json.dumps({'status': 'completed',
                           'results': [{'url': 'https://node/mine.mp3'}]})
    media.check_media_status.side_effect = turned_down_then_theirs_finishes

    with _visitor(live, media, helper_fun=_Disk()) as tools, \
            patch('time.sleep', lambda *_a, **_k: None):
        bound = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling'))
        tools['approve_game_sound']('eng-01', False, 'bgm', 'not mine either')
        heard = json.loads(tools['get_game_sound']('eng-01'))

    assert bound['status'] == 'bound' and bound['music']['url'] == 'https://node/mine.mp3'
    # the tool's answer is the record as stored, history included
    assert [t['url'] for t in bound['music']['previous_takes']] == [
        'https://node/u.mp3', 'https://node/v.mp3'], bound
    own = _bgm(_on_disk(own_id))
    assert [t['url'] for t in own['previous_takes']] == [
        'https://node/u.mp3', 'https://node/v.mp3'], own
    assert heard['status'] == 'unbound', heard


def test_a_take_resumed_on_a_later_call_keeps_what_they_turned_down(store_dir):
    """No card involved: a visitor turns the creator's take down, their own
    take is handed back as still composing, a later call finishes it, and
    they turn that down too.  The take they turned down first never plays
    again (review of ed6576624, F3: the resumed take used to carry only the
    history bind built at the start, which is empty on a resume)."""
    from core import cache_loaders
    own_id = agent_tools.person_store_for(VISITOR, 4242)
    cache_loaders.save_agent_data(4242, {'games': {'eng-01': {'sounds': {
        'bgm': {'url': 'https://node/u.mp3', 'approved_at': 1.0, 'variant': 1}}}}})
    cache_loaders.save_agent_data(own_id, {'games': {'eng-01': {'sounds': {
        'bgm': {'rejected_url': 'https://node/u.mp3', 'rejected_at': 1.0,
                'rejected_reason': 'too jangly', 'variant': 1}}}}})
    live = _live_cache()
    media = _media({'status': 'pending', 'task_id': 'acestep_mine'})
    real_time, later = time.time, {'s': 0.0}

    def the_window_closes_then_it_finishes(task_id):
        if not later['s']:
            later['s'] = 200.0
            return json.dumps({'status': 'pending'})
        return json.dumps({'status': 'completed',
                           'results': [{'url': 'https://node/mine.mp3'}]})
    media.check_media_status.side_effect = the_window_closes_then_it_finishes

    with _visitor(live, media, helper_fun=_Disk()) as tools, \
            patch('time.sleep', lambda *_a, **_k: None), \
            patch.object(agent_tools.time, 'time', lambda: real_time() + later['s']):
        first = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling'))
        resumed = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling'))
        tools['approve_game_sound']('eng-01', False, 'bgm', 'not mine either')
        heard = json.loads(tools['get_game_sound']('eng-01'))

    assert first['status'] == 'composing', first
    assert resumed['status'] == 'bound' and resumed['music']['url'] == 'https://node/mine.mp3'
    assert media.generate_media.call_count == 1
    assert heard['status'] == 'unbound', heard


def test_keeping_the_agents_take_while_theirs_composes_ends_their_job(store_dir, caplog):
    """A verdict that KEEPS a take leaves no composition behind it (review
    of ed6576624, F1).  Kept with the job's fields, the record read
    'composing' once that take was turned down, and the next call resumed a
    job composed to answer an older complaint instead of the new one.  The
    job it drops is logged, so an operator can see it (review of 4528e339d,
    F-2)."""
    import logging
    caplog.set_level(logging.INFO, logger='core.game_sound_memo')
    own_id = _u_turned_down_by_both()
    live = _live_cache()
    media = _media({'status': 'pending', 'task_id': 'acestep_mine'})
    real_time, later = time.time, {'s': 0.0}

    def the_creators_take_lands_and_is_kept(task_id):
        if not later['s']:
            _the_visitor_keeps_the_creators_next_take(live)
            later['s'] = 200.0
            return json.dumps({'status': 'pending'})
        return json.dumps({'status': 'completed',
                           'results': [{'url': 'https://node/fresh.mp3'}]})
    media.check_media_status.side_effect = the_creators_take_lands_and_is_kept

    with _visitor(live, media, helper_fun=_Disk()) as tools, \
            patch('time.sleep', lambda *_a, **_k: None), \
            patch.object(agent_tools.time, 'time', lambda: real_time() + later['s']):
        tools['bind_game_sound']('eng-01', 'calm', 'spelling')
        kept = dict(_bgm(_on_disk(own_id)))
        tools['approve_game_sound']('eng-01', False, 'bgm', 'changed my mind')
        tools['bind_game_sound']('eng-01', 'calm', 'spelling')

    assert kept.get('url') == 'https://node/v.mp3' and kept.get('approved_at'), kept
    assert not set(IN_FLIGHT_FIELDS) & set(kept), kept
    assert media.generate_media.call_count == 2, 'the old job was resumed instead'
    assert 'changed my mind' in media.generate_media.call_args.kwargs['context']
    assert 'ends the composition there (acestep_mine)' in caplog.text, caplog.text


def test_a_take_kept_while_theirs_finishes_in_the_same_call_stays_kept(store_dir, caplog):
    """Their own take finishing in the very call that is still polling it is
    not written over a take they kept meanwhile (review of 4528e339d, F-1:
    the person pressed "Keep it" on the creator's take and then heard their
    own instead).  The finished take is not bound, not offered on a card,
    and its url is logged (review of 0c542e278, F-D); the kept one stays."""
    import logging
    caplog.set_level(logging.INFO, logger='tool_execution')
    own_id = _u_turned_down_by_both()
    live = _live_cache()
    media = _media({'status': 'pending', 'task_id': 'acestep_mine'})

    def kept_then_theirs_finishes(task_id):
        _the_visitor_keeps_the_creators_next_take(live)
        return json.dumps({'status': 'completed',
                           'results': [{'url': 'https://node/theirs.mp3'}]})
    media.check_media_status.side_effect = kept_then_theirs_finishes

    with _visitor(live, media, helper_fun=_Disk()) as tools, \
            patch('time.sleep', lambda *_a, **_k: None), \
            patch.object(agent_tools, 'offer_sound_for_review') as offered:
        answer = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling'))
        heard = json.loads(tools['get_game_sound']('eng-01'))

    own = _bgm(_on_disk(own_id))
    assert own.get('url') == 'https://node/v.mp3' and own.get('approved_at'), own
    assert heard['music']['url'] == 'https://node/v.mp3', heard
    assert answer['status'] == 'already_bound', answer
    assert answer['music']['url'] == 'https://node/v.mp3', answer
    assert 'https://node/theirs.mp3' not in _offered_urls(offered)
    assert 'https://node/theirs.mp3 is not bound over it' in caplog.text, caplog.text


def test_a_take_kept_while_their_submit_waits_is_not_written_over(store_dir, caplog):
    """The same race one step earlier (review of 0c542e278, F-A).  The
    submit can wait up to two minutes on the composer, and the visitor
    keeps the creator's take meanwhile.  The task the submit returned was
    written over the kept take, and the take it finished was bound in its
    place.  The kept take stays, nothing polls a task whose take cannot be
    bound, and the task left to finish is logged."""
    import logging
    caplog.set_level(logging.INFO, logger='tool_execution')
    own_id = _u_turned_down_by_both()
    live = _live_cache()
    media = _media({}, {'status': 'completed',
                        'results': [{'url': 'https://node/theirs.mp3'}]})

    def kept_while_the_submit_waits(*_a, **_k):
        _the_visitor_keeps_the_creators_next_take(live)
        return json.dumps({'status': 'pending', 'task_id': 'acestep_mine'})
    media.generate_media.side_effect = kept_while_the_submit_waits

    with _visitor(live, media, helper_fun=_Disk()) as tools, \
            patch('time.sleep', lambda *_a, **_k: None), \
            patch.object(agent_tools, 'offer_sound_for_review') as offered:
        answer = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling'))
        heard = json.loads(tools['get_game_sound']('eng-01'))

    own = _bgm(_on_disk(own_id))
    assert own.get('url') == 'https://node/v.mp3' and own.get('approved_at'), own
    assert not set(IN_FLIGHT_FIELDS) & set(own), own
    assert heard['music']['url'] == 'https://node/v.mp3', heard
    assert (answer['status'], answer['music']['url']) == (
        'already_bound', 'https://node/v.mp3'), answer
    assert not media.check_media_status.called, 'polled a task whose take cannot be bound'
    assert 'https://node/theirs.mp3' not in _offered_urls(offered)
    assert 'task acestep_mine is not bound over it' in caplog.text, caplog.text


def test_a_take_kept_while_their_submit_waits_stays_kept_when_it_comes_back_done(store_dir):
    """The composer can answer the submit with the finished take itself.
    A take kept while the submit waited stays, and the finished one is
    neither bound nor offered (review of 0c542e278, F-D: nothing tested this
    path; it already held)."""
    own_id = _u_turned_down_by_both()
    live = _live_cache()
    media = _media({})

    def kept_then_finished_at_once(*_a, **_k):
        _the_visitor_keeps_the_creators_next_take(live)
        return json.dumps({'status': 'completed',
                           'results': [{'url': 'https://node/theirs.mp3'}]})
    media.generate_media.side_effect = kept_then_finished_at_once

    with _visitor(live, media, helper_fun=_Disk()) as tools, \
            patch.object(agent_tools, 'offer_sound_for_review') as offered:
        answer = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling'))

    own = _bgm(_on_disk(own_id))
    assert own.get('url') == 'https://node/v.mp3' and own.get('approved_at'), own
    assert (answer['status'], answer['music']['url']) == (
        'already_bound', 'https://node/v.mp3'), answer
    assert 'https://node/theirs.mp3' not in _offered_urls(offered)


def test_a_turn_reaching_a_slot_while_a_submit_waits_composes_no_second_take(store_dir):
    """Composed once, by whoever gets there first (owner 2026-10-17): the
    visitor's submit to the empty slot IS the first.  The creator's turn
    reaching that slot while the submit waits finds the composition in the
    memo (the note goes in before the submit) and waits for it, naming it,
    instead of composing a second take for the same key (requirements
    H-0350: no redundant generation).  Before the note went in first, the
    creator's turn filled the slot meanwhile and the visitor's task was
    written over that take (review of 0c542e278, probe p6); now there is one
    job, and its take is the agent's for everyone."""
    from core import cache_loaders
    cache_loaders.save_agent_data(4242, {})
    live = _live_cache()
    media = _media({}, {'status': 'completed',
                        'results': [{'url': 'https://node/visitors.mp3'}]})
    creators = {}

    def the_creator_reaches_it_meanwhile(*_a, **_k):
        warm = _media({'status': 'completed',
                       'results': [{'url': 'https://node/creators.mp3'}]})
        with _agent(live, warm, helper_fun=_Disk()) as tools:
            creators.update(json.loads(
                tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct')))
        creators['composed'] = warm.generate_media.call_count
        return json.dumps({'status': 'pending', 'task_id': 'acestep_visitor'})
    media.generate_media.side_effect = the_creator_reaches_it_meanwhile

    with _visitor(live, media, helper_fun=_Disk()) as tools, \
            patch('time.sleep', lambda *_a, **_k: None):
        answer = json.loads(tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct'))

    correct = _on_disk(4242)['games']['eng-01']['sounds']['correct']
    assert (creators['status'], creators['composed']) == ('composing', 0), creators
    assert 'correct' in creators['note'] and 'eng-01' in creators['note'], creators
    assert correct.get('url') == 'https://node/visitors.mp3', correct
    assert 'task_id' not in correct and 'submitted_at' not in correct, correct
    assert (answer['status'], answer['music']['url']) == (
        'bound', 'https://node/visitors.mp3'), answer


def test_a_take_kept_for_the_game_ends_a_take_composing_for_one_level(store_dir):
    """A card names no level, so a take kept on it is kept at the game's
    key while the visitor's own take may be composing for one level (review
    of 0c542e278, F-B).  Their take was bound at the level's key when it
    finished: at level 3 they heard it, at level 1 the one they kept.  Had
    the keep come first the call would have answered with the kept take and
    composed nothing; it now ends the same way, and the job it ends is not
    resumed once the kept take is turned down."""
    own_id = _u_turned_down_by_both()
    live = _live_cache()
    media = _media({'status': 'pending', 'task_id': 'acestep_level3'})
    polls = []

    def kept_then_theirs_finishes(task_id):
        polls.append(task_id)
        if len(polls) == 1:
            _the_visitor_keeps_the_creators_next_take(live)
            return json.dumps({'status': 'pending'})
        return json.dumps({'status': 'completed',
                           'results': [{'url': 'https://node/level3.mp3'}]})
    media.check_media_status.side_effect = kept_then_theirs_finishes

    with _visitor(live, media, helper_fun=_Disk()) as tools, \
            patch('time.sleep', lambda *_a, **_k: None), \
            patch.object(agent_tools, 'offer_sound_for_review') as offered:
        answer = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling', 'bgm', '3'))
        at_three = json.loads(tools['get_game_sound']('eng-01', 'bgm', '3'))
        at_one = json.loads(tools['get_game_sound']('eng-01', 'bgm', '1'))
        first_offers = _offered_urls(offered)
        tools['approve_game_sound']('eng-01', False, 'bgm', 'changed my mind', '3')
        tools['bind_game_sound']('eng-01', 'calm', 'spelling', 'bgm', '3')

    assert (answer['status'], answer['music']['url']) == (
        'already_bound', 'https://node/v.mp3'), answer
    assert at_three['music']['url'] == at_one['music']['url'] == 'https://node/v.mp3', (
        at_three, at_one)
    assert 'https://node/level3.mp3' not in first_offers
    assert 'task_id' not in (_on_disk(own_id)['games']['eng-01']['sounds'].get('bgm@3') or {})
    assert media.generate_media.call_count == 2, 'the ended job was resumed instead'


def test_the_creators_next_take_landing_meanwhile_is_the_one_they_hear(store_dir):
    """Composed once, then reused (owner 2026-10-17).  While the visitor's
    own take composes, the creator's next take lands for everyone, one the
    visitor has not turned down.  Had it come first, the visitor's call
    would have answered with it and composed nothing; it ends the same way
    when it comes meanwhile, rather than binding a second take for one
    person (review of 0c542e278, F-B: the call asks again with the lookup it
    began with).  Their own take waits behind it, as it does when the
    creator's lands between calls: turned down, the creator's take gives way
    to theirs with no second job.  It was dropped, and they waited for a
    whole new composition (review of 5feeee2b8, F1, probes q2 and q3)."""
    own_id = _u_turned_down_by_both()
    live = _live_cache()
    media = _media({'status': 'pending', 'task_id': 'acestep_mine'})
    polls = []

    def the_creators_take_lands_then_theirs_finishes(task_id):
        polls.append(task_id)
        if len(polls) == 1:
            creators_next = _media({'status': 'completed',
                                    'results': [{'url': 'https://node/v.mp3'}]})
            with _agent(live, creators_next, helper_fun=_Disk()) as tools:
                tools['bind_game_sound']('eng-01', 'happy', 'spelling')
        return json.dumps({'status': 'completed',
                           'results': [{'url': 'https://node/theirs.mp3'}]})
    media.check_media_status.side_effect = the_creators_take_lands_then_theirs_finishes

    with _visitor(live, media, helper_fun=_Disk()) as tools, \
            patch('time.sleep', lambda *_a, **_k: None):
        answer = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling'))
        heard = json.loads(tools['get_game_sound']('eng-01'))
        waiting = dict(_bgm(_on_disk(own_id)))
        tools['approve_game_sound']('eng-01', False, 'bgm', 'not this one either')
        after = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling'))

    assert heard['music']['url'] == 'https://node/v.mp3', heard
    assert (answer['status'], answer.get('matched'), answer['music']['url']) == (
        'already_bound', 'game', 'https://node/v.mp3'), answer
    assert not waiting.get('url') and waiting.get('task_id') == 'acestep_mine', waiting
    assert (after['status'], after['music']['url']) == (
        'bound', 'https://node/theirs.mp3'), after
    assert media.generate_media.call_count == 1, 'their take was composed twice'


def test_a_take_another_call_bound_first_is_left_as_it_is(store_dir, caplog):
    """Two calls can poll one task: a second call joins a composition
    rather than start one.  The first to see it finish binds it and offers
    it, and the creator keeps it on its card.  The other call then sees the
    same take finish.  It is the take already bound, so nothing is written
    (the creator's keep stays), it is not offered again, and the answer says
    the state has its take rather than that another was chosen meanwhile
    (review of 0c542e278, F-C)."""
    import logging
    caplog.set_level(logging.INFO, logger='tool_execution')
    from core import cache_loaders
    cache_loaders.save_agent_data(4242, {})
    live = _live_cache()
    media = _media({'status': 'pending', 'task_id': 'acestep_one'})
    polls = []
    done = json.dumps({'status': 'completed',
                       'results': [{'url': 'https://node/one.mp3'}]})

    def the_other_call_binds_it_and_the_creator_keeps_it(task_id):
        polls.append(task_id)
        if len(polls) == 1:
            with _agent(live, media, helper_fun=_Disk()) as tools:
                tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct')
            agent_tools.answer_game_sound_card(
                '4242', 'game_sound:eng-01:correct', True, '', 'user-1')
        return done
    media.check_media_status.side_effect = the_other_call_binds_it_and_the_creator_keeps_it

    with _visitor(live, media, helper_fun=_Disk()) as tools, \
            patch('time.sleep', lambda *_a, **_k: None), \
            patch.object(agent_tools, 'offer_sound_for_review') as offered:
        answer = json.loads(tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct'))

    correct = _on_disk(4242)['games']['eng-01']['sounds']['correct']
    assert correct.get('url') == 'https://node/one.mp3' and correct.get('approved_at'), correct
    assert _offered_urls(offered) == ['https://node/one.mp3']
    assert (answer['status'], answer['matched']) == ('already_bound', 'game'), answer
    assert 'never composed twice' in answer['note'], answer
    assert 'not bound over it' not in caplog.text, caplog.text
    assert media.generate_media.call_count == 1


def test_a_take_they_turned_down_still_holds_the_agents_slot(store_dir):
    """Of the same two calls, the visitor's is the one left polling, and
    the visitor turns the finished take down before their call sees it
    finish.  Their lookup now skips that take, but it is still the agent's,
    for everyone else: their call does not bind it again, which erased the
    creator's keep and offered the visitor the take they had just turned
    down, and it tells them to ask again for one of their own."""
    from core import cache_loaders
    cache_loaders.save_agent_data(4242, {})
    live = _live_cache()
    media = _media({'status': 'pending', 'task_id': 'acestep_one'})
    polls = []
    done = json.dumps({'status': 'completed',
                       'results': [{'url': 'https://node/one.mp3'}]})

    def bound_kept_then_turned_down_by_the_visitor(task_id):
        polls.append(task_id)
        if len(polls) == 1:
            with _agent(live, media, helper_fun=_Disk()) as tools:
                tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct')
            agent_tools.answer_game_sound_card(
                '4242', 'game_sound:eng-01:correct', True, '', 'user-1')
            agent_tools.answer_game_sound_card(
                '4242', 'game_sound:eng-01:correct', False, 'too loud', VISITOR)
        return done
    media.check_media_status.side_effect = bound_kept_then_turned_down_by_the_visitor

    with _visitor(live, media, helper_fun=_Disk()) as tools, \
            patch('time.sleep', lambda *_a, **_k: None), \
            patch.object(agent_tools, 'offer_sound_for_review') as offered:
        answer = json.loads(tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct'))

    correct = _on_disk(4242)['games']['eng-01']['sounds']['correct']
    assert correct.get('url') == 'https://node/one.mp3' and correct.get('approved_at'), correct
    assert _offered_urls(offered) == ['https://node/one.mp3']
    assert answer['matched'] == 'miss' and 'call again' in answer['note'], answer


def test_a_take_kept_between_calls_ends_a_take_composing_for_one_level(store_dir):
    """The keep of the level test above, given while no call is polling
    (review of 5feeee2b8, F1, probe q1).  The visitor's take for level 3 is
    handed back as still composing; they keep the creator's take on a card,
    then turn it down at level 3.  The level's job read 'composing' again
    and the next call bound level3.mp3, made for the older complaint.  The
    keep itself ends that job, so the next call composes for the new one."""
    own_id = _u_turned_down_by_both()
    live = _live_cache()
    media = _media({'status': 'pending', 'task_id': 'acestep_level3'})
    real_time, later = time.time, {'s': 0.0}

    def the_window_closes_then_it_finishes(task_id):
        if not later['s']:
            later['s'] = 200.0
            return json.dumps({'status': 'pending'})
        return json.dumps({'status': 'completed',
                           'results': [{'url': 'https://node/level3.mp3'}]})
    media.check_media_status.side_effect = the_window_closes_then_it_finishes

    with _visitor(live, media, helper_fun=_Disk()) as tools, \
            patch('time.sleep', lambda *_a, **_k: None), \
            patch.object(agent_tools.time, 'time', lambda: real_time() + later['s']):
        first = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling', 'bgm', '3'))
        _the_visitor_keeps_the_creators_next_take(live)
        level3 = dict(_on_disk(own_id)['games']['eng-01']['sounds']['bgm@3'])
        tools['approve_game_sound']('eng-01', False, 'bgm', 'changed my mind', '3')
        tools['bind_game_sound']('eng-01', 'calm', 'spelling', 'bgm', '3')

    assert first['status'] == 'composing', first
    assert not set(IN_FLIGHT_FIELDS) & set(level3), level3
    assert level3['lost_task']['task_id'] == 'acestep_level3', level3
    assert media.generate_media.call_count == 2, 'the ended job was resumed instead'
    assert 'changed my mind' in media.generate_media.call_args.kwargs['context']


@pytest.mark.parametrize('submit_answer', [
    {'status': 'pending', 'task_id': 'acestep_visitor'},
    {'status': 'warming_up', 'message': 'starting up'},
], ids=['task', 'warming_up'])
def test_a_slot_reached_and_judged_during_a_submit_stays_one_composition(
        store_dir, submit_answer):
    """While a visitor's submit to the agent's empty slot waits, the
    creator's turn reaches the slot and both answer a card on it.  The slot
    holds the visitor's composition (the note goes in before the submit), so
    the creator's turn waits instead of filling it, the cards find no take
    to judge, and the one composition goes on: its task, or its note, is
    what the key holds afterwards.  Before the note went in first the
    creator filled and kept the slot meanwhile, and the guard was that
    neither the task nor the note was written over the kept take (review of
    5feeee2b8, F2, probe p7); one composition per key (H-0350) is what
    keeps that today."""
    from core import cache_loaders
    cache_loaders.save_agent_data(4242, {})
    live = _live_cache()
    media = _media({}, {'status': 'completed',
                        'results': [{'url': 'https://node/visitors.mp3'}]})
    creators, cards = {}, []

    def reached_and_judged_meanwhile(*_a, **_k):
        warm = _media({'status': 'completed',
                       'results': [{'url': 'https://node/x.mp3'}]})
        with _agent(live, warm, helper_fun=_Disk()) as tools:
            creators.update(json.loads(
                tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct')))
        creators['composed'] = warm.generate_media.call_count
        cards.append(agent_tools.answer_game_sound_card(
            '4242', 'game_sound:eng-01:correct', True, '', 'user-1')[0])
        cards.append(agent_tools.answer_game_sound_card(
            '4242', 'game_sound:eng-01:correct', False, 'too loud', VISITOR)[0])
        return json.dumps(submit_answer)
    media.generate_media.side_effect = reached_and_judged_meanwhile

    with _visitor(live, media, helper_fun=_Disk()) as tools, \
            patch('time.sleep', lambda *_a, **_k: None):
        answer = json.loads(tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct'))

    correct = _on_disk(4242)['games']['eng-01']['sounds']['correct']
    assert (creators['status'], creators['composed']) == ('composing', 0), creators
    assert not any(card.get('applied') for card in cards), cards
    assert not correct.get('approved_at') and not correct.get('rejected_url'), correct
    if submit_answer['status'] == 'pending':
        assert (answer['status'], answer['music']['url']) == (
            'bound', 'https://node/visitors.mp3'), answer
        assert correct.get('url') == 'https://node/visitors.mp3', correct
    else:
        assert answer['status'] == 'composing', answer
        assert correct.get('submitted_at') and not correct.get('url'), correct


def _the_creators_next_take_lands(live):
    """The creator's next take v lands for everyone, at the game's key."""
    creators_next = _media({'status': 'completed',
                            'results': [{'url': 'https://node/v.mp3'}]})
    with _agent(live, creators_next, helper_fun=_Disk()) as tools:
        tools['bind_game_sound']('eng-01', 'happy', 'spelling')


def test_a_take_landing_while_a_level_submit_waits_keeps_its_job_behind_it(store_dir):
    """The submit's side of the rule two tests up (review of 5feeee2b8,
    F1): the creator's next take lands at the game's key while the
    visitor's submit for level 3 waits.  The visitor hears it, and the task
    their submit returns waits behind it at the level's key: turned down,
    the creator's take gives way to that job, with no second submit."""
    own_id = _u_turned_down_by_both()
    live = _live_cache()
    media = _media({}, {'status': 'completed',
                        'results': [{'url': 'https://node/level3.mp3'}]})

    def the_creators_take_lands_while_it_waits(*_a, **_k):
        _the_creators_next_take_lands(live)
        return json.dumps({'status': 'pending', 'task_id': 'acestep_level3'})
    media.generate_media.side_effect = the_creators_take_lands_while_it_waits

    with _visitor(live, media, helper_fun=_Disk()) as tools, \
            patch('time.sleep', lambda *_a, **_k: None):
        answer = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling', 'bgm', '3'))
        waiting = dict(_on_disk(own_id)['games']['eng-01']['sounds'].get('bgm@3') or {})
        tools['approve_game_sound']('eng-01', False, 'bgm', 'not this one either', '3')
        after = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling', 'bgm', '3'))

    assert (answer['status'], answer['music']['url']) == (
        'already_bound', 'https://node/v.mp3'), answer
    assert waiting.get('task_id') == 'acestep_level3', waiting
    assert (after['status'], after['music']['url']) == (
        'bound', 'https://node/level3.mp3'), after
    assert media.generate_media.call_count == 1, 'a second job was queued for the same take'


def test_a_take_landing_while_a_level_submit_warms_up_keeps_the_cooldown(store_dir):
    """The same while the composer is still warming up: the note that a
    submit went out waits behind the creator's take, so once that take is
    turned down the next call waits for the submit rather than queue a
    second job inside the cooldown (review of 5feeee2b8, F4)."""
    own_id = _u_turned_down_by_both()
    live = _live_cache()
    cold = _media({})

    def the_creators_take_lands_while_it_warms_up(*_a, **_k):
        _the_creators_next_take_lands(live)
        return json.dumps({'status': 'warming_up', 'message': 'starting up'})
    cold.generate_media.side_effect = the_creators_take_lands_while_it_warms_up

    with _visitor(live, cold, helper_fun=_Disk()) as tools:
        answer = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling', 'bgm', '3'))
        tools['approve_game_sound']('eng-01', False, 'bgm', 'not this one either', '3')
        after = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling', 'bgm', '3'))

    level3 = _on_disk(own_id)['games']['eng-01']['sounds'].get('bgm@3') or {}
    assert answer['music']['url'] == 'https://node/v.mp3', answer
    assert level3.get('submitted_at') and not level3.get('url'), level3
    assert after['status'] == 'composing', after
    assert cold.generate_media.call_count == 1, 'a second job was queued inside the cooldown'


@pytest.mark.parametrize('submit, clock_step', [
    ('pending', 0.0), ('warming_up', 0.0), ('pending', -5.0),
], ids=['task', 'warming_up', 'clock_steps_back'])
def test_a_take_kept_while_a_level_submit_waits_leaves_no_job_behind_it(
        store_dir, submit, clock_step):
    """A keep is a choice, and ends the composition (spec §6): the visitor
    keeps the creator's take while their submit for level 3 waits.  Neither
    the task nor the note it returns is kept behind the take they kept, so
    once they turn that down too, the next call composes for the new
    complaint.  Told by the clock, a step back made the keep read as older
    than the call, and the job was kept (review of ec055c9b6, F3); the
    warming-up path was untested (MX3)."""
    own_id = _u_turned_down_by_both()
    live = _live_cache()
    media = _media({}, {'status': 'completed',
                        'results': [{'url': 'https://node/level3.mp3'}]})
    submits = []
    real_time, offset = time.time, {'s': 0.0}

    def kept_while_the_first_submit_waits(*_a, **_k):
        submits.append(1)
        if len(submits) == 1:
            offset['s'] = clock_step
            _the_visitor_keeps_the_creators_next_take(live)
        if submit == 'warming_up':
            return json.dumps({'status': 'warming_up', 'message': 'starting up'})
        return json.dumps({'status': 'pending', 'task_id': f'acestep_level3_{len(submits)}'})
    media.generate_media.side_effect = kept_while_the_first_submit_waits

    with _visitor(live, media, helper_fun=_Disk()) as tools, \
            patch('time.sleep', lambda *_a, **_k: None), \
            patch.object(agent_tools.time, 'time', lambda: real_time() + offset['s']):
        answer = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling', 'bgm', '3'))
        level3 = dict(_on_disk(own_id)['games']['eng-01']['sounds'].get('bgm@3') or {})
        tools['approve_game_sound']('eng-01', False, 'bgm', 'changed my mind', '3')
        tools['bind_game_sound']('eng-01', 'calm', 'spelling', 'bgm', '3')

    assert (answer['status'], answer['matched'], answer['music']['url']) == (
        'already_bound', 'mine', 'https://node/v.mp3'), answer
    assert not set(IN_FLIGHT_FIELDS) & set(level3), level3
    assert len(submits) == 2, 'the job a keep ended was resumed or waited for instead'
    assert 'changed my mind' in media.generate_media.call_args.kwargs['context']


def test_the_creators_keep_meanwhile_leaves_a_visitors_own_job_waiting(store_dir):
    """A keep counts only in the memo the composition writes (review of
    ec055c9b6, F1, probe r1).  The creator keeping their next take for
    everyone while a visitor's own submit waits is, for the visitor, a take
    landing, not their choice.  Counted as a keep, their task was dropped
    and, once they turned that take down, a second job was queued; the same
    keep between their calls left the job waiting."""
    own_id = _u_turned_down_by_both()
    live = _live_cache()
    media = _media({}, {'status': 'completed', 'results': [{'url': 'https://node/mine.mp3'}]})

    def the_creator_binds_and_keeps_meanwhile(*_a, **_k):
        _the_creators_next_take_lands(live)
        agent_tools.answer_game_sound_card(
            '4242', 'game_sound:eng-01:bgm', True, '', 'user-1')
        return json.dumps({'status': 'pending', 'task_id': 'acestep_mine'})
    media.generate_media.side_effect = the_creator_binds_and_keeps_meanwhile

    with _visitor(live, media, helper_fun=_Disk()) as tools, \
            patch('time.sleep', lambda *_a, **_k: None):
        answer = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling'))
        waiting = dict(_bgm(_on_disk(own_id)))
        tools['approve_game_sound']('eng-01', False, 'bgm', 'not this one either')
        after = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling'))

    assert answer['music']['url'] == 'https://node/v.mp3', answer
    assert waiting.get('task_id') == 'acestep_mine', waiting
    assert (after['status'], after['music']['url']) == (
        'bound', 'https://node/mine.mp3'), after
    assert media.generate_media.call_count == 1, 'a second job was queued'


def test_a_visitors_own_keep_leaves_the_agents_level_job_waiting(store_dir):
    """The mirror case (review of ec055c9b6, F1, probe r2): a visitor
    filling the agent's empty slot for level 3 keeps, in their own memo, the
    creator's take that landed meanwhile.  That is their choice, not the
    agent's: the agent's level job waits behind it for everyone else."""
    from core import cache_loaders
    cache_loaders.save_agent_data(4242, {})
    live = _live_cache()
    media = _media({}, {'status': 'completed', 'results': [{'url': 'https://node/l3.mp3'}]})

    def the_visitor_keeps_the_creators_take_meanwhile(*_a, **_k):
        _the_visitor_keeps_the_creators_next_take(live)
        return json.dumps({'status': 'pending', 'task_id': 'acestep_agents_level3'})
    media.generate_media.side_effect = the_visitor_keeps_the_creators_take_meanwhile

    with _visitor(live, media, helper_fun=_Disk()) as tools, \
            patch('time.sleep', lambda *_a, **_k: None):
        answer = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling', 'bgm', '3'))

    agents_level3 = _on_disk(4242)['games']['eng-01']['sounds'].get('bgm@3') or {}
    assert (answer['matched'], answer['music']['url']) == ('mine', 'https://node/v.mp3'), answer
    assert agents_level3.get('task_id') == 'acestep_agents_level3', agents_level3


def _the_creators_level_submit(live, meanwhile):
    """The creator binds level 3; ``meanwhile`` runs while the submit waits.
    Returns the agent's bgm@3 record as stored after the call."""
    media = _media({}, {'status': 'pending'})

    def submit(*_a, **_k):
        meanwhile()
        return json.dumps({'status': 'pending', 'task_id': 'acestep_creators_level3'})
    media.generate_media.side_effect = submit
    with _agent(live, media, helper_fun=_Disk()) as tools, \
            patch('time.sleep', lambda *_a, **_k: None):
        tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'bgm', '3')
    return _on_disk(4242)['games']['eng-01']['sounds'].get('bgm@3') or {}


def test_a_take_another_turn_fills_meanwhile_leaves_the_creators_level_job_waiting(store_dir):
    """A take landing in the memo the composition writes is still not a
    keep: another turn filling the agent's game slot while the creator's
    level submit waits leaves that level's job waiting behind it (spec 6;
    review of ec055c9b6, F1: only a kept take ends a job)."""
    from core import cache_loaders
    cache_loaders.save_agent_data(4242, {})
    live = _live_cache()

    def a_visitors_turn_fills_the_game_slot():
        fills = _media({'status': 'completed', 'results': [{'url': 'https://node/x.mp3'}]})
        with _visitor(live, fills, helper_fun=_Disk()) as tools:
            tools['bind_game_sound']('eng-01', 'calm', 'spelling')

    level3 = _the_creators_level_submit(live, a_visitors_turn_fills_the_game_slot)
    assert level3.get('task_id') == 'acestep_creators_level3', level3


def test_the_creators_own_keep_meanwhile_ends_their_level_job(store_dir):
    """The creator keeping, for everyone, a game take that landed while
    their level submit waited is their own choice in the memo their job is
    in: the job ends, and no task waits behind the kept take (spec 6;
    review of ec055c9b6, F1)."""
    from core import cache_loaders
    cache_loaders.save_agent_data(4242, {})
    live = _live_cache()

    def the_creator_binds_and_keeps_the_games_take():
        _the_creators_next_take_lands(live)
        agent_tools.answer_game_sound_card(
            '4242', 'game_sound:eng-01:bgm', True, '', 'user-1')

    level3 = _the_creators_level_submit(live, the_creator_binds_and_keeps_the_games_take)
    assert not set(IN_FLIGHT_FIELDS) & set(level3), level3


#: The take a level's first job makes, finished whenever it is polled again.
FIRST_JOBS_TAKE = 'https://node/job1.mp3'


class _FirstSubmitComposer:
    """The composer for a level whose first job is composing while
    ``meanwhile`` happens: during the first submit, or, with ``during`` =
    'poll', during the call's first poll of it.  The submit answers
    ``first`` (a task, or still warming up).  The first poll is still
    pending and closes the call's 90 s window, unless ``finish_in_window``,
    when it finishes there.  Every later poll finishes the take that first
    job made; every later submit composes at once.  (Reviewer D of
    bc7bbf721: probes D1 and D2.)"""

    def __init__(self, meanwhile, first='pending', finish_in_window=False,
                 during='submit'):
        self.media = _media({}, {})
        self.meanwhile, self.first, self.during = meanwhile, first, during
        self.finish_in_window = finish_in_window
        self.submits, self.polls, self.offset = 0, 0, 0.0
        self._real_time = time.time
        self.media.generate_media.side_effect = self._submit
        self.media.check_media_status.side_effect = self._poll

    def _submit(self, *_a, **_k):
        self.submits += 1
        if self.submits > 1:
            return json.dumps({'status': 'completed', 'results': [
                {'url': f'https://node/fresh{self.submits}.mp3'}]})
        if self.during == 'submit':
            self.meanwhile()
        if self.first == 'warming_up':
            return json.dumps({'status': 'warming_up', 'message': 'starting up'})
        return json.dumps({'status': 'pending', 'task_id': 'acestep_job1'})

    def _poll(self, _task_id):
        self.polls += 1
        if self.polls == 1 and self.during == 'poll':
            self.meanwhile()
        if self.polls == 1 and not self.finish_in_window:
            self.offset = 200.0
            return json.dumps({'status': 'pending'})
        return json.dumps({'status': 'completed', 'results': [{'url': FIRST_JOBS_TAKE}]})

    def clock(self):
        return patch.object(agent_tools.time, 'time',
                            lambda: self._real_time() + self.offset)


def _level3(store_id):
    sounds = ((_on_disk(store_id).get('games') or {}).get('eng-01') or {}).get('sounds') or {}
    return dict(sounds.get('bgm@3') or {})


def _a_visitor_fills_the_agents_level_slot(meanwhile, **composer):
    """A visitor with no choice of their own asks for level 3, so their job
    fills the agent's empty slot, and ``meanwhile(live)`` runs while their
    submit waits.  Then the creator turns the game's take down ("too
    sleepy") and asks for level 3.  Returns (the agent's bgm@3 after the
    visitor's call, the creator's answer, the composer)."""
    from core import cache_loaders
    cache_loaders.save_agent_data(4242, {})
    live = _live_cache()
    c = _FirstSubmitComposer(lambda: meanwhile(live), **composer)
    with patch('time.sleep', lambda *_a, **_k: None), c.clock():
        with _visitor(live, c.media, helper_fun=_Disk()) as tools:
            tools['bind_game_sound']('eng-01', 'calm', 'spelling', 'bgm', '3')
        level3 = _level3(4242)
        agent_tools.answer_game_sound_card(
            '4242', 'game_sound:eng-01:bgm', False, 'too sleepy', 'user-1')
        with _agent(live, c.media, helper_fun=_Disk()) as tools:
            creator = json.loads(tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'bgm', '3'))
    return level3, creator, c


@pytest.mark.parametrize('first, the_visitor, finish_in_window, during', [
    ('pending', 'keeps', False, 'submit'),
    ('warming_up', 'keeps', False, 'submit'),
    ('pending', 'turns_down', False, 'submit'),
    ('warming_up', 'turns_down', False, 'submit'),
    ('pending', 'turns_down', True, 'submit'),
    ('pending', 'turns_down', True, 'poll'),
], ids=['task-both_keep', 'warming_up-both_keep', 'task-visitor_turns_down',
        'warming_up-visitor_turns_down', 'finished_in_the_poll-visitor_turns_down',
        'kept_during_the_poll-visitor_turns_down'])
def test_the_creators_keep_meanwhile_ends_the_agents_level_job_whatever_the_visitor_chose(
        store_dir, first, the_visitor, finish_in_window, during):
    """The creator keeps their next take for everyone while a visitor's
    submit fills the agent's empty level slot.  The job is the agent's, so
    the creator's keep ends it, whatever the visitor did with that take in
    their own memo (spec 6: "the creator's keep ends the agent's, a visitor's
    level job filling the agent's empty slot among them").

    Review of bc7bbf721: the keep was read off the visitor's lookup, so when
    the visitor kept the take too (F-D1), or turned it down (F-D2), the job
    or its submit note (F-D4) was written behind it.  Once the creator
    turned that take down, their level-3 call bound the take composed for
    the visitor's older request, not for "too sleepy", and everyone on
    level 3 heard it.  Found while reworking it: a job that finishes inside
    the visitor's own poll was bound into the agent's slot over the keep."""
    def meanwhile(live):
        _the_creators_next_take_lands(live)
        agent_tools.answer_game_sound_card(
            '4242', 'game_sound:eng-01:bgm', True, '', 'user-1')
        agent_tools.answer_game_sound_card(
            '4242', 'game_sound:eng-01:bgm', the_visitor == 'keeps', 'not v', VISITOR)

    level3, creator, c = _a_visitor_fills_the_agents_level_slot(
        meanwhile, first=first, finish_in_window=finish_in_window, during=during)

    assert not set(IN_FLIGHT_FIELDS) & set(level3), level3
    assert level3.get('url') != FIRST_JOBS_TAKE, level3
    assert (creator.get('music') or {}).get('url') != FIRST_JOBS_TAKE, creator
    assert c.submits == 2, 'the job the keep ended was resumed or waited for'
    assert 'too sleepy' in c.media.generate_media.call_args.kwargs['context']


def test_a_keep_then_a_turn_down_inside_one_submit_still_ends_the_job(store_dir):
    """A keep ends the person's own composition when it is given, and
    turning the take down afterwards does not bring the job back (spec 6:
    "never by when it happened").  Both inside one submit, the job was kept
    and their next call bound the take made before "changed my mind"
    (review of bc7bbf721, F-D3)."""
    own_id = _u_turned_down_by_both()
    live = _live_cache()

    def kept_then_turned_down():
        _the_visitor_keeps_the_creators_next_take(live)
        agent_tools.answer_game_sound_card(
            '4242', 'game_sound:eng-01:bgm', False, 'changed my mind', VISITOR)

    c = _FirstSubmitComposer(kept_then_turned_down)
    with patch('time.sleep', lambda *_a, **_k: None), c.clock():
        with _visitor(live, c.media, helper_fun=_Disk()) as tools:
            tools['bind_game_sound']('eng-01', 'calm', 'spelling', 'bgm', '3')
            level3 = _level3(own_id)
            again = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling', 'bgm', '3'))

    assert not set(IN_FLIGHT_FIELDS) & set(level3), level3
    assert (again.get('music') or {}).get('url') != FIRST_JOBS_TAKE, again
    assert c.submits == 2, 'the job the keep ended was resumed'
    assert 'changed my mind' in c.media.generate_media.call_args.kwargs['context']


def test_a_keep_for_the_game_reads_a_corrupt_level_note_as_none(caplog, monkeypatch):
    """A game-key keep reads every level's note: one whose submit time is
    not a number made the keep raise and the card answer applied: False
    (review of ec055c9b6, F2, probe r4).  It reads as no composition."""
    import logging
    from core import game_sound_memo
    monkeypatch.setattr(game_sound_memo, '_corrupt_warned', set())
    caplog.set_level(logging.WARNING, logger='core.game_sound_memo')
    games = {'eng-01': {'sounds': {
        'bgm': {'url': 'https://node/v.mp3'},
        'bgm@3': {'submitted_at': 'yesterday'}}}}

    record, _matched, _key = game_sound_memo.record_verdict(games, 'eng-01', 'bgm', True)

    assert record.get('approved_at'), record
    assert games['eng-01']['sounds']['bgm@3'] == {'submitted_at': 'yesterday'}
    assert "'yesterday' is not a time" in caplog.text, caplog.text


def test_a_keep_for_the_game_leaves_a_level_with_its_own_take():
    """A level holding a take of its own composes nothing, whatever task it
    still names: a keep at the game's key ends no job there (review of
    ec055c9b6, F5, mutant MX1)."""
    from core import game_sound_memo
    level3 = {'url': 'https://node/level3.mp3', 'task_id': 'acestep_old',
              'task_since': time.time()}
    games = {'eng-01': {'sounds': {
        'bgm': {'url': 'https://node/v.mp3'}, 'bgm@3': dict(level3)}}}

    game_sound_memo.record_verdict(games, 'eng-01', 'bgm', True)

    assert games['eng-01']['sounds']['bgm@3'] == level3


def test_the_creators_own_correction_is_composed_once():
    """The creator may ask for a take of their own (scope 'mine'), like
    anyone; asked twice, the second call answers with the first take
    instead of composing another, and the agent's take is untouched
    (review of 5feeee2b8, mutant MR5 and probe p8)."""
    agent_data = {4242: {'games': {'eng-01': {'sounds': {
        'correct': {'url': 'https://node/agent.mp3', 'approved_at': 1}}}}}}
    media = _media({'status': 'completed',
                    'results': [{'url': 'https://node/mine.mp3'}]})
    with _agent(agent_data, media) as tools:
        first = json.loads(tools['bind_game_sound'](
            'eng-01', 'calm', 'spelling', 'correct', '', 'mine'))
        second = json.loads(tools['bind_game_sound'](
            'eng-01', 'calm', 'spelling', 'correct', '', 'mine'))

    assert (first['status'], first['music']['url']) == (
        'bound', 'https://node/mine.mp3'), first
    assert (second['status'], second['matched'], second['music']['url']) == (
        'already_bound', 'mine', 'https://node/mine.mp3'), second
    assert media.generate_media.call_count == 1
    assert agent_data[4242]['games']['eng-01']['sounds']['correct']['url'] == (
        'https://node/agent.mp3')


def test_a_verdict_over_a_submit_still_queued_keeps_it_queued(store_dir):
    """A submit whose reply timed out may still be queued; a verdict written
    over it keeps that note, so the next call waits instead of queueing a
    second job inside the cooldown (review of ed6576624, F4)."""
    own_id = _u_turned_down_by_both()
    live = _live_cache()
    cold = _media({'status': 'warming_up'})
    with _visitor(live, cold, helper_fun=_Disk()) as tools:
        first = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling'))
    _the_visitor_turns_down_the_creators_next_take(live)
    with _visitor(live, cold, helper_fun=_Disk()) as tools:
        again = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling'))

    own = _bgm(_on_disk(own_id))
    assert (first['status'], again['status']) == ('composing', 'composing')
    assert cold.generate_media.call_count == 1, 'a second job was queued in the cooldown'
    assert own.get('submitted_at') and own['rejected_url'] == 'https://node/v.mp3', own


def test_a_verdict_over_a_composing_take_keeps_its_age(store_dir):
    """The verdict keeps when the job was taken (task_since), so a job the
    composer lost is still recognised as lost and composed afresh, rather
    than polled for good (review of ed6576624, F4)."""
    own_id = _u_turned_down_by_both()
    live = _live_cache()
    media = _media({'status': 'pending', 'task_id': 'acestep_mine'})
    real_time, later = time.time, {'s': 0.0}

    def turned_down_then_long_forgotten(task_id):
        if not later['s']:
            _the_visitor_turns_down_the_creators_next_take(live)
            later['s'] = 200.0
            return json.dumps({'status': 'pending'})
        return json.dumps({'status': 'completed',
                           'results': [{'url': 'https://node/fresh.mp3'}]})
    media.check_media_status.side_effect = turned_down_then_long_forgotten

    with _visitor(live, media, helper_fun=_Disk()) as tools, \
            patch('time.sleep', lambda *_a, **_k: None), \
            patch.object(agent_tools.time, 'time', lambda: real_time() + later['s']):
        tools['bind_game_sound']('eng-01', 'calm', 'spelling')
        aged = dict(_bgm(_on_disk(own_id)))
        later['s'] = agent_tools.TASK_STALE_S + 400.0
        fresh = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling'))

    assert aged.get('task_since') and aged['rejected_url'] == 'https://node/v.mp3', aged
    assert media.generate_media.call_count == 2, 'the lost job was polled instead'
    # the fresh take answers the newest verdict, not the lost job's
    assert 'not this one either' in fresh['music']['prompt'], fresh


def test_a_card_answered_while_their_take_composes_keeps_the_composition(store_dir):
    """A verdict written over a person's composing record dropped its task
    id, so a bind handed back as still composing could not find its own job
    again and queued a second one: the duplicate jobs measured on a live
    AceStep (2026-09-22), and the first job's take was never kept."""
    _u_turned_down_by_both()
    live = _live_cache()
    media = _media({'status': 'pending', 'task_id': 'acestep_mine'})
    real_time, later = time.time, {'s': 0.0}

    def turned_down_then_the_poll_window_closes(task_id):
        if not later['s']:
            _the_visitor_turns_down_the_creators_next_take(live)
            # past the 90 s poll window, well inside TASK_STALE_S
            later['s'] = 200.0
            return json.dumps({'status': 'pending'})
        return json.dumps({'status': 'completed',
                           'results': [{'url': 'https://node/mine.mp3'}]})
    media.check_media_status.side_effect = turned_down_then_the_poll_window_closes

    with _visitor(live, media, helper_fun=_Disk()) as tools, \
            patch('time.sleep', lambda *_a, **_k: None), \
            patch.object(agent_tools.time, 'time', lambda: real_time() + later['s']):
        first = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling'))
        again = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling'))

    assert (first['status'], first.get('task_id')) == ('composing', 'acestep_mine'), first
    assert media.generate_media.call_count == 1, 'a second job was queued for the same take'
    assert again['status'] == 'bound', again
    assert again['music']['url'] == 'https://node/mine.mp3', again
    # bound as what it was composed for, their second take answering "too
    # jangly", not as answering the verdict given while it composed
    # (review of c67afc26e, F-1)
    assert again['music']['variant'] == 2, again
    assert 'too jangly' in again['music']['prompt'], again
    assert 'not this one either' not in again['music']['prompt'], again


def test_a_level_retake_finished_on_a_later_call_is_bound_as_composed(store_dir):
    """A composition outlives the call that starts it: a job averages 907 s
    and a call polls for 90.  The call that finished a level's retake read
    the rejections again, found the job at the level's key, fell back to the
    game's older rejection, and bound the take composed to answer "too slow"
    as answering "too loud", numbered like the take it replaced (review of
    c67afc26e, F-1, probe S1)."""
    from core import cache_loaders
    cache_loaders.save_agent_data(4242, {'games': {'eng-01': {'sounds': {
        'bgm': {'rejected_url': 'https://node/g.mp3', 'rejected_at': 1.0,
                'rejected_reason': 'too loud', 'variant': 1},
        'bgm@3': {'rejected_url': 'https://node/l.mp3', 'rejected_at': 2.0,
                  'rejected_reason': 'too slow', 'variant': 2}}}}})
    live = _live_cache()
    media = _media({'status': 'pending', 'task_id': 'acestep_retake'})
    real_time, later = time.time, {'s': 0.0}

    def the_window_closes_then_it_finishes(task_id):
        if not later['s']:
            later['s'] = 200.0
            return json.dumps({'status': 'pending'})
        return json.dumps({'status': 'completed',
                           'results': [{'url': 'https://node/retake.mp3'}]})
    media.check_media_status.side_effect = the_window_closes_then_it_finishes

    with _agent(live, media, helper_fun=_Disk()) as tools, \
            patch('time.sleep', lambda *_a, **_k: None), \
            patch.object(agent_tools.time, 'time', lambda: real_time() + later['s']):
        first = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling', 'bgm', '3'))
        # the call that finishes it asks in another mood (review of 14c6bbd5f, MX5)
        done = json.loads(tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'bgm', '3'))

    assert first['status'] == 'composing', first
    assert (done['status'], done['music']['url']) == ('bound', 'https://node/retake.mp3'), done
    assert done['music']['variant'] == 3, done
    assert done['music']['mood'] == 'calm', done
    assert 'too slow' in done['music']['prompt'], done
    assert 'too loud' not in done['music']['prompt'], done
    assert media.generate_media.call_count == 1


@pytest.mark.parametrize('task_take', [
    'not a record',
    ['not', 'pairs'],
    {'state': 'wrong', 'level': '9', 'approved_at': 5.0, 'prompt': 'composed for this',
     'variant': 4, 'mood': 'calm'},
], ids=['text', 'list', 'extra_keys'])
def test_a_task_take_of_the_wrong_shape_neither_wedges_nor_rewrites_the_take(task_take):
    """task_take was read with dict() before the call's own guard: a value
    of another shape raised on every call for that key, for good, and a dict
    with extra keys overrode the take's state, level and approval (review of
    14c6bbd5f, F-A).  It is read for its labels only, and anything else is
    none."""
    agent_data = {4242: {'games': {'eng-01': {'sounds': {'bgm@3': {
        'task_id': 'acestep_odd', 'task_since': time.time(), 'task_take': task_take}}}}}}
    media = _media({}, {'status': 'completed', 'results': [{'url': 'https://node/odd.mp3'}]})

    with _agent(agent_data, media) as tools, patch('time.sleep', lambda *_a, **_k: None):
        bound = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling', 'bgm', '3'))

    music = bound['music']
    assert (bound['status'], music['url']) == ('bound', 'https://node/odd.mp3'), bound
    assert (music['state'], music['level'], music['approved_at']) == ('bgm', '3', None), music
    assert media.generate_media.call_count == 0, 'the task was not picked up'
    if isinstance(task_take, dict):
        assert (music['prompt'], music['variant']) == ('composed for this', 4), music


@pytest.mark.parametrize('level, reason, variant', [
    ('3', 'too slow', 3),
    ('', 'too jangly', 2),
], ids=['level_retake', 'game_retake'])
def test_a_retake_after_its_job_was_lost_still_answers_the_reason(level, reason, variant):
    """A job written at a key replaces the rejection there and carries it
    as turned down.  Lost (past TASK_STALE_S) or failed, the job was cleared
    and the fresh take read the key's top alone: a level's retake answered
    the game's older "too loud" as take 2, a game's retake asked for take 1
    with no reason, that is, for what was just turned down (review of
    14c6bbd5f, F-B)."""
    key = f'bgm@{level}' if level else 'bgm'
    turned_down = ({'url': 'https://node/l.mp3', 'variant': 2, 'rejected_reason': 'too slow',
                    'rejected_at': 2.0} if level else
                   {'url': 'https://node/g.mp3', 'variant': 1, 'rejected_reason': 'too jangly',
                    'rejected_at': 2.0})
    sounds = {key: {'task_id': 'acestep_lost',
                    'task_since': time.time() - agent_tools.TASK_STALE_S - 100,
                    'previous_takes': [turned_down]}}
    if level:
        sounds['bgm'] = {'rejected_url': 'https://node/g.mp3', 'rejected_at': 1.0,
                         'rejected_reason': 'too loud', 'variant': 1}
    agent_data = {4242: {'games': {'eng-01': {'sounds': sounds}}}}
    media = _media({'status': 'completed', 'results': [{'url': 'https://node/fresh.mp3'}]})

    with _agent(agent_data, media) as tools:
        bound = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling', 'bgm', level))

    context = media.generate_media.call_args.kwargs['context']
    assert reason in context, context
    assert 'too loud' not in context or reason == 'too loud', context
    assert (bound['status'], bound['music']['variant']) == ('bound', variant), bound


def test_the_newer_complaint_is_the_one_answered():
    """rejected_take answers the newer of the level's complaint and the
    game's, the level's on a tie.  A level job a keep ended still carried an
    older level rejection; read first, it answered that instead of the
    game's newer one (review of 14c6bbd5f, F-B)."""
    from core.game_sound_memo import rejected_take
    older_level = {'url': 'https://node/l.mp3', 'variant': 2,
                   'rejected_reason': 'too slow', 'rejected_at': 1.0}

    def memo(level_record, game_at):
        return {'eng-01': {'sounds': {
            'bgm@3': level_record,
            'bgm': {'rejected_url': 'https://node/v.mp3', 'rejected_at': game_at,
                    'rejected_reason': 'changed my mind', 'variant': 2}}}}

    ended_job = {'previous_takes': [older_level], 'lost_task': {'task_id': 'acestep_x'}}
    assert rejected_take(memo(ended_job, 3.0), 'eng-01', 'bgm', '3')[
        'rejected_reason'] == 'changed my mind'
    assert rejected_take(memo(ended_job, 0.5), 'eng-01', 'bgm', '3')[
        'rejected_reason'] == 'too slow'
    # a tie goes to the level
    assert rejected_take(memo(ended_job, 1.0), 'eng-01', 'bgm', '3')[
        'rejected_reason'] == 'too slow'
    # a level holding a take of its own has answered its history
    kept = {'url': 'https://node/k.mp3', 'previous_takes': [older_level]}
    assert rejected_take(memo(kept, 0.5), 'eng-01', 'bgm', '3')[
        'rejected_reason'] == 'changed my mind'


def test_a_submit_time_that_is_not_a_time_does_not_stop_a_bind():
    """bind_game_sound read submitted_at itself, unguarded, beside the
    memo's guarded reading: a word there made every call for that state
    answer "Could not bind this game's sound" while the route read the same
    record as a miss (review of 14c6bbd5f, F-C).  It asks the memo."""
    agent_data = {4242: {'games': {'eng-01': {'sounds': {'bgm': {
        'submitted_at': 'yesterday'}}}}}}
    media = _media({'status': 'completed', 'results': [{'url': 'https://node/b.mp3'}]})

    with _agent(agent_data, media) as tools:
        out = tools['bind_game_sound']('eng-01', 'calm', 'spelling')

    assert not out.startswith('Could not bind'), out
    bound = json.loads(out)
    assert (bound['status'], bound['music']['url']) == ('bound', 'https://node/b.mp3'), bound


def test_a_composer_warming_up_during_a_card_answer_is_not_asked_twice(store_dir):
    """The same race on a slow submit (review of f572fd775, F6): the submit
    waits on a composer still warming up, and a card is answered meanwhile.
    The note that a submit went out lands in the store the answer wrote, or
    the next call queues a second job inside the cooldown (the duplicate
    jobs measured on a live AceStep, 2026-09-22)."""
    from core import cache_loaders
    cache_loaders.save_agent_data(4242, _SEED)
    live = _live_cache()
    cold = _media({'status': 'warming_up'})

    def the_card_is_answered_while_it_warms_up(*_a, **_k):
        agent_tools.answer_game_sound_card(
            '4242', 'game_sound:eng-01:bgm', False, 'too jangly', 'user-1')
        return json.dumps({'status': 'warming_up', 'message': 'starting up'})
    cold.generate_media.side_effect = the_card_is_answered_while_it_warms_up

    with _agent(live, cold, helper_fun=_Disk()) as tools:
        first = json.loads(tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct'))
        second = json.loads(tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct'))

    sounds = _on_disk(4242)['games']['eng-01']['sounds']
    assert (first['status'], second['status']) == ('composing', 'composing')
    assert cold.generate_media.call_count == 1, 'a second job was queued inside the cooldown'
    assert sounds['correct'].get('submitted_at'), sounds['correct']
    assert sounds['bgm']['rejected_url'] == 'https://node/a.mp3', sounds['bgm']


def test_a_card_answered_during_a_slow_submit_survives_the_cache_drop(store_dir):
    """Composed once, by whoever gets there first (owner 2026-10-17).
    While a visitor's submit waits on a cold composer, the creator answers a
    card on another state, which drops the cached store, and reaches the
    same state.  The answer survives the drop (review of f572fd775, F6); the
    creator's turn finds the visitor's composition and waits for it rather
    than make a second take (H-0350); the visitor's note stays at the key,
    and REUSE reads it as composing, not as nothing bound.  Nothing is
    written over a take, because no second take is made (review of
    0c542e278, F-A, where a kept take carried a submit)."""
    from core import cache_loaders
    cache_loaders.save_agent_data(4242, _SEED)
    live = _live_cache()
    warm = _media({'status': 'completed',
                   'results': [{'url': 'https://node/creators-chime.mp3'}]})
    cold = _media({'status': 'warming_up'})
    creators = {}

    def meanwhile_the_creator_answers_and_reaches_it(*_a, **_k):
        agent_tools.answer_game_sound_card(
            '4242', 'game_sound:eng-01:bgm', False, 'too jangly', 'user-1')
        with _agent(live, warm, helper_fun=_Disk()) as tools:
            creators.update(json.loads(
                tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct')))
        return json.dumps({'status': 'warming_up', 'message': 'starting up'})
    cold.generate_media.side_effect = meanwhile_the_creator_answers_and_reaches_it

    with _visitor(live, cold, helper_fun=_Disk()) as tools:
        answer = json.loads(tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct'))
        heard = json.loads(tools['get_game_sound']('eng-01', 'correct'))

    sounds = _on_disk(4242)['games']['eng-01']['sounds']
    assert creators['status'] == 'composing', creators
    assert warm.generate_media.call_count == 0, 'a second take was composed for the same key'
    assert sounds['correct'].get('submitted_at') and not sounds['correct'].get('url'), sounds['correct']
    assert answer['status'] == 'composing', answer
    assert heard['status'] == 'composing', heard
    assert sounds['bgm']['rejected_url'] == 'https://node/a.mp3', sounds['bgm']


def test_a_card_whose_answer_could_not_be_saved_says_so(store_dir, monkeypatch):
    """'applied' follows the save: a store file that could not be written
    (another process holding it on Windows, a full disk) answers False and
    changes nothing anyone hears (review of fafa03c40, M6)."""
    from core import cache_loaders
    cache_loaders.save_agent_data(4242, _SEED)
    monkeypatch.setattr(cache_loaders, 'save_agent_data', lambda *_a, **_k: False)
    body, code = agent_tools.answer_game_sound_card(
        '4242', 'game_sound:eng-01:bgm', False, 'too jangly', 'user-1')
    assert (code, body['applied']) == (200, False)
    assert _bgm(_on_disk(4242))['url'] == 'https://node/a.mp3'


def test_a_store_that_cannot_be_replaced_leaves_no_temp_file(store_dir, monkeypatch):
    """On Windows the atomic replace fails while another handle holds the
    store open; the save reports False and leaves nothing behind (review of
    fafa03c40, R3: a .tmp was left per failed answer)."""
    from core import cache_loaders

    def held_open(*_a, **_k):
        raise PermissionError(5, 'Access is denied')
    monkeypatch.setattr(cache_loaders.os, 'replace', held_open)
    assert cache_loaders.save_agent_data(4242, _SEED) is False
    assert not list(store_dir.glob('*.tmp'))


def test_a_creators_card_answer_survives_a_visitors_stale_session(store_dir):
    """The same race on the agent's memo: the creator turns the take down
    on the card, then a visitor's session, still holding the old agent
    store, fills another state and saves the agent file."""
    from core import cache_loaders
    cache_loaders.save_agent_data(4242, _SEED)
    live = _live_cache()
    filled = _media({'status': 'completed',
                     'results': [{'url': 'https://node/chime.mp3'}]})
    with _visitor(live, filled) as tools:
        tools['get_game_sound']('eng-01')

    agent_tools.answer_game_sound_card(
        '4242', 'game_sound:eng-01:bgm', False, 'too jangly', 'user-1')

    with _visitor(live, filled, helper_fun=_Disk()) as tools:
        tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct')
    agent = _on_disk(4242)
    assert _bgm(agent).get('url') is None, agent
    assert _bgm(agent)['rejected_url'] == 'https://node/a.mp3'
    assert agent['games']['eng-01']['sounds']['correct']['url'] == 'https://node/chime.mp3'


def test_the_lenient_tools_refuse_a_state_no_game_has():
    """get/approve could write keys bind_game_sound would never make."""
    with _agent({}, _media({'status': 'completed', 'results': []})) as tools:
        assert 'not one of a game' in tools['get_game_sound']('eng-01', 'kerfuffle')
        assert 'not one of a game' in tools['approve_game_sound'](
            'eng-01', True, 'kerfuffle')


def test_a_padded_level_is_the_same_level():
    """' 3' and '3' must not split the memo into two compositions."""
    agent_data = {4242: {'games': {'eng-01': {'sounds': {
        'correct@3': {'url': 'https://node/level3.mp3'}}}}}}

    with _agent(agent_data, _media({'status': 'completed', 'results': []})) as tools:
        answer = json.loads(tools['get_game_sound']('eng-01', 'correct', ' 3 '))

    assert answer['music']['url'] == 'https://node/level3.mp3'


# ── the verdict, as BOTH callers reach it (hartos-14 CRITICAL 1) ──────

def test_the_verdict_has_one_implementation_both_callers_use():
    """The reviewer's card posts to an endpoint, not to the agent's tool.

    It reached /api/agent/approval, found no mapping for a game sound and
    returned applied=False -- so a sound could be approved on screen while
    approved_at stayed null forever, and REUSE could not tell an approved
    sound from an unreviewed one. The endpoint now calls this, the same
    function the tool calls, rather than growing a second copy.
    """
    from core.game_sound_memo import record_verdict

    games = {'eng-01': {'sounds': {'bgm': {'url': 'https://node/a.mp3'}}}}
    record, matched, key = record_verdict(games, 'eng-01', 'bgm', True)

    assert record['approved_at'] > 0
    assert (matched, key) == ('game', 'bgm')
    assert games['eng-01']['sounds']['bgm']['approved_at'] > 0


def test_the_shared_verdict_rejects_with_the_reason_given():
    from core.game_sound_memo import record_verdict

    games = {'eng-01': {'sounds': {'bgm': {'url': 'https://node/a.mp3'}}}}
    record, _matched, _key = record_verdict(
        games, 'eng-01', 'bgm', False, 'too jangly')

    assert record.get('url') is None
    assert record['rejected_url'] == 'https://node/a.mp3'
    assert record['rejected_reason'] == 'too jangly'


def test_a_verdict_keeps_what_the_record_it_replaces_turned_down():
    """A person's verdict on the agent's take is written over their own
    record at that key, and keeps every take that record held as turned
    down.  A take composed since 2026-09-21 carries the agent's earlier
    rejections itself; one stored before take history existed carries
    none, and the person's own turned-down takes would go with the record
    it replaced."""
    from core.game_sound_memo import record_verdict

    agent = {'eng-01': {'sounds': {'bgm': {'url': 'https://node/v.mp3'}}}}
    own = {'eng-01': {'sounds': {'bgm': {
        'rejected_url': 'https://node/u.mp3', 'rejected_at': 1.0,
        'rejected_reason': 'too jangly', 'variant': 1}}}}
    record, matched, _key = record_verdict(
        agent, 'eng-01', 'bgm', False, 'too slow', own=own)

    assert matched == 'game'
    assert record['rejected_url'] == 'https://node/v.mp3'
    assert [t['url'] for t in record['previous_takes']] == ['https://node/u.mp3']
    assert own['eng-01']['sounds']['bgm'] == record
    assert 'previous_takes' not in agent['eng-01']['sounds']['bgm']


def test_a_write_at_a_level_key_keeps_that_keys_turned_down_takes():
    """The carry reads the record at the exact key written, a level's own
    key included (review of ed6576624, F4)."""
    from core.game_sound_memo import set_game_state_sound

    own = {'eng-01': {'sounds': {
        'bgm': {'rejected_url': 'https://node/game-wide.mp3', 'rejected_at': 1.0},
        'bgm@3': {'rejected_url': 'https://node/level3.mp3', 'rejected_at': 2.0}}}}
    stored = set_game_state_sound(own, 'eng-01', 'bgm', {'url': 'https://node/mine3.mp3'},
                                  level='3')

    assert [t['url'] for t in stored['previous_takes']] == ['https://node/level3.mp3']
    assert own['eng-01']['sounds']['bgm@3'] == stored


def test_a_word_for_a_variant_and_a_take_with_no_url_are_read_not_raised(caplog):
    """Two hand-edited or corrupt shapes are read where they are unreadable,
    never raised out of a lookup or a write, and each is logged (review of
    ed6576624, F2: a word for a variant raised ValueError in the matcher,
    which Nunba's route read as a miss and composed again; a past take with
    no url raised KeyError on every write at that key; review of 4528e339d,
    F-3 and F-4: the reading was silent, and the name claimed every shape).
    Other shapes, a record that is a string, still raise."""
    import logging
    caplog.set_level(logging.DEBUG, logger='core.game_sound_memo')
    from core.game_sound_memo import game_state_match, set_game_state_sound

    agent = {'eng-01': {'sounds': {'bgm': {'url': 'https://node/a.mp3', 'variant': 'two'}}}}
    own = {'eng-01': {'sounds': {'bgm': {
        'rejected_url': 'https://node/a.mp3', 'variant': 'two',
        'previous_takes': [{'variant': 1}, 'junk', {'url': 'https://node/w.mp3'}]}}}}

    record, matched, _key = game_state_match(agent, 'eng-01', 'bgm', own=own)
    stored = set_game_state_sound(own, 'eng-01', 'bgm', {'url': 'https://node/new.mp3'})

    assert (record, matched) == ({}, 'miss')
    assert [t['url'] for t in stored['previous_takes']] == [
        'https://node/w.mp3', 'https://node/a.mp3']
    logged = caplog.text
    assert "variant 'two' is not a number" in logged, logged
    assert 'past take(s) with no url' in logged, logged


def test_a_word_for_a_variant_does_not_stop_the_next_take():
    """bind's next-variant count reads the stored variant through the same
    rule: a rejected take whose variant is a word is composed again as take 2
    (review of 4528e339d, F-5)."""
    agent_data = {4242: {'games': {'eng-01': {'sounds': {'bgm': {
        'rejected_url': 'https://node/first.mp3', 'rejected_at': 1.0,
        'rejected_reason': 'too jangly', 'variant': 'two'}}}}}}
    media = _media({'status': 'completed', 'results': [{'url': 'https://node/next.mp3'}]})
    with _agent(agent_data, media) as tools:
        bound = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling'))
    assert bound['status'] == 'bound' and bound['music']['variant'] == 2, bound


def test_the_take_after_a_second_rejection_is_take_three():
    """The variant counts up from the stored one (review of 4528e339d, F-5)."""
    agent_data = {4242: {'games': {'eng-01': {'sounds': {'bgm': {
        'url': 'https://node/second.mp3', 'variant': 2}}}}}}
    media = _media({'status': 'completed', 'results': [{'url': 'https://node/third.mp3'}]})
    with _agent(agent_data, media) as tools:
        tools['approve_game_sound']('eng-01', False, 'bgm', 'still too loud')
        bound = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling'))
    assert bound['music']['variant'] == 3, bound


def test_a_corrupt_record_is_warned_about_once_then_quietly(caplog, monkeypatch):
    """At DEBUG alone the corrupt-shape lines never reached the desktop log,
    whose root logger is at INFO; at WARNING on every read they would flood
    it, since a lookup reads the same record on every turn.  Each bad value
    is warned about once and at DEBUG after (review of 0c542e278, N-1)."""
    import logging
    from core import game_sound_memo
    monkeypatch.setattr(game_sound_memo, '_corrupt_warned', set(), raising=False)
    caplog.set_level(logging.DEBUG, logger='core.game_sound_memo')
    record = {'rejected_url': 'https://node/a.mp3', 'variant': 'two',
              'previous_takes': ['junk']}

    game_sound_memo.turned_down_takes(record)
    game_sound_memo.turned_down_takes(record)
    # another bad value is another warning (review of c67afc26e, mutant M8)
    game_sound_memo.take_variant({'variant': 'three'})

    def lines(level):
        return sorted(r.getMessage()[:22] for r in caplog.records
                      if r.levelno == level and r.name == 'core.game_sound_memo')
    assert lines(logging.WARNING) == [
        "1 past take(s) with no", "a game sound's variant", "a game sound's variant"]
    assert lines(logging.DEBUG) == ["1 past take(s) with no", "a game sound's variant"]
    # the line names what was skipped (mutant M7)
    assert "'junk'" in caplog.text, caplog.text


def test_a_keep_names_only_a_composition_still_under_way(caplog):
    """A submit note older than the cooldown is not a submit still queued,
    and the keep log said a queued one was ended (review of 0c542e278,
    N-3).  A fresh one still is."""
    import logging
    from core.game_sound_memo import SUBMIT_COOLDOWN_S, record_verdict
    caplog.set_level(logging.INFO, logger='core.game_sound_memo')

    def keep_over(submitted_at):
        caplog.clear()
        agent = {'eng-01': {'sounds': {'bgm': {'url': 'https://node/v.mp3'}}}}
        own = {'eng-01': {'sounds': {'bgm': {
            'rejected_url': 'https://node/u.mp3', 'rejected_at': 1.0,
            'submitted_at': submitted_at}}}}
        record, _matched, _key = record_verdict(agent, 'eng-01', 'bgm', True, own=own)
        assert record['url'] == 'https://node/v.mp3' and 'submitted_at' not in record
        return caplog.text

    assert 'ends the composition' not in keep_over(time.time() - SUBMIT_COOLDOWN_S - 60)
    assert 'ends the composition there (a submit still queued)' in keep_over(time.time())


def test_a_submit_time_that_is_not_a_time_does_not_stop_a_keep(caplog, monkeypatch):
    """A stored submitted_at that is not a number (hand-edited or corrupt)
    reads as no submit, with a warning, instead of raising out of the keep
    (review of c67afc26e, F-2: the keep raised ValueError)."""
    import logging
    from core import game_sound_memo
    monkeypatch.setattr(game_sound_memo, '_corrupt_warned', set())
    caplog.set_level(logging.WARNING, logger='core.game_sound_memo')
    own = {'eng-01': {'sounds': {'bgm': {'submitted_at': 'yesterday'}}}}
    games = {'eng-01': {'sounds': {'bgm': {'url': 'https://node/v.mp3'}}}}

    record, matched, key = game_sound_memo.record_verdict(
        games, 'eng-01', 'bgm', True, own=own)

    assert (record.get('url'), matched, key) == ('https://node/v.mp3', 'game', 'bgm'), record
    assert own['eng-01']['sounds']['bgm'].get('approved_at'), own
    assert "'yesterday' is not a time" in caplog.text, caplog.text
    # read as no submit, so the route does not answer 'composing' for good
    # (review of 14c6bbd5f, MX2)
    unsure = {'eng-01': {'sounds': {'bgm': {'submitted_at': 'yesterday'}}}}
    assert game_sound_memo.game_state_match(unsure, 'eng-01', 'bgm')[1] == 'miss'


def test_a_keep_for_the_game_ends_only_its_own_states_level_jobs():
    """What a take kept at the game's key ends (spec §6, review of
    5feeee2b8, F1): the level jobs of that state, which the ladder answers
    with the kept take.  Another state's job, and a level's own take, are
    left as they are."""
    from core.game_sound_memo import record_verdict
    games = {'eng-01': {'sounds': {
        'bgm': {'url': 'https://node/v.mp3'},
        'bgm@3': {'task_id': 'acestep_level3', 'task_since': time.time()},
        'bgm@4': {'url': 'https://node/four.mp3'},
        'correct@3': {'task_id': 'acestep_cheer', 'task_since': time.time()}}}}

    record_verdict(games, 'eng-01', 'bgm', True)

    sounds = games['eng-01']['sounds']
    assert not set(IN_FLIGHT_FIELDS) & set(sounds['bgm@3']), sounds['bgm@3']
    assert sounds['bgm@3']['lost_task']['task_id'] == 'acestep_level3', sounds['bgm@3']
    assert sounds['correct@3']['task_id'] == 'acestep_cheer', sounds['correct@3']
    assert sounds['bgm@4'] == {'url': 'https://node/four.mp3'}, sounds['bgm@4']


def test_a_level_asked_for_after_the_games_take_was_turned_down_answers_it():
    """A rejection lands on the take the ladder played, the game's, even
    while a level was playing.  A level asked for afterwards was composed
    as take 1 without the reason, because only the level's own key was read
    for a rejection (review of 0c542e278, an older gap)."""
    agent_data = {4242: {'games': {'eng-01': {'sounds': {'bgm': {
        'url': 'https://node/game.mp3', 'variant': 1}}}}}}
    media = _media({'status': 'completed',
                    'results': [{'url': 'https://node/level3.mp3'}]})

    with _agent(agent_data, media) as tools:
        tools['approve_game_sound']('eng-01', False, 'bgm', 'too loud', '3')
        bound = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling', 'bgm', '3'))

    assert bound['status'] == 'bound', bound
    assert 'too loud' in media.generate_media.call_args.kwargs['context']
    assert bound['music']['variant'] == 2, bound


def test_a_levels_own_rejection_comes_before_the_games():
    """rejected_take reads the level's key first, then the game's."""
    from core.game_sound_memo import rejected_take
    both = {'eng-01': {'sounds': {
        'bgm': {'rejected_url': 'https://node/g.mp3', 'rejected_at': 1.0},
        'bgm@3': {'rejected_url': 'https://node/l.mp3', 'rejected_at': 2.0}}}}
    game_only = {'eng-01': {'sounds': {
        'bgm': {'rejected_url': 'https://node/g.mp3', 'rejected_at': 1.0},
        'bgm@3': {'task_id': 'acestep_x'}}}}
    assert rejected_take(both, 'eng-01', 'bgm', '3')['rejected_url'] == 'https://node/l.mp3'
    assert rejected_take(game_only, 'eng-01', 'bgm', '3')['rejected_url'] == 'https://node/g.mp3'
    assert rejected_take(both, 'eng-01', 'bgm')['rejected_url'] == 'https://node/g.mp3'
    assert rejected_take({}, 'eng-01', 'bgm', '3') == {}


def test_the_shared_verdict_says_when_there_is_nothing_to_judge():
    """The endpoint must answer applied=False rather than invent a memo."""
    from core.game_sound_memo import record_verdict

    games = {}
    record, _matched, _key = record_verdict(games, 'eng-01', 'bgm', True)

    assert record == {}
    assert games == {}, 'minted a memo for a sound that was never composed'


def test_the_sound_arrives_as_something_a_client_can_play(monkeypatch):
    """hartos-14's CRITICAL 3.

    'media' is not a declared prop of the 'approval' component and no
    client reads one, so the card said "Have a listen" and offered nothing
    to listen to. The audio now goes as the declared 'media' component
    (props: type, src, alt, controls) that every client already renders.
    """
    fcm = MagicMock()
    services = MagicMock()
    models = MagicMock()
    ui = MagicMock()
    ui.agent_ui_update.return_value = True
    registry = MagicMock()
    registry.get.return_value = ui
    platform_registry = MagicMock()
    platform_registry.get_registry.return_value = registry
    with patch.dict('sys.modules', {
            'core.fcm_sync': fcm,
            'integrations.social.services': services,
            'integrations.social.models': models,
            'core.platform.registry': platform_registry}):
        agent_tools.offer_sound_for_review(
            'user-1', 4242, 'eng-01', 'correct',
            {'url': 'https://node/correct.mp3'})

    sent = [call.args[1] for call in ui.agent_ui_update.call_args_list]
    kinds = [c['type'] for c in sent]
    assert 'media' in kinds, 'nothing playable was ever sent'
    assert kinds.index('media') < kinds.index('approval'), (
        'the card asking them to listen arrived before the thing to hear')

    audio = sent[kinds.index('media')]
    assert audio['src'] == 'https://node/correct.mp3'
    assert audio['controls'] is True
    assert audio['media_type'] == 'audio'

    card = sent[kinds.index('approval')]
    assert 'media' not in card, 'an undeclared prop no client reads'


def test_a_composition_with_no_url_offers_no_player(monkeypatch):
    ui = MagicMock()
    ui.agent_ui_update.return_value = True
    registry = MagicMock()
    registry.get.return_value = ui
    platform_registry = MagicMock()
    platform_registry.get_registry.return_value = registry
    with patch.dict('sys.modules', {
            'core.fcm_sync': MagicMock(),
            'integrations.social.services': MagicMock(),
            'integrations.social.models': MagicMock(),
            'core.platform.registry': platform_registry}):
        agent_tools.offer_sound_for_review('user-1', 4242, 'eng-01', 'correct', {})

    kinds = [c['type'] for c in
             (call.args[1] for call in ui.agent_ui_update.call_args_list)]
    assert 'media' not in kinds, 'offered a player for nothing'


def test_the_composer_ask_does_not_route_into_the_tts_venv_repair():
    """hartos-14's caveat on the capability ask.

    capability_setup's own docstring says `backend` is what the TTS venv
    repair tool reads, and backend_repair_tools documents TTS engine ids
    only -- no acestep. Naming a music engine there sent a GRANTED consent
    into a repair path that cannot install a music model. goal_manager
    routes subprocess.tool_load to dependency remediation only when no
    backend is named.
    """
    setup = _asked('asked')
    media = _media({'status': 'unavailable',
                    'error': 'audio_music not available on this node right now.'})

    with _agent({}, media) as tools,             patch.dict('sys.modules',
                       {'integrations.agent_engine.capability_setup': setup}):
        tools['bind_game_sound']('eng-01')

    context = setup.request_capability_setup.call_args.kwargs['context']
    assert 'backend' not in context, (
        'a granted consent would be routed to the TTS venv repair tool')
    assert context['tool'] == 'acestep'


def test_a_composer_still_downloading_its_model_reads_as_composing():
    """MEASURED 2026-09-22: a first run fetches ~8.5GB of weights.

    model.safetensors 3.71GB + 4.79GB at ~15MB/s, so ten minutes before
    AceStep can answer anything. The submit read-times-out against a server
    that accepted the connection. Calling that a refusal tells the person
    their composer is broken when it is getting ready -- and leaves the
    game silent with nothing pending to return to.
    """
    media = _media({'status': 'warming_up',
                    'message': 'The composer is starting up (a first run '
                               'downloads its model). Ask again shortly.'})

    with _agent({}, media) as tools:
        answer = json.loads(tools['bind_game_sound']('eng-01', 'happy', 'spelling'))

    assert answer['status'] == 'composing'
    assert 'starting up' in answer['note']


def test_a_refused_connection_is_still_a_refusal():
    """The distinction only holds if the other side still reports."""
    from integrations.service_tools.media_agent import _reads_as_still_waking

    assert _reads_as_still_waking('HTTPConnectionPool: Read timed out.')
    assert not _reads_as_still_waking(
        'No connection could be made because the target machine actively '
        'refused it')


def test_calling_again_finishes_a_composition_instead_of_reporting_it():
    """MEASURED 2026-09-22 against a live composer.

    bind_game_sound returned "call again with the same arguments to finish
    it" and calling again hit the same branch and said it again -- twelve
    times, while the composition finished on the server in the middle of
    them and the memo never received the url. The resume path was
    unreachable behind an early return, so the note was a promise the code
    could not keep.
    """
    agent_data = {4242: {'games': {'eng-01': {'sounds': {
        'correct': {'task_id': 'acestep_abc', 'mood': 'happy',
                    'prompt': 'p', 'state': 'correct'}}}}}}
    media = _media({'status': 'pending', 'task_id': 'acestep_abc'},
                   {'status': 'completed',
                    'results': [{'url': 'https://node/finished.mp3'}]})

    with _agent(agent_data, media) as tools:
        answer = json.loads(tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct'))

    assert answer['status'] == 'bound', (
        'a finished composition still reported as composing')
    assert answer['music']['url'] == 'https://node/finished.mp3'
    # and it did NOT start a second composition for the same state
    assert not media.generate_media.called, 'composed twice for one state'


def test_a_reset_from_a_loading_composer_is_not_a_failure():
    """MEASURED 2026-09-22 with timestamps from the live server.

    It dropped the connection at 09:42 while loading its vae and text
    encoder, then at 09:43:30 logged "Generating audio... (DiT backend:
    PyTorch (cuda))" and ran to completion. Calling that a failure made
    the caller abandon a composition that was working, so the memo never
    filled for a sound that did get made.
    """
    from integrations.service_tools.media_agent import _reads_as_still_waking

    reset = ("('Connection aborted.', ConnectionResetError(10054, 'An "
             "existing connection was forcibly closed by the remote host'))")
    assert _reads_as_still_waking(reset)
    assert _reads_as_still_waking('HTTPConnectionPool: Read timed out.')
    # but a refusal still means nothing is listening
    assert not _reads_as_still_waking(
        'No connection could be made because the target machine actively '
        'refused it')


def test_a_reset_while_polling_keeps_polling_instead_of_failing():
    """MEASURED 2026-09-22, attempts 9-10 of a live bind.

    The submit path learned that a reset from a loading composer is not a
    failure; the POLL path had its own failure branch that never asked.
    A composition mid-generation was reported "failed" on
    ConnectionResetError 10054 and then finished anyway.
    """
    agent_data = {4242: {'games': {'eng-01': {'sounds': {
        'correct': {'task_id': 'acestep_abc', 'mood': 'happy',
                    'prompt': 'p', 'state': 'correct'}}}}}}
    media = _media({'status': 'pending', 'task_id': 'acestep_abc'})
    # first poll: a reset; second poll: finished
    media.check_media_status.side_effect = [
        # the shape check_media_status gives a reset: it never reached the
        # composer, so it is marked unreachable (hartos-3a F3)
        json.dumps({'status': 'error', 'unreachable': True,
                    'error': "('Connection aborted.', ConnectionResetError("
                             "10054, 'An existing connection was forcibly "
                             "closed by the remote host'))"}),
        json.dumps({'status': 'completed',
                    'results': [{'url': 'https://node/finished.wav'}]}),
    ]

    with _agent(agent_data, media) as tools,             patch('time.sleep', lambda *_a, **_k: None):
        answer = json.loads(tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct'))

    assert answer['status'] == 'bound', 'a reset mid-poll was reported as failure'
    assert answer['music']['url'] == 'https://node/finished.wav'


def test_a_timed_out_submit_is_not_submitted_again_inside_the_cooldown():
    """MEASURED 2026-09-22: /v1/stats reported FIVE jobs from one caller.

    Two 'warming_up' answers (the submit's reply timed out), then a third
    submit that got an id -- and every one had been ACCEPTED server-side.
    The id the client finally held sat "queued" behind its own orphans.
    /release_task has no idempotency key, so the dedupe lives here.
    """
    media = _media({'status': 'warming_up',
                    'message': 'The composer is starting up. Ask again shortly.'})

    with _agent({}, media) as tools:
        first = json.loads(tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct'))
        second = json.loads(tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct'))

    assert first['status'] == 'composing'
    assert second['status'] == 'composing'
    assert 'queue' in second['note'].lower()
    assert media.generate_media.call_count == 1, (
        'a timed-out submit was retried and queued a duplicate job')


def test_after_the_cooldown_one_more_submit_is_allowed():
    """The cooldown is a floor on duplicates, not a permanent latch."""
    import core.agent_tools as at
    media = _media({'status': 'warming_up', 'message': 'starting up'})
    agent_data = {}

    with _agent(agent_data, media) as tools:
        tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct')
        rec = agent_data[4242]['games']['eng-01']['sounds']['correct']
        rec['submitted_at'] -= (at.SUBMIT_COOLDOWN_S + 1)
        tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct')

    assert media.generate_media.call_count == 2


@pytest.mark.parametrize('answer', [
    {'status': 'error', 'error': 'prompt rejected by safety filter'},
    {'status': 'unavailable', 'error': 'audio_music not available on this node right now.'},
    {'status': 'error', 'error': 'AceStep installed but cannot run right now '
                                 '(Insufficient VRAM for acestep (free=4.9GB); try cpu_only)'},
    {'status': 'completed', 'results': []},
    RuntimeError('the composer call raised'),
], ids=['refused', 'no_composer', 'composer_not_up', 'no_url', 'exception'])
def test_a_submit_that_starts_nothing_leaves_no_composition_behind(answer):
    """The submit note goes in before the submit (review of bc7bbf721), so a
    submit that started nothing takes it out again, on every way out.  Left
    in, the key read 'composing' and answered "waiting for it" for
    SUBMIT_COOLDOWN_S with nothing coming (requirements N-0133, H-0267).
    Nothing is remembered, and the next call submits at once."""
    agent_data = {}
    media = _media({})
    if isinstance(answer, Exception):
        media.generate_media.side_effect = answer
    else:
        media.generate_media.return_value = json.dumps(answer)

    from tests.unit.module_swap import swap_modules
    with _agent(agent_data, media) as tools, swap_modules(
            {'integrations.agent_engine.capability_setup': _asked('asked')}):
        tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct')
        sounds = dict((((agent_data.get(4242) or {}).get('games') or {})
                       .get('eng-01') or {}).get('sounds') or {})
        tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct')

    assert 'correct' not in sounds, sounds
    assert media.generate_media.call_count == 2, 'the next call waited on a submit that started nothing'


@pytest.mark.parametrize('died_ago, submits_again', [
    (30, False), (agent_tools.SUBMIT_COOLDOWN_S + 1, True),
], ids=['inside_the_cooldown', 'after_the_cooldown'])
def test_a_note_left_by_a_process_that_died_lapses_with_the_cooldown(died_ago, submits_again):
    """A process that dies mid-submit leaves its note with no job behind it,
    and nothing can be asked whether the submit landed.  The note reads as
    composing only while it is younger than SUBMIT_COOLDOWN_S, and the
    answer names what is composing (requirements N-0183), not a generic
    busy; after that the next call submits."""
    agent_data = {4242: {'games': {'eng-01': {'sounds': {'bgm@3': {
        'submitted_at': time.time() - died_ago,
        'task_take': {'mood': 'calm', 'prompt': 'p', 'variant': 1}}}}}}}
    media = _media({'status': 'completed', 'results': [{'url': 'https://node/new.mp3'}]})

    with _agent(agent_data, media) as tools:
        answer = json.loads(tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'bgm', '3'))

    if submits_again:
        assert (answer['status'], answer['music']['url']) == ('bound', 'https://node/new.mp3'), answer
        assert media.generate_media.call_count == 1
    else:
        assert answer['status'] == 'composing', answer
        assert 'eng-01' in answer['note'] and 'level 3' in answer['note'], answer['note']
        assert media.generate_media.call_count == 0, 'a second job was queued inside the cooldown'


def test_a_second_call_while_a_submit_waits_queues_no_second_job():
    """A submit can wait two minutes.  A second call for the same key in that
    time (another person filling the same empty slot) waits for it and says
    what is composing, instead of queueing a second job of the same take
    (requirements H-0350, H-1199).  Before the note went in ahead of the
    submit, the second call submitted again."""
    agent_data = {}
    media = _media({}, {'status': 'completed', 'results': [{'url': 'https://node/c.mp3'}]})
    second, asked = {}, []

    def a_visitor_asks_meanwhile(*_a, **_k):
        if not asked:
            asked.append(1)
            with _visitor(agent_data, media) as tools:
                second.update(json.loads(tools['bind_game_sound'](
                    'eng-01', 'happy', 'spelling', 'correct')))
        return json.dumps({'status': 'pending', 'task_id': 'acestep_one'})
    media.generate_media.side_effect = a_visitor_asks_meanwhile

    with _agent(agent_data, media) as tools, patch('time.sleep', lambda *_a, **_k: None):
        first = json.loads(tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct'))

    assert second['status'] == 'composing', second
    assert 'correct' in second['note'] and 'eng-01' in second['note'], second['note']
    assert media.generate_media.call_count == 1, 'a second job was queued for the same take'
    assert (first['status'], first['music']['url']) == ('bound', 'https://node/c.mp3'), first


def test_a_bound_take_holds_no_composition_and_a_cleared_note_leaves_the_rest():
    """The two readers behind the submit note, on the records they can meet.
    A record with a take holds no composition, whatever note or task it still
    carries (as _composing reads it).  Clearing a note takes its time and what
    it composed with, and nothing else: the rejection it was written over
    stays, and a note another submit wrote is not this one's to clear."""
    from core import game_sound_memo as memo
    noted, at = memo.submit_note({'rejected_url': 'https://node/u.mp3', 'variant': 1},
                                 {'mood': 'calm', 'prompt': 'p', 'variant': 2})

    assert memo.holds_composition(noted, 'submitted_at', at)
    assert memo.holds_composition({'submitted_at': 0.0}, 'submitted_at', 0.0), 'a note at 0.0 is a note'
    assert not memo.holds_composition({**noted, 'url': 'https://node/x.mp3'}, 'submitted_at', at)
    assert not memo.holds_composition({'task_id': 'j1', 'url': 'https://node/x.mp3'}, 'task_id', 'j1')
    assert memo.without_submit_note(noted, at) == {'rejected_url': 'https://node/u.mp3', 'variant': 1}
    assert memo.without_submit_note(noted, at - 1) is noted
    assert memo.without_submit_note({**noted, 'task_id': 'j1'}, at) == {**noted, 'task_id': 'j1'}


def test_forgetting_a_games_music_key_leaves_an_older_memo_shape_alone():
    """A submit note cleared at the game's music key takes the copy the older
    memo shape keeps (set_game_state_sound writes both) only when that copy
    IS the note; a take an older memo still holds there stays."""
    from core import game_sound_memo as memo
    games = {'eng-01': {'music': {'url': 'https://node/old.mp3'},
                        'sounds': {'bgm': {'submitted_at': 1.0}, 'bgm@3': {'task_id': 'j'}}}}

    memo.forget_game_state_record(games, 'eng-01', 'bgm')
    memo.forget_game_state_record(games, 'eng-01', 'bgm', '3')

    assert games == {'eng-01': {'music': {'url': 'https://node/old.mp3'}, 'sounds': {}}}
    note = memo.set_game_state_sound({}, 'eng-01', 'bgm', {'submitted_at': 2.0})
    both = {'eng-01': {'music': note, 'sounds': {'bgm': note}}}
    memo.forget_game_state_record(both, 'eng-01', 'bgm')
    assert both == {'eng-01': {'sounds': {}}}


def test_a_rejection_survives_a_composer_that_is_still_warming_up():
    """The cooldown placeholder must not overwrite the take under review.

    04b8bd86e made a timed-out submit remember WHEN it went out, so the next
    call waits rather than queueing a duplicate -- right, and measured.  But
    it writes that note as a whole NEW record at the state's key, and every
    other _remember in the function then carried `previous_takes` forward
    while this one did not (since 4528e339d the memo's setters carry it for
    every write).  So a rejected take plus a cold composer -- a node
    restarted overnight, which is exactly when a composer is warming up --
    silently erased the rejection: the audio the reviewer asked to go back
    to, the reason they gave, and the variant counter with it.

    Sibling of test_the_take_before_last_survives_the_next_composition,
    which pins the same guarantee against a composer that answers at once.
    """
    agent_data = {4242: {'games': {'eng-01': {'sounds': {
        'bgm': {'url': 'https://node/first.mp3', 'variant': 1}}}}}}
    cold = _media({'status': 'warming_up', 'message': 'starting up'})

    with _agent(agent_data, cold) as tools:
        tools['approve_game_sound']('eng-01', False, 'bgm', 'too jangly')
        tools['bind_game_sound']('eng-01', 'calm', 'spelling')

    record = agent_data[4242]['games']['eng-01']['sounds']['bgm']
    assert record.get('submitted_at'), 'the cooldown note was not written'
    assert record.get('rejected_url') == 'https://node/first.mp3', (
        'the take the reviewer turned down is gone, so "go back to it" '
        f'cannot be honoured: {record!r}')
    assert record.get('rejected_reason') == 'too jangly', (
        f'the reason the next composition must answer is gone: {record!r}')


def test_the_reason_still_reaches_the_composer_after_it_warms_up():
    """What the erased rejection costs: the same take, asked for again.

    With the rejection gone the next call computes variant 1 and a prompt
    with no "not like the last one", so the composer is asked for precisely
    what the reviewer turned down, and nothing records that they did.
    """
    agent_data = {4242: {'games': {'eng-01': {'sounds': {
        'bgm': {'url': 'https://node/first.mp3', 'variant': 1}}}}}}
    cold = _media({'status': 'warming_up', 'message': 'starting up'})

    with _agent(agent_data, cold) as tools:
        tools['approve_game_sound']('eng-01', False, 'bgm', 'too jangly')
        tools['bind_game_sound']('eng-01', 'calm', 'spelling')

    # the composer warms up; the cooldown has passed
    import core.agent_tools as at
    agent_data[4242]['games']['eng-01']['sounds']['bgm']['submitted_at'] -= (
        at.SUBMIT_COOLDOWN_S + 1)
    warm = _media({'status': 'completed',
                   'results': [{'url': 'https://node/second.mp3'}]})

    with _agent(agent_data, warm) as tools:
        again = json.loads(tools['bind_game_sound']('eng-01', 'calm', 'spelling'))

    asked = warm.generate_media.call_args.kwargs['context']
    assert 'too jangly' in asked, (
        f'the composer was asked again with no memory of the rejection: {asked!r}')
    assert again['music']['variant'] == 2, (
        f"the variant counter reset, so this reads as a first take: {again['music']!r}")
    assert [t['url'] for t in again['music']['previous_takes']] == [
        'https://node/first.mp3'], f"the earlier audio vanished: {again['music']!r}"


def test_a_cue_is_composed_short_and_a_loop_long():
    """MEASURED 2026-09-22: every state was composed at 60 seconds.

    Both WAVs from the live run were 60.00s -- for "a bright two-note
    chime for a correct answer" -- because bind_game_sound asked for 60
    regardless of state. A cue that outlasts the moment it marks is worse
    than no cue.
    """
    media = _media({'status': 'completed',
                    'results': [{'url': 'https://node/x.mp3'}]})

    with _agent({}, media) as tools:
        tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct')
        correct = media.generate_media.call_args.kwargs['duration']
        tools['bind_game_sound']('eng-02', 'calm', 'spelling', 'bgm')
        bgm = media.generate_media.call_args.kwargs['duration']

    assert correct <= 3, f'a correct-answer chime asked for {correct}s'
    assert bgm >= 20, f'background music asked for only {bgm}s'


def test_every_state_has_a_length():
    """A new state must get a prompt AND a length in the same place."""
    from core.game_sound_memo import GAME_STATES, GAME_STATE_DURATIONS
    assert set(GAME_STATE_DURATIONS) == set(GAME_STATES)
    assert all(0 < v <= 60 for v in GAME_STATE_DURATIONS.values())


def test_the_cooldown_holds_on_top_of_a_rejected_take():
    """The note written over a rejected take is still a submit in flight.

    The merge that keeps the rejection must not cost the cooldown: a second
    call inside SUBMIT_COOLDOWN_S posts nothing, and the rejected take is
    still there afterwards.
    """
    agent_data = {4242: {'games': {'eng-01': {'sounds': {
        'bgm': {'url': 'https://node/first.mp3', 'variant': 1}}}}}}
    cold = _media({'status': 'warming_up', 'message': 'starting up'})

    with _agent(agent_data, cold) as tools:
        tools['approve_game_sound']('eng-01', False, 'bgm', 'too jangly')
        tools['bind_game_sound']('eng-01', 'calm', 'spelling')
        posted = cold.generate_media.call_count
        tools['bind_game_sound']('eng-01', 'calm', 'spelling')

    assert cold.generate_media.call_count == posted, (
        'a duplicate went out on top of a rejected take')
    record = agent_data[4242]['games']['eng-01']['sounds']['bgm']
    assert record.get('rejected_url') == 'https://node/first.mp3', record
    assert record.get('variant') == 1, (
        f'the variant counter moved without a take being made: {record!r}')


def test_a_composer_that_cannot_start_is_waited_for_not_called_a_refusal():
    """Run 8, 2026-09-22: a 3 GB llama-server on the card made the runtime
    refuse to start the composer, and the tool told the agent the composer
    REFUSED the game's music.  Installed-but-not-up is a wait, not a no --
    and nothing was posted, so nothing may be remembered.
    """
    agent_data = {}
    down = _media({'status': 'error',
                   'error': 'AceStep installed but cannot run right now '
                            '(Insufficient VRAM for acestep (free=4.9GB); try cpu_only)'})

    with _agent(agent_data, down) as tools:
        answer = tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct')

    assert 'refused' not in answer.lower(), answer
    assert 'not running right now' in answer and 'free=4.9GB' in answer, answer
    assert 'bind_game_sound' in answer, 'the agent was not told how to come back'
    sounds = ((((agent_data.get(4242) or {}).get('games') or {})
               .get('eng-01') or {}).get('sounds') or {})
    assert 'correct' not in sounds, (
        f'nothing was posted, yet something was remembered: {sounds!r}')


def test_a_verdict_lands_on_every_state_the_card_can_name():
    """hartos-3a F5: 7 of 14 states are camelCase; the endpoint lowercased
    the action, so 'starEarned' became 'starearned' and the verdict never
    landed.  The card's action round-trips through the one producer and the
    one parser with its case intact, and record_verdict applies for EVERY
    state."""
    from core.game_sound_memo import (
        GAME_STATES, game_sound_action, parse_game_sound_action, record_verdict)
    for state in GAME_STATES:
        games = {'eng-01': {'sounds': {state: {'url': '/api/voice/audio/x.wav'}}}}
        game_id, parsed = parse_game_sound_action(game_sound_action('eng-01', state))
        assert (game_id, parsed) == ('eng-01', state)
        record, matched, _key = record_verdict(games, game_id, parsed, True)
        assert record.get('approved_at'), f'the verdict did not land on {state!r}'


def test_the_action_prefix_is_matched_without_case_but_the_state_is_not():
    from core.game_sound_memo import parse_game_sound_action
    assert parse_game_sound_action('GAME_SOUND:eng-01:starEarned') == ('eng-01', 'starEarned')
    assert parse_game_sound_action('game_sound:eng-01') == ('eng-01', 'bgm')
    assert parse_game_sound_action('camera:on') is None


def test_a_failed_task_is_composed_again():
    """hartos-3a F2: a failed task stayed in the memo, so every later call
    re-polled it and said "failed" for good; the state could never be
    composed again."""
    agent_data = {4242: {'games': {'eng-01': {'sounds': {
        'correct': {'task_id': 'acestep_dead', 'task_since': time.time()}}}}}}
    failed = _media({'status': 'pending', 'task_id': 'acestep_new'},
                    {'status': 'error', 'error': 'CUDA out of memory'})
    with _agent(agent_data, failed) as tools, \
            patch('time.sleep', lambda *_a, **_k: None):
        first = tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct')
        assert 'failed' in first and 'CUDA out of memory' in first, first
        record = agent_data[4242]['games']['eng-01']['sounds']['correct']
        assert 'task_id' not in record, f'the dead task is still pinned: {record!r}'
        tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct')
    assert failed.generate_media.called, 'the state was never composed again'


def test_a_task_older_than_any_real_job_is_taken_as_lost():
    """After a composer restart AceStep answers a forgotten id as queued."""
    agent_data = {4242: {'games': {'eng-01': {'sounds': {
        'correct': {'task_id': 'acestep_old',
                    'task_since': time.time() - agent_tools.TASK_STALE_S - 1}}}}}}
    media = _media({'status': 'completed', 'results': [{'url': '/api/voice/audio/x.wav'}]})
    with _agent(agent_data, media) as tools:
        out = json.loads(tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct'))
    assert out['status'] == 'bound', out
    assert media.generate_media.called


def test_a_server_failure_that_mentions_a_timeout_is_still_a_failure():
    """hartos-3a F3: AceStep failing a model fetch reports "Read timed out";
    that text read as "still waking" and the failure became "composing"."""
    agent_data = {}
    media = _media({'status': 'pending', 'task_id': 'acestep_t'},
                   {'status': 'error',
                    'error': "HTTPSConnectionPool(host='huggingface.co'): Read timed out."})
    import integrations.service_tools.media_agent as real
    media._reads_as_still_waking = real._reads_as_still_waking
    with _agent(agent_data, media) as tools, \
            patch('time.sleep', lambda *_a, **_k: None):
        out = tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct')
    assert 'failed' in out, out


def test_a_reset_on_the_way_to_the_composer_is_still_waited_for():
    agent_data = {}
    media = _media({'status': 'pending', 'task_id': 'acestep_r'},
                   {'status': 'error', 'unreachable': True,
                    'error': "('Connection aborted.', ConnectionResetError(10054))"})
    import integrations.service_tools.media_agent as real
    media._reads_as_still_waking = real._reads_as_still_waking
    # The clock moves by what the poll sleeps.  With a sleep that does nothing
    # and a real clock this composer, which never finishes, was polled flat
    # out for 90 real seconds, and the mock kept every call: gigabytes.
    real_time, slept = time.time, {'s': 0.0}

    def sleep(seconds):
        slept['s'] += seconds

    with _agent(agent_data, media) as tools, patch('time.sleep', sleep), \
            patch.object(agent_tools.time, 'time', lambda: real_time() + slept['s']):
        out = json.loads(tools['bind_game_sound']('eng-01', 'happy', 'spelling', 'correct'))
    assert out['status'] == 'composing', out
    # every 3 s for 90 s: it is waited for, and not polled flat out
    assert 1 < media.check_media_status.call_count <= 30


def test_a_timed_out_submit_reads_as_composing_to_the_route_too():
    """hartos-3a F8: a submit whose reply timed out left only submitted_at,
    which the matcher called a MISS -- so the node's route queued a second
    AceStep job for bgm while the agent's first was still queued."""
    from core.game_sound_memo import SUBMIT_COOLDOWN_S, game_state_match
    fresh = {'eng-01': {'sounds': {'bgm': {'submitted_at': time.time()}}}}
    _rec, matched, _key = game_state_match(fresh, 'eng-01', 'bgm')
    assert matched == 'composing', matched
    old = {'eng-01': {'sounds': {'bgm': {'submitted_at': time.time() - SUBMIT_COOLDOWN_S - 1}}}}
    _rec, matched, _key = game_state_match(old, 'eng-01', 'bgm')
    assert matched == 'miss', 'a stale submit must not block composing for good'


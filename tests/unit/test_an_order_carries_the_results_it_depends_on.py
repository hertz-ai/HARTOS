"""An action's order carries the receipts of the actions it depends on.

Results-in-order, stage 1 (design D:/claude_scratch/66e67cad/design_1201/
results_in_order.md, revision 2, cleared by hartos-91 12-01 with three
conditions).  A finished action's result reached the next action only as an
old chat turn, and the wire trim, which drops the oldest turns first, ate it:
the News Channel's combine step (action 3, depends on [1, 2]) lost the BBC
and Verge headlines and grew a rule per symptom in the trim.  Here the order
itself carries what its dependencies returned -- the ledger's receipt
(``Task.result``, written by commit_verified_action_completion), not the
verifier's retelling -- sized to the turn's measured message room.

The order is built by the real ``reuse_recipe._build_reuse_action_message``;
only the session's state is stubbed, and the elision store is kept in memory
so no test writes the real agent-data folder.
"""
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))

from agent_ledger import Task, TaskStatus, TaskType  # noqa: E402
from core.constants import ACTION_STEPS_SEPARATOR, MEMORY_ITEM_MAX_CHARS  # noqa: E402
from core.token_utils import count_tokens_for_text  # noqa: E402

OWNER = '10202'
SESSION = f'{OWNER}_1795883185646'
LABEL = 'Results of the actions this one uses:'
LOCAL = [{'model': 'local', 'base_url': 'http://127.0.0.1:8080/v1'}]


def _bbc(n=26):
    return '\n'.join(f'BBC item {i}: World headline number {i} | https://bbc.co.uk/news/{i}'
                     for i in range(n))


def _verge(n=10):
    return '\n'.join(f'Verge item {i}: Tech headline number {i} | https://theverge.com/{i}'
                     for i in range(n))


# The News Channel's saved flow (prompts/1795883185646_0_recipe.json, 12-01):
# 3 -> [1, 2], 4 -> [3], 5 -> [4]; 1 and 2 depend on nothing.
NEWS = [
    (1, 'crawl4ai: Fetch RSS feed http://feeds.bbci.co.uk/news/world/rss.xml and parse', []),
    (2, 'crawl4ai: Fetch RSS feed https://www.theverge.com/rss/index.xml and parse', []),
    (3, 'Logic: Combine results, sort by importance, select top 3 stories', [1, 2]),
    (4, 'Action: Construct response with one short sentence per story', [3]),
    (5, 'send_message_to_user: Send the 3 headlines as a notification', [4]),
]


class _Ledger:
    """The two things the order reads off a SmartLedger: ``tasks`` by id and
    ``get_task``."""

    def __init__(self):
        self.tasks = {}

    def get_task(self, task_id):
        return self.tasks.get(task_id)


def _task(action_id, text, status=TaskStatus.PENDING, result=None):
    t = Task(f'action_{action_id}', text, TaskType.PRE_ASSIGNED, status=status)
    t.result = result
    return t


class _Store:
    """save_agent_data / load_agent_data in memory: the elision store's two
    calls, so a cut receipt's pointer can be read back without a disk."""

    def __init__(self):
        self.items = {}
        self.fail = False

    def save(self, key, value):
        if self.fail:
            return False
        self.items[key] = value
        return True

    def load(self, key):
        return self.items.get(key, {})


@pytest.fixture
def order(monkeypatch):
    pytest.importorskip('flask')
    import flask
    import core.cache_loaders as cl
    import core.llm_outbound_logger as lol
    import hartos.reuse_recipe as rr
    from hartos.helper import Action

    store = _Store()
    monkeypatch.setattr(cl, 'save_agent_data', store.save)
    monkeypatch.setattr(cl, 'load_agent_data', store.load)
    monkeypatch.setattr(lol, '_evict_elided', lambda: None)
    real_room = lol.turn_message_room
    room = {'tokens': 3072, 'real': False}
    monkeypatch.setattr(lol, 'turn_message_room',
                        lambda cl: real_room(cl) if room['real'] else room['tokens'])
    # The window the wire reads (the spawn path's own setting), so no test
    # asks a running server; the seat that answers has a short system prompt
    # unless a test gives it a long one.
    import hartos.helper as hh
    import hartos.lifecycle_hooks as lh
    monkeypatch.setenv('HEVOLVE_LLAMA_CTX_SIZE', '12288')
    monkeypatch.setenv('HEVOLVE_LLAMA_SLOTS', '1')
    # The local server is the fixture's 127.0.0.1:8080, whatever this machine
    # has running or its HEVOLVE_LOCAL_LLM_URL says (review of eeaab34c8, F2:
    # with the live ports dead, the seat read as hosted and 19 tests failed).
    monkeypatch.setattr(lol, '_target_ports', lambda: {8080})
    monkeypatch.setattr(hh, 'get_llm_config', lambda *a, **k: {'config_list': LOCAL})
    seat = SimpleNamespace(system_message='You are News Channel.',
                           llm_config={'config_list': LOCAL, 'max_tokens': 2048})
    group = {'chat': SimpleNamespace(agents=[seat])}
    monkeypatch.setattr(lh, 'get_registered_groupchat', lambda up: group['chat'])
    app = flask.Flask('order_results')

    def _build(action_id, flow=NEWS, done=None, *, states=None, names_deps=True,
               words=None, steps=None):
        """The order of ``action_id`` in ``flow``, with ``done`` {id: receipt}
        COMPLETED and ``states`` {id: TaskStatus} for the rest."""
        actions, recipe = [], []
        for aid, text, deps in flow:
            actions.append({'action_id': aid, 'action': text})
            saved = {'action_id': aid, 'action': text,
                     'recipe': steps if steps is not None else [
                         {'steps': 'crawl4ai_crawl(url)', 'tool_name': 'crawl4ai_crawl'}]}
            if names_deps:
                saved['actions_this_action_depends_on'] = list(deps)
            recipe.append(saved)
        ledger = _Ledger()
        for aid, text, _deps in flow:
            if done and aid in done:
                ledger.tasks[f'action_{aid}'] = _task(aid, text, TaskStatus.COMPLETED, done[aid])
            else:
                ledger.tasks[f'action_{aid}'] = _task(
                    aid, text, (states or {}).get(aid, TaskStatus.PENDING))
        task = Action(actions)
        task.ledger = ledger
        monkeypatch.setitem(rr.user_tasks, SESSION, task)
        monkeypatch.setitem(rr.recipes, SESSION, {'actions': recipe})
        with app.app_context():
            return rr._build_reuse_action_message(SESSION, action_id, user_words=words)

    def _create(action_no, done, words='', flow=NEWS):
        """CREATE's order of ``action_no``: its flow's actions are the plan's
        plain strings and its ledger tasks are named by position."""
        import hartos.create_recipe as cr
        strings = [text for _aid, text, _deps in flow]
        ledger = _Ledger()
        for pos, text in enumerate(strings, 1):
            ledger.tasks[f'action_{pos}'] = (
                _task(pos, text, TaskStatus.COMPLETED, done[pos]) if pos in done
                else _task(pos, text))
        task = Action(strings)
        task.ledger = ledger
        monkeypatch.setitem(cr.user_tasks, SESSION, task)
        with app.app_context():
            return cr._order_with_results(
                SESSION, action_no, cr.step_instruction(action_no, strings[action_no - 1], words))

    _build.store = store
    _build.room = room
    _build.lol = lol
    _build.create = _create
    _build.seat = seat
    _build.group = group
    return _build


def _results_part(message):
    """What sits between the order's head and its steps."""
    head, _sep, _steps = message.partition(ACTION_STEPS_SEPARATOR)
    return head


# -- the News Channel ----------------------------------------------------------

def test_the_combine_step_carries_both_feeds(order):
    msg = order(3, done={1: _bbc(), 2: _verge()})
    before_steps = _results_part(msg)
    assert LABEL in before_steps
    assert 'BBC item 0' in before_steps and 'BBC item 25' in before_steps
    assert 'Verge item 0' in before_steps and 'Verge item 9' in before_steps


def test_the_order_still_names_its_action_first_and_its_steps_last(order):
    from hartos.lifecycle_hooks import dispatch_action_id
    msg = order(3, done={1: _bbc(), 2: _verge()})
    assert dispatch_action_id(msg) == 3
    head, sep, steps = msg.partition(ACTION_STEPS_SEPARATOR)
    assert sep and 'crawl4ai_crawl' in steps and 'BBC item' not in steps


def test_an_action_gets_only_what_it_depends_on(order):
    msg = order(4, done={1: _bbc(), 2: _verge(), 3: 'Top 3: A; B; C'})
    part = _results_part(msg)
    assert 'Top 3: A; B; C' in part
    assert 'BBC item' not in part and 'Verge item' not in part


def test_an_independent_action_in_a_flow_that_names_dependencies_gets_nothing(order):
    """Action 2 (the Verge crawl) names [] in a flow that names
    dependencies: it uses nothing, so its order is as it was."""
    msg = order(2, done={1: _bbc()})
    assert LABEL not in msg and 'BBC item' not in msg


def test_the_first_action_is_unchanged(order):
    msg = order(1)
    assert LABEL not in msg
    assert msg.startswith('Perform this action -> Action #1:')


# -- falling back ----------------------------------------------------------------

def test_a_flow_that_names_no_dependencies_uses_every_earlier_action(order):
    """78% of saved actions name no dependencies, and CREATE writes them only
    at the flow end: such an order carries every earlier action's receipt."""
    msg = order(3, done={1: _bbc(), 2: _verge()}, names_deps=False)
    part = _results_part(msg)
    assert 'BBC item 0' in part and 'Verge item 0' in part


def test_ids_that_name_no_earlier_action_fall_back_to_every_earlier_action(order):
    """#225: a 3-action flow saved [32..36] as action 3's dependencies."""
    flow = NEWS[:2] + [(3, NEWS[2][1], [32, 33, 34, 35, 36])]
    msg = order(3, flow=flow, done={1: _bbc(), 2: _verge()})
    part = _results_part(msg)
    assert 'BBC item 0' in part and 'Verge item 0' in part


def test_a_later_action_is_never_a_dependency(order):
    flow = NEWS[:2] + [(3, NEWS[2][1], [1, 4])] + NEWS[3:]
    msg = order(3, flow=flow, done={1: _bbc(), 2: _verge(), 4: 'FUTURE RESULT'})
    part = _results_part(msg)
    assert 'BBC item 0' in part and 'FUTURE RESULT' not in part


# -- a dependency that did not complete ---------------------------------------

@pytest.mark.parametrize('status', [TaskStatus.FAILED, TaskStatus.SKIPPED,
                                    TaskStatus.PENDING, TaskStatus.IN_PROGRESS])
def test_a_dependency_that_did_not_complete_is_written_with_its_state(order, status):
    """hartos-91's condition 2: its real state, never "no result yet" -- a
    failed step's result will never come, and "yet" tells the model to wait."""
    msg = order(3, done={1: _bbc()}, states={2: status})
    part = _results_part(msg)
    assert 'BBC item 0' in part
    line = next(ln for ln in part.splitlines() if ln.startswith('Action 2'))
    assert status.value in line
    assert 'yet' not in line.lower()


def test_a_completed_dependency_with_no_receipt_says_so(order):
    msg = order(3, done={1: _bbc(), 2: ''})
    line = next(ln for ln in _results_part(msg).splitlines() if ln.startswith('Action 2'))
    assert 'completed' in line and 'no result' in line


# -- the size ------------------------------------------------------------------------

def test_many_earlier_actions_stay_inside_the_turns_message_room(order):
    """hartos-91's condition 3: the receipts share the turn's measured message
    room (turn_message_room), not one 16,000-character cap each.  Eleven big
    receipts in a flow that names no dependencies must leave the whole order
    inside the room."""
    order.room['tokens'] = 1024
    flow = [(i, f'Step {i}: gather part {i}', []) for i in range(1, 13)]
    done = {i: f'part {i} ' + ('lorem ipsum dolor sit amet ' * 120) for i in range(1, 12)}
    msg = order(12, flow=flow, done=done, names_deps=False)
    assert count_tokens_for_text(msg) <= 1024
    part = _results_part(msg)
    for i in range(1, 12):
        assert f'Action {i} ' in part


def test_a_short_receipt_is_kept_whole_beside_long_ones(order):
    """The existing splitter's rule (fit_texts_to_token_budget): a receipt
    shorter than an equal share keeps all of it."""
    order.room['tokens'] = 1024
    long = 'lorem ipsum dolor sit amet ' * 400
    msg = order(3, done={1: long, 2: _verge(3)})
    part = _results_part(msg)
    assert _verge(3) in part


def test_a_cut_receipt_points_to_the_whole_and_only_its_owner_reads_it(order):
    order.room['tokens'] = 1024
    big = _bbc(400)
    msg = order(3, done={1: big, 2: _verge()})
    lol = order.lol
    pointers = lol.parse_elided_pointers(msg)
    assert len(pointers) == 1
    pid, n_chars, kind = pointers[0]
    assert n_chars == len(big) and kind == 'an action result'
    assert lol.read_elided(pid, lol.elision_scope(user_id=OWNER)) == big
    assert lol.read_elided(pid, lol.elision_scope(user_id='99999')) is None


def test_a_receipt_that_cannot_be_saved_gets_a_plain_mark_not_a_pointer(order):
    order.room['tokens'] = 1024
    order.store.fail = True
    msg = order(3, done={1: _bbc(400), 2: _verge()})
    assert order.lol.parse_elided_pointers(msg) == []
    assert ' ...[cut]' in msg


def test_a_hosted_model_keeps_each_receipt_to_the_memory_item_bound(order):
    """No window is read for a hosted model (turn_message_room is None), so
    each receipt keeps the memory rows' existing bound."""
    order.room['tokens'] = None
    big = 'x' * (MEMORY_ITEM_MAX_CHARS + 5000)
    msg = order(3, done={1: big, 2: _verge()})
    part = _results_part(msg)
    assert _verge() in part
    line = next(ln for ln in part.splitlines() if ln.startswith('Action 1'))
    assert len(line) < MEMORY_ITEM_MAX_CHARS + 200
    assert len(order.lol.parse_elided_pointers(line)) == 1


def test_a_hosted_model_bounds_the_whole_results_section_not_each_receipt(order):
    """Review of eeaab34c8, F1: on a hosted model each receipt was cut to
    MEMORY_ITEM_MAX_CHARS but their sum was not, and every CREATE order
    repeats all earlier receipts, so the cost grew with the square of the
    flow: action 15 of a long flow carried 14 receipts, 224,355 characters
    (~136K tokens) on central's paid model.  The whole section now keeps the
    one bound, shared by the same splitter as a local room, every cut
    receipt pointing to its whole."""
    order.room['tokens'] = None
    flow = [(i, f'Step {i}: gather part {i}', []) for i in range(1, 16)]
    done = {i: f'part {i} ' + ' '.join(f'finding {i}.{j}' for j in range(1800))
            for i in range(1, 15)}
    assert all(len(r) > MEMORY_ITEM_MAX_CHARS for r in done.values())
    msg = order.create(15, done, flow=flow)
    results = msg.split(LABEL, 1)[1]
    lines = [ln for ln in results.splitlines() if ln.startswith('Action ')]
    assert [ln.split(' ', 2)[1] for ln in lines] == [str(i) for i in range(1, 15)]
    pointers = order.lol.parse_elided_pointers(results)
    assert len(pointers) == 14
    pointer_chars = sum(len(order.lol.elided_pointer(pid, n, kind)) for pid, n, kind in pointers)
    label_chars = sum(len(ln.split(': ', 1)[0]) + 2 for ln in lines)
    # About one bound of receipt text in all (the bound is the token cost of
    # the results' own first MEMORY_ITEM_MAX_CHARS characters, so it holds
    # in tokens, not to the character), never one bound per receipt.
    receipt_chars = len(results) - pointer_chars - label_chars
    assert receipt_chars < 2 * MEMORY_ITEM_MAX_CHARS, receipt_chars
    pid, n_chars, _kind = pointers[0]
    assert order.lol.read_elided(pid, order.lol.elision_scope(user_id=OWNER)) == done[1]


def test_the_room_is_the_live_windows_message_room(order, monkeypatch):
    """Nothing stubbed between the config list and the room: the window the
    wire reads (HEVOLVE_LLAMA_CTX_SIZE over HEVOLVE_LLAMA_SLOTS, the spawn
    path's own setting) gives a 1,024-token message room at 4,096, and the
    order fits it."""
    import hartos.helper as hh
    monkeypatch.setenv('HEVOLVE_LLAMA_CTX_SIZE', '4096')
    monkeypatch.setenv('HEVOLVE_LLAMA_SLOTS', '1')
    cfg = [{'model': 'local', 'base_url': 'http://127.0.0.1:8080/v1'}]
    monkeypatch.setattr(hh, 'get_llm_config', lambda *a, **k: {'config_list': cfg})
    order.room['real'] = True
    assert order.lol.turn_message_room(cfg) == 1024, 'fixture: not the local window'
    msg = order(3, done={1: _bbc(400), 2: _verge(200)})
    assert count_tokens_for_text(msg) <= 1024
    assert len(order.lol.parse_elided_pointers(msg)) == 2


# -- the request's budget: never paid for with a system prompt ------------------

def _long_system():
    """A system prompt that alone overflows the 12,288 slot's message budget,
    as the 4B agent's (24,734 chars beside 25 tool schemas) does; distinct
    numbered rules, so it tokenizes like prose, not like one repeated
    phrase."""
    return '\n'.join(f'Rule {i}: use tool {i % 25} when step {i} asks for item {i * 7}, '
                     f'then report what it returned in field r{i}.' for i in range(900))


#: Action 3 as an independent action ([] in a flow that names dependencies):
#: its order is the one the builder wrote before results-in-order.
_PLAIN_3 = NEWS[:2] + [(3, NEWS[2][1], [])] + NEWS[3:]


def test_a_seat_whose_system_prompt_fills_the_slot_gets_an_unchanged_order(order):
    """hartos-91 12-01: on the 4B a 10,919-character order cut the kept
    system prompt from 13,363 to 1,650 characters.  When the seat's own
    system prompt already fills the request budget the order is as it was."""
    order.seat.system_message = _long_system()
    msg = order(3, done={1: _bbc(), 2: _verge()})
    assert msg == order(3, flow=_PLAIN_3, done={1: _bbc(), 2: _verge()})
    assert LABEL not in msg and 'BBC item' not in msg


def test_with_no_seat_known_on_the_local_model_the_order_is_unchanged(order):
    order.group['chat'] = None
    msg = order(3, done={1: _bbc(), 2: _verge()})
    assert LABEL not in msg and 'BBC item' not in msg


def test_the_wire_keeps_as_much_system_prompt_as_before(order, monkeypatch):
    """The 4B shape through the real wire trim: a seat whose system prompt
    overflows the slot, its order before and after.  The system prompt kept
    is the same, character for character."""
    lol = order.lol
    system = _long_system()
    order.seat.system_message = system
    monkeypatch.setattr(lol, '_server_prompt_tokens', lambda body: None)
    before = order(3, flow=_PLAIN_3, done={1: _bbc(), 2: _verge()})
    after = order(3, done={1: _bbc(), 2: _verge()})

    def kept(order_text):
        body = {'model': 'local', 'max_tokens': 2048, 'messages': [
            {'role': 'system', 'content': system},
            {'role': 'user', 'name': 'User', 'content': order_text}]}
        out = lol.ContextFit.trim_to_budget(body)[0]
        return out['messages'][0]['content']

    assert len(kept(before)) < len(system), 'fixture: the system prompt must overflow'
    assert kept(after) == kept(before)


def test_a_tight_room_cuts_each_receipt_to_fit_and_points_to_the_rest(order):
    """Between nothing and everything: the receipts share what is left after
    their lines, each cut one ending with its pointer, and the whole order
    stays inside the room."""
    plain = count_tokens_for_text(order(3, flow=_PLAIN_3, done={1: _bbc(), 2: _verge()}))
    room = plain + 160
    order.room['tokens'] = room
    msg = order(3, done={1: _bbc(400), 2: _verge(200)})
    assert LABEL in msg
    assert len(order.lol.parse_elided_pointers(msg)) == 2
    assert 'BBC item 399' not in msg and 'Verge item 199' not in msg
    assert count_tokens_for_text(msg) <= room


# -- CREATE ----------------------------------------------------------------------------

def test_a_create_order_carries_every_earlier_action(order):
    """CREATE writes dependencies only at the flow end, so its order uses
    every earlier action; the person's words stay where step_instruction
    put them, before the results."""
    msg = order.create(3, done={1: _bbc(), 2: _verge()}, words='Only sports news please')
    assert msg.startswith('Execute Action 3: ')
    words_at = msg.index('Only sports news please')
    assert words_at < msg.index(LABEL) < msg.index('BBC item 0') < msg.index('Verge item 0')


def test_creates_next_action_order_carries_the_results(order, monkeypatch):
    import hartos.create_recipe as cr
    order.create(1, done={})
    cr.user_tasks[SESSION].current_action = 2
    for pos, receipt in ((1, _bbc()), (2, _verge())):
        t = cr.user_tasks[SESSION].ledger.tasks[f'action_{pos}']
        t.status, t.result = TaskStatus.COMPLETED, receipt

    def _next(up):
        cr.user_tasks[up].current_action += 1
    monkeypatch.setattr(cr, 'safe_increment_action', _next)
    monkeypatch.setitem(cr.task_time, 'p1', {})
    import flask
    with flask.Flask('next_action').app_context():
        msg = cr.get_execute_next_action_message('p1', SESSION)
    assert msg.startswith('Execute Action 3: ')
    assert 'BBC item 0' in msg and 'Verge item 0' in msg


def test_the_first_create_order_is_unchanged(order):
    import hartos.create_recipe as cr
    msg = order.create(1, done={}, words='hi')
    assert msg == cr.step_instruction(1, NEWS[0][1], 'hi')


def test_the_persons_words_come_before_the_results(order):
    msg = order(3, done={1: _bbc(), 2: _verge()}, words='Only sports news please')
    part = _results_part(msg)
    assert part.index('Only sports news please') < part.index(LABEL)

"""The model bus has one getter, and the callers that ask for it reach it.

#474 G2 #6 (21 Dec, installed build 34194509 / fa5d404a1): no getter existed
in model_bus_service.py, so eight call sites in seven files raised
ImportError and did nothing. The benchmark prover recorded
'model_bus_unavailable' on all 1,470 of its shards since 13 Aug. The only
working caller was the TTS clean-up, because it built and kept its own bus.

These tests import the real code, replace only the bus class (the
boundary), and check what each caller does with the one kept bus.
"""
import logging
import threading
from types import SimpleNamespace

import pytest

from integrations.agent_engine import model_bus_service as mbs


class _FakeBus:
    """Stands in for ModelBusService and records every infer call."""

    built = []

    def __init__(self):
        _FakeBus.built.append(self)
        self.calls = []

    def infer(self, model_type='llm', prompt='', options=None):
        self.calls.append({'model_type': model_type, 'prompt': prompt,
                           'options': options})
        return {'response': 'The answer is 42', 'model': 'fake-local'}


@pytest.fixture
def fake_bus_class(monkeypatch):
    _FakeBus.built = []
    monkeypatch.setattr(mbs, '_BUS', None, raising=False)
    monkeypatch.setattr(mbs, 'ModelBusService', _FakeBus)
    return _FakeBus


def test_one_bus_is_built_and_kept(fake_bus_class):
    first = mbs.get_model_bus_service()
    assert mbs.get_model_bus_service() is first
    assert len(fake_bus_class.built) == 1


def test_racing_first_calls_build_one_bus(monkeypatch):
    built = []
    gate = threading.Barrier(8)

    class SlowBus:
        def __init__(self):
            built.append(self)
            threading.Event().wait(0.05)  # widen the race window

    monkeypatch.setattr(mbs, '_BUS', None, raising=False)
    monkeypatch.setattr(mbs, 'ModelBusService', SlowBus)
    got = []

    def first_call():
        gate.wait()
        got.append(mbs.get_model_bus_service())

    threads = [threading.Thread(target=first_call) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert len(built) == 1
    assert len(got) == 8 and all(b is built[0] for b in got)


def test_a_bus_that_cannot_be_built_is_none_says_why_and_is_tried_again(
        monkeypatch, caplog):
    class BrokenBus:
        def __init__(self):
            raise RuntimeError('no backends module')

    monkeypatch.setattr(mbs, '_BUS', None, raising=False)
    monkeypatch.setattr(mbs, 'ModelBusService', BrokenBus)
    with caplog.at_level(logging.WARNING, logger='hevolve.model_bus'):
        assert mbs.get_model_bus_service() is None
    assert any('no backends module' in r.getMessage() for r in caplog.records)

    _FakeBus.built = []
    monkeypatch.setattr(mbs, 'ModelBusService', _FakeBus)
    assert isinstance(mbs.get_model_bus_service(), _FakeBus)


def test_the_tts_clean_up_uses_the_one_bus(fake_bus_class):
    from integrations.channels.media import tts_text_normalizer as norm
    assert norm._get_model_bus() is mbs.get_model_bus_service()
    assert len(fake_bus_class.built) == 1


def test_the_prover_asks_the_bus_only_for_questions_with_an_answer_key(
        fake_bus_class):
    from integrations.agent_engine.hive_benchmark_prover import (
        HiveBenchmarkProver)
    prover = object.__new__(HiveBenchmarkProver)
    problems = [
        {'id': 'g1', 'type': 'math', 'question': 'What is 6 x 7?',
         'correct_answer': '42'},
        # A generated stub: no answer key, so nothing can grade its answer.
        {'id': 's1', 'type': 'mcq', 'prompt': (
            'Multiple choice question #1. Evaluate using hive context.')},
    ]
    result = prover._solve_with_local_llm(problems, 'gsm8k_mini')

    assert result.get('note') != 'model_bus_unavailable'
    bus = fake_bus_class.built[0]
    assert [c['prompt'].split('\n')[0] for c in bus.calls] == [
        'What is 6 x 7?']
    assert result['gradable'] == 1
    assert result['problems_solved'] == 1
    assert result['score'] == 1.0
    assert result['model_name'] == 'fake-local'


def test_a_stub_only_shard_sends_nothing_to_the_bus(fake_bus_class):
    from integrations.agent_engine.hive_benchmark_prover import (
        HiveBenchmarkProver)
    prover = object.__new__(HiveBenchmarkProver)
    stubs = [{'id': f's{i}', 'type': 'mcq',
              'prompt': f'Multiple choice question #{i}.'} for i in range(5)]
    result = prover._solve_with_local_llm(stubs, 'mmlu_mini')

    assert fake_bus_class.built[0].calls == []
    assert result['ungraded'] is True and result['score'] is None


def test_the_review_summary_reaches_the_bus_as_its_prompt(fake_bus_class):
    from core.platform.pr_guardian import PRGuardian
    comment = PRGuardian.generate_review_comment({
        'passed': False, 'files_analyzed': 1,
        'all_violations': [{'rule': 'file_length', 'severity': 'warning',
                            'message': 'a.py: 900 lines (max 800)'}],
    })
    call = fake_bus_class.built[0].calls[0]
    assert call['prompt'].startswith('Summarize these code review violations')
    assert '### Summary\nThe answer is 42' in comment


class _NoModelBus(_FakeBus):
    """A bus that reaches no model: the reply ModelBusService._route_llm
    gives when no backend answers ({'error': ..., 'response': None})."""

    def infer(self, model_type='llm', prompt='', options=None):
        super().infer(model_type, prompt, options)
        return {'error': 'No LLM backend available', 'response': None}


@pytest.fixture
def no_model_bus_class(monkeypatch):
    _FakeBus.built = []
    monkeypatch.setattr(mbs, '_BUS', None, raising=False)
    monkeypatch.setattr(mbs, 'ModelBusService', _NoModelBus)
    return _NoModelBus


_ANALYSIS_WITH_AN_ANTI_PATTERN = {
    'self_aware': True,
    'affected_subsystems': ['platform_layer'],
    'suggestions': [],
    'pattern_matches': {
        'anti_patterns': [{'pattern': 'bare_except', 'line': 5,
                           'description': 'Bare except'}],
        'good_patterns': [],
    },
}


def test_the_model_s_suggestion_is_added(fake_bus_class):
    from core.platform.evolution_engine import EvolutionEngine
    suggestions = EvolutionEngine.suggest_improvements(
        _ANALYSIS_WITH_AN_ANTI_PATTERN)

    assert fake_bus_class.built[0].calls[0]['prompt'].startswith(
        'Suggest improvements for HART OS code changes')
    assert suggestions[-1] == 'The answer is 42'


def test_a_bus_that_reaches_no_model_adds_no_suggestion(no_model_bus_class):
    from core.platform.evolution_engine import EvolutionEngine
    suggestions = EvolutionEngine.suggest_improvements(
        _ANALYSIS_WITH_AN_ANTI_PATTERN)

    assert len(no_model_bus_class.built[0].calls) == 1
    assert all(isinstance(s, str) and s for s in suggestions), suggestions
    assert 'Anti-pattern detected' in ' '.join(suggestions)


_TWO_KEYED_QUESTIONS = [
    {'id': 'g1', 'type': 'math', 'question': 'What is 6 x 7?',
     'correct_answer': '42'},
    {'id': 'g2', 'type': 'mcq', 'question': 'Pick B.',
     'choices': ['x', 'y'], 'correct_answer': 'B'},
]


def test_a_shard_no_model_answered_is_a_failed_shard(no_model_bus_class,
                                                      caplog):
    """A model that is down must never read as a 0% benchmark score: the
    shard has no result, so _collect_results marks it failed."""
    from integrations.agent_engine.hive_benchmark_prover import (
        HiveBenchmarkProver)
    prover = object.__new__(HiveBenchmarkProver)
    with caplog.at_level(logging.WARNING):
        result = prover._solve_with_local_llm(_TWO_KEYED_QUESTIONS,
                                              'gsm8k_mini')

    assert len(no_model_bus_class.built[0].calls) == 2
    assert result is None
    assert any('No LLM backend available' in r.getMessage()
               for r in caplog.records if r.levelno == logging.WARNING)


def test_a_question_no_model_answered_is_not_counted_wrong(monkeypatch):
    class HalfBus(_FakeBus):
        def infer(self, model_type='llm', prompt='', options=None):
            super().infer(model_type, prompt, options)
            if len(self.calls) == 1:
                return {'response': 'The answer is 42', 'model': 'fake-local'}
            return {'error': 'All LLM backends failed', 'response': None}

    _FakeBus.built = []
    monkeypatch.setattr(mbs, '_BUS', None, raising=False)
    monkeypatch.setattr(mbs, 'ModelBusService', HalfBus)
    from integrations.agent_engine.hive_benchmark_prover import (
        HiveBenchmarkProver)
    prover = object.__new__(HiveBenchmarkProver)
    result = prover._solve_with_local_llm(_TWO_KEYED_QUESTIONS, 'gsm8k_mini')

    assert result['gradable'] == 1
    assert result['problems_solved'] == 1
    assert result['score'] == 1.0


def test_a_shard_with_no_bus_is_a_failed_shard(monkeypatch):
    class BrokenBus:
        def __init__(self):
            raise RuntimeError('no backends module')

    monkeypatch.setattr(mbs, '_BUS', None, raising=False)
    monkeypatch.setattr(mbs, 'ModelBusService', BrokenBus)
    from integrations.agent_engine.hive_benchmark_prover import (
        HiveBenchmarkProver)
    prover = object.__new__(HiveBenchmarkProver)
    result = prover._solve_with_local_llm(_TWO_KEYED_QUESTIONS[:1],
                                          'gsm8k_mini')

    assert result is None


def test_a_run_of_ungraded_shards_adds_up_to_no_score():
    """Since the bus is reached, a stub shard comes back ungraded with no
    score, and _collect_results copies that None into the shard row it
    hands to _aggregate_results (hive_benchmark_prover.py ~2099)."""
    from integrations.agent_engine.hive_benchmark_prover import (
        HiveBenchmarkProver)
    prover = object.__new__(HiveBenchmarkProver)
    row = {'shard_index': 0, 'node_id': 'local', 'status': 'ungraded',
           'problems_solved': 0, 'problems_total': 5, 'score': None,
           'ungraded': True, 'time_seconds': 0.1, 'result': {}}

    out = prover._aggregate_results([row])

    assert out['valid'] is False and out['score'] is None
    assert out['ungraded_shards'] == 1
    assert out['per_node'][0]['score'] is None


def test_the_video_cpu_voice_fallback_reaches_the_bus(fake_bus_class):
    from integrations.agent_engine.video_orchestrator import VideoOrchestrator
    orchestrator = object.__new__(VideoOrchestrator)
    req = SimpleNamespace(user_id='u1', voice_name='', request_id='r1')
    result = orchestrator._tts_cpu_fallback('Hello there', 'uid1', req)

    call = fake_bus_class.built[0].calls[0]
    assert call['model_type'] == 'tts' and call['prompt'] == 'Hello there'
    assert result.success is True


# ── challenge() on a run that measured nothing (rv_68c3 F1) ─────────────
# Since a stub shard comes back ungraded and an unreached shard fails, a run
# can be invalid with score None. challenge() must say "not measured" and
# publish nothing, never raise on the None or name the hive the winner.

_UNGRADED_ROW = {'shard_index': 0, 'node_id': 'local', 'status': 'ungraded',
                 'problems_solved': 0, 'problems_total': 5, 'score': None,
                 'ungraded': True, 'time_seconds': 0.1, 'result': {}}


@pytest.fixture
def challenger(monkeypatch):
    """A prover whose run is the real _aggregate_results over the given
    shard rows, with the event sender recorded instead of sent."""
    from core.platform import events
    from integrations.agent_engine.hive_benchmark_prover import (
        HiveBenchmarkProver)
    sent = []
    monkeypatch.setattr(events, 'emit_event',
                        lambda topic, data=None, async_=True:
                        sent.append((topic, data)))
    prover = object.__new__(HiveBenchmarkProver)

    def with_rows(rows):
        prover.run_distributed_benchmark = (
            lambda benchmark: prover._aggregate_results(rows))
        return prover
    return SimpleNamespace(prover=prover, with_rows=with_rows, sent=sent)


@pytest.mark.parametrize('opponent', ['gpt-5.4', 'no-such-model'])
def test_a_challenge_on_a_run_that_measured_nothing_names_no_winner(
        challenger, opponent):
    prover = challenger.with_rows([_UNGRADED_ROW])

    result = prover.challenge(opponent, 'mmlu_mini')

    assert result['hive_score'] is None
    assert result['winner'] is None and result['margin'] is None
    assert 'UNGRADED' in result['failure_reason']
    assert challenger.sent == []


def test_a_challenge_on_a_benchmark_with_no_questions_names_no_winner(
        challenger):
    """The run's no-problems answer carried a made-up 0.0, so the opponent
    was named the winner and the result was published."""
    prover = challenger.prover
    prover._fetch_problems = lambda name, config: []

    result = prover.challenge('gpt-5.4', 'mmlu_mini')

    assert result['hive_score'] is None
    assert result['winner'] is None and result['margin'] is None
    assert 'no problems' in result['failure_reason']
    assert challenger.sent == []


def test_a_challenge_on_a_measured_run_still_names_the_winner(challenger):
    graded = dict(_UNGRADED_ROW, status='completed', ungraded=False,
                  problems_solved=5, score=0.95)
    prover = challenger.with_rows([graded])

    result = prover.challenge('gpt-5.4', 'mmlu_mini')

    assert result['hive_score'] == 0.95
    assert result['winner'] == 'hive' and result['margin'] == 0.05
    assert [topic for topic, _ in challenger.sent] == [
        'hive.benchmark.challenge']


def test_a_keyed_question_the_scorer_cannot_grade_is_not_sent(fake_bus_class):
    """rv_68c3 F2: only mcq and math answers are compared with the key.
    Code was scored by function shape and every other type by length, so a
    keyed GAIA set (type 'agent') would score almost 100% and be posted."""
    from integrations.agent_engine.hive_benchmark_prover import (
        HiveBenchmarkProver)
    prover = object.__new__(HiveBenchmarkProver)
    keyed_but_ungradable = [
        {'id': 'a1', 'type': 'agent', 'question': 'Which river is longest?',
         'answer': 'Nile'},
        {'id': 'r1', 'type': 'reasoning', 'question': 'Why is ice light?',
         'correct_answer': 'It is less dense than water'},
        {'id': 'c1', 'type': 'code', 'question': 'Write add(a, b).',
         'tests': ['assert add(1, 2) == 3']},
    ]
    result = prover._solve_with_local_llm(keyed_but_ungradable, 'gaia_mini')

    assert fake_bus_class.built[0].calls == []
    assert result['ungraded'] is True and result['score'] is None

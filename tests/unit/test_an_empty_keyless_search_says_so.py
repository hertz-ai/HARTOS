"""An empty web search says so, in words, instead of handing back [].

WHAT WENT WRONG (live, source Nunba on the local 4B, 18 Nov 2026 20:56 IST,
a test account): the research agent was asked "How do speech therapy apps
help children with speech delay?".  Its first google_search came back as the
two characters "[]": the keyless engines answered nothing that moment, and a
desktop has no Google key, so helper.top5_results fell to its
`if search is None: return []` exit.  With no links in its window, the
model's next step crawled two healthline.com links that no search had given
(both 404) and then asked the person what they wanted.  A minute later the
same search returned five real links.

The google_search tool agents call is core/agent_tools.google_search ->
helper.top5_results.  hart_intelligence_entry has its own top5_results whose
empty exits already answer in words (test_google_search_empty_is_diagnosable);
the helper's copy, the one that runs, did not.

THE RULE
  When the keyless search is empty and no Google key is set, top5_results
  returns, in words, that the search gave nothing usable and what to do: not
  make up a link, tell the person, and the owner's fix.  A keyless search
  that found results returns them unchanged.

  Owner 2026-12-01 (D1): an empty search counts as a failure.  The words
  were "search again with other words"; the desktop agent then searched
  three times (2026-11-29 11:25-11:27) and answered without a result.  The
  answer is now the one google_search refusal
  (core.constants.search_refused_result), whose mode lets the step finish
  without the search.

    python -m pytest tests/unit/test_an_empty_keyless_search_says_so.py -q --noconftest
"""
import logging
import types

import hartos.helper as helper
from tests.unit.tool_reply import reply_of

ROWS = [{'text': 'Speech Therapy Apps — help children practise (https://example.org/a)',
         'source': ['https://example.org/a'], 'method': 'serp_snippets'}]


def _searched(query):
    """hartos.helper.top5_results's answer as the model reads it: its rows,
    or the text of the refusal it raises (design d2: an empty search is a
    failed call, raised; tests/unit/tool_reply)."""
    return reply_of(helper.top5_results, query)


def _rig(monkeypatch, keyless):
    monkeypatch.setattr(helper, 'current_app',
                        types.SimpleNamespace(logger=logging.getLogger('t')))
    monkeypatch.setattr(helper, '_keyless_top5', lambda q: keyless)
    monkeypatch.setattr(helper, 'search', None)


def test_an_empty_search_on_a_machine_with_no_key_says_nothing_was_found(monkeypatch):
    _rig(monkeypatch, [])
    out = _searched('speech therapy apps for children')
    assert isinstance(out, str) and out, out
    assert 'no search engine gave a usable answer' in out
    assert 'Do not make up a link' in out
    assert 'Search again' not in out
    assert 'Do not call google_search again now' in out


def test_the_answer_is_not_the_empty_list_the_model_cannot_read(monkeypatch):
    _rig(monkeypatch, [])
    out = _searched('speech therapy apps for children')
    assert out != [] and str(out) != '[]'


def test_the_answer_is_the_one_search_refusal_the_gates_read_as_empty(monkeypatch):
    """rv_4301 S1: the REUSE gate reads the empty search's answer as an empty
    lookup, so it has one definition: search_refused_result, which
    is_empty_search_result reads (D1)."""
    from core import constants
    from core.tool_refusal import refusal_lets_step_finish
    _rig(monkeypatch, [])
    out = _searched('speech therapy apps for children')
    assert constants.is_empty_search_result(out) and constants.tool_result_is_empty(out)
    assert refusal_lets_step_finish(out, 'google_search')


def test_a_search_that_found_results_returns_them_unchanged(monkeypatch):
    _rig(monkeypatch, ROWS)
    assert _searched('speech therapy apps for children') is ROWS

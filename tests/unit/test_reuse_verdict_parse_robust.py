"""A StatusVerifier verdict that says 'completed' hands the turn to the
ChatInstructor: the reuse main-group selector reads the verdict with the
canonical retrieve_json (json / repair_json / ast / regex).

Live root cause 2026-09-05 (Auto Research reuse 18088688973, installed build):
the verdict JSON carried an apostrophe (e.g. "the developer's tools").  The
selector turned every single quote into a double quote before json.loads, so
the apostrophe became a stray quote ("developer"s"), json.loads died with
"Expecting ',' delimiter", the 'completed' status was never read, and the
action looped 21x without advancing.  retrieve_json reads both an apostrophe
inside a string and a Python-style dict in single quotes.

Rewritten 2026-12-06 (review of cf95ce43f).  These were checks on the
selector's source text; they broke whenever a line moved (4d5850bdb) while the
rule held, and they never ran the selector.  Now the REAL main-group selector
runs (the route fixture of test_reuse_helper_turn_routing compiles it out of
reuse_recipe.py) with the REAL retrieve_json, on the verdicts that break each
wrong parser: a quote swap breaks the first, plain json.loads the second.
The selector hands the turn to the ChatInstructor only on a verdict it read
as 'completed' (reuse_recipe.py, the "GOT COMPLETED FOR ACTION" branch).
"""
import pytest

from hartos.helper import retrieve_json
from tests.unit.test_reuse_helper_turn_routing import route  # noqa: F401  (fixture)


@pytest.mark.parametrize('verdict', [
    # The live 2026-09-05 shape: an apostrophe inside a string.
    '{"status": "completed", "action_id": 1, '
    '"message": "the developer\'s tools are set"}',
    # A Python-style dict in single quotes.
    "{'status': 'completed', 'action_id': 1, 'message': 'the tools are set'}",
], ids=['apostrophe_in_a_string', 'python_style_dict'])
def test_a_completed_verdict_hands_the_turn_to_the_chat_instructor(route, verdict):
    route.ns['retrieve_json'] = retrieve_json
    assert route('StatusVerifier', verdict) is route.agents['ChatInstructor']

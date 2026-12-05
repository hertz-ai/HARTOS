"""No place that tells a turn how to sing loses the line silently.

Owner rule: no silent exception.  rv_d087 (hartos-c9, 12-05 on d08727165)
found the import of tts_text_normalizer.SING_TAG_INSTRUCTION wrapped in a bare
``except Exception: <line> = ''`` at three more places from the singing lane
(e7153bb5f / 90fbef048): the reuse agents' system prompt
(reuse_recipe.create_agents_for_user), the fast path's prefix
(hart_intelligence_entry) and the draft's prompt (speculative_dispatcher).  An
import that fails there drops the sing line with no trace.  Each handler now
logs a warning with the traceback; _reuse_seed_message's does since d08727165.

A source guard (CLAUDE.md: test_source_guard_*, never the only test): read from
each file's own syntax tree, so it holds for every such handler, present and
future.  The behaviour is tested where each site is built:
test_a_voiced_reuse_turn_is_told_how_to_sing (the seed),
test_a_reuse_turn_never_tells_the_agent_it_is_the_person (the reuse prompt),
test_an_agent_sings_with_sing_tags (the draft).  get_ans has no fixture, so
this guard is its cover.
"""
import ast
import os

import pytest

_ROOT = os.path.join(os.path.dirname(__file__), '..', '..')
_FILES = ('hartos/reuse_recipe.py', 'hart_intelligence_entry.py',
          'integrations/agent_engine/speculative_dispatcher.py')


def _imports_sing_line(node):
    """The import is in this statement itself, not inside a nested try: an
    outer try around a whole builder (_reuse_seed_message's fall-back) is not
    the sing line's own handler, nor is a try nested straight inside it."""
    if isinstance(node, ast.Try):
        return False
    stack = [node]
    while stack:
        n = stack.pop()
        if isinstance(n, ast.ImportFrom) and any(a.name == 'SING_TAG_INSTRUCTION' for a in n.names):
            return True
        stack.extend(c for c in ast.iter_child_nodes(n) if not isinstance(c, ast.Try))
    return False


def _logs_with_traceback(handler):
    for n in ast.walk(handler):
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and n.func.attr in ('warning', 'error', 'exception')):
            if n.func.attr == 'exception':
                return True
            for kw in n.keywords:
                if kw.arg == 'exc_info' and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    return True
    return False


def _sing_line_handlers(rel):
    with open(os.path.join(_ROOT, rel), encoding='utf-8') as f:
        tree = ast.parse(f.read().replace('\r\n', '\n'))
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Try) and any(_imports_sing_line(s) for s in node.body):
            out.extend((rel, h.lineno, h) for h in node.handlers)
    return out


@pytest.mark.parametrize('rel', _FILES)
def test_source_guard_each_file_has_a_sing_line_handler(rel):
    """The scan finds a handler around the import in every file it names (else it guards nothing)."""
    assert _sing_line_handlers(rel), f'{rel}: no try around the SING_TAG_INSTRUCTION import found'


@pytest.mark.parametrize('rel', _FILES)
def test_source_guard_no_sing_line_handler_swallows_the_failure(rel):
    silent = [f'{r}:{line}' for r, line, h in _sing_line_handlers(rel) if not _logs_with_traceback(h)]
    assert not silent, f'silent except around the sing line at {silent}'

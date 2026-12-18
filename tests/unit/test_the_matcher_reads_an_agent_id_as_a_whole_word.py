"""The matcher reads the agent id in the model's answer as a whole word.

Measured 82 of 1,000 calls: the model answered with agent id 1794820266612
and ``find_matching_agent`` returned agent 82, because it looked for each
catalog row's id as a SUBSTRING of the answer and '82' sits inside the long
id, on an earlier row.  Every caller of the function got the wrong agent.

The model call is stubbed at the seam the router really uses
(``core.safe_hartos_attr.safe_hartos_attr('get_llm')``, as in
tests/unit/test_agentic_router.py); the catalog is given directly so the
row order is the one under test.

Run: pytest tests/unit/test_the_matcher_reads_an_agent_id_as_a_whole_word.py -q
"""

import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))

SHORT_ID = '82'
LONG_ID = '1794820266612'      # contains '82'
UUID_ID = '5f0c82aa-82-4b1e-9d3a-000000000082'   # contains '82' three ways

# The short id's row comes FIRST: that order is what made the defect show.
CATALOG = [
    {'id': SHORT_ID, 'name': 'Short Agent', 'description': 'the earlier row',
     'source': 'recipe'},
    {'id': LONG_ID, 'name': 'Long Agent', 'description': 'the later row',
     'source': 'recipe'},
    {'id': UUID_ID, 'name': 'Uuid Agent', 'description': 'a uuid row',
     'source': 'hive'},
]


def _match(answer, catalog=None):
    """Run find_matching_agent with the model answering ``answer``."""
    from integrations import agentic_router

    llm = MagicMock()
    llm.invoke.return_value = MagicMock(content=answer)
    get_llm = MagicMock(return_value=llm)

    def _fake_attr(name, default=None):
        return get_llm if name == 'get_llm' else default

    with patch('core.safe_hartos_attr.safe_hartos_attr', side_effect=_fake_attr), \
            patch.object(agentic_router, '_build_agent_catalog',
                         return_value=list(catalog or CATALOG)):
        result = agentic_router.find_matching_agent('any task', None)
    assert llm.invoke.called, 'the model was never asked: the stub is off the seam'
    return result


def test_a_long_id_containing_an_earlier_rows_short_id_returns_the_long_ids_agent():
    result = _match(LONG_ID)
    assert result is not None
    assert result['agent_id'] == LONG_ID
    assert result['name'] == 'Long Agent'


def test_a_uuid_containing_an_earlier_rows_short_id_returns_the_uuids_agent():
    result = _match(UUID_ID)
    assert result is not None
    assert result['agent_id'] == UUID_ID


def test_the_short_id_alone_still_returns_the_short_ids_agent():
    result = _match(SHORT_ID)
    assert result == {
        'agent_id': SHORT_ID,
        'name': 'Short Agent',
        'score': 15,
        'source': 'recipe',
        'description': 'the earlier row',
    }


@pytest.mark.parametrize('answer, expected', [
    (f'The best match is agent {LONG_ID}.', LONG_ID),
    (f'ID:{LONG_ID}', LONG_ID),
    (f'"{LONG_ID}"', LONG_ID),
    (f"'{LONG_ID}'", LONG_ID),
    (f'`{LONG_ID}`', LONG_ID),
    (f'({LONG_ID})', LONG_ID),
    (f'**{LONG_ID}**\n', LONG_ID),
    (f'Agent ID: {LONG_ID} | Long Agent', LONG_ID),
    (f'I would pick {SHORT_ID}, it fits best.', SHORT_ID),
    (f'ID:{SHORT_ID}', SHORT_ID),
    (f'"{SHORT_ID}"', SHORT_ID),
    (f'[{UUID_ID}]', UUID_ID),
])
def test_an_id_inside_prose_punctuation_or_quotes_is_still_found(answer, expected):
    result = _match(answer)
    assert result is not None
    assert result['agent_id'] == expected


@pytest.mark.parametrize('answer', ['NONE', 'none', ' None \n', ''])
def test_none_still_returns_no_agent(answer):
    assert _match(answer) is None


def _catalog_with_a_first_row_whose_id_is(blank):
    return [{'id': blank, 'name': 'No Id Agent', 'description': 'a row with no id',
             'source': 'a2a'}] + CATALOG


@pytest.mark.parametrize('blank', ['', '   ', None])
@pytest.mark.parametrize('answer, expected', [
    (f'"{LONG_ID}"', LONG_ID),              # starts with a quote
    (f'**{SHORT_ID}**', SHORT_ID),          # adjacent punctuation
    ('"I am not sure, sorry!!"', None),
    ('... (no good match) ...', None),
    ('None of these fit.', None),
])
def test_a_row_with_no_id_is_never_the_match(blank, answer, expected):
    """An a2a row is built with ``agent.get('id', '')``: an empty id is in
    every answer as a substring, and as a whole word it still sits between
    two punctuation marks."""
    result = _match(answer, _catalog_with_a_first_row_whose_id_is(blank))
    if expected is None:
        assert result is None
    else:
        assert result is not None
        assert result['name'] != 'No Id Agent'
        assert result['agent_id'] == expected


@pytest.mark.parametrize('answer', ['82', 'ID:82', '"82"', 'I pick agent 82.'])
def test_a_row_whose_id_is_an_int_is_still_matched(answer):
    catalog = [
        {'id': 82, 'name': 'Int Agent', 'description': 'an int id row',
         'source': 'hive'},
        {'id': LONG_ID, 'name': 'Long Agent', 'description': 'the later row',
         'source': 'recipe'},
    ]
    result = _match(answer, catalog)
    assert result is not None
    assert result['agent_id'] == 82
    assert result['name'] == 'Int Agent'


def test_an_int_id_row_does_not_stop_a_later_row_being_matched():
    catalog = [
        {'id': 82, 'name': 'Int Agent', 'description': 'an int id row',
         'source': 'hive'},
        {'id': LONG_ID, 'name': 'Long Agent', 'description': 'the later row',
         'source': 'recipe'},
    ]
    result = _match(LONG_ID, catalog)
    assert result is not None
    assert result['agent_id'] == LONG_ID


@pytest.mark.parametrize('answer', [
    '1794820266613',            # holds '82', is no row's id
    '8200',
    '982',
    'agent-82-beta',            # '82' is one part of a longer hyphenated id
    'x82',
])
def test_an_id_that_is_only_part_of_a_longer_id_matching_no_row_returns_no_agent(answer):
    assert _match(answer) is None

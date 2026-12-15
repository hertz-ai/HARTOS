"""A crawl that read no page is a refused call, never the step's work.

WHAT WENT WRONG (live, installed build #49, 14 Dec 2026 09:13 IST, a local
test account, request 1797219769): a CREATE weather step that names crawl4ai
called crawl4ai_crawl twice on wttr.in, and both reads failed ("crawl4ai not
installed, using requests+BeautifulSoup ... could not ...").  The tool
RETURNED its failure as text ("FAILED: <url> / Error: ..."), which
core.constants.tool_reply_failed reads as a call that worked, so the
completion gate took the failed read as the step's own tool result
("[COMPLETION-RECEIPT] ... the action's own tool result ... stands in"), the
step closed, and the agent sent the person weather it made up, twice.

THE RULE (decisions D2, core/tool_refusal.py): a tool whose call cannot be
done RAISES core.tool_refusal.ToolRefused; the executor's one catch answers
the model with its text ("Error: the crawl4ai_crawl call could not be done:
..."), which every reader takes as a failed call.  So:
  * a crawl of one page that could not be read raises, naming the page, why,
    what to do, and the search's links when the page was not one of them;
  * a crawl of several pages raises only when none was read; a list with a
    page read answers with it, as before (that page is work);
  * a page that was read is the step's work, as before;
  * a failed crawl4ai setup still reaches the agent (owner, 22 Nov 2026:
    "Real failure reasons should be available to the agent").

The tool is driven the way an agent calls it: the registry's real endpoint
function for crawl4ai's one endpoint.  Only the page read is replaced; no
network is reached.

    python -m pytest tests/unit/test_a_page_no_crawl_read_is_no_step_work.py -q -p no:cacheprovider
"""
import pytest

import integrations.web_crawler as wc
from core.constants import tool_reply_failed, tool_reply_is_step_work
from core.tool_logging import refusal_for
from core.tool_refusal import ToolRefused
from integrations.service_tools.crawl4ai_tool import Crawl4AITool
from integrations.service_tools.registry import ServiceToolRegistry

PAGE = 'https://wttr.in/Chennai?format=3'
OTHER = 'https://www.example.org/weather/chennai'
NOT_FOUND = '404 Client Error: Not Found for url: ' + PAGE


def _failed(url):
    return {'success': False, 'url': url, 'error': NOT_FOUND if url == PAGE else 'Timeout',
            'progress': '[0.0s] crawl4ai not installed, using requests+BeautifulSoup'}


def _read(url):
    return {'success': True, 'url': url, 'markdown': 'Chennai: +31C, partly cloudy.',
            'word_count': 4, 'progress': '[0.0s] Extracted 4 words'}


@pytest.fixture
def crawl(monkeypatch):
    """crawl4ai_crawl as the agent's executor holds it: the registry's
    endpoint function for the tool's one endpoint (no health probe)."""
    monkeypatch.setattr(ServiceToolRegistry, '_health_check', lambda self, info: True)
    monkeypatch.setattr(wc, '_SEARCH_LINKS', {})
    monkeypatch.setattr(wc, '_setup_failed', False)
    registry = ServiceToolRegistry()
    registry.register_tool(Crawl4AITool.create_tool_info())
    func = registry.create_endpoint_function('crawl4ai', 'crawl')
    assert func.__name__ == 'crawl4ai_crawl'
    return func


def _refusal(call):
    with pytest.raises(ToolRefused) as raised:
        call()
    return raised.value


def test_a_page_that_could_not_be_read_is_a_refused_call(crawl, monkeypatch):
    monkeypatch.setattr(wc, 'crawl_url', lambda url, timeout=30: _failed(url))
    refusal = _refusal(lambda: crawl(url=PAGE))
    text = str(refusal)
    assert text.startswith('Error: the crawl4ai_crawl call could not be done: '), text
    assert PAGE in text and NOT_FOUND in text, text
    assert 'exactly as the search results gave it' in text, text
    assert tool_reply_failed(text), text
    assert not tool_reply_is_step_work(text, 'crawl4ai_crawl'), text


def test_the_model_reads_the_refusal_as_the_executor_answers_it(crawl, monkeypatch):
    """The executor's one catch and LangChain's wrapper answer with
    refusal_for: the refusal's own text, not an API error."""
    monkeypatch.setattr(wc, 'crawl_url', lambda url, timeout=30: _failed(url))
    refusal = _refusal(lambda: crawl(url=PAGE))
    assert refusal_for('crawl4ai_crawl', refusal) == str(refusal)


def test_a_list_crawl_that_read_no_page_is_a_refused_call(crawl, monkeypatch):
    monkeypatch.setattr(wc, 'crawl_urls', lambda urls, timeout=30: [_failed(u) for u in urls])
    text = str(_refusal(lambda: crawl(url=[PAGE, OTHER])))
    assert text.startswith('Error: the crawl4ai_crawl call could not be done: '), text
    assert PAGE in text and NOT_FOUND in text, text
    assert OTHER in text and 'Timeout' in text, text
    assert text.count('What to do:') == 1, text
    assert not tool_reply_is_step_work(text, 'crawl4ai_crawl'), text


def test_a_list_crawl_with_a_page_read_answers_with_it(crawl, monkeypatch):
    monkeypatch.setattr(wc, 'crawl_urls', lambda urls, timeout=30: [
        _read(PAGE), _failed(OTHER)])
    out = crawl(url=[PAGE, OTHER])
    assert 'Chennai: +31C' in out and f'## {OTHER}\nFailed: Timeout' in out, out
    assert out.count('What to do:') == 1, out
    assert tool_reply_is_step_work(out, 'crawl4ai_crawl'), out


def test_a_page_that_was_read_is_the_steps_work(crawl, monkeypatch):
    monkeypatch.setattr(wc, 'crawl_url', lambda url, timeout=30: _read(url))
    out = crawl(url=PAGE)
    assert 'Chennai: +31C' in out and 'What to do' not in out, out
    assert tool_reply_is_step_work(out, 'crawl4ai_crawl'), out


def test_a_failed_setup_still_reaches_the_agent(crawl, monkeypatch):
    monkeypatch.setattr(wc, 'crawl_url', lambda url, timeout=30: _failed(url))
    monkeypatch.setattr(wc, '_setup_failed', True)
    monkeypatch.setattr(wc, '_setup_failure', 'setting crawl4ai up failed: pip: no space left.')
    text = str(_refusal(lambda: crawl(url=PAGE)))
    assert wc.setup_failure_note() in text, text


def test_a_link_no_search_gave_names_the_search_links_in_the_refusal(crawl, monkeypatch):
    from hartos.threadlocal import thread_local_data
    monkeypatch.setattr(thread_local_data, 'get_request_id', lambda: 'req-423')
    monkeypatch.setattr(thread_local_data, 'get_user_id', lambda: 'crawl-user-423')
    wc.remember_search_links('req-423', [OTHER], user_id='crawl-user-423')
    monkeypatch.setattr(wc, 'crawl_url', lambda url, timeout=30: _failed(url))
    text = str(_refusal(lambda: crawl(url=PAGE)))
    assert 'This link was not in the search results' in text and OTHER in text, text

"""data_extraction_from_url reads a website through the one page reader.

WHAT WAS WRONG (audit row H19, parallel path)
  The tool carried its own fetch and cut beside integrations.web_crawler.  Its
  first branch asked service_tool_registry.get_tool('Crawl4AI'); the registry
  (ServiceToolRegistry) has no get_tool, the AttributeError was swallowed, and
  every page was answered by the second branch: the first 5000 raw characters
  of the HTML with the tags stripped, which on a real page is mostly its
  <head>, scripts and menus.

  8c595f0db sent a website to the reader first but kept that second branch
  as a fallback behind it.  Its review (22 Nov) measured what that left:
  every page the reader could not read was fetched a second time (a dead
  host waited 2 x 30 s), and an error page's body (a 404, a login wall) was
  answered as 'Extracted from <url>', a success it never was.

THE RULE
  - a website is read by web_crawler.crawl_url (crawl4ai when it runs, else
    the reader's own plain read) and fitted by web_crawler._fit_for_agent;
  - a page the reader cannot read is REFUSED (decisions D2): the crawl
    tools' one refusal, web_crawler.refuse_unread, naming the link and the
    reader's reason; the tool fetches nothing itself;
  - a reader or a PDF download that raises is not caught here: the
    executor's one catch answers it (core.tool_logging.refusal_for);
  - a PDF is downloaded and counted, as before;
  - CARRIED OVER, unchanged for every caller: the tool's name, its two
    arguments, its description, and its two answer shapes ('Extracted from
    <url>:', 'PDF downloaded (N bytes) ...').

WHY A REFUSAL, NOT 'URL extraction failed: ...' (#423f, conformance sweep of
330e79317): core.constants.tool_reply_failed reads only an 'Error:' reply as
failed, so that text counted as the step's work and a failed read closed the
step.  The same answer from the crawl tool closed a step live on build #49
(14 Dec 2026 09:13 IST) and the agent sent weather no tool had returned.  This
tool is the paper goals' fetch (goal_manager, goal_seeding).

    python -m pytest tests/unit/test_data_extraction_reads_through_the_one_page_reader.py -q
"""
import inspect
from types import SimpleNamespace
from unittest import mock

import pytest

from core.constants import tool_reply_failed
from core.tool_refusal import ToolRefused


def _refused(call):
    """The text of the refusal ``call`` raises: what the executor's one catch
    hands the model (core.tool_logging.refusal_for answers a ToolRefused with
    its own text).  Fails the test when the call answers instead."""
    with pytest.raises(ToolRefused) as raised:
        call()
    text = str(raised.value)
    assert tool_reply_failed(text), (
        'the completion gate must read a failed read as failed: ' + text)
    return text

URL = 'https://example.org/speech-apps'
PAGE = ('<html><head><title>Speech apps</title><script>var a = 1;</script>'
        '</head><body><p>Games keep practice short.</p></body></html>')


@pytest.fixture
def tool():
    from core.agent_tools import build_core_tool_closures
    ctx = {k: None for k in (
        'user_id', 'prompt_id', 'agent_data', 'helper_fun', 'user_prompt',
        'request_id_list', 'recent_file_id', 'scheduler',
        'send_message_to_user1', 'retrieve_json', 'strip_json_values',
        'save_conversation_db')}
    ctx.update(user_id=1, prompt_id='p1', agent_data={}, user_prompt='1_p1',
               request_id_list={'1_p1': 'r1'}, memory_graph=mock.Mock(),
               simplemem_store=None, helper_fun=mock.Mock(),
               send_message_to_user1=mock.Mock(), retrieve_json=lambda v: v)
    return {n: (d, f) for n, d, f in build_core_tool_closures(ctx)}[
        'data_extraction_from_url']


@pytest.fixture
def wire(monkeypatch):
    """The reader and the tool's own HTTP, both faked; what each was asked."""
    import requests
    from integrations import web_crawler
    seen = SimpleNamespace(crawled=[], fetched=[], body=PAGE, raises=None,
                           page={'success': False, 'error': 'HTTP 404'})

    def _crawl(url, timeout=30):
        seen.crawled.append((url, timeout))
        return dict(seen.page, url=url)

    def _get(url, **kw):
        seen.fetched.append((url, kw))
        if seen.raises:
            raise seen.raises
        return SimpleNamespace(text=seen.body, content=seen.body.encode(),
                               status_code=200)
    monkeypatch.setattr(web_crawler, 'crawl_url', _crawl)
    monkeypatch.setattr(requests, 'get', _get)
    return seen


# -- carried over from the tool as it was before the fold --

def test_the_tool_keeps_its_name_arguments_and_description(tool):
    desc, func = tool
    assert list(inspect.signature(func).parameters) == ['url', 'url_type']
    assert inspect.signature(func).parameters['url_type'].default == 'website'
    assert desc == (
        "Extract content from a URL (PDF or website). Input: URL and type "
        "('pdf' or 'website'). Uses Crawl4AI for rich extraction with "
        "fallback to direct HTTP fetch.")


def test_a_pdf_is_downloaded_and_counted_as_before(tool, wire):
    wire.body = '%PDF-1.7 ' + 'x' * 91
    out = tool[1](URL + '.pdf', 'pdf')
    assert out == 'PDF downloaded (100 bytes). Use a PDF parser for full extraction.'
    assert wire.crawled == [], 'a PDF is not sent to the page reader'
    assert wire.fetched == [(URL + '.pdf', {'timeout': 30,
                                            'headers': {'User-Agent': 'Mozilla/5.0'}})]


def _executors_reply(raised):
    """What the model reads for a tool call that raised: the executor's one
    catch answers with core.tool_logging.refusal_for (decisions D2)."""
    from core.tool_logging import refusal_for
    reply = refusal_for('data_extraction_from_url', raised)
    assert tool_reply_failed(reply), 'a raised call must read as failed: ' + reply
    return reply


def test_a_pdf_download_that_raises_reaches_the_executors_one_catch(tool, wire):
    """Not swallowed into a reply the completion gate reads as work."""
    import requests
    wire.raises = requests.ConnectionError('no route to host')
    with pytest.raises(requests.ConnectionError) as raised:
        tool[1](URL + '.pdf', 'pdf')
    assert 'no route to host' in _executors_reply(raised.value)


# -- the fold: one reader --

def test_a_website_is_read_by_the_page_reader(tool, wire):
    wire.page = {'success': True, 'word_count': 6,
                 'markdown': '# Speech apps\n\nGames keep practice short.'}
    out = tool[1](URL)
    assert out == f'Extracted from {URL}:\n# Speech apps\n\nGames keep practice short.'
    assert wire.crawled == [(URL, 30)]
    assert wire.fetched == [], 'one read: the page reader already has the page'


def test_a_long_page_is_fitted_by_the_readers_own_rule(tool, wire):
    from integrations import web_crawler
    long_page = ('![chart](https://example.org/a.png) A sentence about speech '
                 'apps. ') * 400
    wire.page = {'success': True, 'markdown': long_page, 'word_count': 3000}
    out = tool[1](URL)
    fitted = web_crawler._fit_for_agent(long_page, 5000, '\n[Content truncated]')
    assert out == f'Extracted from {URL}:\n{fitted}'
    assert len(fitted) < len(long_page)
    assert fitted.endswith('[Content truncated]')


def test_the_tool_asks_no_registry_for_a_crawler(tool, wire, monkeypatch):
    """The old first branch: service_tool_registry.get_tool('Crawl4AI')."""
    import integrations.service_tools as st
    asked = []
    monkeypatch.setattr(st.service_tool_registry, 'get_tool',
                        lambda name: asked.append(name), raising=False)
    _refused(lambda: tool[1](URL))                  # the wire's page: HTTP 404
    assert asked == []


# -- a page the reader cannot read is refused, fetched once (review of
#    8c595f0db; #423f) --

def test_a_page_the_reader_cannot_read_is_refused_in_the_readers_words(tool, wire):
    wire.page = {'success': False,
                 'error': '404 Client Error: Not Found for url: ' + URL}
    text = _refused(lambda: tool[1](URL))
    assert f'## {URL}\nFailed: 404 Client Error: Not Found for url: {URL}' in text
    assert wire.crawled == [(URL, 30)]
    assert wire.fetched == [], 'the tool fetches nothing itself'


def test_the_refusal_is_the_crawl_tools_own(tool, wire):
    """One refusal for a failed page read, whichever tool read it: the crawl
    tools' (web_crawler.refuse_unread), with its what-to-do sentence."""
    from integrations import web_crawler
    wire.page = {'success': False, 'error': 'HTTP 404'}
    text = _refused(lambda: tool[1](URL))
    with pytest.raises(ToolRefused) as theirs:
        web_crawler.refuse_unread([(URL, 'HTTP 404')], 'data_extraction_from_url')
    assert text == str(theirs.value)
    assert web_crawler._WHAT_TO_DO_ON_A_FAILED_READ.split('.')[0] in text


def test_an_error_pages_body_is_never_answered_as_extracted_text(tool, wire):
    wire.body = '<html><body><h1>404</h1><p>This page could not be found.</p></body></html>'
    text = _refused(lambda: tool[1](URL))
    assert 'Extracted from' not in text
    assert 'could not be found' not in text


def test_a_reader_answer_with_no_text_is_refused(tool, wire):
    wire.page = {'success': True, 'markdown': '', 'word_count': 0}
    assert 'Failed: the page had no text to read' in _refused(lambda: tool[1](URL))
    assert wire.fetched == []


def test_a_failed_read_that_still_carries_text_is_refused(tool, wire):
    wire.page = {'success': False, 'markdown': 'Enable JavaScript to continue.',
                 'error': 'timeout'}
    text = _refused(lambda: tool[1](URL))
    assert 'Failed: timeout' in text
    assert 'Enable JavaScript' not in text


def test_a_reader_that_raises_reaches_the_executors_one_catch(tool, monkeypatch):
    """Not swallowed into a reply: the executor's catch answers it
    (core.tool_logging.refusal_for, an 'Error:' reply read as failed)."""
    from integrations import web_crawler

    def boom(url, timeout=30):
        raise RuntimeError('no event loop')
    monkeypatch.setattr(web_crawler, 'crawl_url', boom)
    with pytest.raises(RuntimeError, match='no event loop') as raised:
        tool[1](URL)
    assert 'no event loop' in _executors_reply(raised.value)


def test_through_the_readers_own_plain_read_a_dead_host_is_asked_once(tool, monkeypatch):
    """The whole path with crawl4ai absent: one requests.get, then the
    refusal.  It was two (the reader's, then the tool's)."""
    import requests
    from integrations import web_crawler
    asked = []

    def dead(url, **kw):
        asked.append(url)
        raise requests.ConnectionError('Max retries exceeded: host is down')
    monkeypatch.setattr(requests, 'get', dead)
    monkeypatch.setattr(web_crawler, '_crawler_available', False)
    monkeypatch.setattr(web_crawler, '_offer_setup', lambda log: None)
    text = _refused(lambda: tool[1](URL))
    assert 'Max retries exceeded: host is down' in text
    assert asked == [URL]


# -- the agent reads why crawl4ai is not set up (review of 42caf1a6f) -------
# This tool answers the page's text without the crawl's progress, where the
# reader says why its setup failed.  The reader's own line
# (web_crawler.setup_failure_note, '' when no setup has failed) is added to
# both answers.

WHY = ('crawl4ai could not be set up on this computer, so this page is read without '
       'JavaScript. setting crawl4ai up failed: pip could not install crawl4ai: ERROR: No '
       'matching distribution found for crawl4ai. Check the internet connection and the '
       'free disk space, then set crawl4ai up again.')


def _setup_failed(monkeypatch, note=WHY):
    from integrations import web_crawler
    monkeypatch.setattr(web_crawler, 'setup_failure_note', lambda: note, raising=False)


def test_a_page_that_was_read_says_why_it_came_without_javascript(tool, wire, monkeypatch):
    _setup_failed(monkeypatch)
    wire.page = {'success': True, 'word_count': 6,
                 'markdown': '# Speech apps\n\nGames keep practice short.'}
    out = tool[1](URL)
    assert out == (f'Extracted from {URL}:\n# Speech apps\n\nGames keep practice short.'
                   f'\n[{WHY}]')


def test_a_page_that_failed_says_why_the_setup_failed_too(tool, wire, monkeypatch):
    _setup_failed(monkeypatch)
    wire.page = {'success': False, 'error': 'Too little content extracted'}
    text = _refused(lambda: tool[1](URL))
    assert 'Failed: Too little content extracted' in text and WHY in text


def test_with_no_failed_setup_nothing_is_added(tool, wire, monkeypatch):
    """Carried over: nothing is added when there is nothing to say."""
    _setup_failed(monkeypatch, note='')
    wire.page = {'success': True, 'markdown': 'Words of the page.', 'word_count': 4}
    assert tool[1](URL) == f'Extracted from {URL}:\nWords of the page.'
    wire.page = {'success': False, 'error': 'HTTP 404'}
    assert 'crawl4ai could not be set up' not in _refused(lambda: tool[1](URL))


def test_a_pdf_answer_carries_no_note(tool, wire, monkeypatch):
    """Carried over: a PDF is not read by the page reader."""
    _setup_failed(monkeypatch)
    wire.body = '%PDF-1.7 ' + 'x' * 91
    assert tool[1](URL + '.pdf', 'pdf') == \
        'PDF downloaded (100 bytes). Use a PDF parser for full extraction.'


def test_the_tool_reads_the_readers_real_line(tool, wire, monkeypatch):
    """Not a copy of the words: the reader's function, as the reader keeps it."""
    from integrations import web_crawler
    monkeypatch.setattr(web_crawler, '_setup_failed', True)
    monkeypatch.setattr(web_crawler, '_setup_failure', 'setting crawl4ai up failed: X.',
                        raising=False)
    wire.page = {'success': False, 'error': 'HTTP 404'}
    assert ('crawl4ai could not be set up on this computer, so this page is read '
            'without JavaScript. setting crawl4ai up failed: X.') in _refused(
                lambda: tool[1](URL))

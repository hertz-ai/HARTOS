"""A page the crawler refused is not read again by an older reader.

WHAT WENT WRONG (measured 14 Dec 2026 on the real functions, the network
replaced by fixed answers): the web search read a page through the crawler
(integrations.web_crawler.crawl_urls), and when the crawler refused it, read
it a second time with hartos.helper.fallback_fetch and, on the Google path,
a third time with hartos.helper.async_main.  Those readers ran the words of
two boxes together ("<center>Welcome</center><center>Today</center>" read
"WelcomeToday", a table row "ItemPriceRice42"), the third removed every
punctuation mark ("Rs 42.50" read "Rs 4250"), and neither looked at the
answer's status, so a 404 page's words came back as the page.

THE RULE: the crawler's answer stands (web_crawler.crawl_url: a page it could
not read fails; a second read only adds time and hands back an error or
"enable JavaScript" page as the content, rv_66web).  So a searched page is
fetched once, and a refused page gives no page words.

Nothing here reaches the network: requests.get (the crawler's read) and
hartos.helper.pooled_get (the old second read) answer 404, and the link is
a dead port, so a read that escapes both fails at once.

    python -m pytest tests/unit/test_a_page_the_crawler_refused_is_not_read_again.py -q -p no:cacheprovider
"""
import pytest
import requests

import hartos.helper as helper
import integrations.web_crawler as wc
from tests.unit.test_a_refused_google_key_says_so import (  # noqa: F401  (fixture)
    _Search, rig)

LINK = 'http://127.0.0.1:9/gone'
GONE = ('<html><body><h1>Page not found</h1><p>'
        + 'sorry ' * 30 + '</p></body></html>')


class _Gone:
    """A 404 answer, as requests and the pool give it."""
    status_code = 404
    url = LINK
    encoding = 'utf-8'
    text = GONE

    def raise_for_status(self):
        raise requests.HTTPError('404 Client Error: Not Found')

    def iter_content(self, chunk_size=65536):
        yield GONE.encode()

    def close(self):
        pass


@pytest.fixture
def reads(monkeypatch):
    """Every page read, from either reader; crawl4ai absent, no setup offer."""
    fetched = []

    def _get(url, *a, **k):
        fetched.append(url)
        return _Gone()
    monkeypatch.setattr(requests, 'get', _get)
    monkeypatch.setattr(helper, 'pooled_get', _get)
    monkeypatch.setattr(wc, '_check_available', lambda: False)
    monkeypatch.setattr(wc, '_offer_setup', lambda log: None)
    return fetched


def test_a_link_the_crawler_refused_is_not_read_again(reads, rig):
    rows = helper._keyless_top5(LINK)
    assert 'Page not found' not in rows[0]['text'], rows
    assert reads == [LINK], reads


def test_a_searched_page_the_crawler_refused_is_not_read_again(
        reads, rig, monkeypatch):
    first = [{'title': 'A', 'link': LINK, 'snippet': 'a'}]
    monkeypatch.setattr(helper, '_remember_links', lambda q, l: None,
                        raising=False)
    rig([], _Search(first, first))
    out = helper.top5_results('rice exporters India')
    assert 'Page not found' not in str(out), out
    assert out == first, out
    assert reads == [LINK], reads

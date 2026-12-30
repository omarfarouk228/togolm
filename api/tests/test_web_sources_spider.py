"""Togolese sites without a WordPress API (web_sources spider)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "corpus"))

from scrapers.middlewares import SkipKnownUrlsMiddleware  # noqa: E402
from scrapers.spiders.web_sources_spider import WebSourcesSpider  # noqa: E402
from scrapy.exceptions import IgnoreRequest  # noqa: E402
from scrapy.http import HtmlResponse, Request, XmlResponse  # noqa: E402

TEXT = "Le ministère publie ses informations officielles pour les citoyens du pays. " * 8


def _html(url: str, body: str) -> HtmlResponse:
    return HtmlResponse(url=url, body=body.encode(), encoding="utf-8", request=Request(url))


def test_portal_lists_the_sites_without_the_zero_counters():
    page = (
        f"<body><p>{TEXT}</p><p>0 M HABITANTS 0 PRÉFECTURES 0 MINISTÈRES</p>"
        "<div><h3>Ministère de la Santé</h3><a href='https://sante.gouv.tg'>Visiter</a></div></body>"
    )
    (doc,) = list(WebSourcesSpider().parse_portal(_html("https://togo.gouv.tg/", page)))
    assert doc["source"] == "togo.gouv.tg"
    assert "0 M HABITANTS" not in doc["raw_content"]
    assert "Ministère de la Santé Visiter : https://sante.gouv.tg" in doc["raw_content"]


def test_listing_follows_the_next_page_only_when_it_brings_something_new():
    page = (
        "<a href='/articles/12-inondations'>a</a>"
        "<a href='https://dagl.tg/accueil/4-actualites?page=2'>2</a>"
    )
    url = "https://dagl.tg/accueil/4-actualites"
    spider = WebSourcesSpider()
    assert [r.url for r in spider.parse_dagl_listing(_html(url, page))] == [
        "https://dagl.tg/articles/12-inondations",
        url + "?page=2",
    ]
    spider.known_urls = {"dagl.tg/articles/12-inondations"}
    assert len(list(spider.parse_dagl_listing(_html(url, page)))) == 1


def test_health_article_date_and_feed_article():
    article = (
        "<article class='article main-article'><header><h1>Paludisme au Togo</h1>"
        f"<span>24/12/2026 11:44</span></header><p>{TEXT}</p></article>"
    )
    spider = WebSourcesSpider()
    url = "https://sante-education.tg/fr/article/9/paludisme"
    (doc,) = list(spider.parse_sante_article(_html(url, article)))
    assert (doc["category"], doc["published_at"]) == ("health", "2026-12-24")

    feed = (
        "<rss><channel><item><title>Riz local</title><link>https://agridigitale.net/article/riz"
        f"</link><description>Intro</description><content><![CDATA[<p>{TEXT}</p>]]></content>"
        "<pubDate>Tue, 29 Dec 2026 11:57:01 +0000</pubDate></item></channel></rss>"
    )
    response = XmlResponse(
        url="https://agridigitale.net/feed", body=feed.encode(), encoding="utf-8"
    )
    (doc,) = list(spider.parse_agri_feed(response))
    assert doc["url"] == "https://agridigitale.net/article/riz"
    assert (doc["source"], doc["published_at"]) == ("agridigitale.net", "2026-12-29")


def test_known_urls_of_every_site_are_loaded_and_entry_pages_always_fetched(monkeypatch):
    monkeypatch.setattr(
        SkipKnownUrlsMiddleware, "_load_known_urls", staticmethod(lambda s: {f"{s}/connu", s})
    )
    middleware = SkipKnownUrlsMiddleware(enabled=True)
    middleware.spider_opened(WebSourcesSpider())
    try:
        middleware.process_request(Request("https://dagl.tg/connu"))
        raise AssertionError("a known page was fetched again")
    except IgnoreRequest:
        pass
    portal = Request("https://togo.gouv.tg/", meta={"always_fetch": True})
    assert middleware.process_request(portal) is None

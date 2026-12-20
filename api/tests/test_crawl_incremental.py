"""Scrapy side of the crawl hardening: atomic JSONL output, pagination that
stops on an incremental crawl, comment sections kept out of ministry pages,
download timeouts."""

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# Scrapy project modules are imported as "scrapers.*" from the corpus/ dir.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "corpus"))

from scrapers import pipelines, settings  # noqa: E402
from scrapers.middlewares import SkipKnownUrlsMiddleware, normalize_url  # noqa: E402
from scrapers.spiders import gouv_ministry_spider  # noqa: E402
from scrapers.spiders.base_spider import BaseTogoSpider  # noqa: E402
from scrapers.spiders.gouv_ministry_spider import (  # noqa: E402
    SITEMAP_INDEX_SKIP,
    GouvMinistrySpider,
)
from scrapers.spiders.letogolais_spider import LetogolaisSpider  # noqa: E402
from scrapers.spiders.presidence_spider import PresidenceSpider  # noqa: E402
from scrapers.spiders.republiquetogolaise_spider import RepubliquetogolaisSpider  # noqa: E402
from scrapers.spiders.togofirst_spider import TogofirstSpider  # noqa: E402
from scrapy.http import HtmlResponse, Request  # noqa: E402

# ── JSONL pipeline: write to .tmp, rename on close ───────────────────────────


@pytest.fixture
def datasets(tmp_path):
    with patch.object(pipelines, "DATASETS_DIR", tmp_path):
        yield tmp_path


def _pipeline(name="otr"):
    pipeline = pipelines.JsonWriterPipeline()
    pipeline.spider_name = name
    return pipeline


class TestJsonWriterPipeline:
    def test_items_go_to_a_tmp_file_renamed_on_close(self, datasets):
        final, tmp = datasets / "otr.jsonl", datasets / "otr.jsonl.tmp"
        final.write_text('{"url": "previous run"}\n')

        pipeline = _pipeline()
        pipeline.open_spider()
        pipeline.process_item({"url": "https://otr.tg/a", "title": "A"})
        pipeline.file.flush()
        # A reader still sees the previous complete output.
        assert final.read_text() == '{"url": "previous run"}\n'
        assert tmp.exists()

        pipeline.close_spider()
        assert final.read_text() == '{"url": "https://otr.tg/a", "title": "A"}\n'
        assert not tmp.exists()
        assert sorted(p.name for p in datasets.iterdir()) == ["otr.jsonl"]

    def test_leftover_tmp_of_a_killed_crawl_is_overwritten(self, datasets):
        (datasets / "otr.jsonl.tmp").write_text('{"url": "stale"}\n{"url": "cut')
        pipeline = _pipeline()
        pipeline.open_spider()
        pipeline.process_item({"url": "https://otr.tg/a"})
        pipeline.close_spider()
        assert (datasets / "otr.jsonl").read_text() == '{"url": "https://otr.tg/a"}\n'

    def test_duplicate_urls_are_written_once(self, datasets):
        pipeline = _pipeline()
        pipeline.open_spider()
        pipeline.process_item({"url": "https://otr.tg/a"})
        pipeline.process_item({"url": "https://otr.tg/a"})
        pipeline.close_spider()
        assert (datasets / "otr.jsonl").read_text().count("\n") == 1

    def test_second_writer_fails_without_truncating_the_first(self, datasets):
        pytest.importorskip("fcntl")
        first = _pipeline()
        first.open_spider()
        first.process_item({"url": "https://otr.tg/a"})
        first.file.flush()

        second = _pipeline()
        with pytest.raises(RuntimeError, match="another crawl"):
            second.open_spider()
        second.close_spider()  # must not publish or delete anything

        first.process_item({"url": "https://otr.tg/b"})
        first.close_spider()
        assert (datasets / "otr.jsonl").read_text().count("\n") == 2

    def test_empty_crawl_publishes_an_empty_file(self, datasets):
        # 0 KB is how the admin spots a spider that stopped extracting.
        pipeline = _pipeline()
        pipeline.open_spider()
        pipeline.close_spider()
        assert (datasets / "otr.jsonl").read_text() == ""
        assert not (datasets / "otr.jsonl.tmp").exists()


# ── Known URLs shared with the spider ────────────────────────────────────────


def _open(spider, known, enabled=True):
    mw = SkipKnownUrlsMiddleware(enabled)
    with patch.object(SkipKnownUrlsMiddleware, "_load_known_urls", return_value=known):
        mw.spider_opened(spider)
    return mw


class TestKnownUrlsHandOff:
    def test_incremental_crawl_hands_the_known_urls_to_the_spider(self):
        spider = LetogolaisSpider()
        known = {normalize_url("https://www.letogolais.com/un-article-deja-ingere/")}
        _open(spider, known)
        assert spider.known_urls == known

    def test_full_crawl_leaves_the_spider_alone(self):
        spider = LetogolaisSpider()
        _open(spider, {"x"}, enabled=False)
        assert spider.known_urls is None

    def test_database_error_means_full_crawl(self):
        spider = LetogolaisSpider()
        mw = SkipKnownUrlsMiddleware(True)
        with patch.object(SkipKnownUrlsMiddleware, "_load_known_urls", side_effect=OSError):
            mw.spider_opened(spider)
        assert spider.known_urls is None


class TestShouldPaginate:
    def _spider(self, known):
        spider = BaseTogoSpider(name="t")
        spider.known_urls = known
        return spider

    def test_full_crawl_always_paginates(self):
        spider = self._spider(None)
        assert spider.should_paginate([])
        assert spider.should_paginate(["https://a.tg/x"])
        assert spider.should_paginate(["https://a.tg/x"])

    def test_page_with_only_known_urls_stops(self):
        spider = self._spider({"a.tg/x", "a.tg/y"})
        assert not spider.should_paginate(["https://www.a.tg/x/", "http://a.tg/y"])

    def test_one_unknown_url_keeps_going(self):
        spider = self._spider({"a.tg/x"})
        assert spider.should_paginate(["https://a.tg/x", "https://a.tg/new"])

    def test_empty_database_still_walks_the_archive(self):
        spider = self._spider(set())
        assert spider.should_paginate(["https://a.tg/1"])
        assert spider.should_paginate(["https://a.tg/2"])

    def test_link_repeated_on_every_page_does_not_keep_pagination_alive(self):
        # A footer link that looks like an article and is never stored.
        spider = self._spider({"a.tg/x"})
        pages = [spider.should_paginate(["https://a.tg/x", "https://a.tg/footer"])]
        for _ in range(5):
            pages.append(spider.should_paginate(["https://a.tg/x", "https://a.tg/footer"]))
        assert pages[0] is True
        assert pages[-1] is False
        assert pages.count(True) == spider.NEW_URL_MAX_LISTINGS

    def test_new_article_on_home_and_category_page_leads_further_on_both(self):
        spider = self._spider({"a.tg/x"})
        assert spider.should_paginate(["https://a.tg/new"])  # home page
        assert spider.should_paginate(["https://a.tg/new"])  # its category


# ── Pagination in the news spiders ───────────────────────────────────────────


def _html(url: str, body: str) -> HtmlResponse:
    return HtmlResponse(url=url, body=body.encode(), encoding="utf-8", request=Request(url))


def _split(results):
    requests = [r for r in results if isinstance(r, Request)]
    articles = [r.url for r in requests if r.callback.__name__ == "parse_article"]
    listings = [r.url for r in requests if r.callback.__name__ != "parse_article"]
    return articles, listings


LETOGOLAIS = "https://www.letogolais.com"
LETOGOLAIS_KNOWN = f"{LETOGOLAIS}/un-article-deja-dans-la-base/"
LETOGOLAIS_NEW = f"{LETOGOLAIS}/un-article-publie-ce-matin/"


def _letogolais_listing(*article_urls):
    links = "".join(f'<h2><a href="{u}">Titre</a></h2>' for u in article_urls)
    return _html(
        f"{LETOGOLAIS}/category/politique/",
        f'<html><body>{links}<a class="next" href="/category/politique/page/2/">Suivant</a>'
        "</body></html>",
    )


class TestLetogolaisPagination:
    def test_full_crawl_follows_pagination(self):
        spider = LetogolaisSpider()
        articles, listings = _split(spider.parse(_letogolais_listing(LETOGOLAIS_KNOWN)))
        assert articles == [LETOGOLAIS_KNOWN]
        assert listings == [f"{LETOGOLAIS}/category/politique/page/2/"]

    def test_incremental_crawl_stops_on_a_page_of_known_articles(self):
        spider = LetogolaisSpider()
        _open(spider, {normalize_url(LETOGOLAIS_KNOWN)})
        articles, listings = _split(spider.parse(_letogolais_listing(LETOGOLAIS_KNOWN)))
        assert listings == []
        # Still requested: the middleware drops it without a download.
        assert articles == [LETOGOLAIS_KNOWN]

    def test_incremental_crawl_continues_while_a_page_has_a_new_article(self):
        spider = LetogolaisSpider()
        _open(spider, {normalize_url(LETOGOLAIS_KNOWN)})
        response = _letogolais_listing(LETOGOLAIS_KNOWN, LETOGOLAIS_NEW)
        articles, listings = _split(spider.parse(response))
        assert articles == [LETOGOLAIS_KNOWN, LETOGOLAIS_NEW]
        assert listings == [f"{LETOGOLAIS}/category/politique/page/2/"]


TOGOFIRST = "https://www.togofirst.com"
TOGOFIRST_KNOWN = f"{TOGOFIRST}/fr/finance/1012-15001-un-article-deja-connu"
TOGOFIRST_NEW = f"{TOGOFIRST}/fr/finance/2012-15090-un-article-nouveau"


def _togofirst_listing(*article_urls):
    links = "".join(f'<a href="{u}">Titre</a>' for u in article_urls)
    return _html(
        f"{TOGOFIRST}/fr/finance",
        f'<html><body>{links}<ul class="pagination"><li><a href="/fr/finance?start=10">2</a></li>'
        '<li class="next"><a href="/fr/finance?start=20">3</a></li></ul></body></html>',
    )


class TestTogofirstPagination:
    def test_full_crawl_follows_pagination(self):
        _, listings = _split(TogofirstSpider().parse(_togofirst_listing(TOGOFIRST_KNOWN)))
        assert f"{TOGOFIRST}/fr/finance?start=10" in listings

    def test_incremental_crawl_stops_on_a_page_of_known_articles(self):
        spider = TogofirstSpider()
        _open(spider, {normalize_url(TOGOFIRST_KNOWN)})
        articles, listings = _split(spider.parse(_togofirst_listing(TOGOFIRST_KNOWN)))
        assert listings == []
        assert articles == [TOGOFIRST_KNOWN]

    def test_incremental_crawl_continues_while_a_page_has_a_new_article(self):
        spider = TogofirstSpider()
        _open(spider, {normalize_url(TOGOFIRST_KNOWN)})
        response = _togofirst_listing(TOGOFIRST_KNOWN, TOGOFIRST_NEW)
        _, listings = _split(spider.parse(response))
        assert f"{TOGOFIRST}/fr/finance?start=10" in listings


REPTOGO = "https://www.republiquetogolaise.tg"
REPTOGO_KNOWN = f"{REPTOGO}/politique/1012-11001-un-article-deja-connu"
REPTOGO_NEW = f"{REPTOGO}/politique/2012-11090-un-article-nouveau"


def _reptogo_listing(*article_urls):
    links = "".join(f'<a href="{u}">Titre</a>' for u in article_urls)
    return _html(f"{REPTOGO}/politique", f"<html><body>{links}</body></html>")


class TestRepubliquetogolaisePagination:
    def test_full_crawl_follows_pagination(self):
        spider = RepubliquetogolaisSpider()
        _, listings = _split(spider.parse(_reptogo_listing(REPTOGO_KNOWN)))
        assert listings == [f"{REPTOGO}/politique?start=10"]

    def test_incremental_crawl_stops_on_a_page_of_known_articles(self):
        spider = RepubliquetogolaisSpider()
        _open(spider, {normalize_url(REPTOGO_KNOWN)})
        articles, listings = _split(spider.parse(_reptogo_listing(REPTOGO_KNOWN)))
        assert listings == []
        assert articles == [REPTOGO_KNOWN]

    def test_incremental_crawl_continues_while_a_page_has_a_new_article(self):
        spider = RepubliquetogolaisSpider()
        _open(spider, {normalize_url(REPTOGO_KNOWN)})
        _, listings = _split(spider.parse(_reptogo_listing(REPTOGO_KNOWN, REPTOGO_NEW)))
        assert listings == [f"{REPTOGO}/politique?start=10"]


class TestPresidencePagination:
    def _listing(self, spider, known: bool):
        link = next(
            u
            for u in (
                "https://presidence.gouv.tg/2026/12/18/conseil-des-ministres-du-18-decembre/",
                "https://presidence.gouv.tg/conseil-des-ministres-du-18-decembre-2026/",
            )
            if spider._is_article_url(u)
        )
        if known:
            _open(spider, {normalize_url(link)})
        url = "https://presidence.gouv.tg/actualites/"
        return _html(url, f'<html><body><a href="{link}">Titre</a></body></html>')

    def test_full_crawl_follows_pagination(self):
        spider = PresidenceSpider()
        _, listings = _split(spider._parse_listing(self._listing(spider, known=False)))
        assert listings == ["https://presidence.gouv.tg/actualites/page/2/"]

    def test_incremental_crawl_stops_on_a_page_of_known_articles(self):
        spider = PresidenceSpider()
        _, listings = _split(spider._parse_listing(self._listing(spider, known=True)))
        assert listings == []


# ── Ministry pages: content container, no comments ───────────────────────────

ARTICLE = (
    "Le ministre a présidé la cérémonie de lancement du programme national d'accès "
    "à l'eau potable dans la région des Savanes, en présence des autorités locales. "
)
FOOTER = "Ministère de l'Eau, avenue de la Présidence, Lomé, République togolaise. "
SPAM = "Купить диплом о высшем образовании быстро и недорого с доставкой по всей стране. "


def _ministry_page(body: str) -> HtmlResponse:
    url = "https://www.tde.tg/lancement-du-programme-eau-potable/"
    return _html(url, f"<html><head><title>TdE</title></head><body>{body}</body></html>")


def _comments(n=50):
    items = "".join(
        f'<li class="comment"><div class="comment-content"><p>{SPAM}</p></div></li>'
        for _ in range(n)
    )
    return (
        f'<div class="th-comments-wrap"><h2>Comments ({n})</h2>'
        f'<ul class="comment-list">{items}</ul></div>'
        '<div id="comments" class="th-comment-form"><div id="respond" class="comment-respond">'
        "<p class='comment-notes'>Votre adresse e-mail ne sera pas publiée, promis.</p>"
        "</div></div>"
    )


class TestGouvMinistryText:
    def _document(self, body: str):
        docs = list(GouvMinistrySpider()._parse_article(_ministry_page(body)))
        assert len(docs) == 1
        return docs[0]

    def test_text_comes_from_the_content_container_only(self, monkeypatch):
        monkeypatch.setattr(gouv_ministry_spider, "USE_CONTENT_CONTAINERS", True)
        doc = self._document(
            "<h1>Lancement du programme eau potable</h1>"
            f'<article><div class="entry-content"><p>{ARTICLE}</p><p>{ARTICLE}</p></div>'
            f"{_comments()}</article>"
            f"<footer><p>{FOOTER}</p></footer>"
        )
        assert doc["raw_content"].count(ARTICLE.strip()) == 2
        assert "Купить" not in doc["raw_content"]
        assert "adresse e-mail" not in doc["raw_content"]
        assert "avenue de la Présidence" not in doc["raw_content"]
        assert doc["metadata"]["word_count"] == len(doc["raw_content"].split())
        assert doc["source"] == "tde.tg"

    def test_comments_are_excluded_when_no_container_matches(self):
        # Elementor page: plain <p> tags, no article/main/entry-content.
        doc = self._document(
            "<h1>Lancement du programme eau potable</h1>"
            f'<div class="elementor-section"><p>{ARTICLE}</p><p>{ARTICLE}</p></div>'
            f'<div class="lp-content-area">{_comments()}</div>'
        )
        assert doc["raw_content"].count(ARTICLE.strip()) == 2
        assert "Купить" not in doc["raw_content"]
        assert "adresse e-mail" not in doc["raw_content"]

    def test_containers_are_off_by_default(self):
        # Footer text stays (as before this change), comments never do.
        doc = self._document(
            "<h1>Lancement du programme eau potable</h1>"
            f'<article><div class="entry-content"><p>{ARTICLE}</p><p>{ARTICLE}</p></div>'
            f"{_comments()}</article>"
            f"<footer><p>{FOOTER}</p></footer>"
        )
        assert "avenue de la Présidence" in doc["raw_content"]
        assert "Купить" not in doc["raw_content"]

    def test_small_container_does_not_replace_the_whole_article(self, monkeypatch):
        monkeypatch.setattr(gouv_ministry_spider, "USE_CONTENT_CONTAINERS", True)
        # The article is outside the only matching container (a short card).
        card = "Lire aussi : le rapport annuel de la société est disponible en ligne. " * 2
        doc = self._document(
            "<h1>Lancement du programme eau potable</h1>"
            f'<div class="elementor-section">{"".join(f"<p>{ARTICLE}</p>" for _ in range(6))}</div>'
            f"<article><p>{card}</p></article>"
        )
        assert doc["raw_content"].count(ARTICLE.strip()) == 6

    def test_page_made_of_comments_only_yields_nothing(self):
        page = _ministry_page(f"<h1>Sample course for beginners</h1>{_comments(200)}")
        assert list(GouvMinistrySpider()._parse_article(page)) == []

    def test_theme_demo_sitemaps_are_not_followed(self):
        for name in ("lp_course", "lp_lesson", "edura_header", "product", "author", "category"):
            assert SITEMAP_INDEX_SKIP.search(f"https://www.tde.tg/{name}-sitemap.xml"), name
        for name in ("post", "page", "wpfd_file"):
            assert not SITEMAP_INDEX_SKIP.search(f"https://www.tde.tg/{name}-sitemap.xml"), name


# ── Settings ─────────────────────────────────────────────────────────────────


class TestSettings:
    def test_download_timeout_is_thirty_seconds(self):
        assert settings.DOWNLOAD_TIMEOUT == 30

    def test_default_closespider_timeout_is_the_long_weekly_one(self):
        from corpus import tasks

        assert settings.CLOSESPIDER_TIMEOUT == 2700
        assert settings.CLOSESPIDER_TIMEOUT < tasks.SPIDER_TIMEOUT_S
        assert tasks.NEWS_CLOSESPIDER_TIMEOUT_S <= 600

    def test_no_spider_uses_start_requests(self):
        # Removed in recent Scrapy: start_urls or "async def start" only.
        spiders_dir = Path(pipelines.__file__).parent / "spiders"
        offenders = [
            p.name for p in spiders_dir.glob("*.py") if "def start_requests" in p.read_text()
        ]
        assert offenders == []


def test_middleware_still_skips_known_articles_after_the_hand_off():
    from scrapy.exceptions import IgnoreRequest

    mw = _open(MagicMock(source="letogolais.com"), {normalize_url(LETOGOLAIS_KNOWN)})
    with pytest.raises(IgnoreRequest):
        mw.process_request(Request(LETOGOLAIS_KNOWN))

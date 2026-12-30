"""Ministries on the government's React platform, read from bk.*.gouv.tg."""

import json
import sys
from pathlib import Path

# Scrapy project modules are imported as "scrapers.*" from the corpus/ dir.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "corpus"))

from scrapers.spiders.gouv_platform_spider import GouvPlatformSpider  # noqa: E402
from scrapy.http import Request, TextResponse  # noqa: E402

BODY = "<p>" + "Le ministère poursuit la modernisation de ses services publics. " * 10 + "</p>"


def _json(url: str, payload, status: int = 200, total_pages: int = 1) -> TextResponse:
    return TextResponse(
        url=url,
        body=json.dumps(payload).encode(),
        encoding="utf-8",
        status=status,
        headers={"X-WP-TotalPages": str(total_pages)},
        request=Request(url),
    )


def test_each_site_gets_its_own_source_category_and_public_url():
    spider = GouvPlatformSpider()
    categories = _json(
        "https://bk.numerique.gouv.tg/wp-json/wp/v2/categories?per_page=100",
        [{"id": 4, "slug": "discours"}],
    )
    posts_req, doc_req = list(spider.parse(categories))
    assert posts_req.url.startswith("https://bk.numerique.gouv.tg/wp-json/wp/v2/posts")
    assert doc_req.url.startswith("https://bk.numerique.gouv.tg/wp-json/wp/v2/documentation")

    post = {
        "id": 1,
        "slug": "backhaul-savanes",
        "date": "2026-10-15T11:52:42",
        "title": {"rendered": "Connectivité à large bande dans les Savanes"},
        "content": {"rendered": BODY},
        "categories": [4],
    }
    (doc,) = list(spider.parse_posts(_json(posts_req.url, [post]), page=1))
    assert doc["url"] == "https://numerique.gouv.tg/actualites/backhaul-savanes"
    assert doc["source"] == "numerique.gouv.tg"
    assert doc["category"] == "economy"
    assert doc["subcategory"] == "discours"
    assert doc["published_at"] == "2026-10-15"

    other = _json("https://bk.defense.gouv.tg/wp-json/wp/v2/posts?page=1", [post])
    (doc,) = list(spider.parse_posts(other, page=1))
    assert doc["source"] == "defense.gouv.tg"
    assert doc["category"] == "politics"
    assert doc["subcategory"] == "actualite"  # defense categories not loaded


def test_site_filter_and_missing_documentation_section():
    spider = GouvPlatformSpider(sites="eau.gouv.tg")
    assert [s["source"] for s in spider.sites] == ["eau.gouv.tg"]
    missing = _json("https://bk.eau.gouv.tg/wp-json/wp/v2/documentation", {"code": "x"}, 404)
    assert list(spider.parse_documentation(missing, 1)) == []


def test_atop_uses_post_link_real_dates_and_topic_subcategories():
    from scrapers.spiders.atop_spider import AtopSpider

    spider = AtopSpider()
    categories = _json(
        "https://atop.tg/wp-json/wp/v2/categories?per_page=100",
        [
            {"id": 1, "slug": "a-la-une"},
            {"id": 133, "slug": "derniere-minute"},
            {"id": 98, "slug": "sante"},
        ],
    )
    requests = list(spider.parse(categories))
    assert [r.url.split("?")[0] for r in requests] == ["https://atop.tg/wp-json/wp/v2/posts"]

    post = {
        "id": 136964,
        "slug": "golfe-6-bureau-du-citoyen",
        "link": "https://atop.tg/golfe-6-bureau-du-citoyen/",
        "date": "2026-10-24T15:06:08",
        "title": {"rendered": "La commune Golfe 6 installe son bureau du citoyen"},
        "content": {"rendered": BODY},
        "categories": [1, 133, 98],
    }
    broken = {**post, "id": 1, "link": "https://atop.tg/vieux/", "date": "1970-01-01T00:00:00"}
    doc, old = list(spider.parse_posts(_json(requests[0].url, [post, broken]), page=1))
    assert doc["url"] == "https://atop.tg/golfe-6-bureau-du-citoyen/"
    assert doc["source"] == "atop.tg"
    assert doc["category"] == "press"
    assert doc["subcategory"] == "health"
    assert doc["published_at"] == "2026-10-24"
    assert old["published_at"] is None


def test_local_wikipedias_are_stored_in_their_language():
    from scrapers.spiders.wikipedia_local_spider import WikipediaLocalSpider

    spider = WikipediaLocalSpider(langs="kbp")
    listing = _json(
        "https://kbp.wikipedia.org/w/api.php?action=query&list=allpages",
        {
            "query": {"allpages": [{"pageid": 7, "title": "Kara"}]},
            "continue": {"apcontinue": "Lama"},
        },
    )
    article_req, next_req = list(spider.parse_list(listing, lang="kbp"))
    assert "pageids=7" in article_req.url
    assert "apcontinue=Lama" in next_req.url

    page = {
        "pageid": 7,
        "title": "Kara",
        "extract": "Kara ɛyʊ Togo tɛtʊ " * 10,
        "canonicalurl": "https://kbp.wikipedia.org/wiki/Kara",
    }
    article = _json(article_req.url, {"query": {"pages": {"7": page}}})
    (doc,) = list(spider.parse_article(article, lang="kbp"))
    assert doc["url"] == "https://kbp.wikipedia.org/wiki/Kara"
    assert doc["source"] == "kbp.wikipedia.org"
    assert doc["language"] == "kbp"

    stub = _json(article_req.url, {"query": {"pages": {"8": {**page, "extract": "Kara."}}}})
    assert list(spider.parse_article(stub, lang="kbp")) == []


def test_atop_daily_crawl_reads_only_the_newest_pages():
    from scrapers.spiders.atop_spider import AtopSpider
    from scrapy.settings import Settings

    spider = AtopSpider()
    url = "https://atop.tg/wp-json/wp/v2/posts?per_page=100&page=5"
    spider.settings = Settings({"SKIP_KNOWN_URLS": True})
    assert list(spider.parse_posts(_json(url, [], total_pages=163), page=5)) == []
    spider.settings = Settings({"SKIP_KNOWN_URLS": False})
    (next_page,) = list(spider.parse_posts(_json(url, [], total_pages=163), page=5))
    assert "page=6" in next_page.url


def test_republiquetogolaise_reads_intro_and_full_text_with_link_text():
    from scrapers.spiders.republiquetogolaise_spider import RepubliquetogolaisSpider
    from scrapy.http import HtmlResponse

    url = "https://www.republiquetogolaise.tg/gestion-publique/1710-12394-togo-chine"
    intro = "Le Togo et la Chine renforcent leur coopération. " * 8
    page = (
        '<h1 class="itemTitle">Le Togo et la Chine scellent 13 accords</h1>'
        f'<div class="itemIntroText"><p>{intro} dans le sillage de '
        '<a href="/x">l’élévation des relations</a>.</p></div>'
        '<div class="itemFullText"> </div><span class="itemDateCreated">'
        "samedi, 17 octobre 2026</span>"
    )
    response = HtmlResponse(url=url, body=page.encode(), encoding="utf-8")
    (doc,) = list(RepubliquetogolaisSpider().parse_article(response))
    assert "dans le sillage de l’élévation des relations" in doc["raw_content"]
    assert doc["source"] == "republiquetogolaise.tg"
    assert doc["published_at"] == "2026-10-17"


def test_eregulations_procedure_becomes_one_readable_document():
    from scrapers.spiders.eregulations_spider import procedure_text

    data = {
        "breadcrumb": [
            {"Name": "ZONE FRANCHE"},
            {"Name": "Carnet bleu"},
            {"Name": "Renouvellement"},
        ],
        "blocksteps/": [
            {"Steps": [{"Name": "Déposer le carnet bleu"}, {"Name": "Payer les frais"}]}
        ],
        "institutions/": [{"Name": "Division des opérations douanières de la zone franche"}],
        "requeriments/": [{"RequirementName": "Carnet bleu", "Comments": None, "CopiesText": None}],
        "costs": [{"Value": 10000.0, "Unit": "CFA", "Comments": "frais de renouvellement"}],
        "timeframe": {"Total": {"Min": 960.0, "Max": 1015.0}},
        "results/": [{"Name": "Carnet bleu renouvelé"}],
        "laws/": [{"Name": "Courrier DG SAZOF sur le carnet bleu"}],
        "additionalinfo": {"Text": ""},
    }
    title, text = procedure_text(data)
    assert title == "Zone franche – Carnet bleu – Renouvellement"
    assert "1. Déposer le carnet bleu ; 2. Payer les frais" in text
    assert "Coût : 10 000 CFA frais de renouvellement." in text
    assert "Durée totale : 2 jours à 2 jours 55 min" in text
    assert "Base légale : Courrier DG SAZOF" in text


def test_dnccp_documents_come_from_their_attached_pdf():
    from unittest.mock import patch

    from scrapers.spiders.dnccp_spider import DnccpSpider
    from scrapy.http import HtmlResponse, Response

    spider = DnccpSpider()
    cats = _json(
        "https://dnccp.gouv.tg/wp-json/wp/v2/categorie_document",
        [{"id": 412, "name": "2026"}, {"id": 485, "name": "Plans de Passation JFE"}],
    )
    (listing_req,) = list(spider.parse(cats))
    doc = {
        "id": 17573,
        "date": "2026-07-10T23:45:56",
        "title": {"rendered": "PPM JFE 2026 Université de Lomé"},
        "link": "https://dnccp.gouv.tg/documents/ppm-jfe-2026-universite-de-lome/",
        "categorie_document": [412, 485],
    }
    (page_req,) = list(spider.parse_list(_json(listing_req.url, [doc]), page=1))
    page = HtmlResponse(
        url=doc["link"],
        body=b'<a href="/wp-content/uploads/ppm.pdf">PDF</a>',
        encoding="utf-8",
    )
    (pdf_req,) = list(spider.parse_page(page, doc=doc))
    assert pdf_req.url == "https://dnccp.gouv.tg/wp-content/uploads/ppm.pdf"

    pdf = Response(url=pdf_req.url, body=b"%PDF", request=Request(pdf_req.url))
    with patch("scrapers.spiders.dnccp_spider._extract_pdf_text", return_value="Marché " * 200):
        (item,) = list(spider.parse_file(pdf, **pdf_req.cb_kwargs))
    assert item["url"] == doc["link"]
    assert item["source"] == "dnccp.gouv.tg"
    assert item["subcategory"] == "plan-passation-jfe"
    assert item["published_at"] == "2026-07-10"


def _wordpress_spider(**site):
    from scrapers.spiders.wp_platform import WordPressPlatformSpider

    class Spider(WordPressPlatformSpider):
        name = "test_wp"
        SITES = [
            {
                "api": "https://www.exemple.tg",
                "public": None,
                "source": "exemple.tg",
                "category": "culture",
                "documentation": False,
                **site,
            }
        ]

    return Spider()


CATEGORIES_URL = "https://www.exemple.tg/wp-json/wp/v2/categories?per_page=100"


def test_pages_pdfs_and_posts_filter_are_only_requested_when_configured():
    plain = [r.url for r in _wordpress_spider().parse(_json(CATEGORIES_URL, []))]
    assert len(plain) == 1 and "/posts?" in plain[0]

    spider = _wordpress_spider(posts_filter="categories=12", pages=["histoire", "faq"], pdfs=True)
    posts, pages, pdfs = [r.url for r in spider.parse(_json(CATEGORIES_URL, []))]
    assert posts.endswith("&categories=12")
    assert "/pages?" in pages and "slug=histoire,faq" in pages
    assert "/media?" in pdfs and "mime_type=application/pdf" in pdfs


def test_static_page_keeps_its_link_and_has_no_publication_date():
    spider = _wordpress_spider(pages=["histoire"], language="en")
    page = {
        "id": 3,
        "slug": "histoire",
        "link": "https://www.exemple.tg/histoire/",
        "date": "2026-12-21T10:00:00",
        "title": {"rendered": "Histoire"},
        "content": {"rendered": BODY},
    }
    (doc,) = list(
        spider.parse_pages(
            _json("https://www.exemple.tg/wp-json/wp/v2/pages?slug=histoire", [page])
        )
    )
    assert doc["url"] == "https://www.exemple.tg/histoire/"
    assert doc["published_at"] is None
    assert (doc["category"], doc["language"]) == ("culture", "en")


def test_media_pdfs_skip_pattern_pagination_and_bare_domain_files():
    spider = _wordpress_spider(pdfs=True, pdf_skip=r"hypotheques-\d{4}")
    base = "https://exemple.tg/wp-content/uploads/"
    media = [
        {"id": 1, "title": {"rendered": "Code"}, "source_url": base + "code.pdf"},
        {"id": 2, "title": {"rendered": "H"}, "source_url": base + "hypotheques-2021-12.pdf"},
    ]
    listing = _json("https://www.exemple.tg/wp-json/wp/v2/media?page=1", media, total_pages=2)
    pdf, following = list(spider.parse_pdfs(listing, page=1))
    assert pdf.url == base + "code.pdf"
    assert "page=2" in following.url
    assert spider._site(pdf.url)["source"] == "exemple.tg"


def test_extra_types_default_subcategory_shortcodes_and_noise_before_json():
    spider = _wordpress_spider(types={"mec-events": "agenda"}, default_subcategory="sport")
    _, events = list(spider.parse(_json(CATEGORIES_URL, [])))
    assert "/mec-events?" in events.url
    entry = {
        "id": 9,
        "slug": "concert",
        "link": "https://www.exemple.tg/events/concert/",
        "date": "2026-11-02T10:00:00",
        "title": {"rendered": "Concert"},
        "content": {"rendered": '[vc_row css=".a{b:c}"]' + BODY + "[/vc_row]"},
        "categories": [],
    }
    (event,) = list(spider.parse_type(_json(events.url, [entry]), "mec-events", page=1))
    assert (event["subcategory"], event["url"]) == ("agenda", entry["link"])
    assert "vc_row" not in event["raw_content"]

    noisy = TextResponse(
        url="https://www.exemple.tg/wp-json/wp/v2/posts?page=1",
        body=("<style id='a'>.a{b:c}</style>" + json.dumps([entry])).encode(),
        encoding="utf-8",
    )
    (post,) = list(spider.parse_posts(noisy, page=1))
    assert post["subcategory"] == "sport"


def test_new_spiders_declare_the_sources_already_stored():
    from scrapers.spiders.culture_sites_spider import CultureSitesSpider
    from scrapers.spiders.otr_spider import OtrSpider
    from scrapers.spiders.public_bodies_spider import PublicBodiesSpider
    from scrapers.spiders.wp_press_spider import WpPressSpider

    assert OtrSpider().sources == ("otr.tg",)
    assert "numerique.gouv.tg" in GouvPlatformSpider().sources
    for cls in (CultureSitesSpider, PublicBodiesSpider, WpPressSpider):
        spider = cls()
        assert len(set(spider.sources)) == len(cls.SITES)
        for site in cls.SITES:  # a media or API URL must lead back to its own site
            assert spider._site(site["api"] + "/wp-json/")["source"] == site["source"]

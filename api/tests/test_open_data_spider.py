"""Open data written as French documents (open_data, theses, Wikidata titles)."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "corpus"))

from scrapers.spiders.open_data_spider import OpenDataSpider, _number  # noqa: E402
from scrapers.spiders.theses_spider import ThesesSpider  # noqa: E402
from scrapers.spiders.web_sources_spider import WebSourcesSpider  # noqa: E402
from scrapers.spiders.wikipedia_spider import WikipediaSpider  # noqa: E402
from scrapy.http import HtmlResponse, Request, TextResponse  # noqa: E402


def _json(url: str, payload) -> TextResponse:
    return TextResponse(
        url=url, body=json.dumps(payload).encode(), encoding="utf-8", request=Request(url)
    )


def _rows(*rows) -> dict:
    return {"results": {"bindings": [{k: {"value": v} for k, v in row.items()} for row in rows]}}


def _wikidata(people, positions, facts):
    spider = OpenDataSpider()
    url = "https://query.wikidata.org/sparql"
    # The three answers may come in any order.
    assert list(spider.parse_wikidata(_json(url, _rows(*facts)), "facts")) == []
    assert list(spider.parse_wikidata(_json(url, _rows(*positions)), "positions")) == []
    return list(spider.parse_wikidata(_json(url, _rows(*people)), "people"))


def test_numbers_use_french_separators():
    assert _number(8591626) == "8 591 626"
    assert _number(6.31) == "6,31"
    assert _number(70.0) == "70"


def test_person_sheet_states_dated_offices_without_exact_birth_date():
    docs = _wikidata(
        [
            {"p": "e/Q1", "pLabel": "Ama Test", "birth": "1960-05-17T00:00:00Z"},
            {"p": "e/Q2", "pLabel": "Kofi Connu", "article": "https://fr.wikipedia.org/wiki/K"},
            {"p": "e/Q3", "pLabel": "Q3"},
        ],
        [
            {
                "p": "e/Q1",
                "posLabel": "maire",
                "ofLabel": "Sokodé",
                "start": "1973-01-01T00:00:00Z",
                "end": "1975-01-01T00:00:00Z",
            }
        ],
        [{"p": "e/Q2", "prop": "Activité", "vLabel": "footballeur"}],
    )
    person, mayors = docs  # Kofi has a Wikipedia article, Q3 has no name
    assert person["url"] == "https://www.wikidata.org/wiki/Q1"
    assert "maire (Sokodé), de 1973 à 1975" in person["raw_content"]
    assert "Naissance : 1960." in person["raw_content"]
    assert "17" not in person["raw_content"]
    assert mayors["title"] == "Maires togolais"
    assert "Ama Test : maire (Sokodé), de 1973 à 1975" in mayors["raw_content"]


def test_offices_are_named_as_in_togo():
    office = OpenDataSpider._office
    prime = {"posLabel": "Premier ministre du Togo"}
    assert office({**prime, "start": "2020-09-28T00:00:00Z", "end": "2025-05-03T00:00:00Z"}) == (
        "Premier ministre du Togo, de 2020 à 2025"
    )
    assert office({**prime, "start": "2025-05-03T00:00:00Z"}) == (
        "président du Conseil des ministres du Togo, à partir de 2025"
    )


def test_food_prices_compare_with_the_same_month_last_year():
    head = "date,admin1,admin2,market,commodity,unit,pricetype,currency,price"
    row = "{},Kara,Kozah,{},Maize (white),KG,Retail,XOF,{}"
    body = "\n".join(
        [
            head,
            row.format("2024-11-15", "Kara", 999),
            row.format("2025-11-15", "Kara", 250),
            row.format("2026-11-15", "Kara", 200),
            row.format("2026-11-15", "Ketao", 300),
        ]
    )
    response = TextResponse(url="https://data.humdata.org/x.csv", body=body, encoding="utf-8")
    kara, ketao, maize = list(OpenDataSpider().parse_prices(response))
    assert "maïs blanc : 200 FCFA le kilo (un an plus tôt : 250 FCFA)" in kara["raw_content"]
    assert (kara["published_at"], "un an" in ketao["raw_content"]) == ("2026-11-15", False)
    assert "en moyenne 250 FCFA sur 2 marchés" in maize["raw_content"]
    assert "999" not in maize["raw_content"]


def test_donor_projects_skip_empty_descriptions_and_flag_shared_amounts():
    base = {
        "title": "Projet eau",
        "reporting": "AFD",
        "status_code": 2,
        "day_start": 18908,
        "commitment": 5000000,
        "country_percent": 40,
        "description": "mot " * 25,
    }
    rows = [
        {**base, "aid": "A"},
        {**base, "aid": "A"},
        {**base, "aid": "B", "description": "indisponible"},
        {**base, "aid": "C", "reporting": "World Bank"},
        {**base, "aid": "D", "status_code": 5},
    ]
    (doc,) = list(OpenDataSpider().parse_iati(_json("https://d-portal.org/q.json", {"rows": rows})))
    assert "5 000 000 dollars (tous pays confondus)" in doc["raw_content"]
    assert "Début : octobre 2021." in doc["raw_content"]


def test_dropped_world_bank_projects_are_left_out():
    project = {
        "id": "P1",
        "project_name": "Digital",
        "status": "Active",
        "boardapprovaldate": "2024-12-18T00:00:00Z",
        "closingdate": "1/31/2030 12:00:00 AM",
        "curr_total_commitment": "100",
    }
    payload = {"projects": {"P1": project, "P2": {**project, "id": "P2", "status": "Dropped"}}}
    (doc,) = list(OpenDataSpider().parse_wb_projects(_json("https://x.org/", payload)))
    assert "Clôture : janvier 2030. Financement : 100 millions de dollars." in doc["raw_content"]


def test_theses_skip_known_unfinished_and_unrelated_ones():
    spider = ThesesSpider()
    spider.known_urls = {"theses.fr/K"}
    listed = {
        "id": "N",
        "status": "soutenue",
        "dateSoutenance": "03/12/2005",
        "etabSoutenanceN": "Lyon 3",
        "auteurs": [{"nom": "Mensah", "prenom": "Afi"}],
        "sujetsRameau": [],
    }
    page = {
        "totalHits": 3,
        "theses": [listed, {**listed, "id": "K"}, {**listed, "id": "P", "status": "enCours"}],
    }
    (request,) = list(spider.parse_list(_json("https://theses.fr/api", page), offset=0))
    detail = {"titrePrincipal": "Le mandat", "discipline": "Droit"}
    about = {**detail, "resumes": {"fr": "Le Togo sous mandat français. " * 10}}
    (doc,) = list(spider.parse_thesis(_json(request.url, about), listed))
    assert (doc["url"], doc["published_at"]) == ("https://theses.fr/N", "2005-12-03")
    other = {**detail, "resumes": {"fr": "Une étude sur le droit chinois. " * 10}}
    assert list(spider.parse_thesis(_json(request.url, other), listed)) == []


def test_wikipedia_fetches_an_article_once_whichever_way_it_is_found():
    spider = WikipediaSpider()
    article = {"article": "https://fr.wikipedia.org/wiki/Floyd_Ayit%C3%A9"}
    url = "https://query.wikidata.org/sparql?format=json"
    (from_wikidata,) = list(spider.parse(_json(url, _rows(article))))
    member = {"ns": 0, "title": "Floyd Ayité"}
    category = {"query": {"categorymembers": [member]}}
    (from_tree,) = list(spider.parse(_json("https://fr.wikipedia.org/w/api.php", category)))
    assert from_wikidata.url == from_tree.url


def test_plain_listing_follows_articles_and_next_page():
    url = "https://togobreakingnews.info/category/diaspora/"
    page = (
        "<h2 class='entry-title'><a href='https://togobreakingnews.info/un-article/'>a</a></h2>"
        "<a href='https://togobreakingnews.info/category/diaspora/page/2/'>2</a>"
        "<a href='https://togobreakingnews.info/contact/'>contact</a>"
    )
    response = HtmlResponse(url=url, body=page, encoding="utf-8", request=Request(url))
    spider = WebSourcesSpider()
    found = list(spider.parse_listing(response, "togobreakingnews.info", "diaspora"))
    assert [r.url for r in found] == [
        "https://togobreakingnews.info/un-article/",
        url + "page/2/",
    ]

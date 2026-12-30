"""
Doctoral theses about Togo, with their abstracts (theses.fr public API):
history, law, health, geography, languages.

One request per thesis at the 5 s delay of its robots.txt: the first run stops
at the crawl time limit and the next ones continue, known theses being skipped.
"""

import json

import scrapy
from scrapers.middlewares import normalize_url
from scrapers.spiders.base_spider import BaseTogoSpider

API = "https://theses.fr/api/v1/theses"
PAGE = 100
MIN_ABSTRACT_WORDS = 40


class ThesesSpider(BaseTogoSpider):
    name = "theses"
    source = "theses.fr"
    category = "education"

    custom_settings = {
        "DOWNLOAD_DELAY": 5,
        "RANDOMIZE_DOWNLOAD_DELAY": False,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 1,
        "SKIP_KNOWN_URLS": True,
    }

    async def start(self):
        yield self._list_request(0)

    def _list_request(self, offset: int):
        return scrapy.Request(
            f"{API}/recherche/?q=Togo&debut={offset}&nombre={PAGE}",
            callback=self.parse_list,
            cb_kwargs={"offset": offset},
            priority=10,
        )

    def parse_list(self, response, offset):
        data = json.loads(response.text)
        for thesis in data.get("theses", []):
            tid = thesis.get("id")
            # Theses in preparation have no abstract.
            if not tid or thesis.get("status") != "soutenue":
                continue
            if normalize_url(f"https://theses.fr/{tid}") in (self.known_urls or ()):
                continue
            yield scrapy.Request(
                f"{API}/these/{tid}", callback=self.parse_thesis, cb_kwargs={"listed": thesis}
            )
        if offset + PAGE < data.get("totalHits", 0):
            yield self._list_request(offset + PAGE)

    def parse_thesis(self, response, listed):
        thesis = json.loads(response.text)
        abstracts = thesis.get("resumes") or {}
        abstract = " ".join((abstracts.get("fr") or abstracts.get("en") or "").split())
        title = " ".join((thesis.get("titrePrincipal") or "").split())
        if len(abstract.split()) < MIN_ABSTRACT_WORDS:
            return
        # The search also returns authors called Togo.
        if "togo" not in f"{title} {abstract} {listed.get('sujetsRameau')}".lower():
            return
        authors = ", ".join(f"{a['prenom']} {a['nom']}" for a in listed.get("auteurs", []))
        day, month, year = (listed.get("dateSoutenance") or "//").split("/")
        text = f"Thèse de doctorat en {thesis.get('discipline')} : {title}. Auteur : {authors}."
        if listed.get("etabSoutenanceN"):
            text += f" Soutenue à {listed['etabSoutenanceN']} en {year}."
        doc = self.make_document(
            response,
            title=title,
            raw_content=f"{text} Résumé : {abstract}",
            subcategory="these",
            published_at=f"{year}-{month}-{day}" if year else None,
            metadata={"word_count": len(abstract.split())},
        )
        doc["url"] = f"https://theses.fr/{listed['id']}"
        yield doc

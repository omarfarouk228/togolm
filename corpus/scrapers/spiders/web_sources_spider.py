"""
Togolese sites without a WordPress API, one small reader each:

  togo.gouv.tg        government portal: a single page, the official directory
                      of ministries, institutions and public services
  dagl.tg             District autonome du Grand Lomé (13 communes)
  sante-education.tg  health magazine, its news page only: the other sections
                      recommend plant remedies for asthma, hypertension...
  agridigitale.net    agriculture daily, full articles in its RSS feed
  togobreakingnews.info  its diaspora and culture sections
  togo.un.org         stories and press releases of the UN in Togo
  ansat.tg            food security agency (cereal purchases and stocks)
  aeroportdelome.com  airport services and news, never the live flight pages
  fr.wikivoyage.org   the ~20 travel pages about Togo

Incremental: known articles are not downloaded again and listings stop at the
first page with nothing new.
"""

import re

import scrapy
from scrapers.spiders.base_spider import BaseTogoSpider, parse_date

MIN_WORDS = 40
SLASH_DATE_RE = re.compile(r"\b(\d{2})/(\d{2})/(20\d{2})\b")
# Animated counters, all at zero in the HTML: they would read as facts.
ZERO_COUNTERS_RE = re.compile(r"\b0 M HABITANTS 0 PRÉFECTURES 0 MINISTÈRES\b", re.I)

SITES = {
    "togo.gouv.tg": ("administrative", "annuaire"),
    "dagl.tg": ("administrative", "actualite"),
    "sante-education.tg": ("health", "actualite"),
    "agridigitale.net": ("agriculture", "actualite"),
    "fr.wikivoyage.org": ("culture", "tourisme"),
    "togobreakingnews.info": ("press", "societe"),
    "togo.un.org": ("administrative", "cooperation"),
    "ansat.tg": ("agriculture", "actualite"),
    "aeroportdelome.com": ("administrative", "transport"),
}

# Plain listing + article sites: entry pages, article links, article body,
# next listing page and, for a section, its own subcategory.
LISTINGS = {
    "togobreakingnews.info": {
        "start": {
            "https://togobreakingnews.info/category/diaspora/": "diaspora",
            "https://togobreakingnews.info/category/culture/": "culture",
        },
        "links": "h2.entry-title a::attr(href)",
        "match": r"^https://togobreakingnews\.info/[^/]+/$",
        "body": ".entry-content",
        "next": True,
    },
    "togo.un.org": {
        "start": {
            "https://togo.un.org/fr/stories": None,
            "https://togo.un.org/fr/press-centre/press-releases": None,
        },
        "links": "a::attr(href)",
        "match": r"/fr/\d+-",
        "body": "main article, main",
    },
    "ansat.tg": {
        "start": {
            "https://ansat.tg/actualites": None,
            "https://ansat.tg/communiques": None,
            "https://ansat.tg/presentation": None,
        },
        "links": "a::attr(href)",
        "match": r"^https://ansat\.tg/(actualites/.+|missions|organisation|nos-activites"
        r"|presentation|textes-de-reference)$",
        "body": ".prose",
    },
    "aeroportdelome.com": {
        "start": {"https://aeroportdelome.com/actualites": None},
        "links": "a::attr(href)",
        "match": r"/(actualite/.+|services(/.+)?|escale|la-salt|aige|securit%C3%A9)$",
        "body": "main, [role=main], .region-content",
    },
}


class WebSourcesSpider(BaseTogoSpider):
    name = "web_sources"
    source = "togo.gouv.tg"  # per site, see SITES
    sources = tuple(SITES)
    category = "administrative"

    custom_settings = {
        "DOWNLOAD_DELAY": 1.5,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 1,
        "SKIP_KNOWN_URLS": True,
    }

    def __init__(self, *args, sites=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.only = set(sites.split(",")) if sites else set(SITES)

    async def start(self):
        starts = {
            "togo.gouv.tg": ("https://togo.gouv.tg/", self.parse_portal),
            "dagl.tg": ("https://dagl.tg/accueil/4-actualites", self.parse_dagl_listing),
            "sante-education.tg": (
                "https://sante-education.tg/fr/categorie/2/actualite",
                self.parse_sante_listing,
            ),
            "agridigitale.net": ("https://agridigitale.net/feed", self.parse_agri_feed),
            "fr.wikivoyage.org": (
                "https://fr.wikivoyage.org/wiki/Cat%C3%A9gorie:Togo",
                self.parse_wikivoyage_category,
            ),
        }
        for site, (url, callback) in starts.items():
            if site in self.only:
                # The portal is a document and an entry page: always fetched.
                yield scrapy.Request(url, callback=callback, meta={"always_fetch": True})

        for site, config in LISTINGS.items():
            if site in self.only:
                for url, section in config["start"].items():
                    yield scrapy.Request(
                        url,
                        callback=self.parse_listing,
                        cb_kwargs={"site": site, "section": section},
                        meta={"always_fetch": True},
                    )

    # ── Plain listing + article sites ────────────────────────────────────────

    def parse_listing(self, response, site, section, page=1):
        config = LISTINGS[site]
        urls = {response.urljoin(h) for h in response.css(config["links"]).getall()}
        urls = {u for u in urls if re.search(config["match"], u)}
        for url in sorted(urls):
            yield scrapy.Request(
                url,
                callback=self.parse_listed_article,
                cb_kwargs={"site": site, "section": section},
                priority=10,
            )
        following = response.css(f"a[href$='/page/{page + 1}/']::attr(href)").get()
        if config.get("next") and following and self.should_paginate(urls):
            yield response.follow(
                following,
                callback=self.parse_listing,
                cb_kwargs={"site": site, "section": section, "page": page + 1},
            )

    def parse_listed_article(self, response, site, section):
        title = " ".join(response.css("h1 ::text").getall()) or response.css("title::text").get("")
        body = next(
            (b for s in LISTINGS[site]["body"].split(", ") if (b := response.css(s).get())), ""
        )
        doc = self._document(
            response,
            site,
            " ".join(title.split()),
            self.html_to_text(body),
            # togo.un.org prints the date in the first lines of the body only.
            published_at=self.extract_published_at(response, "article time", ".date", ".meta")
            or parse_date(self.html_to_text(body)[:400]),
        )
        if doc:
            doc["subcategory"] = section or doc["subcategory"]
            yield doc

    def _document(self, response, site, title, text, **kwargs):
        text = " ".join(text.split())
        if len(title.strip()) < 4 or len(text.split()) < MIN_WORDS:
            return None
        category, subcategory = SITES[site]
        doc = self.make_document(
            response,
            title=title,
            raw_content=text,
            subcategory=subcategory,
            metadata={"word_count": len(text.split())},
            **kwargs,
        )
        doc["source"] = site
        doc["category"] = category
        return doc

    # ── togo.gouv.tg ─────────────────────────────────────────────────────────

    def parse_portal(self, response):
        text = ZERO_COUNTERS_RE.sub("", self.html_to_text(response.css("body").get("")))
        links = []
        for anchor in response.css("a[href^='http']"):
            card = " ".join(anchor.xpath("..//text()").getall())
            line = f"{' '.join(card.split())[:160]} : {anchor.attrib['href']}"
            if line not in links:
                links.append(line)
        doc = self._document(
            response,
            "togo.gouv.tg",
            "Portail officiel du gouvernement togolais : annuaire des ministères et services",
            f"{text} Adresses des sites : {' ; '.join(links)}",
        )
        if doc:
            yield doc

    # ── dagl.tg ──────────────────────────────────────────────────────────────

    def parse_dagl_listing(self, response):
        urls = {
            response.urljoin(h)
            for h in response.css("a::attr(href)").getall()
            if re.search(r"/articles/\d+-", h)
        }
        for url in sorted(urls):
            yield scrapy.Request(url, callback=self.parse_dagl_article, priority=10)
        page = int((re.search(r"page=(\d+)", response.url) or [0, 1])[1])
        has_next = response.css(f"a[href$='page={page + 1}']")
        if urls and has_next and self.should_paginate(urls):
            yield scrapy.Request(
                f"https://dagl.tg/accueil/4-actualites?page={page + 1}",
                callback=self.parse_dagl_listing,
            )

    def parse_dagl_article(self, response):
        title = response.css("title::text").get("").split("|", 1)[-1]
        body = response.css(".single-blog-item .post-excerpt").get("")
        date = " ".join(response.css(".single-blog-item .post-info ::text").getall())
        doc = self._document(
            response, "dagl.tg", title, self.html_to_text(body), published_at=parse_date(date)
        )
        if doc:
            yield doc

    # ── sante-education.tg ───────────────────────────────────────────────────

    def parse_sante_listing(self, response):
        urls = {
            response.urljoin(h)
            for h in response.css("a::attr(href)").getall()
            if re.search(r"/fr/article/\d+/", h)
        }
        for url in sorted(urls):
            yield scrapy.Request(url, callback=self.parse_sante_article, priority=10)
        # No pagination: page 2 leads to /tout-article, remedies included.

    def parse_sante_article(self, response):
        article = response.css("article.main-article")
        title = " ".join(
            article.css("h1 ::text").getall() or response.css("h1 ::text").getall()[:1]
        )
        text = self.html_to_text(article.get(""))
        # The date is in the <header>, which html_to_text drops.
        found = SLASH_DATE_RE.search(" ".join(article.css("::text").getall()))
        published_at = parse_date("-".join(reversed(found.groups()))) if found else None
        doc = self._document(response, "sante-education.tg", title, text, published_at=published_at)
        if doc:
            yield doc

    # ── agridigitale.net ─────────────────────────────────────────────────────

    def parse_agri_feed(self, response):
        from email.utils import parsedate_to_datetime

        response.selector.remove_namespaces()
        for item in response.xpath("//item"):
            url = item.xpath("link/text()").get("").strip()
            if not url:
                continue
            intro = item.xpath("description/text()").get("")
            body = "".join(item.xpath("content/text() | encoded/text()").getall())
            try:
                date = parsedate_to_datetime(item.xpath("pubDate/text()").get("")).date()
                published_at = date.isoformat()
            except (TypeError, ValueError):
                published_at = None
            doc = self._document(
                response,
                "agridigitale.net",
                item.xpath("title/text()").get("").strip(),
                f"{self.html_to_text(intro)} {self.html_to_text(body)}",
                published_at=published_at,
            )
            if doc:
                doc["url"] = url
                yield doc

    # ── fr.wikivoyage.org ────────────────────────────────────────────────────

    def parse_wikivoyage_category(self, response):
        for href in response.css("#mw-pages a::attr(href)").getall():
            if href.startswith("/wiki/"):
                yield response.follow(href, callback=self.parse_wikivoyage_page)

    def parse_wikivoyage_page(self, response):
        name = "".join(response.css("#firstHeading ::text").getall()).strip()
        parts = response.css(
            "#mw-content-text p, #mw-content-text li, #mw-content-text h2"
        ).getall()
        doc = self._document(
            response,
            "fr.wikivoyage.org",
            f"{name} (guide de voyage)",
            " ".join(self.html_to_text(p) for p in parts),
        )
        if doc:
            yield doc

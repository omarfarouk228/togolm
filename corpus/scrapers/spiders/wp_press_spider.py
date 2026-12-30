"""
Specialised press with an open WordPress REST API: football, fact-checking,
civil society, environment, digital, northern Togo, arts.

Crawled daily with the news spiders: with SKIP_KNOWN_URLS only the newest 100
posts of each site are read. The first run reads the whole archives
(-s SKIP_KNOWN_URLS=0 -s CLOSESPIDER_TIMEOUT=0).

The five largest sites are read from January 2025 on: their full archives
(33,000 articles) would add about 280,000 chunks, a third of the whole index,
on a server short of memory. Remove RECENT to load them.
"""

from scrapers.spiders.wp_platform import WordPressPlatformSpider

RECENT = "after=2025-01-01T00:00:00"


def _site(api: str, source: str, subcategories: dict | None = None, **options) -> dict:
    return {
        "api": api,
        "public": None,
        "source": source,
        "category": "press",
        "documentation": False,
        "subcategories": subcategories or {},
        **options,
    }


class WpPressSpider(WordPressPlatformSpider):
    name = "wp_press"
    source = "togofoot.tg"  # per site, see SITES
    category = "press"
    incremental_pages = 1

    custom_settings = {
        **WordPressPlatformSpider.custom_settings,
        # togopresse.tg asks for 30 s between requests (robots.txt Crawl-delay).
        "DOWNLOAD_SLOTS": {
            "togopresse.tg": {"concurrency": 1, "delay": 30, "randomize_delay": False},
            "fr.globalvoices.org": {"concurrency": 1, "delay": 10, "randomize_delay": False},
        },
    }

    SITES = [
        _site(
            "https://togofoot.tg", "togofoot.tg", posts_filter=RECENT, default_subcategory="sport"
        ),
        _site("https://www.togocheck.com", "togocheck.com", default_subcategory="verification"),
        _site(
            "https://societecivilemedias.com",
            "societecivilemedias.com",
            posts_filter=RECENT,
            default_subcategory="societe",
        ),
        _site(
            "https://vert-togo.tg",
            "vert-togo.tg",
            posts_filter=RECENT,
            default_subcategory="environnement",
        ),
        # Pan-African magazine: its "togo" tag only.
        _site(
            "https://cio-mag.com",
            "cio-mag.com",
            posts_filter="tags=124",
            default_subcategory="technologies",
        ),
        _site("https://laabali.com", "laabali.com", {"culture": "culture", "sante": "health"}),
        # Culture, music, cinema, arts, religion and sport sections only.
        _site(
            "https://elitedafrique.com",
            "elitedafrique.com",
            {
                "culture": "culture",
                "musique": "culture",
                "cinema": "culture",
                "arts": "culture",
                "religion": "religion",
                "sport": "sport",
                "football": "sport",
            },
            posts_filter="categories=12,48,47,43,52,14,361",
        ),
        _site(
            "https://togopresse.tg",
            "togopresse.tg",
            {
                "culture": "culture",
                "sante": "health",
                "education": "education",
                "economie": "economy",
                "agriculture": "agriculture",
                "politique": "politics",
                "sport": "sport",
                "sports": "sport",
                "religion": "religion",
            },
            posts_filter=RECENT,
        ),
        # Independent daily with a critical line, next to the official sources.
        _site("https://libertetogo.tg", "libertetogo.tg", posts_filter=RECENT),
        # Culture, remembrance, initiatives and sport sections only.
        _site(
            "https://togoscoop.tg",
            "togoscoop.tg",
            {"culture": "culture", "devoir-de-memoire": "histoire", "sports": "sport"},
            posts_filter="categories=18,19,24,31",
            default_subcategory="societe",
        ),
        # CC BY features about Togo.
        _site(
            "https://fr.globalvoices.org",
            "fr.globalvoices.org",
            posts_filter="categories=29",
            default_subcategory="societe",
        ),
    ]

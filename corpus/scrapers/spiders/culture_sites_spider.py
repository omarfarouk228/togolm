"""
Culture, tourism and food: WordPress sites with an open REST API, crawled
weekly in full (a few thousand entries, 100 per request).
"""

from scrapers.spiders.wp_platform import WordPressPlatformSpider


def _site(api: str, source: str, category: str = "culture", **options) -> dict:
    return {
        "api": api,
        "public": None,
        "source": source,
        "category": category,
        "documentation": False,
        **options,
    }


class CultureSitesSpider(WordPressPlatformSpider):
    name = "culture_sites"
    source = "togocultures.com"  # per site, see SITES
    category = "culture"

    SITES = [
        # Literature, music, theatre, festivals, traditions, cinema.
        _site("https://togocultures.com", "togocultures.com"),
        # Copyright office: registering works, royalties.
        _site("https://butodra.tg", "butodra.tg"),
        # Concerts, plays, exhibitions with a presentation of the artists.
        _site(
            "https://institutfrancais-togo.com",
            "institutfrancais-togo.com",
            types={"mec-events": "agenda"},
        ),
        # Official tourism portal: heritage sites, towns, circuits.
        _site(
            "https://togotourisme.tg",
            "togotourisme.tg",
            has_categories=False,
            types={
                "site": "tourisme",
                "destinations": "tourisme",
                "ville": "tourisme",
                "activite": "tourisme",
                "tour-item": "tourisme",
                "evenements": "agenda",
            },
        ),
        # Togolese recipes in French only (the site is bilingual and pan-African).
        _site(
            "https://cuisinetogolaise.com",
            "cuisinetogolaise.com",
            "culinary",
            posts_filter="categories=5368,5366",
        ),
    ]

"""
Ministries and public agencies found through the directory of togo.gouv.tg
(December 2026), read from their public WordPress REST APIs.

Separate from gouv_platform, which already uses its whole weekly time budget.
"""

from scrapers.spiders.gouv_platform_spider import _site as platform_site
from scrapers.spiders.wp_platform import WordPressPlatformSpider


def _classic(api: str, source: str, category: str, **options) -> dict:
    """An ordinary WordPress site: articles keep their own link."""
    return {
        "api": api,
        "public": None,
        "source": source,
        "category": category,
        "documentation": False,
        **options,
    }


class PublicBodiesSpider(WordPressPlatformSpider):
    name = "public_bodies"
    source = "gouv.tg"  # per site, see SITES
    category = "administrative"

    SITES = [
        platform_site("actionsociale", "administrative"),  # solidarity, women, children
        platform_site("devbase", "economy"),  # youth employment, microfinance, crafts
        platform_site("investissement", "economy"),  # investment, industry
        platform_site("travauxpublics", "economy"),  # roads and works
        _classic(  # decentralisation, communes, chiefs, religious affairs
            "https://territoire.gouv.tg", "territoire.gouv.tg", "administrative", documentation=True
        ),
        _classic(  # higher education: scholarships, exams, accredited schools
            "https://edusup.gouv.tg", "edusup.gouv.tg", "education", documentation=True
        ),
        _classic("https://maritime.gouv.tg", "maritime.gouv.tg", "economy"),
        _classic("https://www.arse.tg", "arse.tg", "economy"),  # electricity, water regulator
        _classic(  # personal data protection
            "https://ipdcp.tg",
            "ipdcp.tg",
            "legal",
            types={"document": "document", "publication": "document"},
        ),
        _classic("https://ancy.gouv.tg", "ancy.gouv.tg", "administrative"),  # cybersecurity
        # Reconciliation and reparations for political violence.
        _classic("https://hcrrun-tg.org", "hcrrun-tg.org", "politics"),
        _classic("https://itra.tg", "itra.tg", "agriculture"),  # agronomic research
        _classic("https://icat.tg", "icat.tg", "agriculture"),  # farming advice
    ]

"""
Spider for otr.tg, the Office Togolais des Recettes (tax and customs office).

The site moved from Joomla to WordPress in 2026: every /index.php/fr/... URL
now redirects to one news post or to a 404, and the old spider brought nothing.
Read from the public REST API: notices and communiqués (posts), the real
static pages, and the PDFs (Cahier fiscal, orders, signed notices).

Most of the site's 145 pages are demo pages of its theme ("Sport Shop",
"Pricing"...), hence the list of slugs. The monthly land registry tables
(otr-dadc-*, ~260 PDFs of bare figures) are skipped.
"""

from scrapers.spiders.wp_platform import WordPressPlatformSpider


class OtrSpider(WordPressPlatformSpider):
    name = "otr"
    source = "otr.tg"
    category = "legal"

    SITES = [
        {
            "api": "https://www.otr.tg",
            "public": None,
            "source": "otr.tg",
            "category": "legal",
            "documentation": False,
            "subcategories": {"communiques-otr": "communique", "evenement": "evenement"},
            "pages": [
                "institution",
                "equipe-dirigeante",
                "mot-du-commissaire",
                "contacts",
                "impots",
                "douanes",
                "foncier",
                "documentation",
                "documents-dimana",
                "contexte",
                "principales-reformes",
                "realisations",
                "partenariats-importants",
                "distinctions-et-recompenses",
            ],
            "pdfs": True,
            "pdf_skip": r"/otr-dadc-",
        }
    ]

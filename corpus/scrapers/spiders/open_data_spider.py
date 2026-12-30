"""
Open data about Togo, written as short French documents:

  wikidata.org          public figures: offices held, occupation, works (CC0)
  data.humdata.org      WFP monthly food prices, per market and per product
  data.worldbank.org    World Bank indicators, ten-year series per theme
  projects.worldbank.org  World Bank projects
  d-portal.org          IATI: current projects of all donors (AFD, EU, UN...)
  communes.tg           the 117 communes, per region and prefecture

The text never holds the crawl date: an unchanged record keeps its content
hash and is not embedded again. Run one part with -a sites=<source>.
"""

import csv
import io
import json
import re
from collections import defaultdict
from datetime import date, timedelta
from urllib.parse import quote, urlencode

import scrapy
from scrapers.spiders.base_spider import BaseTogoSpider

MONTHS = (
    "janvier février mars avril mai juin juillet août septembre octobre novembre décembre"
).split()

SITES = {
    "wikidata.org": ("encyclopedie", "personnalites"),
    "data.humdata.org": ("economy", "prix"),
    "data.worldbank.org": ("economy", "statistiques"),
    "projects.worldbank.org": ("economy", "projets"),
    "d-portal.org": ("economy", "projets"),
    "communes.tg": ("administrative", "communes"),
}

# ── Wikidata ─────────────────────────────────────────────────────────────────
SPARQL = "https://query.wikidata.org/sparql"
_PERSON = "?p wdt:P27 wd:Q945; wdt:P31 wd:Q5."
_LABELS = 'SERVICE wikibase:label { bd:serviceParam wikibase:language "fr,en,mul". }'
# Public role only: no family, residence, religion, health or exact birth date.
WIKIDATA_QUERIES = {
    "people": (
        "SELECT ?p ?pLabel ?pDescription ?birth ?death ?placeLabel ?article WHERE { "
        + _PERSON
        + " OPTIONAL{?p wdt:P569 ?birth} OPTIONAL{?p wdt:P570 ?death} OPTIONAL{?p wdt:P19 ?place}"
        " OPTIONAL{?article schema:about ?p; schema:isPartOf <https://fr.wikipedia.org/>} "
        + _LABELS
        + " }"
    ),
    "positions": (
        "SELECT ?p ?posLabel ?start ?end ?legLabel ?ofLabel WHERE { "
        + _PERSON
        + " ?p p:P39 ?s. ?s ps:P39 ?pos. OPTIONAL{?s pq:P580 ?start} OPTIONAL{?s pq:P582 ?end}"
        " OPTIONAL{?s pq:P2937 ?leg} OPTIONAL{?s pq:P642|pq:P768 ?of} " + _LABELS + " }"
    ),
    "facts": (
        "SELECT ?p ?prop ?vLabel WHERE { " + _PERSON + " VALUES (?prop ?pp) {"
        "('Activité' wdt:P106) ('Études' wdt:P69) ('Distinctions' wdt:P166)"
        " ('Clubs et équipes' wdt:P54) ('Participations' wdt:P1344)"
        " ('Œuvres' wdt:P800) ('Genre artistique' wdt:P136)} ?p ?pp ?v. " + _LABELS + " }"
    ),
}
QID_RE = re.compile(r"^Q\d+$")
# Lists that answer "who are the deputies / mayors / prime ministers".
OFFICE_LISTS = {
    "Députés à l'Assemblée nationale du Togo": re.compile(
        r"^député à l'assemblée nationale du togo", re.I
    ),
    "Maires togolais": re.compile(r"^maire(?! d)", re.I),
    "Premiers ministres du Togo": re.compile(r"^premier ministre du togo", re.I),
    "Présidents de l'Assemblée nationale du Togo": re.compile(
        r"^président de l'assemblée nationale", re.I
    ),
    "Sénateurs du Togo": re.compile(r"^sénateur", re.I),
}
PEOPLE_PER_LIST = 60
# Wikidata labels that read badly, or wrongly, in a Togolese sentence.
OFFICE_LABELS = {
    "Président de la République du togolaise": "Président de la République togolaise",
    "Ministère des Affaires étrangères du Togo": "ministre des Affaires étrangères du Togo",
    "Chairperson of ECOWAS": "président en exercice de la CEDEAO",
    "député ou députée": "député(e)",
    "sénateur ou sénatrice": "sénateur/sénatrice",
}
# Says nothing without the organisation it applies to.
VAGUE_OFFICES = {"président ou présidente", "vice-président", "directeur ou directrice"}
# The May 2024 constitution replaced the prime minister by the president of the
# Council, in office since May 2025; Wikidata files both under one item.
PRIME_MINISTER = "Premier ministre du Togo"
COUNCIL_SINCE = "2025-05"

# ── Food prices ──────────────────────────────────────────────────────────────
_HDX = (
    "https://data.humdata.org/dataset/f6b47ff7-48aa-4e13-b2e7-e5e487d43c19/resource/"
    "13b52287-f019-49a3-aa56-1480f2aab026/download/wfp_food_prices_tgo.csv"
)
HDX_PAGE = "https://data.humdata.org/dataset/wfp-food-prices-for-togo"
COMMODITIES = {
    "Maize (white)": "maïs blanc",
    "Cassava meal (gari)": "gari (farine de manioc)",
    "Soybeans": "soja",
    "Beans (white)": "haricot blanc",
    "Beans (red)": "haricot rouge",
    "Sorghum (red)": "sorgho rouge",
    "Sorghum": "sorgho",
    "Rice (local)": "riz local",
    "Rice (imported)": "riz importé",
    "Millet": "mil",
    "Yam": "igname",
}

# ── World Bank ───────────────────────────────────────────────────────────────
WB_THEMES = {
    "population": "SP.POP.TOTL SP.POP.GROW SP.URB.TOTL.IN.ZS SP.RUR.TOTL.ZS SP.DYN.TFRT.IN"
    " SP.DYN.CBRT.IN SP.DYN.CDRT.IN SP.POP.0014.TO.ZS SP.POP.65UP.TO.ZS EN.POP.DNST",
    "économie et croissance": "NY.GDP.MKTP.CD NY.GDP.MKTP.KD.ZG NY.GDP.PCAP.CD NY.GNP.PCAP.CD"
    " FP.CPI.TOTL.ZG NV.AGR.TOTL.ZS NV.IND.TOTL.ZS NV.SRV.TOTL.ZS NE.GDI.TOTL.ZS",
    "commerce extérieur et transferts": "NE.EXP.GNFS.ZS NE.IMP.GNFS.ZS BN.CAB.XOKA.GD.ZS"
    " BX.KLT.DINV.WD.GD.ZS BX.TRF.PWKR.CD.DT BX.TRF.PWKR.DT.GD.ZS DT.ODA.ODAT.CD",
    "dette et finances publiques": "DT.DOD.DECT.CD DT.DOD.DECT.GN.ZS GC.TAX.TOTL.GD.ZS"
    " GC.DOD.TOTL.GD.ZS DT.TDS.DECT.GN.ZS",
    "pauvreté et inégalités": "SI.POV.NAHC SI.POV.DDAY SI.POV.GINI SI.DST.10TH.10 SI.DST.FRST.20",
    "santé": "SP.DYN.LE00.IN SH.DYN.MORT SP.DYN.IMRT.IN SH.STA.MMRT SH.STA.BRTC.ZS SH.IMM.MEAS"
    " SH.DYN.AIDS.ZS SH.MED.PHYS.ZS SH.XPD.CHEX.GD.ZS SH.MLR.INCD.P3 SN.ITK.DEFC.ZS",
    "éducation": "SE.ADT.LITR.ZS SE.PRM.ENRR SE.PRM.CMPT.ZS SE.SEC.ENRR SE.TER.ENRR"
    " SE.XPD.TOTL.GD.ZS SE.PRM.ENRL.TC.ZS SE.ENR.PRSC.FM.ZS",
    "eau, énergie et numérique": "EG.ELC.ACCS.ZS EG.ELC.ACCS.RU.ZS EG.ELC.ACCS.UR.ZS"
    " EG.CFT.ACCS.ZS SH.H2O.BASW.ZS SH.STA.BASS.ZS IT.CEL.SETS.P2 IT.NET.USER.ZS"
    " EG.FEC.RNEW.ZS",
    "emploi": "SL.UEM.TOTL.ZS SL.UEM.1524.ZS SL.TLF.CACT.ZS SL.TLF.CACT.FE.ZS SL.AGR.EMPL.ZS"
    " SL.IND.EMPL.ZS SL.SRV.EMPL.ZS",
    "agriculture et environnement": "AG.LND.AGRI.ZS AG.LND.ARBL.ZS AG.LND.FRST.ZS AG.YLD.CREL.KG"
    " AG.PRD.CREL.MT AG.PRD.FOOD.XD ER.PTD.TOTL.ZS",
}
WB_STATUS = {"Active": "en cours", "Closed": "terminé", "Pipeline": "en préparation"}

# ── IATI ─────────────────────────────────────────────────────────────────────
IATI_STATUS = {1: "en préparation", 2: "en cours", 3: "en finalisation", 4: "terminé"}
IATI_SINCE = "2024-01-01"
MIN_DESCRIPTION_WORDS = 20


def _number(value, decimals=2) -> str:
    """1234567.5 -> "1 234 567,5" (French separators)."""
    value = float(value)
    decimals = 0 if abs(value) >= 1000 else decimals
    text = f"{value:,.{decimals}f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text.replace(",", " ").replace(".", ",")


def _month(iso: str) -> str:
    return f"{MONTHS[int(iso[5:7]) - 1]} {iso[:4]}"


def _year(raw: str | None) -> str:
    return raw[:4] if raw and re.match(r"\d{4}-", raw) else ""


class OpenDataSpider(BaseTogoSpider):
    name = "open_data"
    source = "wikidata.org"  # per site, see SITES
    sources = tuple(SITES)
    category = "economy"

    custom_settings = {
        "DOWNLOAD_DELAY": 1.5,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 1,
        "DOWNLOAD_TIMEOUT": 90,  # 6 MB price file, slow World Bank answers
    }

    def __init__(self, *args, sites=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.only = set(sites.split(",")) if sites else set(SITES)
        self.wikidata: dict[str, list[dict]] = {}

    async def start(self):
        for request in self._requests():
            yield request

    def _requests(self):
        if "wikidata.org" in self.only:
            for name, query in WIKIDATA_QUERIES.items():
                # robots.txt keeps search engines out of /sparql; the query
                # service itself is documented for programs, within limits
                # (60 s of processing per minute) three weekly queries respect.
                yield scrapy.Request(
                    f"{SPARQL}?{urlencode({'query': query, 'format': 'json'})}",
                    callback=self.parse_wikidata,
                    cb_kwargs={"name": name},
                    meta={"dont_obey_robotstxt": True},
                )
        if "data.humdata.org" in self.only:
            yield scrapy.Request(_HDX, callback=self.parse_prices)
        if "data.worldbank.org" in self.only:
            for theme, codes in WB_THEMES.items():
                yield scrapy.Request(
                    "https://api.worldbank.org/v2/fr/country/TGO/indicator/"
                    f"{';'.join(codes.split())}?source=2&format=json&mrv=10&per_page=1000",
                    callback=self.parse_indicators,
                    cb_kwargs={"theme": theme},
                )
        if "projects.worldbank.org" in self.only:
            yield scrapy.Request(
                "https://search.worldbank.org/api/v2/projects?format=json"
                "&countrycode_exact=TG&rows=500&fl=*",
                callback=self.parse_wb_projects,
            )
        if "d-portal.org" in self.only:
            yield scrapy.Request(
                "https://d-portal.org/q.json?from=act,country&country_code=TG"
                f"&limit=5000&day_end_gt={IATI_SINCE}",
                callback=self.parse_iati,
            )
        if "communes.tg" in self.only:
            yield scrapy.Request(
                "https://communes.tg/api/v1/referentiel/communes/", callback=self.parse_communes
            )

    def _document(self, response, site, url, title, text, published_at=None):
        text = " ".join(text.split())
        category, subcategory = SITES[site]
        doc = self.make_document(
            response,
            title=title,
            raw_content=text,
            subcategory=subcategory,
            published_at=published_at,
            metadata={"word_count": len(text.split())},
        )
        doc["source"], doc["url"], doc["category"] = site, url, category
        return doc

    # ── Public figures ───────────────────────────────────────────────────────

    def parse_wikidata(self, response, name):
        rows = json.loads(response.text)["results"]["bindings"]
        self.wikidata[name] = [{k: v["value"] for k, v in row.items()} for row in rows]
        if len(self.wikidata) == len(WIKIDATA_QUERIES):
            yield from self._people(response)

    @staticmethod
    def _office(row) -> str:
        """ "maire (Sokodé), de 1973 à 1975" """
        text = OFFICE_LABELS.get(row["posLabel"], row["posLabel"])
        if text == PRIME_MINISTER and row.get("start", "") >= COUNCIL_SINCE:
            text = "président du Conseil des ministres du Togo"
        place = row.get("ofLabel", "")
        if place and not QID_RE.match(place):
            text += f" ({place})"
        start, end = _year(row.get("start")), _year(row.get("end"))
        if start and end:
            text += f", en {start}" if start == end else f", de {start} à {end}"
        elif start:
            text += f", à partir de {start}"
        elif end:
            text += f", jusqu'en {end}"
        legislature = row.get("legLabel", "")
        if legislature and not QID_RE.match(legislature):
            text += f", {legislature}"
        return text

    def _people(self, response):
        people = {}
        for row in self.wikidata["people"]:  # several rows when two dates are given
            people.setdefault(row["p"].rsplit("/", 1)[-1], row)
        offices, facts = defaultdict(list), defaultdict(lambda: defaultdict(list))
        for row in sorted(self.wikidata["positions"], key=lambda r: (r.get("start", ""), str(r))):
            vague = row["posLabel"] in VAGUE_OFFICES and not row.get("ofLabel")
            if not vague and not QID_RE.match(row["posLabel"]):
                office = self._office(row)
                known = offices[row["p"].rsplit("/", 1)[-1]]
                if office not in known:
                    known.append(office)
        for row in sorted(self.wikidata["facts"], key=lambda r: (r["prop"], r["vLabel"])):
            if not QID_RE.match(row["vLabel"]):
                values = facts[row["p"].rsplit("/", 1)[-1]][row["prop"]]
                if row["vLabel"] not in values:
                    values.append(row["vLabel"])

        for qid, person in people.items():
            name = person.get("pLabel", "")
            # Someone with a French article is already covered by the
            # wikipedia spider; the offices and their dates still add to it.
            if QID_RE.match(name) or ("article" in person and qid not in offices):
                continue
            if not offices[qid] and not facts[qid]:
                continue
            intro = person.get("pDescription") or "personnalité togolaise"
            sentences = [f"{name} : {intro}."]
            birth, death = _year(person.get("birth")), _year(person.get("death"))
            place = person.get("placeLabel", "")
            if birth:
                where = f" à {place}" if place and not QID_RE.match(place) else ""
                sentences.append(f"Naissance : {birth}{where}.")
            if death:
                sentences.append(f"Décès : {death}.")
            if offices[qid]:
                sentences.append(f"Fonctions occupées : {' ; '.join(offices[qid])}.")
            for prop, values in facts[qid].items():
                sentences.append(f"{prop} : {', '.join(values)}.")
            sentences.append(
                f"Fiche de {name}, personnalité du Togo, d'après la base ouverte Wikidata,"
                " qui peut être incomplète."
            )
            yield self._document(
                response,
                "wikidata.org",
                f"https://www.wikidata.org/wiki/{qid}",
                f"{name} : fonctions et parcours",
                " ".join(sentences),
            )

        for title, pattern in OFFICE_LISTS.items():
            entries = []
            for qid, held in offices.items():
                name = people.get(qid, {}).get("pLabel", "")
                matching = [o for o in held if pattern.search(o)]
                if name and not QID_RE.match(name) and matching:
                    entries.append(f"{name} : {' ; '.join(matching)}")
            entries.sort()
            for part, start in enumerate(range(0, len(entries), PEOPLE_PER_LIST), 1):
                suffix = f" (partie {part})" if len(entries) > PEOPLE_PER_LIST else ""
                yield self._document(
                    response,
                    "wikidata.org",
                    f"https://www.wikidata.org/wiki/Q945?liste={quote(title)}&partie={part}",
                    f"{title}{suffix}",
                    f"{title}, liste non exhaustive d'après la base ouverte Wikidata. Une fonction"
                    " sans date de fin n'est pas forcément encore exercée. "
                    + ". ".join(entries[start : start + PEOPLE_PER_LIST])
                    + ".",
                )

    # ── Food prices ──────────────────────────────────────────────────────────

    def parse_prices(self, response):
        rows = [
            r
            for r in csv.DictReader(io.StringIO(response.text))
            if r["pricetype"] == "Retail" and r["currency"] == "XOF" and r["unit"] == "KG"
        ]
        if not rows:
            return
        last = max(r["date"] for r in rows)
        year_ago = f"{int(last[:4]) - 1}{last[4:]}"
        by_market, by_product = defaultdict(lambda: defaultdict(dict)), defaultdict(dict)
        places = {}
        for r in rows:
            if r["date"] < year_ago:
                continue
            product = COMMODITIES.get(r["commodity"], r["commodity"])
            by_market[r["market"]][product][r["date"]] = float(r["price"])
            by_product[product].setdefault(r["date"], {})[r["market"]] = float(r["price"])
            places[r["market"]] = (r["admin1"], r["admin2"])

        source = "Source : Programme alimentaire mondial (PAM), prix de détail relevés chaque mois."
        for market, products in sorted(by_market.items()):
            latest = max(d for dates in products.values() for d in dates)
            lines = []
            for product, dates in sorted(products.items()):
                if latest not in dates:
                    continue
                line = f"{product} : {_number(dates[latest])} FCFA le kilo"
                before = dates.get(f"{int(latest[:4]) - 1}{latest[4:]}")
                if before:
                    line += f" (un an plus tôt : {_number(before)} FCFA)"
                lines.append(line)
            region, prefecture = places[market]
            yield self._document(
                response,
                "data.humdata.org",
                f"{HDX_PAGE}?marche={quote(market)}",
                f"Prix des produits alimentaires au marché de {market} ({prefecture})",
                f"Prix au marché de {market}, préfecture de {prefecture}, région {region}, Togo,"
                f" en {_month(latest)}. {'. '.join(lines)}. {source}",
                published_at=latest,
            )
        for product, dates in sorted(by_product.items()):
            latest = max(dates)
            prices = dates[latest]
            cheap, dear = min(prices, key=prices.get), max(prices, key=prices.get)
            trend = ", ".join(
                f"{_month(d)} : {_number(sum(p.values()) / len(p), 0)} FCFA"
                for d, p in sorted(dates.items())
            )
            detail = ", ".join(f"{m} {_number(p)}" for m, p in sorted(prices.items()))
            yield self._document(
                response,
                "data.humdata.org",
                f"{HDX_PAGE}?produit={quote(product)}",
                f"Prix du kilo de {product} au Togo",
                f"Prix du kilo de {product} au Togo en {_month(latest)} : en moyenne"
                f" {_number(sum(prices.values()) / len(prices), 0)} FCFA sur {len(prices)} marchés."
                f" Le moins cher : {_number(prices[cheap])} FCFA à {cheap}."
                f" Le plus cher : {_number(prices[dear])} FCFA à {dear}."
                f" Prix moyen par mois : {trend}. Prix par marché en FCFA le kilo : {detail}."
                f" {source}",
                published_at=latest,
            )

    # ── World Bank ───────────────────────────────────────────────────────────

    def parse_indicators(self, response, theme):
        payload = json.loads(response.text)
        if len(payload) < 2 or not payload[1]:
            self.logger.warning("World Bank: no data for %s", theme)
            return
        series = defaultdict(list)
        for row in payload[1]:
            if row["value"] is not None:
                series[row["indicator"]["value"]].append((row["date"], row["value"]))
        lines = []
        for label, values in series.items():
            values.sort(reverse=True)
            lines.append(f"{label} : " + ", ".join(f"{_number(v)} en {y}" for y, v in values))
        if lines:
            yield self._document(
                response,
                "data.worldbank.org",
                f"https://donnees.banquemondiale.org/pays/togo?theme={quote(theme)}",
                f"Chiffres clés du Togo : {theme}",
                f"Indicateurs du Togo ({theme}) selon la Banque mondiale, dix dernières années"
                f" disponibles. {'. '.join(lines)}.",
            )

    def parse_wb_projects(self, response):
        for project in json.loads(response.text).get("projects", {}).values():
            pid, name = project.get("id"), (project.get("project_name") or "").strip()
            status = WB_STATUS.get(project.get("status"))
            if not pid or not name or not status:  # dropped projects never existed
                continue
            text = f"Projet de la Banque mondiale au Togo : {name} ({pid}), {status}."
            approved = (project.get("boardapprovaldate") or "")[:10]
            if approved:
                text += f" Approuvé en {_month(approved)}."
            closing = re.match(r"(\d+)/\d+/(\d{4})", project.get("closingdate") or "")
            if closing:
                text += f" Clôture : {MONTHS[int(closing[1]) - 1]} {closing[2]}."
            amount = (project.get("curr_total_commitment") or "").replace(",", "")
            if amount and float(amount) > 0:
                text += f" Financement : {_number(amount)} millions de dollars."
            if project.get("impagency"):
                text += f" Mise en œuvre : {project['impagency']}."
            abstract = project.get("project_abstract") or project.get("pdo") or ""
            if isinstance(abstract, dict):
                abstract = abstract.get("cdata") or abstract.get("cdata!") or ""
            if abstract:
                text += f" Objectif (texte de la Banque mondiale) : {self.html_to_text(abstract)}"
            yield self._document(
                response,
                "projects.worldbank.org",
                f"https://projects.worldbank.org/en/projects-operations/project-detail/{pid}",
                f"Projet Banque mondiale : {name}",
                text,
                published_at=approved or None,
            )

    # ── IATI, all donors ─────────────────────────────────────────────────────

    def parse_iati(self, response):
        seen = set()
        for row in json.loads(response.text)["rows"]:
            aid, title = row.get("aid"), " ".join((row.get("title") or "").split())
            status = IATI_STATUS.get(row.get("status_code"))
            description = self.html_to_text(row.get("description") or " ")
            donor = " ".join((row.get("reporting") or "").split())
            # The World Bank's own API gives its projects in more detail.
            if not aid or aid in seen or not title or not status or donor.startswith("World Bank"):
                continue
            if len(description.split()) < MIN_DESCRIPTION_WORDS:
                continue
            seen.add(aid)
            text = f"Projet d'aide au développement au Togo financé ou déclaré par {donor} :"
            text += f" {title}. État : {status}."
            for label, key in (("Début", "day_start"), ("Fin prévue ou réelle", "day_end")):
                if row.get(key):
                    day = date(1970, 1, 1) + timedelta(days=int(row[key]))
                    text += f" {label} : {_month(day.isoformat())}."
            if row.get("commitment"):
                text += f" Montant engagé : {_number(row['commitment'])} dollars"
                shared = (row.get("country_percent") or 0) < 100
                text += " (tous pays confondus)." if shared else "."
            text += f" Description : {description} Source : registre international IATI."
            yield self._document(
                response,
                "d-portal.org",
                f"https://d-portal.org/ctrack.html?country=TG&aid={quote(aid)}"
                f"#view=act&aid={quote(aid)}",
                f"{title} ({donor})"[:300],
                text,
            )

    # ── Communes ─────────────────────────────────────────────────────────────

    def parse_communes(self, response):
        regions = defaultdict(lambda: defaultdict(list))
        for commune in json.loads(response.text)["communes"]:
            regions[commune["region"]][commune["prefecture"]].append(commune["shortName"])
        total = sum(len(c) for p in regions.values() for c in p.values())
        for region, prefectures in sorted(regions.items()):
            count = sum(map(len, prefectures.values()))
            detail = ". ".join(
                f"Préfecture {name} ({len(communes)}) : {', '.join(sorted(communes))}"
                for name, communes in sorted(prefectures.items())
            )
            yield self._document(
                response,
                "communes.tg",
                f"https://communes.tg/?region={quote(region)}",
                f"Communes et préfectures de la région {region} (Togo)",
                f"La région {region} compte {count} communes dans {len(prefectures)} préfectures,"
                f" sur les {total} communes du Togo. {detail}.",
            )

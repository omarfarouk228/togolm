"""
Administrative procedures as structured cards ("fiches démarches").

Two sources describe procedures field by field: service-public.gouv.tg
("Description: ... | Pièces à fournir: ... | Coût de la procédure: ...") and
investirautogo.tg, the eRegulations portal (lines "Étapes : 1. ... ; 2. ...",
"Coût : ...", written by corpus/scrapers/spiders/eregulations_spider.py).
Their stored text is parsed back into fields, so the web and bot clients can
show the exact documents, cost and time of a procedure next to the generated
answer, which on 2026-10-24 turned "10 000 FCFA" into "10 000 to 15 000 FCFA".
"""

import re

PROCEDURE_SOURCES = ("service-public.gouv.tg", "investirautogo.tg")


def title_stems(text: str) -> set[str]:
    """Word stems used to match a procedure title against a question."""
    from rag.retrieval.enrichment import normalize_query

    # Six-letter prefixes make "renouveler" meet "renouvellement"; short words
    # (de, du, la, en, ...) carry no meaning here.
    return {w[:6] for w in re.findall(r"[a-z0-9]+", normalize_query(text)) if len(w) >= 4}


# Stems of words every procedure question or title can carry ("quels documents
# faut-il pour...", "Demande de..."): sharing only these says nothing about
# which procedure is meant.
_GENERIC_STEMS = {
    "quel",
    "quels",
    "quell",
    "pour",
    "faut",
    "comme",
    "combie",
    "docume",
    "pieces",
    "piece",
    "demand",
    "dossie",
    "obteni",
    "obtien",
    "obtent",
    "avoir",
    "faire",
    "quoi",
    "sont",
    "dois",
    "doit",
    "besoi",
    "fourni",
    "etape",
    "etapes",
    "procad",
    "proced",
    "delai",
    "cout",
    "coute",
    "prix",
    "togo",
    "togola",
    "mon",
    "notre",
    "votre",
    # The act, not the document: a licence renewal is not a post-box renewal.
    "renouv",
    "duplic",
}


def title_matches(question: str, title: str) -> bool:
    """Whether a card's title names what the question is about."""
    return bool((title_stems(question) & title_stems(title)) - _GENERIC_STEMS)


# Field -> label patterns (first match wins), both sources' wordings.
FIELDS = [
    ("summary", r"description"),
    ("who", r"(identification des )?personnes|personnes concern"),
    ("conditions", r"conditions"),
    ("steps", r"[ée]tapes"),
    ("documents", r"pi[èe]ces"),
    ("office", r"o[ùu] aller|contact"),
    ("cost", r"co[ûu]t"),
    ("duration", r"d[ée]lai|dur[ée]e totale"),
    ("validity", r"dur[ée]e de validit"),
    ("result", r"ce que vous obtenez"),
    ("legal", r"base l[ée]gale"),
]
LIST_FIELDS = ("steps", "documents")
EMPTY = {"n/a", "na", "-", "aucun", "aucune", "néant", "neant", ""}
LABEL_RE = re.compile(r"^\s*([^:]{3,90}?)\s?:\s*(.*)$", re.DOTALL)
# eRegulations cards are stored as one paragraph once cleaned at ingest:
# split them before each of their labels.
EREG_LABELS = re.compile(
    r"(?<=[.;])\s+(?=(?:Étapes|Où aller|Pièces à fournir|Coût|Durée totale|"
    r"Ce que vous obtenez|Base légale|Informations complémentaires)\s?:)"
)


def _field(label: str) -> str | None:
    label = label.strip().lower()
    for name, pattern in FIELDS:
        if name == "duration" and re.search(r"validit", label):
            continue
        if re.match(pattern, label):
            return name
    return None


def _clean(label: str, value: str) -> str:
    value = " ".join(value.split())
    # Page furniture captured with the text: Cloudflare's hidden e-mails, the
    # share button, the "service provider" caption before an office's name.
    value = re.sub(r"\s*\[email\s*protected\]", "", value)
    value = re.sub(r"\s*Partager$", "", value)
    value = re.sub(r"^Fournisseur de service\s+", "", value)
    # service-public repeats the label at the start of some values
    # ("Conditions: Conditions La souscription..."): drop the echo.
    first = label.split()[0]
    if value.lower().startswith(first.lower() + " "):
        value = value[len(first) + 1 :]
    return value.strip(" .;")


def _items(value: str) -> list[str]:
    """'1. A ; 2. B' or 'A ; B' as ['A', 'B']."""
    parts = re.split(r"\s*;\s*|\s+(?=\d{1,2}\.\s)", value)
    items = [re.sub(r"^\d{1,2}\.\s*", "", p).strip(" .") for p in parts]
    return [i for i in items if i]


def parse_procedure(text: str) -> dict:
    """Fields of a procedure from its stored text (unknown fields are omitted)."""
    sections = [
        part
        for section in re.split(r"\s+\|\s+|\n+", text or "")
        for part in EREG_LABELS.split(section)
    ]
    card: dict = {}
    for section in sections:
        match = LABEL_RE.match(section)
        if not match:
            continue
        label, value = match.groups()
        name = _field(label)
        if not name or name in card:
            continue
        value = _clean(label, value)
        if value.lower() in EMPTY or value.lower().startswith("voir la description"):
            continue
        card[name] = _items(value) if name in LIST_FIELDS else value
    return card


def procedure_card(doc_id: str, title: str, url: str, source: str, text: str) -> dict | None:
    """The card shown to users, or None when the text has no procedure fields."""
    fields = parse_procedure(text)
    if not (fields.get("steps") or fields.get("documents") or fields.get("cost")):
        return None
    return {"id": doc_id, "title": title, "url": url, "source": source, **fields}


def load_card(url: str) -> dict | None:
    """The whole card of a procedure document, or None (unknown, or no database)."""
    from db import get_conn

    try:
        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id::text, title, url, source, clean_content FROM documents "
                    "WHERE status = 'active' AND source = ANY(%s) AND url = %s LIMIT 1",
                    [list(PROCEDURE_SOURCES), url],
                )
                row = cur.fetchone()
        finally:
            conn.close()
        return procedure_card(*row) if row else None
    except Exception:
        return None


# How each field is named to the model, the figures people act on first.
_CARD_LABELS = {
    "cost": "Coût",
    "duration": "Délai",
    "documents": "Pièces à fournir",
    "steps": "Étapes",
    "conditions": "Conditions",
    "who": "Personnes concernées",
    "office": "Où aller",
    "validity": "Validité",
    "summary": "Description",
}


def card_text(card: dict) -> str:
    """A card as labelled lines, missing figures said to be missing."""
    lines = []
    for field, label in _CARD_LABELS.items():
        value = card.get(field)
        if isinstance(value, list):
            value = " ; ".join(value)
        if value:
            lines.append(f"{label} : {value}")
        elif field in ("cost", "duration"):
            lines.append(f"{label} : non indiqué par la fiche")
    return "\n".join(lines)


_AMOUNT_RE = re.compile(r"\d[\d .\u00a0\u202f]*\s?(?:F\b|FCFA|CFA|francs)", re.IGNORECASE)
_FREE_RE = re.compile(r"gratuit|sans frais|aucun frais", re.IGNORECASE)


def gives_amount(card: dict) -> bool:
    """Whether the card states a price, in its cost or anywhere else."""
    cost = str(card.get("cost") or "")
    return bool(
        re.search(r"\d", cost) or _FREE_RE.search(cost) or _AMOUNT_RE.search(card_text(card))
    )


def gives_delay(card: dict) -> bool:
    return bool(
        re.search(r"\d|imm[ée]diat|instantan|s[ée]ance tenante", card.get("duration") or "")
    )

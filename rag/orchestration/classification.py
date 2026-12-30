"""
Deterministic micro-guard for trivially off-topic messages.

Catches only the obvious, zero-ambiguity cases (greetings, bare math, very short
messages) so they skip both retrieval and the LLM router. Everything else is left
to the agentic router (``rag.generation.route_query``), which decides intent with
a structured LLM call inside the graph.
"""

import re

_GREETINGS_RE = re.compile(
    r"^\s*(hello|hi|hey|bonjour|salut|bonsoir|bonne\s*nuit|good\s*morning|good\s*evening|"
    r"coucou|allo|allô|yo|ok|okay|merci|thanks|thank\s*you|au\s*revoir|bye|bonne\s*journée|"
    r"bonne\s*soirée|slt|bjr|svp|s\'il\s*vous\s*plaît)\s*[!?.,]?\s*$",
    re.IGNORECASE,
)
# Talking to the assistant rather than asking it something: "bonjour, comment
# tu vas ?", "tu m'entends ?", "parlons en français". Searched like questions,
# these came back with unrelated sources. The whole message must be made of
# such phrases: "bonjour, comment avoir un passeport ?" is still a question.
_SMALL_TALK_RE = re.compile(
    r"(?:"
    r"hello|hi|hey|bonjour|salut|bonsoir|coucou|all[oô]|"
    r"(?:et )?(?:comment )?(?:ça|ca) va(?: bien)?|"
    r"comment (?:tu vas|vas[- ]tu|allez[- ]vous|vous allez)|"
    r"(?:est-ce que )?(?:tu|vous) (?:vas|allez) bien|(?:je vais |très |ça va )?bien(?: merci)?|"
    r"et (?:toi|vous)|"
    r"(?:est-ce que )?(?:tu m['’ ]?entends|vous m['’ ]?entendez|m['’ ]?entends[- ]tu)(?: bien)?|"
    r"(?:est-ce que )?(?:tu es|vous êtes|t['’]es) (?:là|la|prêt)|"
    r"(?:parlons|parle|parlez|réponds|répondez|continuons|continue)(?:[- ]moi)?(?: plutôt)? en "
    r"(?:français|anglais|éwé|ewe|kabiyè|kabye)|"
    r"merci(?: (?:beaucoup|bien|à toi|à vous))?|d['’]accord|ok(?:ay)?|parfait|super|très bien|"
    r"au revoir|à (?:bientôt|plus|demain)|bonne (?:journée|soirée|nuit)|"
    r"how are you(?: doing)?(?: today)?|can you hear me|are you there|"
    r"(?:let['’]s )?(?:speak|talk|answer)(?: to me)? in (?:french|english|ewe|kabiye)|"
    r"thanks|thank you(?: very much| so much)?|good (?:morning|evening|night|afternoon)|"
    r"goodbye|bye|"
    r"togolm|s['’]il (?:te|vous) pla[iî]t|please"
    r")",
    re.IGNORECASE,
)
_MATH_RE = re.compile(r"^\s*[\d\s\+\-\*\/\^\(\)=.,]+\s*$")


def is_small_talk(message: str) -> bool:
    """Whether the message holds nothing but greetings and small talk."""
    parts = [p.strip() for p in re.split(r"[,.!?;:…]+", message)]
    parts = [p for p in parts if p]
    if not parts:
        return False
    for part in parts:
        while part:  # "bonjour comment tu vas": several phrases, no comma
            found = _SMALL_TALK_RE.match(part)
            if not found or part[found.end() : found.end() + 1].isalnum():
                return False
            part = part[found.end() :].strip()
    return True


def is_trivially_off_topic(question: str, has_history: bool = False) -> bool:
    """Return True only for obvious non-domain messages: greetings, small talk,
    bare math, or messages too short to carry a real question (< 3 words).

    The short-message rule only applies with no prior conversation: inside an
    ongoing exchange, a short reply ("Explique", "Et Ewe ?") is almost always
    a follow-up on the previous on-topic turn, not a standalone non-sequitur,
    so it's left to the agentic router (which does see history) instead of
    being trivially rejected here.
    """
    q = question.strip()
    if _GREETINGS_RE.match(q):
        return True
    if is_small_talk(q):
        return True
    if _MATH_RE.match(q):
        return True
    if not has_history and len(q.split()) < 3:
        return True
    return False

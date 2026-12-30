"""
Small talk: recognised without a model, and answered with ready replies.

"Bonjour, comment tu vas ?" needs neither a search nor a language model, and a
voice conversation should answer it at once. The replies are fixed so that
their audio is too: POST /v1/speech keeps it (see is_ready_text).
"""

import re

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


# First match wins: "merci, au revoir" is a goodbye, "bien merci, et toi ?" is
# asked back. Two wordings each, taken in turn along the conversation.
_REPLIES: tuple[tuple[re.Pattern[str], dict[str, tuple[str, str]]], ...] = (
    (
        re.compile(
            r"au revoir|à (?:bientôt|plus|demain)|bonne (?:journée|soirée|nuit)|bye|good night",
            re.I,
        ),
        {
            "fr": (
                "Au revoir, et à bientôt sur TogoLM !",
                "À bientôt ! Je reste là si une autre question vous vient.",
            ),
            "en": (
                "Goodbye, and see you soon on TogoLM!",
                "See you soon! I'm here if another question comes up.",
            ),
        },
    ),
    (
        re.compile(r"entend|hear me|\bes (?:là|la|prêt)|êtes (?:là|la|prêt)|are you there", re.I),
        {
            "fr": (
                "Oui, je vous entends très bien ! Que voulez-vous savoir sur le Togo ?",
                "Oui, je suis là et je vous écoute. Quelle est votre question ?",
            ),
            "en": (
                "Yes, I can hear you very well! What would you like to know about Togo?",
                "Yes, I'm here and listening. What is your question?",
            ),
        },
    ),
    (
        re.compile(
            r"comment (?:tu|vas|vous|allez)|comment (?:ça|ca) va|(?:ça|ca) va(?! bien)|"
            r"(?:vas|allez) bien|et (?:toi|vous)|how are you",
            re.I,
        ),
        {
            "fr": (
                "Bonjour ! Je vais très bien, merci. Que puis-je faire pour vous aujourd'hui ?",
                "Tout va bien, merci de demander ! Dites-moi ce que vous cherchez.",
            ),
            "en": (
                "Hello! I'm doing very well, thank you. What can I do for you today?",
                "All good, thanks for asking! Tell me what you are looking for.",
            ),
        },
    ),
    (
        re.compile(r"merci|thank", re.I),
        {
            "fr": (
                "Avec plaisir ! Je reste à votre écoute si vous avez une autre question.",
                "Je vous en prie ! Voulez-vous savoir autre chose ?",
            ),
            "en": (
                "My pleasure! I'm listening if you have another question.",
                "You're welcome! Is there anything else you would like to know?",
            ),
        },
    ),
    (
        re.compile(
            r"hello|\bhi\b|\bhey\b|bonjour|salut|bonsoir|coucou|all[oô]|"
            r"good (?:morning|evening|afternoon)",
            re.I,
        ),
        {
            "fr": (
                "Bonjour et bienvenue ! Que voulez-vous savoir sur le Togo ?",
                "Bonjour ! Je vous écoute, posez-moi votre question.",
            ),
            "en": (
                "Hello and welcome! What would you like to know about Togo?",
                "Hello! I'm listening, ask me your question.",
            ),
        },
    ),
    (
        re.compile(r""),  # "d'accord", "parfait", "TogoLM ?"
        {
            "fr": (
                "Très bien. Je vous écoute si vous avez une autre question.",
                "D'accord ! Dites-moi si vous voulez savoir autre chose.",
            ),
            "en": (
                "Very well. I'm listening if you have another question.",
                "All right! Tell me if you want to know anything else.",
            ),
        },
    ),
)
_READY_TEXTS = "\n".join(
    text for _, by_language in _REPLIES for texts in by_language.values() for text in texts
)


def ready_reply(message: str, language: str | None, turn: int = 0) -> str | None:
    """The reply to small talk, or None when it takes a model: a real request,
    a language without replies, or a wish to change language."""
    language = language or "fr"
    if language not in ("fr", "en") or not is_small_talk(message):
        return None
    if re.search(r"\b(?:en|in) \w+", message, re.I):
        return None
    for pattern, replies in _REPLIES:
        if pattern.search(message):
            return replies[language][turn % 2]
    return None


def is_ready_text(text: str) -> bool:
    """Whether this is a ready reply, or the part of one sent to be read."""
    return len(text) >= 10 and text in _READY_TEXTS

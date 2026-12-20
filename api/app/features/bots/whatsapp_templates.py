"""
WhatsApp message templates (no dependency: also read by the setup script).

Meta only accepts free-form messages within 24 hours of the user's last one.
The morning alert usually falls outside that window, so it goes out as an
approved template: a short notice with two buttons. Tapping one is a message
from the user, which reopens the window, and the bot then sends the full list.

Submit or check them with scripts/bots/whatsapp_setup.py --templates.
"""

ALERT_TEMPLATE = "togolm_alerte"
TEMPLATE_LANGUAGE = "fr"

SHOW_PREFIX = "alert-show"
STOP_PREFIX = "alert-stop"

TEMPLATES = [
    {
        "name": ALERT_TEMPLATE,
        "language": TEMPLATE_LANGUAGE,
        "category": "UTILITY",
        "components": [
            {
                "type": "BODY",
                "text": (
                    "Votre alerte TogoLM sur « {{1}} » : {{2}} depuis le dernier envoi.\n\n"
                    "Le plus récent : {{3}}\n\n"
                    "Vous recevez ce message car vous avez créé cette alerte avec la "
                    "commande /alerte."
                ),
                "example": {
                    "body_text": [
                        [
                            "appel d'offres informatique",
                            "2 nouveaux documents",
                            "Avis d'appel d'offres pour la fourniture de matériel informatique",
                        ]
                    ]
                },
            },
            {
                "type": "BUTTONS",
                "buttons": [
                    {"type": "QUICK_REPLY", "text": "Voir les documents"},
                    {"type": "QUICK_REPLY", "text": "Arrêter cette alerte"},
                ],
            },
        ],
    }
]


def _parameter(text: str, limit: int) -> dict:
    """Meta refuses line breaks, tabs and runs of spaces in a parameter."""
    return {"type": "text", "text": " ".join(text.split())[:limit] or "-"}


def alert_message(to: str, sub_id: str, since: str, query: str, count: str, title: str) -> dict:
    """The alert template as a /messages payload. The buttons carry the
    subscription and the date to search from: nothing is stored meanwhile."""
    payloads = [f"{SHOW_PREFIX}:{sub_id}:{since}", f"{STOP_PREFIX}:{sub_id}"]
    return {
        "messaging_product": "whatsapp",
        "to": to,
        "type": "template",
        "template": {
            "name": ALERT_TEMPLATE,
            "language": {"code": TEMPLATE_LANGUAGE},
            "components": [
                {
                    "type": "body",
                    "parameters": [
                        _parameter(query, 200),
                        _parameter(count, 60),
                        _parameter(title, 200),
                    ],
                },
                *(
                    {
                        "type": "button",
                        "sub_type": "quick_reply",
                        "index": str(i),
                        "parameters": [{"type": "payload", "payload": payload}],
                    }
                    for i, payload in enumerate(payloads)
                ),
            ],
        },
    }

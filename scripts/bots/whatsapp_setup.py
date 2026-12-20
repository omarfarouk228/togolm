"""
Point the TogoLM WhatsApp number's webhook at the API (run once, then after
changing the verify token).

    WHATSAPP_TOKEN=... WHATSAPP_PHONE_NUMBER_ID=... WHATSAPP_VERIFY_TOKEN=... \\
        python scripts/bots/whatsapp_setup.py

Same values as in the API's environment (Coolify), which must already be
deployed: Meta calls the webhook with the verify token before accepting it.

The webhook is set on the phone number only (an "override"), not on the Meta
app: other numbers of the same app keep the app's own callback URL. With
WHATSAPP_BUSINESS_ACCOUNT_ID set, the script also checks that the app is
subscribed to the WhatsApp Business account (required to receive messages).

    python scripts/bots/whatsapp_setup.py --status   # show, change nothing
    python scripts/bots/whatsapp_setup.py --remove   # back to the app's URL

Message templates (the morning alert, see whatsapp_templates.py): submits the
missing ones to Meta for approval and prints the status of each. Needs only
WHATSAPP_TOKEN and WHATSAPP_BUSINESS_ACCOUNT_ID.

    python scripts/bots/whatsapp_setup.py --templates
"""

import os
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from api.app.features.bots.whatsapp_templates import TEMPLATES  # noqa: E402

WEBHOOK_URL = os.getenv("WHATSAPP_WEBHOOK_URL", "https://api.togolm.com/v1/bots/whatsapp/webhook")
GRAPH = "https://graph.facebook.com/" + os.getenv("WHATSAPP_GRAPH_VERSION", "v27.0")


def _show(label: str, response: httpx.Response) -> bool:
    ok = response.status_code < 400
    print(label, "ok" if ok else f"REFUSED ({response.status_code}): {response.text[:400]}")
    return ok


def _templates(client: httpx.Client, waba_id: str) -> int:
    url, ok = f"{GRAPH}/{waba_id}/message_templates", True
    for template in TEMPLATES:
        params = {
            "name": template["name"],
            "fields": "name,language,status,category,rejected_reason",
        }
        response = client.get(url, params=params)
        if response.status_code >= 400:
            return 0 if _show("read templates", response) else 1
        found = [
            t
            for t in response.json().get("data", [])
            if (t["name"], t["language"]) == (template["name"], template["language"])
        ]
        if found:
            print(found[0])
            continue
        response = client.post(url, json=template)
        ok = _show(f"submit {template['name']}", response) and ok
        if response.status_code < 400:
            print(response.json())
    return 0 if ok else 1


def main() -> int:
    token = os.environ.get("WHATSAPP_TOKEN", "").strip()
    phone_id = os.environ.get("WHATSAPP_PHONE_NUMBER_ID", "").strip()
    verify_token = os.environ.get("WHATSAPP_VERIFY_TOKEN", "").strip()
    waba_id = os.environ.get("WHATSAPP_BUSINESS_ACCOUNT_ID", "").strip()
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode not in ("", "--status", "--remove", "--templates"):
        print(__doc__, file=sys.stderr)
        return 1
    if mode == "--templates":
        if not token or not waba_id:
            print("WHATSAPP_TOKEN and WHATSAPP_BUSINESS_ACCOUNT_ID are required", file=sys.stderr)
            return 1
        headers = {"Authorization": f"Bearer {token}"}
        return _templates(httpx.Client(headers=headers, timeout=40), waba_id)
    if not token or not phone_id or (mode == "" and not verify_token):
        print(
            "WHATSAPP_TOKEN, WHATSAPP_PHONE_NUMBER_ID and WHATSAPP_VERIFY_TOKEN are required",
            file=sys.stderr,
        )
        return 1

    client = httpx.Client(headers={"Authorization": f"Bearer {token}"}, timeout=40)
    ok = True
    if mode == "":
        configuration = {"override_callback_uri": WEBHOOK_URL, "verify_token": verify_token}
        ok = _show(
            "set webhook",
            client.post(f"{GRAPH}/{phone_id}", json={"webhook_configuration": configuration}),
        )
    elif mode == "--remove":
        ok = _show(
            "remove webhook",
            client.post(
                f"{GRAPH}/{phone_id}",
                json={"webhook_configuration": {"override_callback_uri": ""}},
            ),
        )

    if waba_id:
        apps = client.get(f"{GRAPH}/{waba_id}/subscribed_apps").json().get("data", [])
        if not apps and mode == "":
            ok = _show("subscribe app", client.post(f"{GRAPH}/{waba_id}/subscribed_apps")) and ok
        else:
            names = [a.get("whatsapp_business_api_data", {}).get("name") for a in apps]
            print("subscribed apps:", names or "NONE (messages will not be delivered)")

    info = client.get(
        f"{GRAPH}/{phone_id}",
        params={"fields": "display_phone_number,verified_name,status,webhook_configuration"},
    ).json()
    print("number:", info.get("display_phone_number"), "|", info.get("verified_name"))
    print("status:", info.get("status"))
    print("webhook:", info.get("webhook_configuration"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

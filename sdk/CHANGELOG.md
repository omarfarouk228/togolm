# SDK changelog (Python `togolm`, JS `@togolm/sdk`)

## 0.2.0 (2026-12-21)

- Fix: default base URL is now `https://api.togolm.com/v1`. 0.1.2 still pointed to the retired `api.togolm.kofcorporation.com` and every call failed with 503.
- Fix (Python): default timeout raised from httpx's 5 s to 120 s; answers often take 10 to 30 s. New `timeout` argument.
- Fix (Python): really works on Python 3.9 (`from __future__ import annotations`).
- New: `speech` (spoken answers, fr/en/ee/kbp), `transcribe`, `procedures` / `procedure`, `recent_documents` / `recentDocuments`, `usage`, `rotate_key` / `rotateKey`, `create_alert` / `createAlert`, `plans`, `checkout`, `payments`, `payment`.
- New: `query` accepts an image; `search` accepts `category`, `source`, `limit`.

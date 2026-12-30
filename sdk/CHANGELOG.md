# SDK changelog (Python `togolm`, JS `@togolm/sdk`)

## 0.3.0 (2026-12-30)

- New: `spoken` on `query` and the stream: a short answer without formatting, to be read aloud.
- New: `translate` on `transcribe`: `false` skips the French translation, the text comes sooner. English is accepted.
- New: `feedback` (report a wrong answer) and `preview` (title and favicon of a cited page).
- The streamed query accepts an image too.
- `history` goes up to 60 messages (was 20): send the whole conversation, so that "what did we talk about?" has an answer.
- JS types: `status` stream event, `Language`, full `transcribe` response.

## 0.2.0 (2026-12-21)

- Fix: default base URL is now `https://api.togolm.com/v1`. 0.1.2 still pointed to the retired `api.togolm.kofcorporation.com` and every call failed with 503.
- Fix (Python): default timeout raised from httpx's 5 s to 120 s; answers often take 10 to 30 s. New `timeout` argument.
- Fix (Python): really works on Python 3.9 (`from __future__ import annotations`).
- New: `speech` (spoken answers, fr/en/ee/kbp), `transcribe`, `procedures` / `procedure`, `recent_documents` / `recentDocuments`, `usage`, `rotate_key` / `rotateKey`, `create_alert` / `createAlert`, `plans`, `checkout`, `payments`, `payment`.
- New: `query` accepts an image; `search` accepts `category`, `source`, `limit`.

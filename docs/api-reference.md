# TogoLM API Reference

Base URL: `https://api.togolm.com/v1` (production) / `http://localhost:8000/v1` (local)

## SDKs

Official minimal clients: [`sdk/js`](../sdk/js) (`npm install @togolm/sdk`) and [`sdk/python`](../sdk/python) (`pip install togolm`). Both cover every endpoint below, including SSE streaming.

## Authentication

```
X-API-Key: your_api_key
```

V1 uses simple API key authentication. Omit the header for public (rate-limited) access.

---

## Endpoints overview

The complete list (public, account and billing, bots, admin) is kept in the [README](../README.md#api-endpoints); the live OpenAPI schema is at `GET /openapi.json` and the interactive docs at `GET /docs`. This page details the most used endpoints.

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/v1/stats` | Corpus statistics |
| `GET` | `/v1/categories` | Available categories |
| `GET` | `/v1/documents/recent` | Recent documents feed |
| `GET` | `/v1/documents` | Paginated document list |
| `GET` | `/v1/documents/{id}` | Document detail + chunks |
| `GET` | `/v1/search?q=` | Full-text search |
| `POST` | `/v1/query` | RAG query (full response), optional image |
| `POST` | `/v1/query/stream` | RAG query (SSE stream). `spoken: true`: a short answer without formatting, to be read aloud |
| `POST` | `/v1/embed` | Generate embedding vector |
| `POST` | `/v1/transcribe` | Transcribe a spoken question (French, English, Éwé, Kabiyè). `translate: false` skips the French translation and answers sooner |
| `POST` | `/v1/speech` | Answer read aloud, MP3, in two parts (`part` 0 then 1; 204 when there is no part 1) |
| `GET` | `/v1/procedures?q=`, `/v1/procedures/{id}` | Procedure cards: cost, delay, documents, steps |
| `POST` | `/v1/alerts` | Subscribe to a topic alert by e-mail |
| `POST` | `/v1/auth/register` | Request a free API key |
| `GET` | `/v1/auth/me`, `/v1/auth/usage` | Current key info, daily usage |
| `POST` | `/v1/auth/keys/rotate` | Revoke this key and get its replacement |
| `GET` | `/v1/billing/plans` | Paid plans and prices |
| `POST` | `/v1/billing/checkout` | Start a Flooz or T-Money payment (PayGate) |

A spoken question counts as one query: `/v1/transcribe` and `/v1/speech` do not use the plan's quota. They have their own daily allowance, three times as large.

---

## POST /v1/query

Query the Togolese corpus via RAG.

**Request**
```json
{
  "question": "How to register a company in Togo?",
  "category": "legal",
  "language": "fr"
}
```

Optional fields: `spoken` (`true`: 2 to 4 plain sentences, to be read aloud; text questions only), `language` (`fr`, `en`, `ee` for Éwé, `kbp` for Kabiyè; default `fr`), `max_tokens` (50 to 4096), `history` (up to 60 earlier `{role, content}` messages, for follow-up questions) and `image` (`{data, mime_type}`, base64, to ask about a photo or a scanned document).

`category` is optional. It restricts retrieval to documents whose category **or** subcategory matches: news articles are stored as `press` with their topic (`health`, `economy`...) as subcategory, so `"category": "health"` also returns health news. Use a value listed by `GET /v1/categories`.

**Response**
```json
{
  "answer": "To register a company in Togo...",
  "sources": [
    {
      "title": "Service Public Togo — Business Registration",
      "url": "https://service-public.gouv.tg/...",
      "score": 0.92
    }
  ],
  "model": "togolm-rag-v1",
  "latency_ms": 340,
  "procedure": null
}
```

`procedure` holds the matching procedure card (cost, delay, documents to bring, steps) when the question is about an administrative procedure, else `null`.

---

## POST /v1/query/stream

Stream a RAG answer via Server-Sent Events (SSE). Identical request body to `/v1/query`.

```bash
curl -N -X POST http://localhost:8000/v1/query/stream \
  -H "Content-Type: application/json" \
  -d '{"question": "Comment créer une entreprise au Togo ?"}'
```

**SSE event stream:**

```
data: {"type": "status", "stage": "routing"}
data: {"type": "status", "stage": "retrieving"}
data: {"type": "status", "stage": "generating"}
data: {"type": "chunk", "text": "Pour créer "}
data: {"type": "chunk", "text": "une entreprise au Togo, "}
data: {"type": "chunk", "text": "il faut d'abord..."}
data: {"type": "sources", "sources": [...], "latency_ms": 1240}
data: [DONE]
```

**Event types:**

| Type | Fields | Description |
|------|--------|-------------|
| `status` | `stage: str` | Progress and keep-alive. Sent when a stage starts (`translating`, `analyzing`, `routing`, `rewriting`, `retrieving`, `generating`) and repeated every 10 s while it runs. Clients must ignore event types they do not know |
| `thinking` | `text: str` | Reasoning tokens (Gemini thinking mode) |
| `chunk` | `text: str` | Next token(s) of the answer |
| `sources` | `sources: list`, `latency_ms: int` | Retrieved sources (sent after generation) |
| `error` | `message: str` | Error during retrieval or generation |

**Using the [`@togolm/sdk`](../sdk/js) client:**

```typescript
import { TogoLM } from "@togolm/sdk";

const client = new TogoLM();

for await (const event of client.queryStream({ question: "Comment créer une entreprise au Togo ?" })) {
  if (event.type === "chunk") process.stdout.write(event.text);
  if (event.type === "sources") console.log("Sources:", event.sources);
}
```

---

## POST /v1/transcribe

```json
{ "audio": { "mime_type": "audio/webm", "data": "<base64>" }, "language": "fr", "translate": false }
```

Accepted types: webm, ogg, mp4, aac, mpeg, wav, about 2 minutes. `language` is the one expected (`fr`, `en`, `ee`, `kbp`); `spoken_language` in the response is the one heard. `translation_fr` is empty with `"translate": false`.

```json
{ "text": "Quel est le prix du passeport ?", "translation_fr": "", "language": "fr", "spoken_language": "fr" }
```

---

## POST /v1/speech

```json
{ "text": "Le passeport coûte 30 000 FCFA.", "language": "fr", "part": 0 }
```

Returns MP3 bytes. `part` 0 is the first sentence or two, ready sooner; `part` 1 is the rest (204 when there is none). Without `part`, the whole text.

---

## POST /v1/feedback

Report a wrong answer (20 per IP per hour, does not use the quota). `category`: `incorrect`, `broken_source`, `harmful` or `other`.

```json
{ "category": "incorrect", "question": "...", "answer": "...", "comment": "Le prix a changé", "language": "fr" }
```

---

## POST /v1/embed

Generate an embedding vector for a text.

**Request**
```json
{
  "text": "Agricultural policy in Togo 2025"
}
```

**Response**
```json
{
  "embedding": [0.023, -0.411, ...],
  "model": "togolm-embed-v1",
  "token_count": 8
}
```

---

## GET /v1/categories

Returns the categories that currently hold documents, so filtering on any of them returns results. `counts` gives the number of active documents for every known category (category or subcategory match, the same rule as the query filter), zeros included.

**Response**
```json
{
  "categories": ["administrative", "legal", "education", "economy", "health", "agriculture", "politics", "press", "culture", "culinary"],
  "total": 10,
  "counts": {"administrative": 6, "legal": 771, "health": 412, "culinary": 0, "...": 0}
}
```

---

## GET /v1/stats

Public corpus statistics.

**Response**
```json
{
  "total_documents": 133903,
  "total_chunks": 797278,
  "languages": ["ee", "fr", "kbp"],
  "categories": ["administrative", "legal", ...],  // non-empty categories only
  "last_updated": "2026-05-17T08:00:00Z",
  "model_version": "togolm-embed-v1"
}
```

---

## Rate limits

Per 24-hour window. A refused request answers `429`.

| Plan | Requests/day | Price |
|------|-------------|-------|
| Anonymous (no key) | 20 per device (`X-Client-Id`), at most 150 per IP | Free |
| Free key | 200 | Free |
| Developer | 1 000 | 5 000 FCFA/month |
| Institution | 100 000 | 50 000 FCFA/month |

Prices are live at `GET /v1/billing/plans`.

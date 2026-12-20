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

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/v1/stats` | Corpus statistics |
| `GET` | `/v1/categories` | Available categories |
| `GET` | `/v1/documents` | Paginated document list |
| `GET` | `/v1/documents/{id}` | Document detail + chunks |
| `GET` | `/v1/search?q=` | Full-text search |
| `POST` | `/v1/query` | RAG query (full response) |
| `POST` | `/v1/query/stream` | RAG query (SSE stream) |
| `POST` | `/v1/embed` | Generate embedding vector |
| `POST` | `/v1/auth/register` | Request a free API key |
| `GET` | `/v1/auth/me` | Current key info and usage |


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
  "latency_ms": 340
}
```

---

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
  "model": "paraphrase-multilingual-MiniLM-L12-v2",
  "token_count": 8
}
```

---

## GET /v1/categories

Returns the categories that currently hold documents, so filtering on any of them returns results. `counts` gives the number of active documents for every known category (category or subcategory match, the same rule as the query filter), zeros included.

**Response**
```json
{
  "categories": ["administrative", "legal", "education", "economy", "health", "agriculture", "politics", "press"],
  "total": 8,
  "counts": {"administrative": 6, "legal": 771, "health": 412, "culinary": 0, "...": 0}
}
```

---

## GET /v1/stats

Public corpus statistics.

**Response**
```json
{
  "total_documents": 12450,
  "total_chunks": 89320,
  "languages": ["fr"],
  "categories": ["administrative", "legal", ...],  // non-empty categories only
  "last_updated": "2026-05-17T08:00:00Z",
  "model_version": "togolm-7b-v1"
}
```

---

## Rate limits

| Plan | Requests/day | Tokens/month |
|------|-------------|--------------|
| Free | 100 | 500 000 |
| Dev | 1 000 | 5 000 000 |
| Institution | Unlimited | Unlimited |

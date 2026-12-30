# TogoLM Admin API Reference

Base URL: `https://api.togolm.com/v1` (production) / `http://localhost:8000/v1` (local)

The admin API is intended for platform operators and the admin dashboard. It is not part of the public developer API.

---

## Authentication

All admin endpoints (except `/admin/login`) require a JWT passed as `Authorization: Bearer <token>`.

### POST /v1/admin/login

Exchange the `API_SECRET_KEY` value for an 8-hour JWT token.

**Request**
```json
{ "key": "your_API_SECRET_KEY_value" }
```

**Response**
```json
{
  "token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
  "expires_at": "2026-06-20T10:00:00Z"
}
```

Use the token in subsequent requests:
```bash
curl http://localhost:8000/v1/admin/corpus/stats \
  -H "Authorization: Bearer <token>"
```

> The legacy `X-Admin-Key` header (raw `API_SECRET_KEY` value) is still accepted for backward compatibility.

---

## Endpoints

### Corpus

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/v1/admin/corpus/stats` | Corpus totals by category and language |
| `GET` | `/v1/admin/corpus/sources` | Per-source doc count and last scrape date |
| `GET` | `/v1/admin/corpus/recent` | Recently ingested documents (`?limit=20`) |

**Example — corpus stats**
```bash
curl http://localhost:8000/v1/admin/corpus/stats \
  -H "Authorization: Bearer <token>"
```
```json
{
  "total_documents": 62168,
  "total_chunks": 101240,
  "by_category": { "press": 28400, "legal": 12300, "education": 5200 },
  "by_language": { "fr": 61800, "en": 368 },
  "last_ingested_at": "2026-06-18T22:14:00Z"
}
```

---

### API Keys

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/v1/admin/keys` | List keys, paginated: `{items, total, page, page_size}` (supports `?page=1&page_size=20&plan=free&active_only=true`) |
| `POST` | `/v1/admin/keys` | Create a key |
| `PATCH` | `/v1/admin/keys/{id}` | Update plan or active status |
| `POST` | `/v1/admin/keys/{id}/reset` | Issue a new secret (returned once); the old key stops working immediately |
| `DELETE` | `/v1/admin/keys/{id}` | Hard-delete a key |

**Create a key**
```json
// POST /v1/admin/keys
{ "owner": "Akossiwa Dev", "email": "akossiwa@example.com", "plan": "dev" }
```
```json
// 201 Created
{ "key": "tlm_abc123...", "id": "uuid", "plan": "dev", "created_at": "..." }
```

**Update a key**
```json
// PATCH /v1/admin/keys/{id}
{ "plan": "institution", "is_active": true }
```

---

### Queries

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/v1/admin/queries` | Paginated query history (`?page=1&page_size=20&off_topic_only=false`) |
| `GET` | `/v1/admin/queries/stats` | Analytics: off-topic rate, avg latency, totals (`?days=7`) |

---

### Usage & Health

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/v1/admin/stats` | API request counts from Redis (`?days=7`) |
| `GET` | `/v1/admin/health/detailed` | DB connection, Redis, embedding coverage |
| `GET` | `/v1/admin/usage` | Usage per channel (`?days=30`): questions, users, voice, images, latency, errors, `reports`, `incidents`, and `useful` / `not_useful` taps on the bots |
| `GET` | `/v1/admin/usage/log`, `/v1/admin/usage/export.csv` | Question log, filtered by channel, language, status; CSV export |
| `GET` | `/v1/admin/usage/history` | Daily and monthly totals, kept after questions are erased |
| `GET` | `/v1/admin/usage/events` | Incidents and outages per channel |
| `GET`, `POST` | `/v1/admin/usage/health`, `/v1/admin/usage/health/check` | State of each channel, check now |
| `GET`, `PUT`, `POST` | `/v1/admin/usage/alerts`, `/v1/admin/usage/alerts/test` | Outage e-mail address, test message |

**Health response**
```json
{
  "db": "ok",
  "redis": "ok",
  "documents_total": 62168,
  "chunks_with_embeddings": 101240,
  "embedding_coverage": 0.997
}
```

---

### Reports, languages, billing

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/v1/admin/feedback` | Reported answers, filtered by `status`, `category`, `channel` (`web`, `api`, `telegram`, `whatsapp`) and `commented=true`. `api_key_prefix` is `bot:telegram` or `bot:whatsapp` for the bots; a "Pas utile" without a remark has the category `other` and no comment |
| `PATCH` | `/v1/admin/feedback/{id}` | Set the status: `open`, `reviewed`, `dismissed` |
| `GET`, `PATCH` | `/v1/admin/language-reviews`, `/v1/admin/language-reviews/{id}` | Éwé and Kabiyè reviews by native speakers |
| `GET`, `PATCH`, `DELETE` | `/v1/admin/language-items`, `/v1/admin/language-items/{id}` | Answers offered for review |
| `GET`, `PUT` | `/v1/admin/billing/plans`, `/v1/admin/billing/plans/{plan}` | Price, quota and availability of the paid plans |
| `GET` | `/v1/admin/billing/payments` | Payments |

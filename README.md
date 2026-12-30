# TogoLM

> **The first open-source AI infrastructure focused on Togo**

[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://python.org)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-pgvector-336791)](https://github.com/pgvector/pgvector)
[![HuggingFace](https://img.shields.io/badge/🤗-togolm-yellow)](https://huggingface.co/togolm)

TogoLM is an open-source AI knowledge layer for Togo — a complete pipeline from raw web scraping to a fine-tuned LLM and public REST API that developers, startups, and institutions can build upon.

---

## What it does

| Layer | Description |
|-------|-------------|
| **Corpus** | 133 000+ structured Togolese documents (laws, official journal, government data, press, education, health, culture, sport, theses) from 104 sources, in French, Éwé and Kabiyè, about 790 000 searchable extracts |
| **RAG Engine** | Retrieval-Augmented Generation over the Togolese corpus |
| **Public API** | REST endpoints consumable by any developer or app: JSON or streamed (SSE) answers, voice transcription, spoken answers, image questions |
| **Procedure cards** | Exact cost, delay and documents to bring for administrative procedures (service-public.gouv.tg, investirautogo.tg), attached to answers |
| **Bots** | Telegram (@TogoLMBot) and WhatsApp bots answering from the same RAG engine: text, voice notes or the photo of a document, with follow-up questions, answer ratings, `/erreur` reports and `/alerte <topic>` subscriptions |
| **Alerts** | Daily digest of new public documents on a topic, by e-mail (double opt-in), WhatsApp or Telegram |
| **Billing** | Paid plans through PayGate Global (Flooz, T-Money): Developer 5 000 FCFA/month, Institution 50 000 FCFA/month |
| **Admin API** | Protected endpoints for corpus management, API key CRUD, query analytics |
| **Fine-tuned LLM** | Mistral 7B adapted to the Togolese context (training in progress) |
| **SDKs** | Official JS/TS and Python clients (`sdk/`) for the public API |

## Why

Togolese public data is scattered across dozens of government portals and absent from the training sets of international LLMs. TogoLM provides a reusable, open infrastructure layer for Togo and francophone West Africa.

---

## Repository structure

```
togolm/
├── corpus/
│   ├── scrapers/
│   │   └── spiders/          # 50 Scrapy spider modules, one per source or family of sources
│   └── datasets/             # Scraped JSONL files (gitignored)
├── rag/
│   ├── generation/           # LangChain LCEL chains, prompts, LLM config
│   ├── retrieval/            # Vector + fulltext search, query enrichment
│   ├── indexation/           # Chunker, cleaner, embedder, ingestor
│   └── orchestration/        # LangGraph query graph, intent classification
├── db/                       # Shared PostgreSQL connection (get_conn)
├── api/
│   ├── app/
│   │   ├── main.py           # FastAPI entry point
│   │   ├── core/             # auth.py, rate_limit.py, models.py
│   │   └── features/
│   │       ├── admin/        # router.py, service.py, schemas.py
│   │       ├── alerts/       # topic alerts by e-mail (double opt-in)
│   │       ├── auth/         # register, me, key rotation, usage
│   │       ├── billing/      # plans, PayGate checkout and callback
│   │       ├── bots/         # Telegram and WhatsApp webhooks
│   │       ├── contribute/   # Éwé / Kabiyè answer reviews
│   │       ├── corpus/       # public stats
│   │       ├── documents/    # list, detail, search, link preview
│   │       ├── feedback/     # answer feedback
│   │       ├── procedures/   # procedure cards
│   │       └── query/        # HTTP layer, delegates to rag/
│   └── tests/                # pytest integration tests
├── alembic/                  # Database migrations (Alembic)
│   └── versions/
├── finetuning/
│   ├── dataset/
│   │   ├── generator.py      # Q&A pair generation (Gemini)
│   │   └── formatter.py      # Alpaca / ShareGPT format
│   ├── train/
│   │   ├── config.py         # QLoRA hyperparameters
│   │   └── trainer.py        # SFTTrainer fine-tuning script
│   ├── scripts/
│   │   ├── publish.py        # Push LoRA adapter to HuggingFace
│   │   └── push_model_card.py
│   └── notebooks/
│       └── train_colab.ipynb # Google Colab training notebook
├── sdk/
│   ├── js/                    # @togolm/sdk — npm package
│   └── python/                # togolm — PyPI package
├── scripts/
│   ├── corpus/
│   │   ├── run_scrapers.py   # Master scraping + ingest + embed pipeline
│   │   ├── ingest_docs.sh    # Convert local PDF/TXT/MD to corpus JSONL
│   │   ├── embed_missing.py  # Backfill embeddings for existing docs
│   │   └── push_dataset.py   # Export corpus to HuggingFace dataset
│   ├── vps/
│   │   ├── setup.sh          # One-time VPS provisioning
│   │   ├── update.sh         # Run corpus pipeline on VPS via SSH
│   │   ├── ingest_docs.sh    # Upload JSONL + ingest + embed on VPS
│   │   ├── push_dataset.sh   # Push corpus to HuggingFace from VPS
│   │   └── db_export.sh      # Export local DB and import on VPS
│   └── admin/
│       └── create_api_key.py # CLI to create/list/revoke API keys
├── .env.example
└── pyproject.toml
```

---

## Quick start

### Prerequisites

- Python 3.11+, [uv](https://github.com/astral-sh/uv)
- PostgreSQL with [pgvector](https://github.com/pgvector/pgvector) extension
- Node.js 18+ (optional — only needed to use `sdk/js`)

### 1 — Clone and configure

```bash
git clone https://github.com/omarfarouk228/togolm.git
cd togolm
cp .env.example .env
# Edit .env — set POSTGRES_USER, POSTGRES_PASSWORD, POSTGRES_DB, GEMINI_API_KEY
```

### 2 — Install Python dependencies

```bash
uv sync
```

### 3 — Initialize the database

```bash
uv run --env-file .env alembic upgrade head
```

### 4 — Run the full corpus pipeline

```bash
# Scrape all sources, ingest into PostgreSQL, embed
uv run python scripts/corpus/run_scrapers.py

# Or a single spider
uv run python scripts/corpus/run_scrapers.py --spiders inseed
```

### 5 — Start the API

```bash
uv run uvicorn api.app.main:app --reload --port 8000
```

```bash
# Query the corpus (in development, with API_KEYS empty, any X-API-Key is accepted)
curl -X POST http://localhost:8000/v1/query \
  -H "X-API-Key: dev" \
  -H "Content-Type: application/json" \
  -d '{"question": "Comment créer une entreprise au Togo ?"}'
```

### 6 — Use a client SDK

```bash
npm install @togolm/sdk       # JS/TS
pip install togolm            # Python
```

```ts
import { TogoLM } from "@togolm/sdk";

const client = new TogoLM({ baseUrl: "http://localhost:8000/v1" });
const { answer } = await client.query({ question: "Comment créer une entreprise au Togo ?" });
```

See [`sdk/js`](sdk/js) and [`sdk/python`](sdk/python) for full usage, including SSE streaming.

---

## API endpoints

Interactive docs: `GET /docs` (OpenAPI at `/openapi.json`). Endpoints marked 🔑 are rate limited: 20 requests per day without a key, 200 per day with a free key (`X-API-Key` header), more on paid plans.

### Public

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/v1/stats` | Corpus statistics |
| `GET` | `/v1/categories` | Categories that currently hold documents |
| `GET` | `/v1/documents/recent` | Recent documents feed |
| `GET` | `/v1/documents` 🔑 | Paginated document list |
| `GET` | `/v1/documents/{id}` 🔑 | Document detail + chunks |
| `GET` | `/v1/documents/preview?url=` 🔑 | Title, description and favicon of a cited URL |
| `GET` | `/v1/search?q=` 🔑 | French full-text search |
| `POST` | `/v1/query` 🔑 | RAG answer as JSON, with sources and the procedure card when relevant |
| `POST` | `/v1/query/stream` 🔑 | Same answer streamed as Server-Sent Events |
| `POST` | `/v1/embed` 🔑 | 384-dim embedding vector |
| `POST` | `/v1/transcribe` 🔑 | Transcribe a spoken question (Éwé and Kabiyè included); own allowance, not the plan's quota |
| `POST` | `/v1/speech` 🔑 | Read an answer aloud, MP3 (Éwé and Kabiyè: Meta MMS voices, or Yodi) |
| `GET` | `/v1/procedures?q=` | Search procedure cards |
| `GET` | `/v1/procedures/{id}` | One procedure card: cost, delay, documents, steps |
| `POST` | `/v1/feedback` | Report a wrong answer |
| `GET` | `/v1/contribute/items` | Éwé / Kabiyè answers waiting for review |
| `POST` | `/v1/contribute/reviews` | Submit a review (daily cap per IP) |
| `POST` | `/v1/alerts` | Subscribe to a topic alert (confirmation e-mail) |
| `GET` | `/v1/alerts/confirm` | Confirm an alert |
| `GET` | `/v1/alerts/unsubscribe` | Stop an alert |

### Account and billing

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/v1/auth/register` | Request a free API key (5 per IP per day) |
| `GET` | `/v1/auth/me` 🔑 | Current key info and usage |
| `GET` | `/v1/auth/usage` 🔑 | Daily usage history |
| `POST` | `/v1/auth/keys/rotate` 🔑 | Revoke this key and issue its replacement |
| `POST` | `/v1/auth/keys/claim` | Website only (`X-Internal-Token`): new key for a verified e-mail |
| `GET` | `/v1/billing/plans` | Plans and prices |
| `POST` | `/v1/billing/checkout` 🔑 | Start a PayGate payment (one pending at a time) |
| `GET` | `/v1/billing/payments` 🔑 | This key's payments |
| `GET` | `/v1/billing/payments/{identifier}` 🔑 | One payment's status |
| `POST` | `/v1/billing/paygate/callback` | PayGate notification (status re-checked with PayGate) |

### Bots

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/v1/bots/telegram/webhook` | Telegram updates (secret token header). Run `scripts/bots/telegram_setup.py` once, and after a change of the update types |
| `GET` | `/v1/bots/whatsapp/webhook` | WhatsApp webhook verification |
| `POST` | `/v1/bots/whatsapp/webhook` | WhatsApp messages (signed by Meta) |

### Admin (JWT from `POST /v1/admin/login`)

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/v1/admin/login` | Exchange the admin key for an 8-hour JWT (10 failures per IP per 15 min) |
| `GET` | `/v1/admin/overview` | Dashboard summary |
| `GET` | `/v1/admin/corpus/stats` | Corpus totals by category/language |
| `GET` | `/v1/admin/corpus/sources` | Per-source doc count and last scrape |
| `GET` | `/v1/admin/corpus/recent` | Recently ingested documents |
| `GET` | `/v1/admin/keys` | List API keys |
| `POST` | `/v1/admin/keys` | Create an API key |
| `PATCH` | `/v1/admin/keys/{id}` | Update plan or active status |
| `POST` | `/v1/admin/keys/{id}/reset` | Reset an API key (new secret) |
| `DELETE` | `/v1/admin/keys/{id}` | Delete an API key |
| `GET` | `/v1/admin/queries` | Paginated query history |
| `GET` | `/v1/admin/queries/stats` | Query analytics (off-topic rate, latency) |
| `GET` | `/v1/admin/feedback` | Answer feedback |
| `PATCH` | `/v1/admin/feedback/{id}` | Set feedback status (approved, rejected, pending) |
| `GET` | `/v1/admin/language-reviews` | Éwé / Kabiyè reviews |
| `PATCH` | `/v1/admin/language-reviews/{id}` | Set review status (approved, rejected, pending) |
| `GET` | `/v1/admin/billing/plans` | Plans (editable) |
| `PUT` | `/v1/admin/billing/plans/{plan}` | Update a plan's price or quota |
| `GET` | `/v1/admin/billing/payments` | All payments |
| `GET` | `/v1/admin/eval/retrieval` | Last retrieval evaluation |
| `POST` | `/v1/admin/eval/retrieval/run` | Run the retrieval evaluation |
| `GET` | `/v1/admin/stats` | API request counts from Redis |
| `GET` | `/v1/admin/health/detailed` | DB, Redis, embedding coverage |

---

## Configuration

All settings come from environment variables (see [`.env.example`](.env.example)).

| Variable | Purpose |
|----------|---------|
| `POSTGRES_*` | Database connection |
| `GEMINI_API_KEY`, `GEMINI_MODEL`, `GEMINI_FALLBACK_MODEL` | Generation, routing, image understanding, embeddings |
| `ANTHROPIC_API_KEY`, `CLAUDE_MODEL` | Optional Claude fallback when Gemini is unavailable |
| `API_ENV` | `development` (or `dev`, `local`, `test`) enables the development key fallback; any other value, or none, disables it |
| `API_KEYS` | Static keys; empty in development means any key is accepted (never in production) |
| `API_SECRET_KEY` | Admin key for `POST /v1/admin/login`: long and random |
| `ADMIN_JWT_SECRET` | Signs admin JWTs; must differ from `API_SECRET_KEY` (`openssl rand -hex 32`) |
| `INTERNAL_API_TOKEN` | Shared with the website for `/v1/auth/keys/claim` and the register cap exemption |
| `REGISTER_PER_IP_PER_DAY` | Free keys per IP per day (default 5) |
| `CORS_ORIGINS` | Allowed browser origins |
| `CELERY_BROKER_URL`, `CELERY_RESULT_BACKEND`, `REDIS_URL` | Celery and rate limits |
| `EMAIL_SERVER_HOST`, `EMAIL_SERVER_PORT`, `EMAIL_SERVER_USER`, `EMAIL_SERVER_PASSWORD`, `EMAIL_FROM` | Alert e-mails |
| `PUBLIC_API_URL` | Base URL used in alert confirmation links |
| `PAYGATE_API_KEY` | PayGate Global payments |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_WEBHOOK_SECRET` | Telegram bot |
| `WHATSAPP_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_BUSINESS_ACCOUNT_ID`, `WHATSAPP_APP_SECRET`, `WHATSAPP_VERIFY_TOKEN` | WhatsApp bot (then run `scripts/bots/whatsapp_setup.py` once to point the number's webhook at the API, and with `--templates` to submit the alert template to Meta) |
| `YODI_API_KEY` | Éwé and Kabiyè voices from yodi.tg, used if the built-in Meta MMS voices fail |
| `MMS_TTS_ENABLED` | `0` turns off the Meta MMS voices (CC-BY-NC 4.0 licence); default on |
| `SPEECH_DAILY_LIMIT` | Spoken answers synthesized per day, all users (default 1000) |
| `GEMINI_TTS_VOICE`, `MMS_THREADS` | French/English voice (default `Kore`), CPU threads for the MMS voices (default 2) |
| `EMBED_DAILY_BUDGET` | Texts embedded per day (default 1000, `0` = unlimited) |
| `QUESTION_RETENTION_DAYS` | Days before the text and user hash of a question are erased for good (default `0` = never, minimum 70) |
| `GEMINI_TRANSCRIBE_MODEL`, `GEMINI_SUGGEST_MODEL` | Light model for French and English transcription, and for the bots' follow-up questions (default `gemini-3.5-flash-lite`) |
| `BOT_DAILY_LIMIT` | Questions per bot user per day (default 30) |
| `RAG_HNSW_EF_SEARCH`, `RAG_CONTEXT_NEIGHBORS` | Retrieval tuning |

---

## Embeddings

| Backend | Model | Requires |
|---------|-------|----------|
| Gemini (production) | `gemini-embedding-001`, truncated to 384 dims | `GEMINI_API_KEY` |
| Local fallback | `paraphrase-multilingual-MiniLM-L12-v2` (384 dims) | Nothing (auto-downloaded ~120 MB) |

Every vector has 384 dimensions, and `chunks.embedding_model` records which model wrote it, so the two never get mixed at search time. Crawls only ingest text: the Celery task `embed_pending_chunks` (every 15 minutes) is the single writer of vectors and drains the backlog in bounded batches. `EMBED_DAILY_BUDGET` caps texts embedded per day (default 1000, `0` = unlimited, for a paid Gemini key).

---

## Fine-tuning

The fine-tuning pipeline targets Mistral 7B Instruct v0.3 with QLoRA.

```bash
# 1. Generate Q&A pairs from the corpus (requires GEMINI_API_KEY)
uv run python -m finetuning.dataset.generator \
  --out finetuning/datasets/qa_raw.jsonl \
  --limit 500

# 2. Format to Alpaca / ShareGPT
uv run python -m finetuning.dataset.formatter \
  --input finetuning/datasets/qa_raw.jsonl \
  --output finetuning/datasets/train.jsonl \
  --format alpaca

# 3. Fine-tune (Google Colab recommended)
# Open: finetuning/notebooks/train_colab.ipynb

# 4. Publish to HuggingFace
uv run python -m finetuning.scripts.publish \
  --model finetuning/checkpoints/togolm-7b/final \
  --repo togolm/togolm-7b-instruct-v1
```

---

## Corpus coverage (133 903 documents, 104 sources)

Snapshot of 2026-12-30; live numbers: `GET /v1/stats`. Categories: administrative, legal, education, economy, health, agriculture, politics, press, culture, culinary.

| Source | Documents |
|--------|-----------|
| icilome.com | 23 495 |
| atop.tg | 15 426 |
| togoactualite.com | 13 900 |
| republiquetogolaise.tg | 11 414 |
| togofirst.com | 9 853 |
| lomeinfos.com | 4 364 |
| jo.gouv.tg | 4 066 |
| anpetogo.org | 3 065 |
| letogolais.com | 2 917 |
| fr.wikipedia.org | 2 564 |
| togofoot.tg | 2 458 |
| savoirnews.net | 2 411 |
| republicoftogo.com | 2 090 |
| kbp.wikipedia.org | 1 963 |
| edusup.net | 1 801 |
| togopresse.tg | 1 622 |
| wikidata.org | 1 334 |
| ee.wikipedia.org | 1 308 |
| campus-togo.com | 1 293 |
| togo24.tg | 1 223 |
| finances.gouv.tg | 1 185 |
| environnement.gouv.tg | 1 116 |
| elitedafrique.com | 1 052 |
| vert-togo.tg | 1 015 |
| laabali.com | 1 011 |
| institutfrancais-togo.com | 1 000 |
| d-portal.org | 977 |
| togocultures.com | 855 |
| togoscoop.tg | 794 |
| arcep.tg | 733 |
| sante-assurances.gouv.tg | 727 |
| univ-lome.tg | 693 |
| commerce.gouv.tg | 616 |
| devbase.gouv.tg | 558 |
| cnss.tg | 550 |
| yas.tg | 511 |
| togocheck.com | 498 |
| diplomatie.gouv.tg | 496 |
| agriculture.gouv.tg | 471 |
| presidenceduconseil.gouv.tg | 469 |
| theses.fr | 453 |
| societecivilemedias.com | 447 |
| tourisme.gouv.tg | 406 |
| territoire.gouv.tg | 403 |
| planification.gouv.tg | 400 |
| otr.tg | 399 |
| defense.gouv.tg | 374 |
| numerique.gouv.tg | 362 |
| actionsociale.gouv.tg | 351 |
| education.gouv.tg | 343 |
| togo-port.net | 317 |
| urbanisme.gouv.tg | 257 |
| justice.gouv.tg | 255 |
| cio-mag.com | 254 |
| togotourisme.tg | 254 |
| agridigitale.net | 250 |
| edusup.gouv.tg | 249 |
| sports.gouv.tg | 248 |
| hcrrun-tg.org | 239 |
| togobreakingnews.info | 239 |
| communication.gouv.tg | 214 |
| ohada.org | 210 |
| investissement.gouv.tg | 195 |
| dnccp.gouv.tg | 185 |
| arse.tg | 181 |
| service-public.gouv.tg | 151 |
| ipdcp.tg | 140 |
| libertetogo.tg | 139 |
| eau.gouv.tg | 136 |
| dagl.tg | 132 |
| travauxpublics.gouv.tg | 126 |
| data.humdata.org | 124 |
| fr.globalvoices.org | 122 |
| tde.tg | 121 |
| maritime.gouv.tg | 118 |
| securite.gouv.tg | 114 |
| inseed.tg | 103 |
| legitogo.gouv.tg | 91 |
| projects.worldbank.org | 89 |
| fonctionpublique.gouv.tg | 87 |
| moov-africa.tg | 84 |
| cuisinetogolaise.com | 82 |
| energie.gouv.tg | 76 |
| butodra.tg | 73 |
| ancy.gouv.tg | 71 |
| investirautogo.tg | 54 |
| economie.gouv.tg | 53 |
| itra.tg | 38 |
| transports.gouv.tg | 34 |
| presidence.gouv.tg | 26 |
| icat.tg | 26 |
| togo.un.org | 25 |
| fr.wikivoyage.org | 19 |
| ansat.tg | 13 |
| aeroportdelome.com | 12 |
| sante-education.tg | 12 |
| data.worldbank.org | 10 |
| assemblee-nationale.tg | 8 |
| communes.tg | 5 |
| ftf.tg | 4 |
| inam.tg | 3 |
| togo.gouv.tg | 1 |
| europa.eu | 1 |
| unicef.org | 1 |

---

## Contributing

We welcome contributions — new corpus sources, scrapers, API improvements, translations.

→ [CONTRIBUTING.md](CONTRIBUTING.md)

**Issue labels:** `corpus` · `api` · `finetuning` · `sdk` · `bug` · `enhancement`

---

## HuggingFace

| Artifact | Type | Link |
|----------|------|------|
| `togolm-7b-instruct-v1` | Fine-tuned LLM (Mistral 7B QLoRA) | [🤗 togolm/togolm-7b-instruct-v1](https://huggingface.co/togolm/togolm-7b-instruct-v1) |
| `togolm-corpus-v1` | Corpus dataset | [🤗 togolm/togolm-corpus-v1](https://huggingface.co/datasets/togolm/togolm-corpus-v1) |

```python
from transformers import pipeline

pipe = pipeline("text-generation", model="togolm/togolm-7b-instruct-v1")
result = pipe(
    "Comment créer une entreprise au Togo ?",
    max_new_tokens=300,
    temperature=0.7,
)
print(result[0]["generated_text"])
```

---

## License

| Component | License |
|-----------|---------|
| Code | [MIT](LICENSE) |
| Corpus | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) |
| Fine-tuned model | Apache 2.0 |

---

**Project lead:** Omar Farouk KOUGBADA · GDE Flutter · Director, KOF CORPORATION · Lomé, Togo

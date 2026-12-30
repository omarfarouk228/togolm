# Architecture technique : TogoLM

> Première infrastructure IA open source centrée sur le Togo
> Version 2.0, décembre 2026 (remplace la version de juin 2026)

---

## Vue d'ensemble

```
   Sites publics togolais (gouvernement, Journal officiel, presse, éducation, santé...)
                                   │  Scrapy, 42 spiders
                                   ▼
   ┌───────────────────────────────────────────────────────────────────────┐
   │ Collecte et indexation (corpus/, rag/indexation/)                     │
   │ nettoyage · déduplication (content_hash) · filtre anti-spam · chunks  │
   │ embeddings 384 dims (Gemini, repli local), écrits par une seule tâche │
   └───────────────────────────────┬───────────────────────────────────────┘
                                   ▼
   ┌───────────────────────────────────────────────────────────────────────┐
   │ PostgreSQL 16 + pgvector       │ Redis 7                              │
   │ documents, chunks (HNSW),      │ quotas, cache, cooldown du modèle,   │
   │ clés, requêtes, alertes,       │ broker Celery                        │
   │ paiements, avis, relectures    │                                      │
   └───────────────────────────────┬───────────────────────────────────────┘
                                   ▼
   ┌───────────────────────────────────────────────────────────────────────┐
   │ Moteur RAG (rag/) : LangGraph                                         │
   │ guard → router → enrich → retrieve (vecteur + plein texte, RRF)       │
   │       → answer (Gemini, repli Gemini, repli Claude optionnel)         │
   └───────────────────────────────┬───────────────────────────────────────┘
                                   ▼
   ┌───────────────────────────────────────────────────────────────────────┐
   │ API FastAPI v1 (api/) : https://api.togolm.com                         │
   │ question JSON/SSE · voix (STT, TTS) · démarches · alertes · clés      │
   │ paiements PayGate · webhooks Telegram/WhatsApp · admin (JWT)          │
   └──────┬──────────────┬──────────────┬──────────────┬───────────────────┘
          ▼              ▼              ▼              ▼
     togolm.com    admin.togolm.com   Bots          SDK npm / PyPI
     (Next.js 16)  (Next.js 15)       Telegram,     @togolm/sdk, togolm
                                      WhatsApp
```

Trois dépôts privés :

| Dépôt | Rôle |
|-------|------|
| `togolm` | API, moteur RAG, collecte, tâches planifiées, SDK, fine-tuning |
| `togolm-showcase` | Site public togolm.com : chat, démarches, corpus, alertes, console développeur |
| `togolm-admin` | Tableau de bord privé admin.togolm.com |

---

## 1. Collecte (`corpus/`)

### 1.1 Spiders

48 spiders Scrapy dans `corpus/scrapers/spiders/`, plus `base_spider.py` (classe commune) et `wp_platform.py` (aide pour les sites WordPress). Certains couvrent une famille de sites : `gouv_ministry` (les ministères en `*.gouv.tg`), `gouv_platform`, `public_bodies` (ministères et agences repérés sur togo.gouv.tg), `culture_sites`, `wp_press` (presse spécialisée), `web_sources`, `open_data` (Wikidata, prix du PAM, Banque mondiale, projets des bailleurs, communes), `theses`, `international`, `beta_sources`. Le corpus couvre 60 sources (instantané du 2026-12-21 : 114 526 documents, 762 218 extraits indexés ; chiffres en direct : `GET /v1/stats`).

Familles de sources :

| Famille | Exemples |
|---------|----------|
| Juridique | jo.gouv.tg (Journal officiel, un document par acte), legitogo.gouv.tg, ohada.org, PDF légaux |
| Administration | service-public.gouv.tg, investirautogo.tg (eRegulations), ministères, DNCCP (marchés publics) |
| Économie, finances | finances.gouv.tg, otr.tg, inseed.tg, cnss.tg, togo-port.net |
| Presse | icilome.com, atop.tg, togoactualite.com, togofirst.com, republiquetogolaise.tg, lomeinfos.com |
| Éducation, santé | univ-lome.tg, edusup, campus-togo, sante-assurances.gouv.tg |
| Culture, sport | togocultures.com, institutfrancais-togo.com, togofoot.tg, cuisinetogolaise.com |
| Données ouvertes, recherche | wikidata.org, d-portal.org, data.humdata.org, projects.worldbank.org, theses.fr |
| Langues | Wikipédia en éwé (ee) et en kabiyè (kbp), en plus du français |

Réglages Scrapy (`corpus/scrapers/settings.py`) : respect de `robots.txt`, délai entre requêtes, nouvelles tentatives. `SCRAPY_DOWNLOAD_DELAY` et `SCRAPY_CONCURRENT_REQUESTS` les ajustent.

### 1.2 Tâches planifiées (`corpus/celery_app.py`, `corpus/tasks.py`)

Celery worker + Celery beat, broker Redis. Heures de Lomé (UTC).

| Tâche | Quand | Rôle |
|-------|-------|------|
| `run_all_spiders` | dimanche 02:00 | Sources institutionnelles, juridiques et de référence |
| `run_news_spiders` | chaque jour 06:00 | Presse |
| `embed_pending_chunks` | toutes les 15 min | Seule tâche qui écrit des vecteurs : nouveaux extraits, échecs, anciens modèles |
| `send_alert_digests` | chaque jour 08:00 | Alertes par e-mail, WhatsApp et Telegram, seulement s'il y a du nouveau |
| `split_journal_officiel` | chaque jour 10:00 | Un document par acte pour les numéros du Journal officiel |
| `classify_questions` | chaque jour 00:30 | Donne un thème, avec Gemini, aux questions que les mots-clés n'ont pas classées (`category_source = 'model'`) |
| `apply_question_retention` | chaque jour 01:00 | Enregistre les totaux d'utilisateurs, puis efface texte, empreinte et détail d'erreur des questions de plus de `QUESTION_RETENTION_DAYS` jours (désactivé par défaut) |
| `run_retrieval_eval` | lundi 04:00 | Évaluation de la recherche sur le vrai corpus (`evals/`) |

Les crawls n'écrivent jamais de vecteurs : ils ingèrent le texte, et `embed_pending_chunks` vide la file par lots bornés. `EMBED_DAILY_BUDGET` plafonne le nombre de textes vectorisés par jour (`0` = illimité, avec une clé Gemini payante).

---

## 2. Indexation (`rag/indexation/`)

| Module | Rôle |
|--------|------|
| `cleaner.py` | Retire le HTML/JS/CSS résiduel, normalise le texte, écarte les pages trop courtes |
| `chunker.py` | Découpe en extraits dimensionnés pour le modèle d'embedding, avec chevauchement |
| `embedder.py` | `gemini-embedding-001` tronqué à 384 dimensions ; repli local `paraphrase-multilingual-MiniLM-L12-v2` (384 dimensions) |
| `embed_budget.py` | Compteur journalier des vectorisations (Redis) |
| `ingestor.py` | Upsert idempotent sur l'URL, `content_hash` pour ignorer les doublons, filtres anti-spam (`INGEST_MAX_*`) |

Chaque vecteur garde son modèle dans `chunks.embedding_model` : la recherche ne compare que des vecteurs du même modèle.

---

## 3. Base de données

PostgreSQL 16 avec pgvector (`pgvector/pgvector:pg16`), schéma géré par Alembic (18 migrations, appliquées au démarrage du conteneur API).

| Table | Contenu |
|-------|---------|
| `documents` | Texte, source, catégorie, langue, date, `content_hash`, index plein texte français (`fts_vector`) |
| `chunks` | Extraits, vecteur 384 dimensions, `embedding_model`; index HNSW cosinus (`m = 16`, `ef_construction = 64`) |
| `api_keys` | Clés hachées SHA-256 (préfixe `tlm_`), plan, propriétaire |
| `user_queries` | Journal des questions : latence, hors sujet, extraits trouvés, clé, empreinte de l'utilisateur |
| `usage_users` | Utilisateurs distincts et revenus, par jour et par mois : totaux gardés après l'effacement des empreintes |
| `response_feedback` | Signalements d'erreurs (site, `/erreur` et « Pas utile » des bots) |
| `channel_events` | Incidents par canal et avis « Utile / Pas utile » des bots |
| `language_reviews`, `language_review_items` | Relectures des réponses en éwé et kabiyè |
| `alert_subscriptions` | Alertes par sujet (e-mail en double opt-in, WhatsApp, Telegram) |
| `billing_plans`, `payments` | Offres payantes et paiements PayGate |

Redis 7 (256 Mo, `volatile-lru`) porte les quotas, les compteurs de statistiques (35 jours), le cache des embeddings de questions, le cooldown du modèle principal et la file Celery.

---

## 4. Moteur RAG (`rag/`)

### 4.1 Graphe de requête (`rag/orchestration/graph.py`)

```
START → guard ──hors sujet évident──→ off_topic → END
          │
          ▼
        router ──hors sujet──→ off_topic → END
          │
          ▼
        enrich → retrieve → answer → END
```

| Nœud | Rôle |
|------|------|
| `guard` | Micro-filtre local des questions trivialement hors sujet, sans appel au modèle |
| `router` | Classement par le modèle : sujet togolais ou non |
| `enrich` | Réécriture avec l'historique, détection de catégorie, de fonctions officielles et d'énumérations |
| `retrieve` | Recherche hybride (ci-dessous) |
| `answer` | Génération avec sources, et fiche démarche quand la question en relève |

### 4.2 Recherche (`rag/retrieval/search.py`)

1. Vectorisation de la question (Gemini `RETRIEVAL_QUERY`, ou modèle local), avec cache Redis.
2. Deux classements : similarité cosinus dans pgvector (HNSW, `RAG_HNSW_EF_SEARCH`, 100 par défaut) et plein texte français sur `documents.fts_vector`.
3. Fusion par Reciprocal Rank Fusion, extraits voisins ajoutés pour le contexte (`RAG_CONTEXT_NEIGHBORS`).

### 4.3 Génération (`rag/generation/`)

| Module | Rôle |
|--------|------|
| `llm.py` | Modèle principal `gemini-3.8-flash`, repli `gemini-3.5-flash` (`GEMINI_MODEL`, `GEMINI_FALLBACK_MODEL`). Bascule rapide : délais courts sur le principal, cooldown partagé dans Redis après une erreur. Modèles retirés remappés automatiquement |
| `claude.py` | Dernier repli, actif seulement si `ANTHROPIC_API_KEY` est défini |
| `chains.py`, `prompts.py` | Chaînes LangChain, prompts versionnés (réponse, hors sujet, routeur) |
| `speech.py` | Réponses lues à voix haute (ci-dessous) |

Si aucun modèle ne répond, l'API renvoie les extraits les plus pertinents plutôt qu'une erreur.

### 4.4 Voix

| Sens | Français, anglais | Éwé, kabiyè |
|------|-------------------|-------------|
| Question parlée (`/v1/transcribe`) | Gemini léger (`GEMINI_TRANSCRIBE_MODEL`, `gemini-3.5-flash-lite` par défaut), puis les modèles habituels en secours | Gemini (modèles habituels) |
| Réponse lue (`/v1/speech`) | Gemini TTS (`GEMINI_TTS_VOICE`, `Kore` par défaut) | Meta MMS (`facebook/mms-tts-ewe`, `-kbp`) sur le CPU du serveur, ou Yodi (yodi.tg) si `YODI_API_KEY` est défini |

La réponse lue part en deux morceaux (`part` 0 puis 1) pour que la lecture commence vite. Meta MMS est sous licence CC-BY-NC 4.0, utilisé sur décision du propriétaire (`MMS_TTS_ENABLED=0` le coupe) ; ses voix sautent les chiffres. `SPEECH_DAILY_LIMIT` plafonne les synthèses par jour.

---

## 5. API FastAPI (`api/`)

Liste complète des routes : [README](../README.md#api-endpoints). Détail des principales : [api-reference.md](api-reference.md). Routes admin : [admin-api.md](admin-api.md).

```
api/app/
├── main.py            # application, middlewares (taille de requête, CORS), routeurs
├── core/              # auth.py (X-API-Key), rate_limit.py, models.py, redis.py
└── features/
    ├── query/         # /query, /query/stream, /embed, /transcribe, /speech
    ├── documents/     # liste, détail, recherche, flux récent, aperçu de lien
    ├── corpus/        # /stats, /categories
    ├── procedures/    # fiches démarches
    ├── alerts/        # alertes par sujet
    ├── auth/          # inscription, clé courante, usage, rotation, clés du site
    ├── billing/       # offres, paiement PayGate, rappel PayGate
    ├── bots/          # webhooks Telegram et WhatsApp (core.py commun)
    ├── feedback/      # avis sur les réponses
    ├── contribute/    # relectures éwé et kabiyè
    └── admin/         # tableau de bord (JWT)
```

### 5.1 Authentification

| Accès | Mécanisme |
|-------|-----------|
| Public | En-tête `X-API-Key` facultatif ; clé hachée SHA-256 et cherchée dans `api_keys` |
| Site togolm.com | `X-Internal-Token` (`INTERNAL_API_TOKEN`) pour créer la clé d'un compte vérifié |
| Admin | `POST /v1/admin/login` avec la clé admin (`API_SECRET_KEY`), échangée contre un JWT de 8 h signé par `ADMIN_JWT_SECRET` ; 10 échecs par IP en 15 min bloquent l'IP |
| Telegram | En-tête secret `TELEGRAM_WEBHOOK_SECRET` |
| WhatsApp | Signature Meta vérifiée avec `WHATSAPP_APP_SECRET` |
| PayGate | Statut toujours revérifié auprès de PayGate, jamais pris du rappel seul |

En développement (`API_ENV=development`) avec `API_KEYS` vide, n'importe quelle clé est acceptée ; jamais en production.

### 5.2 Quotas (par 24 h)

| Plan | Requêtes | Prix |
|------|----------|------|
| Anonyme | 20 par appareil (`X-Client-Id`), 150 au plus par IP ; 20 par IP sans identifiant d'appareil | Gratuit |
| Clé gratuite | 200 | Gratuit |
| Développeur | 1 000 | 5 000 FCFA / mois |
| Institution | 100 000 | 50 000 FCFA / mois |

Une question vocale compte pour une seule requête : `/v1/transcribe` et `/v1/speech` ont leur propre compteur, trois fois plus large. Compteurs Redis `INCR` + `EXPIRE`, atomiques entre workers. En cas de panne Redis, les requêtes passent (fail-open). L'identifiant d'appareil existe parce que beaucoup d'utilisateurs mobiles togolais partagent une même IP publique.

### 5.3 Bots et alertes

Les bots Telegram (@TogoLMBot) et WhatsApp (+228 99 17 92 70) passent par le même moteur que l'API. Ils acceptent le texte, les messages vocaux et la photo d'un document (jamais enregistrée ; seule la légende est journalisée), limitent chaque utilisateur à `BOT_DAILY_LIMIT` questions par jour (30 par défaut) et gèrent `/alerte <sujet>`. Sous chaque réponse : questions de suite (modèle léger, après l'envoi) et « Utile / Pas utile ». « Pas utile » et `/erreur` créent un signalement visible dans l'admin. Les boutons Telegram exigent `callback_query` dans le webhook : relancer `scripts/bots/telegram_setup.py`. Sur WhatsApp, les alertes partent avec le modèle de message approuvé `togolm_alerte`.

### 5.4 Paiements

PayGate Global (`PAYGATE_API_KEY`), réseaux Flooz et T-Money. Une seule transaction en attente par clé. Les prix et quotas des offres se règlent dans l'admin (`billing_plans`) ; une offre n'est en vente que si elle est active et a un prix.

---

## 6. Clients

| Client | Pile | Notes |
|--------|------|-------|
| togolm.com | Next.js 16, React 19, Tailwind CSS 4, Auth.js 5 (Google, lien magique), Drizzle sur une base Postgres séparée | Chat avec historique synchronisé, démarches, corpus, alertes, console développeur, PWA |
| admin.togolm.com | Next.js 15, TanStack Query 5, Tailwind CSS 3, Recharts | Vue d'ensemble, corpus, clés, requêtes, avis, langues, facturation, santé |
| `@togolm/sdk` (npm) | JavaScript, `fetch`, types TypeScript | Version 0.3.0 |
| `togolm` (PyPI) | Python 3.9+, httpx | Version 0.3.0, délai par défaut 120 s |

Les deux SDK couvrent questions (JSON et SSE, image), recherche, documents, démarches, voix, alertes, usage, rotation de clé et paiements. Historique : [`sdk/CHANGELOG.md`](../sdk/CHANGELOG.md).

---

## 7. Déploiement

Production sur un VPS géré par Coolify, partagé avec d'autres applications. `docker-compose.prod.yml` décrit les services :

| Service | Image ou commande |
|---------|-------------------|
| `db` | `pgvector/pgvector:pg16` |
| `redis` | `redis:7-alpine`, 256 Mo |
| `api` | `Dockerfile` (Python 3.11) : `alembic upgrade head` puis `uvicorn api.app.main:app --workers 2` |
| `celery-worker` | Même image, tâches de collecte, vectorisation, alertes, évaluation |
| `celery-beat` | Même image, planification |

Chaque push sur `main` redéploie l'application concernée (webhook Coolify). Flux de branches : branche de travail → `dev` → `main`, par pull request.

Santé : `GET /health`, `GET /ready`, `GET /health/retrieval`, `GET /health/generation`. Un workflow GitHub (`uptime.yml`) surveille l'API.

### Intégration continue (`.github/workflows/ci.yml`)

| Job | Contenu |
|-----|---------|
| Test API | pytest sur une base PostgreSQL + pgvector de test |
| Lint | ruff (vérification et format) |
| Build Docker image | Construction de l'image de production |

---

## 8. Fine-tuning (`finetuning/`)

Mistral 7B Instruct v0.3 adapté par QLoRA (4 bits, LoRA rang 16, alpha 32), sur des paires question/réponse générées depuis le corpus. Entraînement sur Google Colab (`finetuning/notebooks/train_colab.ipynb`). Publiés sur Hugging Face : le modèle `togolm/togolm-7b-instruct-v1` et le jeu de données `togolm/togolm-corpus-v1`. L'API en production n'utilise pas ce modèle : elle répond avec Gemini.

---

## 9. Variables d'environnement

La liste commentée est dans [`.env.example`](../.env.example) et le tableau de référence dans le [README](../README.md#configuration). Secrets à ne jamais commiter : clés Gemini, Anthropic, PayGate, Telegram, WhatsApp, Yodi, `API_SECRET_KEY`, `ADMIN_JWT_SECRET`, `INTERNAL_API_TOKEN`, mots de passe SMTP et base.

---

*Document maintenu par KOF CORPORATION, Lomé, Togo. Dernière mise à jour : 21 décembre 2026.*

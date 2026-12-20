"""
Embedding backend for TogoLM.

Priority:
  1. sentence-transformers (local, no API key, default)
  2. Gemini Embeddings API (when GEMINI_API_KEY is set — for production)

Both produce 384-dim vectors compatible with the pgvector schema, but they live
in DIFFERENT vector spaces: a query embedded by one model cannot be compared
with a chunk embedded by the other. Every stored vector is therefore tagged
with ``model_id`` (chunks.embedding_model). Search skips vectors tagged with a
non-canonical model, and rag.indexation.backfill re-embeds them.
"""

import os

MODEL_NAME = "paraphrase-multilingual-MiniLM-L12-v2"  # 384-dim, multilingual, ~120 MB

# The local model silently truncates inputs past max_seq_length, so chunks MUST be
# sized to fit or their tail is never embedded. Sizing always targets the local
# budget because embed_batch falls back to the local model when the Gemini quota
# is exhausted mid-run.
LOCAL_MAX_TOKENS = 128  # paraphrase-multilingual-MiniLM-L12-v2 max_seq_length
_SPECIAL_TOKENS = 2  # [CLS] + [SEP]
# Worst-case subword-per-word ratio measured on French Togo text for this model
# (observed 1.6–2.0). Using the upper bound guarantees no truncation.
_TOKENS_PER_WORD = 2.1


def max_chunk_words(max_tokens: int = LOCAL_MAX_TOKENS) -> int:
    """Largest word count whose embedding fits within the model's token window."""
    return max(16, int((max_tokens - _SPECIAL_TOKENS) / _TOKENS_PER_WORD))


LOCAL_MODEL_ID = "minilm-l12-v2"
GEMINI_MODEL_ID = "gemini-embedding-001@384"


class LocalEmbedder:
    """Sentence-transformers local embedder. Downloaded once, then cached."""

    model_id = LOCAL_MODEL_ID

    def __init__(self, model_name: str = MODEL_NAME):
        self.model_name = model_name
        self._model = None

    def _best_device(self) -> str:
        try:
            import torch

            if torch.backends.mps.is_available():
                return "mps"
            if torch.cuda.is_available():
                return "cuda"
        except ImportError:
            pass
        return "cpu"

    def _load(self):
        if self._model is None:
            from sentence_transformers import SentenceTransformer

            device = self._best_device()
            print(f"Loading embedding model '{self.model_name}' on {device}...")
            self._model = SentenceTransformer(self.model_name, device=device)
        return self._model

    def encode(self, texts: list[str]) -> list[list[float]]:
        model = self._load()
        vectors = model.encode(texts, normalize_embeddings=True, show_progress_bar=False)
        return [v.tolist() for v in vectors]

    def encode_one(self, text: str) -> list[float]:
        return self.encode([text])[0]

    def encode_query(self, text: str) -> list[float]:
        """Embed a search query (symmetric model: same as a document)."""
        return self.encode_one(text)


EMBED_TIMEOUT_MS = int(os.getenv("GEMINI_EMBED_TIMEOUT_MS", "10000"))
# gemini-embedding-001 reads at most 2048 tokens per input; anything longer is
# wasted quota, and one oversized text can exceed the tokens-per-minute quota
# by itself and fail its whole batch. ~4 characters per token in French.
MAX_EMBED_CHARS = 8000


class GeminiEmbedder:
    """Gemini text-embedding-004 via google-genai SDK — requires GEMINI_API_KEY."""

    MODEL = "gemini-embedding-001"  # 3072 dims by default, can be truncated to 768
    model_id = GEMINI_MODEL_ID

    TARGET_DIMS = 384

    def __init__(self):
        from google import genai
        from google.genai import types

        # Without a timeout a stalled call blocked retrieval indefinitely (one
        # weekly-eval question took 456 s during a deploy). On timeout,
        # retrieval falls back to full-text search (rag.retrieval.search).
        self._client = genai.Client(
            api_key=os.environ["GEMINI_API_KEY"],
            http_options=types.HttpOptions(timeout=EMBED_TIMEOUT_MS),
        )
        self._types = types

    def encode(self, texts: list[str], task_type: str = "RETRIEVAL_DOCUMENT") -> list[list[float]]:
        # Every text counts against the shared daily quota, whoever asks
        # (backfill, ingest, user question): see rag.indexation.embed_budget.
        from rag.indexation import embed_budget

        try:
            result = self._client.models.embed_content(
                model=self.MODEL,
                contents=[t[:MAX_EMBED_CHARS] for t in texts],
                config=self._types.EmbedContentConfig(
                    output_dimensionality=self.TARGET_DIMS,
                    task_type=task_type,
                ),
            )
        except Exception as exc:
            embed_budget.note_error(exc)  # a per-day 429 silences everyone until the reset
            raise
        embed_budget.record(len(texts))
        return [e.values for e in result.embeddings]

    def encode_one(self, text: str) -> list[float]:
        return self.encode([text])[0]

    def encode_query(self, text: str) -> list[float]:
        """Embed a search query with the asymmetric RETRIEVAL_QUERY task type.

        Measured on prod (8 questions, top 10): more relevant chunks than
        embedding the query as a document in 5 cases, equal in 3, never worse.
        Cosine scores come out ~0.09 lower, hence the retrieval thresholds.
        """
        return self.encode([text], task_type="RETRIEVAL_QUERY")[0]


def _has_valid_gemini_key() -> bool:
    key = os.getenv("GEMINI_API_KEY", "")
    return bool(key) and len(key) > 10


def get_embedder() -> LocalEmbedder | GeminiEmbedder:
    """Return the best available embedder."""
    if _has_valid_gemini_key():
        return GeminiEmbedder()
    return LocalEmbedder()

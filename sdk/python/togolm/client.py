from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from typing import Any

import httpx

DEFAULT_BASE_URL = "https://api.togolm.com/v1"
DEFAULT_TIMEOUT = 120.0


def _drop_none(params: dict) -> dict:
    return {k: v for k, v in params.items() if v is not None}


class TogoLMError(Exception):
    def __init__(self, message: str, status: int, body: str):
        super().__init__(message)
        self.status = status
        self.body = body


class TogoLM:
    def __init__(
        self,
        api_key: str | None = None,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
    ):
        """`timeout` is in seconds: an answer can take 10 to 30 s to generate."""
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self._client = httpx.Client(
            base_url=self.base_url,
            headers=self._headers(),
            timeout=httpx.Timeout(timeout, connect=10.0),
        )

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["X-API-Key"] = self.api_key
        return headers

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        res = self._client.request(method, path, **kwargs)
        if res.is_error:
            raise TogoLMError(f"TogoLM API error: {res.status_code}", res.status_code, res.text)
        return res.json()

    @staticmethod
    def _query_body(
        question: str,
        category: str | None,
        language: str | None,
        max_tokens: int | None,
        history: list[dict] | None,
        image: tuple[bytes, str] | None = None,
        spoken: bool = False,
    ) -> dict:
        body: dict = {"question": question}
        if image is not None:
            data, mime_type = image
            body["image"] = {"mime_type": mime_type, "data": base64.b64encode(data).decode()}
        if category is not None:
            body["category"] = category
        if language is not None:
            body["language"] = language
        if max_tokens is not None:
            body["max_tokens"] = max_tokens
        if history is not None:
            body["history"] = history
        if spoken:
            body["spoken"] = True
        return body

    def query(
        self,
        question: str,
        category: str | None = None,
        language: str | None = None,
        max_tokens: int | None = None,
        history: list[dict] | None = None,
        image: tuple[bytes, str] | None = None,
        spoken: bool = False,
    ) -> dict:
        """RAG query, full (non-streamed) response.

        `history` is a list of {"role": "user" | "assistant", "content": str},
        oldest first, for multi-turn conversations (max 60 messages).
        `image` is (bytes, mime type), e.g. a photo of an official document.
        `spoken=True` asks for a short answer without formatting, to be read aloud.
        The response may carry a `procedure` card for step-by-step procedures.
        """
        body = self._query_body(question, category, language, max_tokens, history, image, spoken)
        return self._request("POST", "/query", json=body)

    def query_stream(
        self,
        question: str,
        category: str | None = None,
        language: str | None = None,
        max_tokens: int | None = None,
        history: list[dict] | None = None,
        image: tuple[bytes, str] | None = None,
        spoken: bool = False,
    ) -> Iterator[dict]:
        """RAG query streamed via SSE. Yields {"type": ...} events:
        "status" | "thinking" | "chunk" | "sources" | "error". Ignore the types
        you do not know: new ones may be added.

        `history` is a list of {"role": "user" | "assistant", "content": str},
        oldest first, for multi-turn conversations (max 60 messages).
        """
        body = self._query_body(question, category, language, max_tokens, history, image, spoken)
        with self._client.stream("POST", "/query/stream", json=body) as res:
            if res.is_error:
                raise TogoLMError(
                    f"TogoLM API error: {res.status_code}", res.status_code, res.read().decode()
                )
            for line in res.iter_lines():
                if not line.startswith("data: "):
                    continue
                payload = line[len("data: ") :]
                if payload == "[DONE]":
                    return
                yield json.loads(payload)

    def embed(self, text: str) -> dict:
        """Generate an embedding vector for a text."""
        return self._request("POST", "/embed", json={"text": text})

    def search(
        self,
        q: str,
        category: str | None = None,
        source: str | None = None,
        limit: int | None = None,
    ) -> dict:
        """Full-text search over the corpus."""
        params = {"q": q, "category": category, "source": source, "limit": limit}
        return self._request("GET", "/search", params=_drop_none(params))

    def categories(self) -> dict:
        """List available corpus categories."""
        return self._request("GET", "/categories")

    def stats(self) -> dict:
        """Public corpus statistics."""
        return self._request("GET", "/stats")

    def documents(
        self,
        page: int | None = None,
        page_size: int | None = None,
        category: str | None = None,
        source: str | None = None,
        language: str | None = None,
    ) -> dict:
        """Paginated document list."""
        params = {
            "page": page,
            "page_size": page_size,
            "category": category,
            "source": source,
            "language": language,
        }
        return self._request("GET", "/documents", params=_drop_none(params))

    def document(self, doc_id: str) -> dict:
        """Document detail, including chunks."""
        return self._request("GET", f"/documents/{doc_id}")

    def recent_documents(self, limit: int | None = None) -> dict:
        """Most recently added documents."""
        return self._request("GET", "/documents/recent", params=_drop_none({"limit": limit}))

    def procedures(
        self, q: str | None = None, limit: int | None = None, offset: int | None = None
    ) -> dict:
        """Step-by-step administrative procedures (documents to bring, cost, office)."""
        params = {"q": q, "limit": limit, "offset": offset}
        return self._request("GET", "/procedures", params=_drop_none(params))

    def procedure(self, procedure_id: str) -> dict:
        """One procedure card."""
        return self._request("GET", f"/procedures/{procedure_id}")

    def speech(self, text: str, language: str = "fr", part: int | None = None) -> bytes | None:
        """Read a text aloud: MP3 bytes. Languages: fr, en, ee (Ewe), kbp (Kabiye).

        `part` 0 returns a short first part (ready sooner) and 1 the rest, which
        is None when there is none. Without `part`, the whole text is read.
        """
        body = _drop_none({"text": text, "language": language, "part": part})
        res = self._client.request("POST", "/speech", json=body)
        if res.status_code == 204:
            return None
        if res.is_error:
            raise TogoLMError(f"TogoLM API error: {res.status_code}", res.status_code, res.text)
        return res.content

    def transcribe(
        self,
        audio: bytes,
        mime_type: str = "audio/mpeg",
        language: str = "fr",
        translate: bool = True,
    ) -> dict:
        """Transcribe a short voice recording (fr, en, ee, kbp).

        `translate=False` skips the French translation: the text comes sooner.
        """
        body = {
            "audio": {"mime_type": mime_type, "data": base64.b64encode(audio).decode()},
            "language": language,
            "translate": translate,
        }
        return self._request("POST", "/transcribe", json=body)

    def feedback(
        self,
        category: str,
        question: str,
        answer: str,
        comment: str | None = None,
        sources: list[dict] | None = None,
        language: str | None = None,
    ) -> dict:
        """Report a wrong answer to the TogoLM team.

        `category` is "incorrect", "broken_source", "harmful" or "other".
        """
        body = {
            "category": category,
            "question": question,
            "answer": answer,
            "comment": comment,
            "sources": sources,
            "language": language,
        }
        return self._request("POST", "/feedback", json=_drop_none(body))

    def preview(self, url: str) -> dict:
        """Title, description and favicon of a page cited as a source."""
        return self._request("GET", "/documents/preview", params={"url": url})

    def create_alert(self, email: str, query: str, category: str | None = None) -> dict:
        """Get the new public documents on a topic every morning by e-mail.
        A confirmation link is sent to the address first."""
        body = _drop_none({"email": email, "query": query, "category": category})
        return self._request("POST", "/alerts", json=body)

    def register_key(self, email: str, name: str, use_case: str | None = None) -> dict:
        """Request a free API key. The plain-text key is returned once — save it immediately."""
        body = {"email": email, "name": name}
        if use_case is not None:
            body["use_case"] = use_case
        return self._request("POST", "/auth/register", json=body)

    def me(self) -> dict:
        """Current API key info and usage."""
        return self._request("GET", "/auth/me")

    def usage(self, days: int | None = None) -> dict:
        """Daily usage of the current API key."""
        return self._request("GET", "/auth/usage", params=_drop_none({"days": days}))

    def rotate_key(self) -> dict:
        """Replace the current API key with a new one (returned once). The old key
        stops working; the client switches to the new key."""
        result = self._request("POST", "/auth/keys/rotate")
        if result.get("api_key"):
            self.api_key = result["api_key"]
            self._client.headers["X-API-Key"] = self.api_key
        return result

    def plans(self) -> dict:
        """Paid plans on sale (price in FCFA per month, daily quota)."""
        return self._request("GET", "/billing/plans")

    def checkout(self, plan: str, phone: str, network: str, months: int = 1) -> dict:
        """Pay a plan by mobile money (network: "FLOOZ" or "TMONEY").
        Confirm the payment on the phone; then follow it with `payment()`."""
        body = {"plan": plan, "phone": phone, "network": network.upper(), "months": months}
        return self._request("POST", "/billing/checkout", json=body)

    def payments(self) -> dict:
        """Payments made with the current API key."""
        return self._request("GET", "/billing/payments")

    def payment(self, identifier: str) -> dict:
        """Status of one payment."""
        return self._request("GET", f"/billing/payments/{identifier}")

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> TogoLM:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

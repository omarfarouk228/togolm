const DEFAULT_BASE_URL = "https://api.togolm.com/v1";

export class TogoLMError extends Error {
  constructor(message, status, body) {
    super(message);
    this.name = "TogoLMError";
    this.status = status;
    this.body = body;
  }
}

/** Bytes (Uint8Array, ArrayBuffer or Node Buffer) to the API's base64 attachment. */
function attachment({ data, mimeType }) {
  const bytes = data instanceof Uint8Array ? data : new Uint8Array(data);
  let binary = "";
  for (let i = 0; i < bytes.length; i += 0x8000) binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return { mime_type: mimeType, data: btoa(binary) };
}

function queryBody({ question, category, language, maxTokens, history, image, spoken }) {
  return {
    question,
    category,
    language,
    max_tokens: maxTokens,
    history,
    image: image && attachment(image),
    spoken,
  };
}

export class TogoLM {
  /**
   * @param {{ apiKey?: string, baseUrl?: string }} [options]
   */
  constructor({ apiKey, baseUrl = DEFAULT_BASE_URL } = {}) {
    this.apiKey = apiKey;
    this.baseUrl = baseUrl.replace(/\/$/, "");
  }

  _headers(extra = {}) {
    const headers = { "Content-Type": "application/json", ...extra };
    if (this.apiKey) headers["X-API-Key"] = this.apiKey;
    return headers;
  }

  _url(path, params) {
    const url = new URL(this.baseUrl + path);
    for (const [key, value] of Object.entries(params ?? {})) {
      if (value !== undefined && value !== null) url.searchParams.set(key, value);
    }
    return url;
  }

  async _fetch(method, path, { params, body } = {}) {
    const res = await fetch(this._url(path, params), {
      method,
      headers: this._headers(),
      body: body ? JSON.stringify(body) : undefined,
    });
    if (!res.ok) {
      const text = await res.text().catch(() => "");
      throw new TogoLMError(`TogoLM API error: ${res.status}`, res.status, text);
    }
    return res;
  }

  async _request(method, path, { params, body } = {}) {
    return (await this._fetch(method, path, { params, body })).json();
  }


  /**
   * RAG query, full (non-streamed) response.
   * `history` is a list of {role: "user"|"assistant", content: string}, oldest
   * first, for multi-turn conversations (max 60 messages).
   * `spoken: true` asks for a short answer without formatting, to be read aloud.
   */
  query(params) {
    return this._request("POST", "/query", { body: queryBody(params) });
  }

  /**
   * RAG query streamed via SSE. Yields `{type, ...}` events:
   * "status" | "thinking" | "chunk" | "sources" | "error". Ignore the types you
   * do not know: new ones may be added.
   * `history` is a list of {role: "user"|"assistant", content: string}, oldest
   * first, for multi-turn conversations (max 60 messages).
   * @returns {AsyncGenerator<object>}
   */
  async *queryStream(params) {
    const res = await fetch(`${this.baseUrl}/query/stream`, {
      method: "POST",
      headers: this._headers(),
      body: JSON.stringify(queryBody(params)),
    });
    if (!res.ok || !res.body) {
      const text = await res.text().catch(() => "");
      throw new TogoLMError(`TogoLM API error: ${res.status}`, res.status, text);
    }

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });

      const lines = buffer.split("\n");
      buffer = lines.pop() ?? "";

      for (const line of lines) {
        if (!line.startsWith("data: ")) continue;
        const payload = line.slice(6);
        if (payload === "[DONE]") return;
        yield JSON.parse(payload);
      }
    }
  }

  /** Generate an embedding vector for a text. */
  embed(text) {
    return this._request("POST", "/embed", { body: { text } });
  }

  /** Full-text search over the corpus. */
  search(q, { category, source, limit } = {}) {
    return this._request("GET", "/search", { params: { q, category, source, limit } });
  }

  /** List available corpus categories. */
  categories() {
    return this._request("GET", "/categories");
  }

  /** Public corpus statistics. */
  stats() {
    return this._request("GET", "/stats");
  }

  /** Paginated document list. */
  documents({ page, pageSize, category, source, language } = {}) {
    return this._request("GET", "/documents", {
      params: { page, page_size: pageSize, category, source, language },
    });
  }

  /** Document detail, including chunks. */
  document(id) {
    return this._request("GET", `/documents/${id}`);
  }

  /** Most recently added documents. */
  recentDocuments({ limit } = {}) {
    return this._request("GET", "/documents/recent", { params: { limit } });
  }

  /** Step-by-step administrative procedures (documents to bring, cost, office). */
  procedures({ q, limit, offset } = {}) {
    return this._request("GET", "/procedures", { params: { q, limit, offset } });
  }

  /** One procedure card. */
  procedure(id) {
    return this._request("GET", `/procedures/${id}`);
  }

  /**
   * Read a text aloud: MP3 bytes. Languages: fr, en, ee (Ewe), kbp (Kabiye).
   * `part` 0 returns a short first part (ready sooner) and 1 the rest, which is
   * null when there is none. Without `part`, the whole text is read.
   * @returns {Promise<Uint8Array | null>}
   */
  async speech({ text, language = "fr", part }) {
    const res = await this._fetch("POST", "/speech", { body: { text, language, part } });
    if (res.status === 204) return null;
    return new Uint8Array(await res.arrayBuffer());
  }

  /**
   * Transcribe a short voice recording (fr, en, ee, kbp). `audio` is bytes.
   * `translate: false` skips the French translation: the text comes sooner.
   */
  transcribe({ audio, mimeType = "audio/mpeg", language = "fr", translate }) {
    return this._request("POST", "/transcribe", {
      body: { audio: attachment({ data: audio, mimeType }), language, translate },
    });
  }

  /**
   * Report a wrong answer to the TogoLM team. `category` is "incorrect",
   * "broken_source", "harmful" or "other".
   */
  feedback({ category, question, answer, comment, sources, language }) {
    return this._request("POST", "/feedback", {
      body: { category, question, answer, comment, sources, language },
    });
  }

  /** Title, description and favicon of a page cited as a source. */
  preview(url) {
    return this._request("GET", "/documents/preview", { params: { url } });
  }

  /** Get the new public documents on a topic every morning by e-mail (confirmation link sent first). */
  createAlert({ email, query, category }) {
    return this._request("POST", "/alerts", { body: { email, query, category } });
  }

  /** Request a free API key. The plain-text key is returned once — save it immediately. */
  registerKey({ email, name, useCase }) {
    return this._request("POST", "/auth/register", {
      body: { email, name, use_case: useCase },
    });
  }

  /** Current API key info and usage. */
  me() {
    return this._request("GET", "/auth/me");
  }

  /** Daily usage of the current API key. */
  usage({ days } = {}) {
    return this._request("GET", "/auth/usage", { params: { days } });
  }

  /** Replace the current API key with a new one (returned once); the client switches to it. */
  async rotateKey() {
    const result = await this._request("POST", "/auth/keys/rotate");
    if (result.api_key) this.apiKey = result.api_key;
    return result;
  }

  /** Paid plans on sale (price in FCFA per month, daily quota). */
  plans() {
    return this._request("GET", "/billing/plans");
  }

  /** Pay a plan by mobile money (network "FLOOZ" or "TMONEY"); confirm on the phone, then follow it with payment(). */
  checkout({ plan, phone, network, months = 1 }) {
    return this._request("POST", "/billing/checkout", {
      body: { plan, phone, network: network.toUpperCase(), months },
    });
  }

  /** Payments made with the current API key. */
  payments() {
    return this._request("GET", "/billing/payments");
  }

  /** Status of one payment. */
  payment(identifier) {
    return this._request("GET", `/billing/payments/${identifier}`);
  }
}

export default TogoLM;

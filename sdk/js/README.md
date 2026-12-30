# @togolm/sdk

Minimal JavaScript/TypeScript client for the [TogoLM API](https://github.com/omarfarouk228/togolm/blob/main/docs/api-reference.md).

Requires Node.js 18+ (native `fetch`) or any environment with a global `fetch`. Ships its own TypeScript types — no `@types` package needed.

## Install

```bash
npm install @togolm/sdk
```

## Get an API key

```js
import { TogoLM } from "@togolm/sdk";

const client = new TogoLM(); // no key needed for this call
const { api_key } = await client.registerKey({ email: "you@example.com", name: "Your Name" });
// shown once — save it
```

You can also call `client.query(...)` without a key — public access is rate-limited (see [rate limits](https://github.com/omarfarouk228/togolm/blob/main/docs/api-reference.md#rate-limits)).

## Usage

```js
import { TogoLM } from "@togolm/sdk";

const client = new TogoLM({ apiKey: process.env.TOGOLM_API_KEY });

const { answer, sources } = await client.query({
  question: "Comment créer une entreprise au Togo ?",
});
console.log(answer, sources);
```

### Streaming

```js
for await (const event of client.queryStream({ question: "..." })) {
  if (event.type === "chunk") process.stdout.write(event.text);
  if (event.type === "sources") console.log("Sources:", event.sources);
}
```

### Multi-turn conversations

```js
let history = [];
for (const question of ["Comment créer une entreprise au Togo ?", "Et pour les impôts ?"]) {
  const { answer } = await client.query({ question, history });
  history.push({ role: "user", content: question });
  history.push({ role: "assistant", content: answer });
}
```

`history` is capped at 60 messages server-side; oldest first. `maxTokens` (default 3000, 50–4096) caps the generated answer length.

### Local development

Point at a local API instead of production:

```js
const client = new TogoLM({ baseUrl: "http://localhost:8000/v1" });
```

### Error handling

Non-2xx responses throw `TogoLMError` (`status` and `body` fields):

```js
import { TogoLM, TogoLMError } from "@togolm/sdk";

try {
  await client.query({ question: "..." });
} catch (err) {
  if (err instanceof TogoLMError) {
    console.error(err.status, err.body);
  }
}
```

### Spoken answers

```js
const { answer } = await client.query({ question: "Comment payer le casier judiciaire au Togo ?", language: "ee" });
const mp3 = await client.speech({ text: answer, language: "ee" }); // Ewe and Kabiye voices skip digits
```

### Voice conversation

A spoken question counts as one query: `transcribe` and `speech` have their own allowance.

```js
const { text } = await client.transcribe({ audio, mimeType: "audio/webm", translate: false });
const { answer } = await client.query({ question: text, history, spoken: true }); // 2 to 4 plain sentences
const mp3 = await client.speech({ text: answer });
```

### Photo of a document

```js
import { readFile } from "node:fs/promises";

const image = { data: await readFile("avis.jpg"), mimeType: "image/jpeg" };
const { answer } = await client.query({ question: "Que dois-je payer, et avant quand ?", image });
```

## All methods

| Method | Description |
|--------|-------------|
| `query({ question, category?, language?, maxTokens?, history?, image?, spoken? })` | RAG query, full response (`image` = `{ data, mimeType }`; may include a `procedure` card) |
| `queryStream({ ...same as query })` | RAG query, SSE stream (async generator) |
| `embed(text)` | Generate an embedding vector |
| `search(q, { category?, source?, limit? })` | Full-text search over the corpus |
| `categories()` | List available corpus categories |
| `stats()` | Public corpus statistics |
| `documents({ page?, pageSize?, category?, source?, language? })` | Paginated document list |
| `document(id)` | Document detail, including chunks |
| `recentDocuments({ limit? })` | Most recently added documents |
| `procedures({ q?, limit?, offset? })` / `procedure(id)` | Step-by-step administrative procedures |
| `speech({ text, language?, part? })` | Read a text aloud, MP3 bytes (`fr`, `en`, `ee`, `kbp`) |
| `transcribe({ audio, mimeType?, language?, translate? })` | Transcribe a voice recording (`translate: false`: no French translation, sooner) |
| `feedback({ category, question, answer, comment?, sources?, language? })` | Report a wrong answer |
| `preview(url)` | Title, description and favicon of a cited page |
| `createAlert({ email, query, category? })` | Morning e-mail alert on a topic (confirmation link first) |
| `registerKey({ email, name, useCase? })` | Request a free API key |
| `me()` | Current API key info and usage |
| `usage({ days? })` | Daily usage of the current key |
| `rotateKey()` | Replace the current key (the client switches to the new one) |
| `plans()` | Paid plans on sale (FCFA per month, daily quota) |
| `checkout({ plan, phone, network, months? })` | Pay a plan by Flooz or TMoney |
| `payments()` / `payment(identifier)` | Payments of the current key |

Full request/response shapes: [API reference](https://github.com/omarfarouk228/togolm/blob/main/docs/api-reference.md).

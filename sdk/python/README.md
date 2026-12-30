# togolm

Minimal Python client for the [TogoLM API](https://github.com/omarfarouk228/togolm/blob/main/docs/api-reference.md).

Requires Python 3.9+. Built on [httpx](https://www.python-httpx.org/).

## Install

```bash
pip install togolm
```

## Get an API key

```python
from togolm import TogoLM

client = TogoLM()  # no key needed for this call
result = client.register_key(email="you@example.com", name="Your Name")
api_key = result["api_key"]  # shown once — save it
```

You can also call `client.query(...)` without a key — public access is rate-limited (see [rate limits](https://github.com/omarfarouk228/togolm/blob/main/docs/api-reference.md#rate-limits)).

## Usage

```python
from togolm import TogoLM

client = TogoLM(api_key="your_api_key")

result = client.query("Comment créer une entreprise au Togo ?")
print(result["answer"], result["sources"])
```

### Streaming

```python
for event in client.query_stream("Comment créer une entreprise au Togo ?"):
    if event["type"] == "chunk":
        print(event["text"], end="")
    if event["type"] == "sources":
        print("Sources:", event["sources"])
```

### Multi-turn conversations

```python
history = []
for question in ["Comment créer une entreprise au Togo ?", "Et pour les impôts ?"]:
    result = client.query(question, history=history)
    history.append({"role": "user", "content": question})
    history.append({"role": "assistant", "content": result["answer"]})
```

`history` is capped at 60 messages server-side; oldest first. `max_tokens` (default 3000, 50–4096) caps the generated answer length.

### Local development

Point at a local API instead of production:

```python
client = TogoLM(base_url="http://localhost:8000/v1")
```

### Error handling

Non-2xx responses raise `TogoLMError` (`status` and `body` attributes):

```python
from togolm import TogoLM, TogoLMError

try:
    client.query("...")
except TogoLMError as err:
    print(err.status, err.body)
```

### Spoken answers

```python
answer = client.query("Comment payer le casier judiciaire au Togo ?", language="ee")["answer"]
mp3 = client.speech(answer, language="ee")  # Ewe and Kabiye voices skip digits
open("reponse.mp3", "wb").write(mp3)
```

### Voice conversation

A spoken question counts as one query: `transcribe` and `speech` have their own allowance.

```python
text = client.transcribe(audio, "audio/webm", translate=False)["text"]
answer = client.query(text, history=history, spoken=True)["answer"]  # 2 to 4 plain sentences
mp3 = client.speech(answer)
```

### Photo of a document

```python
with open("avis.jpg", "rb") as photo:
    image = (photo.read(), "image/jpeg")
client.query("Que dois-je payer, et avant quand ?", image=image)
```

### Timeout

Answers can take 10 to 30 s; the default timeout is 120 s: `TogoLM(timeout=60)` to change it.

### Context manager

`TogoLM` holds an `httpx.Client`; use it as a context manager to close it automatically:

```python
with TogoLM(api_key="your_api_key") as client:
    result = client.query("...")
```

## All methods

| Method | Description |
|--------|-------------|
| `query(question, category=None, language=None, max_tokens=None, history=None, image=None, spoken=False)` | RAG query, full response (`image` = `(bytes, mime_type)`; may include a `procedure` card) |
| `query_stream(...)`, same arguments as `query` | RAG query, SSE stream (generator) |
| `embed(text)` | Generate an embedding vector |
| `search(q, category=None, source=None, limit=None)` | Full-text search over the corpus |
| `categories()` | List available corpus categories |
| `stats()` | Public corpus statistics |
| `documents(page=None, page_size=None, category=None, source=None, language=None)` | Paginated document list |
| `document(doc_id)` | Document detail, including chunks |
| `recent_documents(limit=None)` | Most recently added documents |
| `procedures(q=None, limit=None, offset=None)` / `procedure(id)` | Step-by-step administrative procedures |
| `speech(text, language="fr", part=None)` | Read a text aloud, MP3 bytes (`fr`, `en`, `ee`, `kbp`) |
| `transcribe(audio, mime_type="audio/mpeg", language="fr", translate=True)` | Transcribe a voice recording (`translate=False`: no French translation, sooner) |
| `feedback(category, question, answer, comment=None, sources=None, language=None)` | Report a wrong answer |
| `preview(url)` | Title, description and favicon of a cited page |
| `create_alert(email, query, category=None)` | Morning e-mail alert on a topic (confirmation link first) |
| `register_key(email, name, use_case=None)` | Request a free API key |
| `me()` | Current API key info and usage |
| `usage(days=None)` | Daily usage of the current key |
| `rotate_key()` | Replace the current key (the client switches to the new one) |
| `plans()` | Paid plans on sale (FCFA per month, daily quota) |
| `checkout(plan, phone, network, months=1)` | Pay a plan by Flooz or TMoney |
| `payments()` / `payment(identifier)` | Payments of the current key |
| `close()` | Close the underlying HTTP client |

Full request/response shapes: [API reference](https://github.com/omarfarouk228/togolm/blob/main/docs/api-reference.md).

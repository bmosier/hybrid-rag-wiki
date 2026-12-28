# Models — plugging one in

The platform commits to an interface, not a model, and is useful with none:
retrieval, ranking, lifecycle, the graph and the pages are deterministic.
Models add dense retrieval (on by default, in-process), reranking and
generated answers (both off until you bind them).

## The roles

| role | config key | default | without it |
|---|---|---|---|
| embed | `models.spaces[]` | `bge-small-en-v1.5` (MIT, 384d), in-process via fastembed, baked into the image | lexical + literal + entities |
| rerank | `models.rerank` | none | fusion order stands |
| chat | `models.chat` | none | the extractive answer: the entity card and the top live passages, cited |

Providers: `openai` (any server speaking the OpenAI HTTP API), `fastembed`
(in-process ONNX), `hash` (tests only), `none`.

## Plugging in a chat model

Any OpenAI-compatible server works: llama.cpp's `llama-server` (MIT), Ollama
(MIT), vLLM (Apache-2.0), LocalAI (MIT). On this CPU (i7-10710U, 3 cores under
cpulimit), a 3–4B model at 4-bit quantisation is the practical size: expect
~20–60 tokens/s of prompt processing and ~6–12 tokens/s of generation. That is
why the context is capped at ~1,500 source tokens and six sources, and why
answers stream.

The bundled route is the `llm` compose profile (llama.cpp):

```bash
# on CT 108
cd /opt/zara/models && curl -LO <a GGUF you have chosen, e.g. a 4B instruct at Q4_K_M>
cd /opt/zara && LLM_GGUF=<file>.gguf docker compose --profile llm up -d llm
```

then in `/opt/zara/zara.yaml`:

```yaml
models:
  chat:
    provider: openai
    base_url: http://llm:8081/v1
    model: local                  # llama.cpp ignores it; recorded in every llm_call row
    context_tokens: 8192
    max_output_tokens: 400
    temperature: 0.1
    concurrency: 1
    extra_body: { cache_prompt: true }     # llama.cpp reuses the system-prompt prefill
```

and `docker compose restart api worker worker-cpu`, then `zara models probe`.
Reasoning models (Qwen3 and friends) stream their thinking separately; it is
dropped, and `chat_template_kwargs: {enable_thinking: false}` in `extra_body`
turns it off on servers that support it.

Check the model's licence before you pull it — the house rule is FOSS,
permissive preferred, licence named.

## Adding an embedding space

A different model is a **new space** — vectors are only comparable within one.

```yaml
models:
  spaces:
    - id: bge-small-en-v1.5    # keep the current one
      …
    - id: nomic-embed-text-v1.5
      provider: fastembed       # or openai + base_url for a server
      model: nomic-ai/nomic-embed-text-v1.5   # Apache-2.0, 768d
      dims: 768
      query_prefix: "search_query: "
      doc_prefix: "search_document: "
```

Restart; the hourly sweep (or `zara embed --space nomic-embed-text-v1.5`)
fills it while `bge-small` keeps serving. Then:

```bash
zara eval --space nomic-embed-text-v1.5 --split dev
zara eval --space nomic-embed-text-v1.5 --split holdout   # only when you mean to switch
zara spaces activate nomic-embed-text-v1.5
```

Rollback is `zara spaces activate bge-small-en-v1.5`; its vectors are still
there. Candidates worth evaluating, all shipped by fastembed: `BAAI/bge-base-en-v1.5`
(MIT, 768d), `snowflake/snowflake-arctic-embed-m` (Apache-2.0, 768d),
`nomic-ai/nomic-embed-text-v1.5` (Apache-2.0, 768d, 8k context).

## A reranker

```yaml
models:
  rerank:
    provider: fastembed
    model: Xenova/ms-marco-MiniLM-L-6-v2      # Apache-2.0, 80 MB
```

or `jinaai/jina-reranker-v1-turbo-en` (Apache-2.0). **Not**
`jina-reranker-v2-base-multilingual`: CC-BY-NC-4.0, not a FOSS licence. A
server works too (`provider: openai`, a Cohere/Jina-shaped `/rerank`; `flavor:
tei` for Hugging Face TEI's shape). The reranker's logits become
probabilities and its *order* is fused with the first stage (w=2 vs 1) rather
than replacing it. Measure it: `zara eval` with and without `--no-rerank`.

## What every call leaves behind

A `ledger.llm_call` row (role, provider, model, prompt template hash, tokens,
latency, outcome) and, for chat and rerank, a `zara.llm.call.completed` event.
Prompt templates are versioned files in `zara/llm/prompts/`; "the answers got
worse on Tuesday" is answered by a template hash or a model name, not argued
about.

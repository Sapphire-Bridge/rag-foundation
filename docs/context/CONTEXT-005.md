RAG Codebase Context 005 — Benchmark Runner (scripts/benchmark)

Scope (files covered)
- scripts/benchmark/run_benchmark.py — CLI: auth → prepare stores → chat SSE → metrics/output
- scripts/benchmark/stores.py — Uploads missing docs and proves what each store contains
- scripts/benchmark/metrics.py — EM/F1 normalization, refusal classes, citation resolution, mean/p95 helpers
- scripts/benchmark/benchmarks.yml — Benchmark definitions (store display_name/id, questions path, docs path/per-store docs, concurrency/max_questions/model)
- scripts/benchmark/datasets/sample/* — Sample questions JSONL (with gold docs) and the three fictional documents they refer to
- scripts/benchmark/README.md — Usage/args overview

Behavior & Flow
- Auth: uses `/api/auth/token` (dev) when only email is supplied; `/api/auth/login` when password is provided; or accepts `--token`. All requests include `X-Requested-With`.
- Store: `find_store` lists `/api/stores` and matches `display_name`; creates via `POST /api/stores` if missing, except with `--skip-upload`. Optional `store_id` pins reuse.
- Uploads: all stores used by the questions are prepared once, before the first question. Each must hold exactly the files under `docs_path` (or `docs_path_per_store`), all DONE and with the same SHA-256 as `content_sha256` in `GET /api/documents/store/{id}`; missing files are uploaded with their relative path as display name, anything else ends the run as invalid. All names of one store are resolved first; different or missing paths for it are an error. The local files are read again right before the first question; a changed folder is an error. An ERROR document counts as absent only if `indexing_unsettled` is false, otherwise the run is invalid. After the questions the stores are listed again, and any change makes the run invalid. MIME guessed (`.pdf` → application/pdf else text/plain). Enforces `--max-upload-mb`, polls `/api/upload/op-status/{op_id}` every 2s (timeout 300s; HTTP errors there use the normal retry limits).
- Chat: Streams SSE to `/api/chat` with `{question, storeIds:[id], model?}`; skips keepalives, concatenates `text-delta` chunks, collects `source-document` events as citations. Events end with a blank line, `data` lines of one event are joined. Only `finish` followed by `[DONE]` is status `ok`. Model precedence: `--model`, question, config, backend default; the effective model comes from the finish frame.
- Concurrency: ThreadPoolExecutor sized by `concurrency` (default 3). HTTP 429/500/502/503 are tried up to 3 times, following `Retry-After` within `--retry-budget`; errors after the stream has begun are final. Statuses: `http_error_<code>`, `timeout`, `connection_error`, `incomplete_stream`, `sse_error_<code>`, `sse_parse_error`, `sse_order_error`, `finish_<reason>`.

Metrics & Scoring
- EM/F1: `_normalize` lowercases, strips non-alnum, drops articles; compares against gold + aliases. Empty/None gold yields (0,0).
- Refusal: English phrases per clause, anything else beside them is doubtful → `refusal`, `unclear` or `answer`; only `refusal` scores. `refusal_ok` only computed when `unanswerable` or gold empty.
- Citation hit: a citation counts only if `doc_id`/`uri`/`filename`/`title` together leave exactly one document of the queried store and it is in `gold_docs` (or `supporting_docs[].doc_id`). `sourceId` is a position and ignored; `sourceType: web` never counts; a field in `shortened` must still fit only one document (`shortened_reference` otherwise); without `storeId` the citation is marked `store_confirmed: false`. Returns 1/0/None (None when no gold docs); `document_recall` is the share of gold documents cited.
- Aggregates: each metric with its own denominator, see the table in scripts/benchmark/README.md. Error rows score 0 and stay in the denominators.

Data Formats
- benchmarks.yml entry: `display_name`, optional `store_id`, `questions` (JSONL), optional `docs_path`, optional `docs_path_per_store` map, `skip_upload`, `concurrency`, `max_questions`, optional `model`, `description`. `top_k` and `language` are ignored and reported as such.
- Questions JSONL fields: `id` (optional), `question` (required), `answer` (gold; empty/None → unanswerable), `aliases` (optional), `gold_docs` or `supporting_docs[{doc_id,span_start,span_end}]` for recall checks, optional `store` override, `unanswerable` (bool), `domain/difficulty/context_doc/expected_behavior` metadata, optional `model`.

Outputs
- `results.jsonl`: per-question row (run_id, bench, store, id, question, gold/pred, em/f1, refusal_ok/refusal_class, citation_hit/document_recall, citations with resolution, latency/total/wait ms, attempts, status, model_requested/model, metadata).
- `results.csv`: tabular subset for quick review.
- `summary.json`: run_id, status (`running`, `completed`, `completed_with_errors`, `invalid`, `unverified`), `valid`, `errors`, metrics and counts. `main` writes an invalid summary before it reads the config, so a failed start never leaves old results. If the command line itself is wrong, that happens only if it is certain which folder was meant. Without `docs_path` a run is `unverified`: `valid` is false and the metrics are only under `diagnostics`. Exit codes 0/1/2.
- Default output dir: `artifacts/benchmarks/<bench>/` unless `--out-dir` set.

CLI Usage
- Install deps: `pip install httpx pyyaml`
- Run: `python -m scripts.benchmark.run_benchmark --bench sample --email you@example.com --base-url http://localhost:8000/api`
- Or: `python -m scripts.benchmark.run_benchmark --bench sample --token $JWT`
- Flags: `--limit` question cap; `--timeout` seconds for a whole chat attempt or the login (default 60); `--retry-budget` (default 150); `--skip-upload`; `--max-upload-mb`; `--model` override all questions; `--config` to point at custom benchmarks.yml.

Notes / Caveats
- The SSE parser stops at the first problem; text received before it is kept in the row.
- Uses httpx: asynchronous for chat and login, so that one limit covers the whole attempt, synchronous for everything else. With the default limit of 10 chats per minute, larger runs wait for the next window.
- After changing a sample document, read it against all eight questions; a test pins the checksums.

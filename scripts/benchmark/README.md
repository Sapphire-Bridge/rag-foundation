# Benchmark Runner

Run repeatable RAG benchmarks against the existing API:

```bash
pip install httpx pyyaml

# Dev auth (uses /api/auth/token)
python -m scripts.benchmark.run_benchmark --bench sample --email you@example.com

# Or with an existing bearer token
python -m scripts.benchmark.run_benchmark --bench sample --token YOUR_JWT
```

Config lives in `benchmarks.yml`; each entry points to a JSONL questions file and optional docs directory (PDFs). Add your PDFs under `docs_path` (or skip to reuse an existing indexed store).

Outputs land in `artifacts/benchmarks/<bench>/`: `results.jsonl`, `results.csv`, `summary.json`. Metrics include EM/F1, refusal handling for empty golds, citation recall (when gold_docs are provided), and latency.

The `sample` benchmark is self-contained: three fictional insurance documents under `datasets/sample/docs`, six answerable and two unanswerable questions. It needs a running backend, worker and Redis, and `ALLOW_DEV_LOGIN=true` for `--email` without a password.

**Mock mode checks the pipeline, not answer quality.** With `GEMINI_MOCK_MODE=true` the backend echoes the question and always cites "Mock Document", so `citation_hit_rate` and `refusal_rate` are 0 by design. Look at `error_rate` there, and use a real Gemini key for quality scores.

Finished uploads are remembered in `<docs_path>/.uploads.<store>.done`. Delete that file after resetting the database, otherwise the run skips the uploads and queries an empty store.

The backend allows 10 chat requests per user and minute by default. The runner retries a 429 only twice within about 6 seconds, so raise `CHAT_RATE_LIMIT_PER_MINUTE` on the backend for larger question sets; otherwise rows end up as `http_error_429`.

Args (common):
- `--bench` benchmark key from benchmarks.yml (default: sample)
- `--base-url` API root (default: http://localhost:8000/api)
- `--email` / `--password` for login, or `--token` to skip login
- `--out-dir` override output directory
- `--limit` cap number of questions
- `--timeout` per-request timeout seconds
- `--skip-upload` reuse existing indexed docs (skip uploading docs_path)
- `--max-upload-mb` max file size to upload (default 25)
- `--model` override model for all questions

Config tips:
- `benchmarks.yml` supports `display_name`, optional `store_id` (reuse an existing store), `docs_path` (files to upload; cached with .uploads.<store>.done), `docs_path_per_store` mapping for multi-store runs, `skip_upload`, `concurrency`, `top_k`, `language`, `max_questions`, optional `model`.
- Question JSONL supports `answer`, `aliases`, `unanswerable` (bool), `domain`, `difficulty`, `context_doc`, `expected_behavior`, `gold_docs`/`supporting_docs` (maps doc_id to recall), optional `store` to route a question to a specific store (name or numeric ID), optional `model` per question.

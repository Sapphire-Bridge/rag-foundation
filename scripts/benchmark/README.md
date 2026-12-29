# Benchmark Runner

Run repeatable RAG benchmarks against the existing API:

```bash
pip install httpx pyyaml

# Dev auth (uses /api/auth/token)
python -m scripts.benchmark.run_benchmark --bench sample --email you@example.com

# Or with an existing bearer token
python -m scripts.benchmark.run_benchmark --bench sample --token YOUR_JWT
```

Config lives in `benchmarks.yml`; each entry points to a JSONL questions file and an optional docs directory.

The `sample` benchmark is self-contained: three fictional insurance documents under `datasets/sample/docs`, six answerable and two unanswerable questions. It needs a running backend, worker and Redis, and `ALLOW_DEV_LOGIN=true` for `--email` without a password.

**Mock mode checks the pipeline, not answer quality.** With `GEMINI_MOCK_MODE=true` the backend echoes the question and always cites "Mock Document", so `citation_hit_rate` and `refusal_rate` are 0 by design. Look at `error_rate` there, and use a real Gemini key for quality scores.

## Which runs count

Before the first question, the runner checks every store the questions use. It must hold exactly the files under `docs_path`, all with status `DONE` and with the same content. The proof is `content_sha256`, the checksum the backend takes of the bytes it receives. Right before the first question the local files are read a second time, so a folder that changes in the meantime is noticed. Files are matched by their path relative to `docs_path`, which is also the display name in the store. Hidden files and folders are ignored.

- Missing files are uploaded, for example after a database reset or with another user.
- A changed file, an additional or duplicate document, a document that is not indexed, or a document of unknown content ends the run as invalid. The runner never deletes anything: remove the document in the app, or use a new `display_name`. Documents uploaded before the backend stored checksums (migration 0017) have none, so their content is unknown.
- A failed upload is ignored and can be repeated if it is certain that the provider did not index it. Otherwise, for example after a timeout, it is an `unsettled_document` and the run is invalid. Use a new store then: deleting the document in the app removes it from the list, but maybe not from the index. Failed uploads from before migration 0018 count as unsettled.
- After the last question the stores are checked again. If a document was added, replaced or removed in the meantime, the run is invalid with `store_changed`, or with `unsettled_document` for a failed upload that may be in the index (one that was added and removed again between the two checks is not noticed) and its metrics are only under `diagnostics`.
- One store can have several names: the main one, its display name and its ID. All paths that `docs_path` and `docs_path_per_store` give for it are put together before anything is uploaded, also those under a name that no question uses, for example because of `--limit`. Two different ones, or one that does not exist, are an error.
- `--skip-upload` uploads nothing, but the same check applies.
- Without `docs_path`, or with an empty one, nothing proves what a store contains. The questions still run, but only for diagnosis: `status` is `unverified`, `valid` is `false`, and the metrics are under `diagnostics`. Do not use them for comparisons. One such store is enough to make the whole run unverified; `content_verified` in each row shows which questions are affected.

The runner writes nothing into `docs_path`. Files named `.uploads.<store>.done` are from older versions and can be deleted.

| Exit code | `status` in `summary.json` | Meaning |
| --- | --- | --- |
| 0 | `completed` | Every question got a complete answer |
| 1 | `completed_with_errors` | Some rows have an error status |
| 2 | `invalid` | No quality metrics; reasons are in `errors`. This includes a failed start: arguments, configuration, unknown benchmark, login |
| 2 | `unverified` | A store has no `docs_path`; metrics only under `diagnostics` |

Old results are removed at the start. While `summary.json` says `running`, or after an aborted run, `valid` is `false`. A wrong command line also replaces them, but only if it is certain which folder was meant. With a help option anywhere, `--out-dir` without a value, a value that belongs to no option or an unknown option such as `--output-dir`, no file changes.

## Outputs

`results.jsonl`, `results.csv` and `summary.json` land in `artifacts/benchmarks/<bench>/`. Rows with a status other than `ok` score 0 in every metric that applies to them and stay in the denominators.

| Metric | Denominator |
| --- | --- |
| `em`, `f1` | answerable questions (`answerable_count`) |
| `em_all_questions`, `f1_all_questions` | all questions; an unanswerable one always scores 0 |
| `refusal_rate` | unanswerable questions (`unanswerable_count`) |
| `citation_hit_rate`, `document_recall` | questions with gold documents (`gold_docs_count`) |
| `avg_latency_ms`, `p95_latency_ms` | complete answers, last attempt only |
| `avg_total_ms`, `p95_total_ms` | all questions, including failed attempts and waits |

**Citations.** A citation counts only if it names exactly one document of the queried store. `doc_id`, `uri`, `filename` and `title` must agree; `sourceId` is only a position. A title counts as a file name if it has a document extension; free text such as "Section A.B" is ignored next to another reference. With `alpha/policy.md` and `beta/policy.md` in the store, the title "policy" is no hit. Each citation in `results.jsonl` has a `resolution`: `resolved`, `ambiguous`, `contradictory`, `unknown_document`, `foreign_store`, `web_source`, `shortened_reference` or `no_reference`. The backend leaves internal folders out and lists such fields in `shortened`. What is left of them must fit only one document of the store; otherwise the citation is a `shortened_reference` and counts as no hit. The same applies with `titleReplaced`: the title comes from the URI, because the original one may name another document but cannot be shown. The backend sends `storeId` only if the provider names the store. Each question queries one store, so a citation without it still counts if it names a document there, but `store_confirmed` is `false` and `citation_store_unconfirmed_count` counts it. `citation_hit` needs one of the gold documents, `document_recall` is the share of them.

**Refusals** are recognized by English phrases. Every clause must say that the answer is missing, or be an apology, an introduction ("Based on the insurance documents") or a next step ("Please contact HR"). An introduction with a statement of its own ("In practice they earn more") is none. A refusal next to anything else, such as another statement, a number, a reason ("because", "why") or a hedge ("cannot answer definitively"), is `unclear`: it scores 0 and is counted in `refusal_unclear_count`, so check those rows by hand. The rules prefer `unclear` to a wrong refusal, so longer lists ("the price, the start date and the owner") can end there too.

**Complete answers.** A row is `ok` only if the stream ends with `finish` and then `[DONE]`, each closed by a blank line. A damaged event is `sse_parse_error`. Other statuses include `incomplete_stream`, `sse_error_<code>`, `sse_parse_error`, `timeout` and `http_error_<code>`. Text and citations received so far are kept. Once the outcome is known, a connection that closes slowly does not change it.

## Retries and rate limits

HTTP 429, 500, 502 and 503 are tried up to three times. The runner follows `Retry-After` but waits at most `--retry-budget` seconds per request. This also applies to asking for the status of an upload; waiting for the index itself is no retry and ends after 300 seconds. Errors after a stream has begun are never retried, because the backend may already have produced an answer.

The backend allows 10 chat requests per user and minute by default. The runner waits for the next window, so larger question sets are slow; raise `CHAT_RATE_LIMIT_PER_MINUTE` on the backend to speed them up. Access tokens expire after 15 minutes by default, and later rows then end as `http_error_401`.

## Args

- `--bench` benchmark key from benchmarks.yml (default: sample)
- `--config` path to another benchmarks.yml
- `--base-url` API root (default: http://localhost:8000/api)
- `--email` / `--password` for login, or `--token` to skip login
- `--out-dir` override output directory
- `--limit` cap number of questions
- `--timeout` seconds for a whole chat attempt or the login, from connecting to the last byte (default 60). Waits between attempts are limited by `--retry-budget` instead. For uploads and other requests it limits each network step
- `--retry-budget` seconds a request may wait for retries (default 150)
- `--skip-upload` upload nothing; the store is still checked
- `--max-upload-mb` max file size to upload (default 25)
- `--model` model for all questions

## Config

- `benchmarks.yml` supports `display_name`, optional `store_id` (use an existing store), `docs_path`, `docs_path_per_store` mapping for multi-store runs, `skip_upload`, `concurrency`, `max_questions`, optional `model`.
- `top_k` and `language` have no effect, because the chat API has no such options. If a config still sets them, the runner warns and lists them under `ignored_options`.
- The model is taken from `--model`, then the question, then the config, then the backend default. Rows show `model_requested` and `model`, the one the backend reports.
- Question JSONL supports `answer`, `aliases`, `unanswerable` (bool), `domain`, `difficulty`, `context_doc`, `expected_behavior`, `gold_docs`/`supporting_docs` (path relative to `docs_path`, or a unique file name), optional `store` to route a question to a specific store (name or numeric ID), optional `model` per question. IDs must be unique.

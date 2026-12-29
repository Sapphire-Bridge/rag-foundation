# SPDX-License-Identifier: Apache-2.0
"""The benchmark as a process: which command lines may touch the results of an earlier run."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.fixtures.benchmark import BENCHMARK_DIR, Bench, FakeBackend, answer

DEFAULT = "artifacts/benchmarks/sample"
TOKEN = "s3cret-token"
QUESTIONS = BENCHMARK_DIR / "datasets" / "sample" / "questions.jsonl"


@pytest.fixture
def work(tmp_path: Path) -> Path:
    """A folder with the results of a successful run in the default and in a separate output folder."""
    question = {"id": "q1", "question": "How long?", "answer": "14 days"}
    bench = Bench(tmp_path, [question], {"a.md": "14 days"})
    assert bench.run(FakeBackend(reply=lambda _q, _s: answer("14 days")))["valid"] is True
    work = tmp_path / "work"
    for name in (DEFAULT, "separate"):
        shutil.copytree(bench.out, work / name)
    return work


def _files(folder: Path) -> dict[str, bytes]:
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def _run(work: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "scripts.benchmark.run_benchmark", *arguments],
        cwd=work,
        env={**os.environ, "PYTHONPATH": str(BENCHMARK_DIR.parents[1]), "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.mark.parametrize(
    ("arguments", "code"),
    [
        # Help, wherever it stands and whatever else is wrong.
        ("--help", 0),
        ("-h", 0),
        ("--out-dir separate --help", 0),
        ("--help --timeout 1s", 0),
        ("--timeout 1s --help", 2),
        ("--timeout 1s -h", 2),
        ("--help --m", 2),
        ("--m --help", 2),
        ("--out-dir separate --timeout 1s --help", 2),
        ("--out-dir separate --help --timeout 1s", 0),
        ("--help --timeout 1s --out-dir separate", 0),
        # It is not certain which folder is meant.
        ("--output-dir separate", 2),
        ("--output-dir=separate", 2),
        ("--timeout 1s --output-dir separate", 2),
        ("--out-dir separate --output-dir other", 2),
        ("--out-dir", 2),
        ("--out-dir --timeout 1s", 2),
        ("--timeout 1s --out-dir=", 2),
        ("--out-dir=", 2),
        ("--results separate", 2),
        ("--base-dir separate", 2),
        ("--config-dir=separate --timeout 1s", 2),
        ("--skip-uploads separate", 2),
        ("separate", 2),
        ("--timeout 1s separate", 2),
        ("--out-dir separate folder", 2),  # a path with a space, but without quotes
        ("--limit x --bench", 2),
        ("--limit x --b sample", 2),
    ],
)
def test_help_or_an_unclear_target_changes_no_file(work, arguments, code):
    before = _files(work)

    process = _run(work, *shlex.split(arguments))

    assert process.returncode == code, process.stderr
    assert _files(work) == before


@pytest.mark.parametrize(
    ("arguments", "options", "code"),
    [
        ("--timeout 1s", {}, "invalid_arguments"),
        ("--limit 1.5", {}, "invalid_arguments"),
        ("--skip-uploads", {}, "invalid_arguments"),
        ("--timeout", {}, "invalid_arguments"),
        ("--password '' --timeout 1s", {}, "invalid_arguments"),  # an unset variable
        ("--base-url http://127.0.0.1:bad", {}, "backend_error"),
        ("", {"concurrency": float("inf")}, "invalid_config"),
        ("", {"max_questions": "many"}, "invalid_config"),
    ],
    ids=["timeout", "limit", "skip-uploads", "no-value", "empty-value", "bad-url", "concurrency", "max-questions"],
)
@pytest.mark.parametrize(
    ("target", "folder"),
    [
        ("", DEFAULT),
        ("--out-dir separate", "separate"),
        ("--out-dir=separate", "separate"),
        ("--out separate", "separate"),
    ],
)
def test_failed_start_replaces_only_the_results_in_its_folder(work, arguments, options, code, target, folder):
    config = work / "benchmarks.yml"
    # JSON is YAML, except for infinity.
    content = json.dumps({"sample": {"display_name": "bench", "questions": str(QUESTIONS), **options}})
    config.write_text(content.replace("Infinity", ".inf"))
    before = _files(work)

    # The tested option comes last, because "--timeout" must stay without a value.
    process = _run(work, "--token", TOKEN, "--config", str(config), *target.split(), *shlex.split(arguments))

    after = _files(work)
    assert process.returncode == 2, process.stderr
    assert set(before) - set(after) == {f"{folder}/results.jsonl", f"{folder}/results.csv"}
    assert {name for name in after if after[name] != before.get(name)} == {f"{folder}/summary.json"}
    summary = json.loads(after[f"{folder}/summary.json"])
    assert (summary["status"], summary["valid"], [e["code"] for e in summary["errors"]]) == ("invalid", False, [code])
    assert TOKEN not in json.dumps(summary)

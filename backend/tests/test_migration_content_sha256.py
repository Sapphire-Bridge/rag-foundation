# SPDX-License-Identifier: Apache-2.0
"""Migration 0017 on a database that already holds documents."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

VERSIONS = Path(__file__).resolve().parents[1] / "alembic" / "versions"


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, VERSIONS / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_upgrade_keeps_documents_and_downgrade_removes_only_the_column(monkeypatch):
    migration = _load("0017_document_content_sha256")
    assert migration.down_revision == _load("0016_chat_sessions").revision
    engine = sa.create_engine("sqlite://")

    def columns(connection: sa.Connection) -> list[str]:
        return [c["name"] for c in sa.inspect(connection).get_columns("documents")]

    with engine.begin() as connection:
        connection.execute(sa.text("create table documents (id integer primary key, filename text)"))
        connection.execute(sa.text("insert into documents values (1, 'old.md')"))
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

        migration.upgrade()

        assert columns(connection) == ["id", "filename", "content_sha256"]
        assert list(connection.execute(sa.text("select * from documents"))) == [(1, "old.md", None)]

        migration.downgrade()

        assert columns(connection) == ["id", "filename"]
        assert list(connection.execute(sa.text("select * from documents"))) == [(1, "old.md")]

#!/usr/bin/env python3
"""Zero-dependency local HTTP + SQLite (WAL) server for MR_ZEZO_SCHOOL.

Binds exclusively to 127.0.0.1 and uses relative paths beside this script so
the school folder is portable across drives and Windows desktops.
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import http.server
import json
import logging
import logging.handlers
import mimetypes
import os
from pathlib import Path
import re
import signal
import sqlite3
import sys
import threading
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request
import uuid


LOOPBACK_HOST = "127.0.0.1"
DEFAULT_PORT = 3000
DEFAULT_SUPABASE_URL = "https://xgsyktjoerrymqoutqcb.supabase.co"
PLACEHOLDER_ANON_KEY = "REPLACE_WITH_SUPABASE_ANON_KEY"
SQLITE_BUSY_TIMEOUT_MS = 5000

DEFAULT_SYSTEM_TABLES: dict[str, dict[str, Any]] = {
    "students": {"pk": "code", "indexes": ["nid", "name", "grade", "class"]},
    "teachers": {"pk": "nid", "indexes": ["code", "name", "subject", "emp_status"]},
    "contract_teachers": {"pk": "nid", "indexes": ["name", "subject", "status"]},
    "system_roles": {"pk": "role_key", "indexes": ["role_name"]},
    "system_capsules": {"pk": "id", "indexes": ["updated_at"]},
    "supervision": {"pk": "id", "indexes": ["day", "stage"]},
    "daily_logs": {"pk": "id", "indexes": ["log_type", "updated_at"]},
    "teacher_requests": {"pk": "id", "indexes": ["teacher_nid", "status", "created_at"]},
    "primary_registration": {"pk": "id", "indexes": ["created_at", "c1"]},
    "reserve_exclusions": {"pk": "id", "indexes": []},
    "school_map": {"pk": "id", "indexes": []},
}

DEFAULT_CONFIG: dict[str, Any] = {
    "host": LOOPBACK_HOST,
    "port": DEFAULT_PORT,
    "supabase_url": DEFAULT_SUPABASE_URL,
    "supabase_anon_key": PLACEHOLDER_ANON_KEY,
    "db_path": "data/zezo_local.db",
    "backup_dir": "Backup",
    "log_path": "logs/server.log",
    "backup_retention": 20,
    "online_check_timeout": 2.0,
    "system_tables": DEFAULT_SYSTEM_TABLES,
}

# Paths inside the repository that must never be served directly via HTTP.
BLOCKED_STATIC_PREFIXES = (
    "data",
    "Backup",
    "logs",
    ".git",
    ".scratch",
    "__pycache__",
)
BLOCKED_STATIC_FILES = {
    "config.json",
    "config.example.json",
    "local_server.py",
    ".gitignore",
}

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _validate_identifier(name: str) -> str:
    if not _IDENT_RE.match(name):
        raise ValueError(f"Invalid SQL identifier: {name!r}")
    return name


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def resolve_relative_path(base_dir: Path, raw_path: str | Path) -> Path:
    """Resolve a path relative to base_dir when not already absolute."""
    path = Path(raw_path)
    if path.is_absolute():
        return path.resolve()
    return (base_dir / path).resolve()


def load_config(base_dir: Path, config_path: Path | None = None) -> dict[str, Any]:
    """Load config.json -> config.example.json -> DEFAULT_CONFIG with safe merges."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    candidates: list[Path] = []
    if config_path is not None:
        candidates.append(resolve_relative_path(base_dir, config_path))
    else:
        candidates.append(base_dir / "config.json")
        candidates.append(base_dir / "config.example.json")

    loaded: dict[str, Any] = {}
    for candidate in candidates:
        if candidate.is_file():
            with candidate.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                loaded = data
            break

    for key, value in loaded.items():
        if key == "system_tables" and isinstance(value, dict):
            merged_tables = copy.deepcopy(DEFAULT_SYSTEM_TABLES)
            for table_name, meta in value.items():
                if isinstance(meta, dict) and "pk" in meta:
                    merged_tables[table_name] = {
                        "pk": str(meta["pk"]),
                        "indexes": [str(col) for col in meta.get("indexes", [])],
                    }
            cfg["system_tables"] = merged_tables
        else:
            cfg[key] = value

    # Environment overrides (useful for CI, local dev, or Windows env vars).
    if os.environ.get("SUPABASE_URL"):
        cfg["supabase_url"] = os.environ["SUPABASE_URL"].strip()
    if os.environ.get("SUPABASE_ANON_KEY"):
        cfg["supabase_anon_key"] = os.environ["SUPABASE_ANON_KEY"].strip()

    # Enforce loopback-only binding regardless of config file contents.
    configured_host = str(cfg.get("host", LOOPBACK_HOST)).strip()
    if configured_host != LOOPBACK_HOST:
        raise ValueError(
            f"Refusing to bind to non-loopback host {configured_host!r}; only {LOOPBACK_HOST!r} is allowed."
        )
    cfg["host"] = LOOPBACK_HOST
    cfg["port"] = int(cfg.get("port", DEFAULT_PORT))
    cfg["db_path_resolved"] = resolve_relative_path(base_dir, cfg["db_path"])
    cfg["backup_dir_resolved"] = resolve_relative_path(base_dir, cfg["backup_dir"])
    cfg["log_path_resolved"] = resolve_relative_path(base_dir, cfg["log_path"])
    return cfg


def resolve_supabase_anon_key(config: dict[str, Any], base_dir: Path) -> str:
    """Return anon key from env, config, or fallback extraction from zezo-db.js."""
    env_key = os.environ.get("SUPABASE_ANON_KEY", "").strip()
    if env_key:
        return env_key

    cfg_key = str(config.get("supabase_anon_key", "")).strip()
    if cfg_key and cfg_key != PLACEHOLDER_ANON_KEY:
        return cfg_key

    zezo_db_path = base_dir / "zezo-db.js"
    if zezo_db_path.is_file():
        content = zezo_db_path.read_text(encoding="utf-8", errors="ignore")
        match = re.search(r"""const\s+SUPABASE_KEY\s*=\s*["']([^"']+)["']""", content)
        if match:
            return match.group(1).strip()

    return ""


STUDENT_EPHEMERAL_FIELDS = (
    "internal_key",
    "age_day",
    "age_month",
    "age_year",
    "is_class_transferred",
)
_POSTGREST_RESERVED_PARAMS = frozenset(
    {"select", "order", "limit", "offset", "on_conflict", "columns"}
)


class DuplicateKeyError(Exception):
    """Raised on plain INSERT when a record with the same primary key already exists."""


class UnknownTableError(Exception):
    """Raised when a REST request references a table outside the registered System Tables."""


def sanitize_record(table_name: str, row: dict[str, Any]) -> dict[str, Any]:
    """Strip ephemeral/conflicting fields and normalize PK types before persistence or sync."""
    clean = dict(row)
    if table_name == "students":
        for field in STUDENT_EPHEMERAL_FIELDS:
            clean.pop(field, None)
    elif table_name == "contract_teachers":
        raw_id = clean.get("id")
        if isinstance(raw_id, (int, float)) and not isinstance(raw_id, bool):
            clean.pop("id", None)
    elif table_name == "reserve_exclusions":
        raw_id = clean.get("id")
        if isinstance(raw_id, str) and raw_id.isdigit():
            clean["id"] = int(raw_id)
    return clean


def ensure_primary_key(table_name: str, pk_col: str, row: dict[str, Any]) -> dict[str, Any]:
    """Ensure the row has a valid primary key, synthesizing one for server-generated inserts."""
    clean = sanitize_record(table_name, row)
    val = clean.get(pk_col)
    if val is not None and str(val) != "":
        return clean

    if table_name == "students" and pk_col == "code":
        nid = clean.get("nid")
        if nid is not None and str(nid).strip() != "":
            clean["code"] = f"NID_{str(nid).strip()}"
            return clean
        raise ValueError("Student record is missing required 'code' (and has no 'nid' fallback).")

    if pk_col == "id" and table_name != "reserve_exclusions":
        clean["id"] = str(uuid.uuid4())
        return clean

    raise ValueError(f"Record in '{table_name}' is missing required primary key '{pk_col}'.")


def _split_csv_respecting_quotes(raw: str) -> list[str]:
    items: list[str] = []
    buf: list[str] = []
    in_quotes = False
    escaped = False
    for ch in raw:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\" and in_quotes:
            escaped = True
            continue
        if ch == '"':
            in_quotes = not in_quotes
            continue
        if ch == "," and not in_quotes:
            items.append("".join(buf).strip())
            buf = []
            continue
        buf.append(ch)
    if buf or raw.endswith(","):
        items.append("".join(buf).strip())
    return items


def _values_equal(row_val: Any, target_str: str) -> bool:
    if row_val is None:
        return False
    if isinstance(row_val, bool):
        return str(row_val).lower() == target_str.lower()
    return str(row_val) == target_str


def _evaluate_operator(row_val: Any, expr: str) -> bool:
    if expr.startswith("not."):
        inner = expr[4:]
        if row_val is None and not inner.startswith("is."):
            return False
        return not _evaluate_operator(row_val, inner)
    if expr.startswith("eq."):
        return _values_equal(row_val, expr[3:])
    if expr.startswith("neq."):
        # In SQL/PostgREST, NULL != x evaluates to NULL (falsy), not true.
        if row_val is None:
            return False
        return not _values_equal(row_val, expr[4:])
    if expr.startswith("is."):
        rhs = expr[3:].lower()
        if rhs == "null":
            return row_val is None
        if rhs == "true":
            return row_val is True
        if rhs == "false":
            return row_val is False
        return False
    if expr.startswith("in.(") and expr.endswith(")"):
        inner = expr[4:-1]
        if not inner.strip():
            return False
        allowed = _split_csv_respecting_quotes(inner)
        if row_val is None:
            return False
        return any(_values_equal(row_val, candidate) for candidate in allowed)
    raise ValueError(f"Unsupported filter expression: {expr!r}")


def _evaluate_or_group(row: dict[str, Any], raw_group: str) -> bool:
    inner = raw_group.strip()
    if inner.startswith("(") and inner.endswith(")"):
        inner = inner[1:-1]
    if not inner.strip():
        return False
    branches = _split_csv_respecting_quotes(inner)
    for branch in branches:
        parts = branch.split(".", 2)
        if len(parts) != 3:
            raise ValueError(f"Unsupported OR condition: {branch!r}")
        col, op, val = parts
        if _evaluate_operator(row.get(col), f"{op}.{val}"):
            return True
    return False


def _row_matches_query(row: dict[str, Any], query_params: dict[str, list[str]]) -> bool:
    for key, values in query_params.items():
        if key in _POSTGREST_RESERVED_PARAMS:
            continue
        if key == "or":
            for raw_group in values:
                if not _evaluate_or_group(row, raw_group):
                    return False
        else:
            for expr in values:
                if not _evaluate_operator(row.get(key), expr):
                    return False
    return True


def _sort_key_value(val: Any) -> Any:
    if isinstance(val, bool):
        return (0, int(val))
    if isinstance(val, (int, float)):
        return (0, val)
    return (1, str(val))


def _sort_rows(rows: list[dict[str, Any]], order_param: str | None) -> list[dict[str, Any]]:
    if not order_param or not order_param.strip():
        return rows
    clauses = [c.strip() for c in order_param.split(",") if c.strip()]
    result = list(rows)
    # Apply stable sort from least significant clause to most significant clause.
    for clause in reversed(clauses):
        parts = [p.strip() for p in clause.split(".") if p.strip()]
        col = parts[0]
        direction = parts[1].lower() if len(parts) > 1 else "asc"
        reverse = direction == "desc"
        nulls_pos = None
        for mod in parts[2:]:
            if mod.lower() in ("nullsfirst", "nullslast"):
                nulls_pos = mod.lower()
        if nulls_pos is None:
            # PostgREST defaults: ASC NULLS LAST, DESC NULLS FIRST.
            nulls_pos = "nullsfirst" if reverse else "nullslast"

        non_nulls = [r for r in result if r.get(col) is not None]
        nulls = [r for r in result if r.get(col) is None]
        non_nulls.sort(key=lambda r: _sort_key_value(r.get(col)), reverse=reverse)
        result = (nulls + non_nulls) if nulls_pos == "nullsfirst" else (non_nulls + nulls)
    return result


def _parse_range_header(range_header: str | None) -> tuple[int, int | None] | None:
    if not range_header:
        return None
    raw = range_header.strip()
    if "=" in raw:
        unit, spec = raw.split("=", 1)
        if unit.strip().lower() != "items":
            return None
        raw = spec.strip()
    if "-" not in raw:
        return None
    raw_start, raw_end = raw.split("-", 1)
    if not raw_start.strip().isdigit():
        return None
    start = int(raw_start.strip())
    end = int(raw_end.strip()) if raw_end.strip().isdigit() else None
    return (start, end)


def _format_content_range(start: int, returned_len: int, total: int) -> str:
    if total == 0 or returned_len == 0:
        return f"*/{total}"
    end = start + returned_len - 1
    return f"{start}-{end}/{total}"


def _project_row(row: dict[str, Any], select_param: str | None) -> dict[str, Any]:
    if not select_param or select_param.strip() in ("", "*"):
        return dict(row)
    cols = [c.strip() for c in select_param.split(",") if c.strip()]
    if "*" in cols:
        return dict(row)
    return {col: row.get(col) for col in cols}


def _parse_prefer_header(header_value: str | None) -> set[str]:
    if not header_value:
        return set()
    return {tok.strip().lower() for tok in header_value.split(",") if tok.strip()}


class LocalDatabase:
    """Thread-safe SQLite WAL database holding the 11 System Tables + internal tables."""

    def __init__(self, db_path: Path, system_tables: dict[str, dict[str, Any]] | None = None):
        self.db_path = Path(db_path).resolve()
        self.system_tables = copy.deepcopy(system_tables or DEFAULT_SYSTEM_TABLES)
        self._lock = threading.RLock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            str(self.db_path),
            timeout=SQLITE_BUSY_TIMEOUT_MS / 1000.0,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self.init_schema()

    def _apply_pragmas(self) -> None:
        self._conn.execute("PRAGMA encoding = 'UTF-8';")
        self._conn.execute("PRAGMA journal_mode = WAL;")
        self._conn.execute("PRAGMA synchronous = NORMAL;")
        self._conn.execute("PRAGMA foreign_keys = OFF;")
        self._conn.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS};")

    def init_schema(self) -> None:
        with self._lock:
            self._apply_pragmas()
            self._create_system_tables()
            self._create_internal_tables()
            self._conn.commit()

    def _create_system_tables(self) -> None:
        for raw_table, meta in self.system_tables.items():
            table = _validate_identifier(raw_table)
            pk = _validate_identifier(str(meta["pk"]))
            indexes = [_validate_identifier(str(col)) for col in meta.get("indexes", [])]

            cols = [f'"{pk}" TEXT PRIMARY KEY']
            for col in indexes:
                if col != pk:
                    cols.append(f'"{col}" TEXT')
            cols.append('"_raw_json" TEXT NOT NULL')
            cols.append('"_updated_at" TEXT')

            self._conn.execute(
                f'CREATE TABLE IF NOT EXISTS "{table}" ({", ".join(cols)});'
            )
            for col in indexes:
                if col != pk:
                    idx_name = _validate_identifier(f"idx_{table}_{col}")
                    self._conn.execute(
                        f'CREATE INDEX IF NOT EXISTS "{idx_name}" ON "{table}" ("{col}");'
                    )

    def _create_internal_tables(self) -> None:
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS _sync_queue (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                table_name TEXT NOT NULL,
                record_pk TEXT NOT NULL,
                operation TEXT NOT NULL CHECK (operation IN ('UPSERT', 'DELETE')),
                payload_json TEXT,
                status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'failed', 'synced')),
                error_message TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                synced_at TEXT
            );
            """
        )
        sq_cols = {
            row[1] for row in self._conn.execute("PRAGMA table_info(_sync_queue);").fetchall()
        }
        if "synced_at" not in sq_cols:
            self._conn.execute("ALTER TABLE _sync_queue ADD COLUMN synced_at TEXT;")
        self._conn.execute(
            'CREATE INDEX IF NOT EXISTS idx_sync_queue_status ON _sync_queue (status);'
        )
        self._conn.execute(
            'CREATE INDEX IF NOT EXISTS idx_sync_queue_table_pk ON _sync_queue (table_name, record_pk);'
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS _sync_meta (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at TEXT NOT NULL
            );
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS _backup_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT NOT NULL,
                backup_type TEXT NOT NULL,
                trigger_type TEXT,
                file_path TEXT NOT NULL,
                size_bytes INTEGER DEFAULT 0,
                total_rows INTEGER DEFAULT 0,
                reason TEXT,
                created_at TEXT NOT NULL
            );
            """
        )
        # Safely migrate databases created before Ticket 02 added trigger_type/total_rows.
        existing_cols = {
            row[1] for row in self._conn.execute("PRAGMA table_info(_backup_history);").fetchall()
        }
        if "trigger_type" not in existing_cols:
            self._conn.execute("ALTER TABLE _backup_history ADD COLUMN trigger_type TEXT;")
        if "total_rows" not in existing_cols:
            self._conn.execute("ALTER TABLE _backup_history ADD COLUMN total_rows INTEGER DEFAULT 0;")

    def get_pending_and_failed_counts(self) -> tuple[int, int]:
        with self._lock:
            pending_sync = self._conn.execute(
                "SELECT COUNT(*) FROM _sync_queue WHERE UPPER(status) = 'PENDING';"
            ).fetchone()[0]
            failed_sync = self._conn.execute(
                "SELECT COUNT(*) FROM _sync_queue WHERE UPPER(status) = 'FAILED';"
            ).fetchone()[0]
            return int(pending_sync), int(failed_sync)

    def get_total_system_rows(self) -> int:
        with self._lock:
            total = 0
            for raw_table in self.system_tables:
                table = _validate_identifier(raw_table)
                total += int(self._conn.execute(f'SELECT COUNT(*) FROM "{table}";').fetchone()[0])
            return total

    def get_health_stats(self) -> dict[str, Any]:
        with self._lock:
            roles_count = self._conn.execute(
                'SELECT COUNT(*) FROM "system_roles";'
            ).fetchone()[0]
            pending_sync, failed_sync = self.get_pending_and_failed_counts()
            meta_row = self._conn.execute(
                "SELECT value FROM _sync_meta WHERE key = 'last_pull_at';"
            ).fetchone()
            return {
                "db_ready": True,
                "roles_count": int(roles_count),
                "pending_sync": pending_sync,
                "failed_sync": failed_sync,
                "last_pull_at": meta_row[0] if meta_row else None,
            }

    def get_pragmas(self) -> dict[str, Any]:
        with self._lock:
            return {
                "journal_mode": self._conn.execute("PRAGMA journal_mode;").fetchone()[0],
                "synchronous": self._conn.execute("PRAGMA synchronous;").fetchone()[0],
                "encoding": self._conn.execute("PRAGMA encoding;").fetchone()[0],
                "foreign_keys": self._conn.execute("PRAGMA foreign_keys;").fetchone()[0],
                "busy_timeout": self._conn.execute("PRAGMA busy_timeout;").fetchone()[0],
            }

    def create_safety_backup(
        self,
        backup_dir: Path,
        *,
        prefix: str = "pre_pull",
        trigger_type: str = "MANUAL_PULL",
        reason: str = "",
    ) -> dict[str, Any]:
        """Create a WAL-consistent SQLite backup copy and record it in _backup_history."""
        backup_dir = Path(backup_dir).resolve()
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
        filename = f"{prefix}_{stamp}.db"
        target_path = backup_dir / filename
        created_at = utc_now_iso()

        with self._lock:
            total_rows = self.get_total_system_rows()
            dest_conn = sqlite3.connect(str(target_path))
            try:
                self._conn.backup(dest_conn)
            finally:
                dest_conn.close()
            size_bytes = target_path.stat().st_size if target_path.exists() else 0
            self._conn.execute(
                """
                INSERT INTO _backup_history
                    (filename, backup_type, trigger_type, file_path, size_bytes, total_rows, reason, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (filename, trigger_type, trigger_type, str(target_path), size_bytes, total_rows, reason, created_at),
            )
            self._conn.commit()

        return {
            "filename": filename,
            "file_path": str(target_path),
            "trigger_type": trigger_type,
            "size_bytes": size_bytes,
            "total_rows": total_rows,
            "created_at": created_at,
        }

    def replace_all_tables(
        self,
        snapshot: dict[str, list[dict[str, Any]]],
        *,
        clear_sync_queue: bool = False,
        pulled_at: str | None = None,
    ) -> dict[str, Any]:
        """Atomically replace all 11 System Tables and update _sync_meta in one transaction."""
        timestamp = pulled_at or utc_now_iso()
        row_counts: dict[str, int] = {}

        with self._lock:
            # Close any implicit read transaction before starting an explicit IMMEDIATE write tx.
            if self._conn.in_transaction:
                self._conn.commit()
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                for raw_table, meta in self.system_tables.items():
                    table = _validate_identifier(raw_table)
                    pk = _validate_identifier(str(meta["pk"]))
                    indexes = [
                        _validate_identifier(str(col))
                        for col in meta.get("indexes", [])
                        if str(col) != pk
                    ]
                    cols = [pk, *indexes, "_raw_json", "_updated_at"]
                    placeholders = ", ".join("?" for _ in cols)
                    quoted_cols = ", ".join(f'"{c}"' for c in cols)
                    insert_sql = (
                        f'INSERT OR REPLACE INTO "{table}" ({quoted_cols}) VALUES ({placeholders});'
                    )

                    self._conn.execute(f'DELETE FROM "{table}";')
                    rows = snapshot.get(raw_table, [])
                    if not isinstance(rows, list):
                        raise ValueError(f"Expected list of rows for table {raw_table!r}")

                    batch_params: list[tuple[Any, ...]] = []
                    for row in rows:
                        if not isinstance(row, dict):
                            raise ValueError(f"Expected dict row for table {raw_table!r}")
                        pk_raw = row.get(pk)
                        if pk_raw is None or str(pk_raw) == "":
                            raise ValueError(f"Row in {raw_table!r} is missing primary key {pk!r}")
                        pk_text = str(pk_raw)

                        idx_values: list[str | None] = []
                        for col in indexes:
                            val = row.get(col)
                            if val is None:
                                idx_values.append(None)
                            elif isinstance(val, (dict, list)):
                                idx_values.append(json.dumps(val, ensure_ascii=False))
                            else:
                                idx_values.append(str(val))

                        raw_json = json.dumps(row, ensure_ascii=False)
                        batch_params.append((pk_text, *idx_values, raw_json, timestamp))

                    if batch_params:
                        self._conn.executemany(insert_sql, batch_params)
                    row_counts[raw_table] = len(batch_params)

                if clear_sync_queue:
                    self._conn.execute(
                        "DELETE FROM _sync_queue WHERE UPPER(status) IN ('PENDING', 'FAILED');"
                    )

                self._conn.execute(
                    """
                    INSERT INTO _sync_meta (key, value, updated_at)
                    VALUES ('last_pull_at', ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at;
                    """,
                    (timestamp, timestamp),
                )
                self._conn.execute(
                    """
                    INSERT INTO _sync_meta (key, value, updated_at)
                    VALUES ('row_counts', ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at;
                    """,
                    (json.dumps(row_counts, ensure_ascii=False), timestamp),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

        return {
            "tables": row_counts,
            "total_rows": sum(row_counts.values()),
            "pulled_at": timestamp,
        }

    def _table_meta(self, table_name: str) -> tuple[str, str, list[str]]:
        if table_name not in self.system_tables:
            raise UnknownTableError(f"Unknown table: {table_name}")
        meta = self.system_tables[table_name]
        table = _validate_identifier(table_name)
        pk = _validate_identifier(str(meta["pk"]))
        indexes = [
            _validate_identifier(str(col))
            for col in meta.get("indexes", [])
            if str(col) != pk
        ]
        return table, pk, indexes

    def _write_system_row(
        self,
        table: str,
        pk: str,
        indexes: list[str],
        record: dict[str, Any],
        timestamp: str,
    ) -> str:
        pk_text = str(record[pk])
        idx_values: list[str | None] = []
        for col in indexes:
            val = record.get(col)
            if val is None:
                idx_values.append(None)
            elif isinstance(val, (dict, list)):
                idx_values.append(json.dumps(val, ensure_ascii=False))
            else:
                idx_values.append(str(val))
        cols = [pk, *indexes, "_raw_json", "_updated_at"]
        quoted_cols = ", ".join(f'"{c}"' for c in cols)
        placeholders = ", ".join("?" for _ in cols)
        raw_json = json.dumps(record, ensure_ascii=False)
        self._conn.execute(
            f'INSERT OR REPLACE INTO "{table}" ({quoted_cols}) VALUES ({placeholders});',
            (pk_text, *idx_values, raw_json, timestamp),
        )
        return pk_text

    def _enqueue_sync(
        self,
        table_name: str,
        record_pk: str,
        operation: str,
        payload_json: str | None,
        timestamp: str,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO _sync_queue
                (table_name, record_pk, operation, payload_json, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, 'pending', ?, ?);
            """,
            (table_name, record_pk, operation, payload_json, timestamp, timestamp),
        )

    def _load_table_rows(self, table: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(f'SELECT "_raw_json" FROM "{table}";').fetchall()
        result: list[dict[str, Any]] = []
        for r in rows:
            parsed = json.loads(r[0])
            if isinstance(parsed, dict):
                result.append(sanitize_record(table, parsed))
        return result

    def rest_select(
        self,
        table_name: str,
        query_params: dict[str, list[str]],
        range_header: str | None = None,
    ) -> tuple[list[dict[str, Any]], int, int]:
        table, _, _ = self._table_meta(table_name)
        with self._lock:
            all_rows = self._load_table_rows(table)

        matched = [r for r in all_rows if _row_matches_query(r, query_params)]
        order_param = query_params.get("order", [None])[0]
        matched = _sort_rows(matched, order_param)
        total = len(matched)

        offset = 0
        limit: int | None = None
        if "offset" in query_params and query_params["offset"][0].isdigit():
            offset = int(query_params["offset"][0])
        if "limit" in query_params and query_params["limit"][0].isdigit():
            limit = int(query_params["limit"][0])

        parsed_range = _parse_range_header(range_header)
        if parsed_range is not None:
            r_start, r_end = parsed_range
            offset = r_start
            if r_end is not None:
                limit = max(0, r_end - r_start + 1)

        if limit is None:
            sliced = matched[offset:]
        else:
            sliced = matched[offset : offset + limit]

        select_param = query_params.get("select", ["*"])[0]
        projected = [_project_row(r, select_param) for r in sliced]
        return projected, total, offset

    def rest_insert_or_upsert(
        self,
        table_name: str,
        records: list[dict[str, Any]],
        *,
        merge_duplicates: bool = False,
        ignore_duplicates: bool = False,
    ) -> list[dict[str, Any]]:
        table, pk, indexes = self._table_meta(table_name)
        timestamp = utc_now_iso()
        saved: list[dict[str, Any]] = []

        with self._lock:
            if self._conn.in_transaction:
                self._conn.commit()
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                for raw_row in records:
                    if not isinstance(raw_row, dict):
                        raise ValueError("Each record must be a JSON object.")
                    record = ensure_primary_key(table_name, pk, raw_row)
                    pk_text = str(record[pk])
                    existing_row = self._conn.execute(
                        f'SELECT "_raw_json" FROM "{table}" WHERE "{pk}" = ?;',
                        (pk_text,),
                    ).fetchone()
                    if existing_row is not None:
                        if ignore_duplicates:
                            continue
                        if not merge_duplicates:
                            raise DuplicateKeyError(
                                f"duplicate key value violates unique constraint on {table_name}.{pk}"
                            )
                        existing_obj = json.loads(existing_row[0])
                        record = sanitize_record(table_name, {**existing_obj, **record})
                    else:
                        record = sanitize_record(table_name, record)

                    self._write_system_row(table, pk, indexes, record, timestamp)
                    self._enqueue_sync(
                        table_name,
                        pk_text,
                        "UPSERT",
                        json.dumps(record, ensure_ascii=False),
                        timestamp,
                    )
                    saved.append(record)
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return saved

    def rest_update(
        self,
        table_name: str,
        patch_fields: dict[str, Any],
        query_params: dict[str, list[str]],
    ) -> list[dict[str, Any]]:
        table, pk, indexes = self._table_meta(table_name)
        if not isinstance(patch_fields, dict):
            raise ValueError("PATCH payload must be a JSON object.")
        timestamp = utc_now_iso()
        updated: list[dict[str, Any]] = []

        with self._lock:
            if self._conn.in_transaction:
                self._conn.commit()
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                all_rows = self._load_table_rows(table)
                matched = [r for r in all_rows if _row_matches_query(r, query_params)]
                for existing in matched:
                    old_pk_val = existing.get(pk)
                    old_pk_text = str(old_pk_val) if old_pk_val is not None else None
                    merged = sanitize_record(table_name, {**existing, **patch_fields})
                    merged = ensure_primary_key(table_name, pk, merged)
                    new_pk_text = str(merged[pk])
                    if old_pk_text is not None and new_pk_text != old_pk_text:
                        self._conn.execute(
                            f'DELETE FROM "{table}" WHERE "{pk}" = ?;', (old_pk_text,)
                        )
                        self._enqueue_sync(table_name, old_pk_text, "DELETE", None, timestamp)
                    pk_text = self._write_system_row(table, pk, indexes, merged, timestamp)
                    self._enqueue_sync(
                        table_name,
                        pk_text,
                        "UPSERT",
                        json.dumps(merged, ensure_ascii=False),
                        timestamp,
                    )
                    updated.append(merged)
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return updated

    def rest_delete(
        self,
        table_name: str,
        query_params: dict[str, list[str]],
    ) -> list[dict[str, Any]]:
        table, pk, _ = self._table_meta(table_name)
        timestamp = utc_now_iso()
        deleted: list[dict[str, Any]] = []

        with self._lock:
            if self._conn.in_transaction:
                self._conn.commit()
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                all_rows = self._load_table_rows(table)
                matched = [r for r in all_rows if _row_matches_query(r, query_params)]
                for row in matched:
                    pk_val = row.get(pk)
                    if pk_val is None:
                        continue
                    pk_text = str(pk_val)
                    self._conn.execute(f'DELETE FROM "{table}" WHERE "{pk}" = ?;', (pk_text,))
                    self._enqueue_sync(table_name, pk_text, "DELETE", None, timestamp)
                    deleted.append(row)
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return deleted

    def get_sync_queue_rows(self, *, failed_only: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            if failed_only:
                rows = self._conn.execute(
                    """
                    SELECT seq, table_name, record_pk, operation, payload_json, status, error_message, attempts, created_at
                    FROM _sync_queue
                    WHERE UPPER(status) = 'FAILED'
                    ORDER BY seq ASC;
                    """
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT seq, table_name, record_pk, operation, payload_json, status, error_message, attempts, created_at
                    FROM _sync_queue
                    WHERE UPPER(status) IN ('PENDING', 'FAILED')
                    ORDER BY seq ASC;
                    """
                ).fetchall()
            return [dict(r) for r in rows]

    def get_sync_status(self) -> dict[str, Any]:
        pending_total, failed_total = self.get_pending_and_failed_counts()
        rows = self.get_sync_queue_rows(failed_only=False)
        compacted = compact_sync_queue(rows)

        by_table: dict[str, dict[str, int]] = {}
        for entry in compacted:
            tbl = entry["table_name"]
            bucket = by_table.setdefault(tbl, {"upserts": 0, "deletes": 0, "failed": 0})
            if entry["operation"] == "UPSERT":
                bucket["upserts"] += 1
            else:
                bucket["deletes"] += 1
        for row in rows:
            if str(row["status"]).upper() == "FAILED":
                tbl = row["table_name"]
                bucket = by_table.setdefault(tbl, {"upserts": 0, "deletes": 0, "failed": 0})
                bucket["failed"] += 1

        failed_items = [
            {
                "seq": row["seq"],
                "table_name": row["table_name"],
                "record_key": row["record_pk"],
                "operation": row["operation"],
                "error_msg": row["error_message"],
                "created_at": row["created_at"],
            }
            for row in rows
            if str(row["status"]).upper() == "FAILED"
        ]

        return {
            "pending_total": pending_total,
            "failed_total": failed_total,
            "compacted_total": len(compacted),
            "by_table": by_table,
            "failed_items": failed_items,
        }

    def mark_sync_queue_status(
        self,
        seqs: list[int],
        *,
        status: str,
        error_message: str | None = None,
        synced_at: str | None = None,
    ) -> None:
        if not seqs:
            return
        timestamp = utc_now_iso()
        normalized = status.lower()
        clean_err = scrub_sensitive_text(error_message) if error_message else None
        placeholders = ", ".join("?" for _ in seqs)
        with self._lock:
            if normalized == "synced":
                self._conn.execute(
                    f"""
                    UPDATE _sync_queue
                    SET status = 'synced',
                        error_message = NULL,
                        synced_at = ?,
                        updated_at = ?
                    WHERE seq IN ({placeholders});
                    """,
                    (synced_at or timestamp, timestamp, *seqs),
                )
            else:
                self._conn.execute(
                    f"""
                    UPDATE _sync_queue
                    SET status = ?,
                        error_message = ?,
                        attempts = attempts + 1,
                        updated_at = ?
                    WHERE seq IN ({placeholders});
                    """,
                    (normalized, clean_err, timestamp, *seqs),
                )
            self._conn.commit()

    def set_sync_meta(self, key: str, value: str) -> None:
        timestamp = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO _sync_meta (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at;
                """,
                (key, value, timestamp),
            )
            self._conn.commit()

    def record_backup_history(
        self,
        *,
        filename: str,
        trigger_type: str,
        file_path: Path | str,
        size_bytes: int,
        total_rows: int,
        reason: str = "",
        created_at: str | None = None,
    ) -> None:
        stamp = created_at or utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO _backup_history
                    (filename, backup_type, trigger_type, file_path, size_bytes, total_rows, reason, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (filename, trigger_type, trigger_type, str(file_path), size_bytes, total_rows, reason, stamp),
            )
            self._conn.commit()

    def export_all_tables_snapshot(self) -> tuple[dict[str, list[dict[str, Any]]], int]:
        tables_out: dict[str, list[dict[str, Any]]] = {}
        total_rows = 0
        with self._lock:
            for raw_table in self.system_tables:
                table = _validate_identifier(raw_table)
                rows = self._load_table_rows(table)
                tables_out[raw_table] = rows
                total_rows += len(rows)
        return tables_out, total_rows

    def replace_selected_tables(
        self,
        tables_payload: dict[str, list[dict[str, Any]]],
    ) -> dict[str, int]:
        timestamp = utc_now_iso()
        row_counts: dict[str, int] = {}
        with self._lock:
            if self._conn.in_transaction:
                self._conn.commit()
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                for raw_table, rows in tables_payload.items():
                    table, pk, indexes = self._table_meta(raw_table)
                    if not isinstance(rows, list):
                        raise ValueError(f"Expected list of rows for table {raw_table!r}")
                    self._conn.execute(f'DELETE FROM "{table}";')
                    for raw_row in rows:
                        if not isinstance(raw_row, dict):
                            raise ValueError(f"Expected dict row for table {raw_table!r}")
                        clean = ensure_primary_key(raw_table, pk, raw_row)
                        self._write_system_row(table, pk, indexes, clean, timestamp)
                    row_counts[raw_table] = len(rows)
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return row_counts

    def restore_from_db_backup(
        self,
        source_db_path: Path,
        backup_dir: Path,
        *,
        retention: int = 20,
    ) -> dict[str, Any]:
        """Take a pre_restore_* safety copy, then restore cleanly via SQLite online backup API."""
        safety_info = self.create_safety_backup(
            backup_dir,
            prefix="pre_restore",
            trigger_type="PRE_RESTORE",
            reason=f"before_restore:{source_db_path.name}",
        )
        with self._lock:
            if self._conn.in_transaction:
                self._conn.commit()
            src_conn = sqlite3.connect(str(source_db_path))
            try:
                src_conn.backup(self._conn)
            finally:
                src_conn.close()
            # Ensure older backups have any newer internal columns.
            self.init_schema()
            total_rows = self.get_total_system_rows()

        self.record_backup_history(
            filename=source_db_path.name,
            trigger_type="RESTORE_DB",
            file_path=source_db_path,
            size_bytes=source_db_path.stat().st_size if source_db_path.exists() else 0,
            total_rows=total_rows,
            reason=f"safety_backup:{safety_info['filename']}",
        )
        pruned = prune_safety_backups(backup_dir, retention=retention)
        return {
            "restored_file": source_db_path.name,
            "safety_backup": safety_info["filename"],
            "total_rows": total_rows,
            "pruned_backups": pruned,
        }

    def close(self) -> None:
        with self._lock:
            self._conn.close()


_SENSITIVE_KEY_PATTERN = (
    r"(?:plain_password|password|passwd|secret|apikey|api_key|"
    r"access_token|refresh_token|service_role_key|authorization)"
)
_SCRUB_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # JSON / dict quoted keys with string values: "plain_password": "secret"
    (
        re.compile(
            rf"""(["']{_SENSITIVE_KEY_PATTERN}["']\s*:\s*)(["'])(?:\\.|(?!\2).)*\2""",
            re.IGNORECASE,
        ),
        r"\1\2[REDACTED]\2",
    ),
    # JSON / dict quoted keys with numeric values: "password": 123456
    (
        re.compile(
            rf"""(["']{_SENSITIVE_KEY_PATTERN}["']\s*:\s*)(?!\[REDACTED\])-?\d+(?:\.\d+)?""",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    # Unquoted keys with quoted string values: password="quoted secret" or plain_password='my secret'
    (
        re.compile(
            rf"""(\b{_SENSITIVE_KEY_PATTERN}\s*[:=]\s*)(["'])(?:\\.|(?!\2).)*\2""",
            re.IGNORECASE,
        ),
        r"\1\2[REDACTED]\2",
    ),
    # Authorization header with optional Bearer/Basic scheme
    (
        re.compile(
            r"""(\bauthorization\s*[:=]\s*)(?:bearer\s+|basic\s+)?[^\s"',;&]+""",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    # Generic header or query/assignment forms: apikey: xyz, password=abc, plain_password=def
    (
        re.compile(
            rf"""(\b{_SENSITIVE_KEY_PATTERN}\s*[:=]\s*)(?!\[REDACTED\])(?!["']\[REDACTED\]["'])[^\s"',;&}}]+""",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    # Raw Bearer tokens anywhere in a log line
    (
        re.compile(r"""(\bbearer\s+)[A-Za-z0-9\-._~+/]+=*""", re.IGNORECASE),
        r"\1[REDACTED]",
    ),
]


def scrub_sensitive_text(text: str) -> str:
    """Redact credentials, passwords, apikeys, and authorization tokens from log text."""
    redacted = text
    for pattern, replacement in _SCRUB_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


class CredentialScrubbingFilter(logging.Filter):
    """Logging filter that scrubs credentials after formatting args into the message."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        record.msg = scrub_sensitive_text(rendered)
        record.args = ()
        return True


def setup_logger(
    log_path: Path,
    logger_name: str | None = None,
    max_bytes: int = 2 * 1024 * 1024,
    backup_count: int = 5,
) -> logging.Logger:
    log_path = Path(log_path).resolve()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    name = logger_name or f"zezo_local_server.{hash(str(log_path)) & 0xFFFFFFFF:x}"
    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for existing in list(logger.handlers):
        logger.removeHandler(existing)
        existing.close()

    handler = logging.handlers.RotatingFileHandler(
        filename=str(log_path),
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    )
    handler.addFilter(CredentialScrubbingFilter())
    logger.addHandler(handler)
    return logger


def check_online_reachable(supabase_url: str, timeout: float = 2.0) -> bool:
    """Lightweight connectivity probe to the configured Supabase URL."""
    if not supabase_url:
        return False
    req = urllib.request.Request(supabase_url, method="HEAD")
    try:
        with urllib.request.urlopen(req, timeout=timeout):
            return True
    except urllib.error.HTTPError:
        # Receiving an HTTP status (even 401/404) proves the remote server is reachable.
        return True
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


AUTO_BACKUP_PREFIXES = ("pre_pull_", "pre_sync_", "pre_restore_")
_BACKUP_STAMP_RE = re.compile(r"(\d{8}_\d{6}(?:_\d+)?)")


def _backup_sort_key(path: Path) -> tuple[str, float, str]:
    match = _BACKUP_STAMP_RE.search(path.name)
    stamp = match.group(1) if match else ""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = 0.0
    return (stamp, mtime, path.name)


def prune_safety_backups(backup_dir: Path, retention: int = 20) -> list[str]:
    """Keep only the latest `retention` automatic .db safety backups.

    Never deletes manual JSON exports or unrelated files.
    """
    backup_dir = Path(backup_dir).resolve()
    if not backup_dir.is_dir():
        return []
    keep = max(0, int(retention))
    auto_files = [
        p
        for p in backup_dir.iterdir()
        if p.is_file() and p.suffix == ".db" and p.name.startswith(AUTO_BACKUP_PREFIXES)
    ]
    auto_files.sort(key=_backup_sort_key, reverse=True)
    deleted: list[str] = []
    for stale in auto_files[keep:]:
        try:
            stale.unlink()
            deleted.append(stale.name)
        except OSError:
            continue
    return deleted


def _parse_content_range_total(header_value: str | None) -> int | None:
    if not header_value or "/" not in header_value:
        return None
    raw_total = header_value.split("/", 1)[1].strip()
    if raw_total.isdigit():
        return int(raw_total)
    return None


def fetch_table_from_supabase(
    supabase_url: str,
    anon_key: str,
    table_name: str,
    *,
    page_size: int = 1000,
    timeout: float = 30.0,
    missing_tables: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Fetch every row of a single table via PostgREST Range pagination."""
    base_url = supabase_url.rstrip("/")
    encoded_table = urllib.parse.quote(table_name, safe="")
    url = f"{base_url}/rest/v1/{encoded_table}?select=*"

    all_rows: list[dict[str, Any]] = []
    start = 0
    step = max(1, int(page_size))

    while True:
        end = start + step - 1
        req = urllib.request.Request(
            url,
            method="GET",
            headers={
                "apikey": anon_key,
                "Authorization": f"Bearer {anon_key}",
                "Accept": "application/json",
                "Range": f"{start}-{end}",
                "Range-Unit": "items",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_body = resp.read().decode("utf-8")
                content_range = resp.headers.get("Content-Range")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="ignore")[:300]
            if exc.code == 404 and ("PGRST205" in detail or "Could not find the table" in detail):
                if missing_tables is not None and table_name not in missing_tables:
                    missing_tables.append(table_name)
                return []
            raise RuntimeError(
                f"Upstream error pulling table '{table_name}' (HTTP {exc.code}): {detail}"
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError(
                f"Network error pulling table '{table_name}': {exc}"
            ) from exc

        try:
            page = json.loads(raw_body)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"Invalid JSON returned for table '{table_name}': {exc}") from exc

        if not isinstance(page, list):
            raise RuntimeError(f"Expected JSON array for table '{table_name}', got {type(page).__name__}")

        all_rows.extend(page)
        if not page:
            break

        total = _parse_content_range_total(content_range)
        start += len(page)
        if total is not None and start >= total:
            break
        if len(page) < step:
            break

    return all_rows


def pull_all_tables(
    supabase_url: str,
    anon_key: str,
    system_tables: dict[str, dict[str, Any]],
    *,
    page_size: int = 1000,
    timeout: float = 30.0,
    missing_tables: list[str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Fetch all registered System Tables fully into memory before replacing local SQLite."""
    snapshot: dict[str, list[dict[str, Any]]] = {}
    for table_name in system_tables:
        snapshot[table_name] = fetch_table_from_supabase(
            supabase_url,
            anon_key,
            table_name,
            page_size=page_size,
            timeout=timeout,
            missing_tables=missing_tables,
        )
    return snapshot


SYNC_BATCH_SIZE = 100


def compact_sync_queue(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse repeated queue operations per (table_name, record_pk) ordered by seq ASC.

    Rules:
    - UPSERT -> UPSERT: single UPSERT with latest payload_json
    - UPSERT -> DELETE: single DELETE (payload_json=None)
    - DELETE -> UPSERT: single UPSERT with latest payload_json
    - DELETE -> DELETE: single DELETE
    """
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    order: list[tuple[str, str]] = []

    for row in rows:
        table_name = str(row["table_name"])
        record_pk = str(row["record_pk"])
        op = str(row["operation"]).upper()
        seq = int(row["seq"])
        key = (table_name, record_pk)
        if key not in by_key:
            order.append(key)
            by_key[key] = {
                "table_name": table_name,
                "record_pk": record_pk,
                "operation": op,
                "payload_json": row.get("payload_json") if op == "UPSERT" else None,
                "source_seqs": [seq],
            }
        else:
            entry = by_key[key]
            entry["operation"] = op
            entry["payload_json"] = row.get("payload_json") if op == "UPSERT" else None
            entry["source_seqs"].append(seq)

    return [by_key[k] for k in order]


def push_upsert_batch_to_supabase(
    supabase_url: str,
    anon_key: str,
    table_name: str,
    pk_col: str,
    records: list[dict[str, Any]],
    *,
    timeout: float = 30.0,
) -> tuple[bool, int, str]:
    """Push a batch of upserts via PostgREST on_conflict + resolution=merge-duplicates."""
    base_url = supabase_url.rstrip("/")
    encoded_table = urllib.parse.quote(table_name, safe="")
    encoded_pk = urllib.parse.quote(pk_col, safe="")
    url = f"{base_url}/rest/v1/{encoded_table}?on_conflict={encoded_pk}"
    payload = json.dumps(records, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={
            "apikey": anon_key,
            "Authorization": f"Bearer {anon_key}",
            "Content-Type": "application/json; charset=utf-8",
            "Prefer": "resolution=merge-duplicates,return=minimal",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            code = resp.status
        return (200 <= code < 300), code, ""
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="ignore")[:500]
        return False, exc.code, scrub_sensitive_text(f"HTTP {exc.code}: {detail}")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return False, 0, scrub_sensitive_text(str(exc))


def push_delete_to_supabase(
    supabase_url: str,
    anon_key: str,
    table_name: str,
    pk_col: str,
    record_pk: str,
    *,
    timeout: float = 30.0,
) -> tuple[bool, int, str]:
    """Send an explicit DELETE by primary key to Supabase REST to prevent Ghost Deletes."""
    base_url = supabase_url.rstrip("/")
    encoded_table = urllib.parse.quote(table_name, safe="")
    encoded_pk = urllib.parse.quote(pk_col, safe="")
    encoded_val = urllib.parse.quote(str(record_pk), safe="")
    url = f"{base_url}/rest/v1/{encoded_table}?{encoded_pk}=eq.{encoded_val}"
    req = urllib.request.Request(
        url,
        method="DELETE",
        headers={
            "apikey": anon_key,
            "Authorization": f"Bearer {anon_key}",
            "Prefer": "return=minimal",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            code = resp.status
        return (200 <= code < 300), code, ""
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="ignore")[:500]
        return False, exc.code, scrub_sensitive_text(f"HTTP {exc.code}: {detail}")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return False, 0, scrub_sensitive_text(str(exc))


def list_backup_files(backup_dir: Path) -> list[dict[str, Any]]:
    """List direct .db and .json backup files inside backup_dir, newest first."""
    backup_dir = Path(backup_dir).resolve()
    if not backup_dir.is_dir():
        return []
    entries: list[tuple[tuple[float, str], dict[str, Any]]] = []
    for p in backup_dir.iterdir():
        if not p.is_file():
            continue
        suffix = p.suffix.lower()
        if suffix not in (".db", ".json"):
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        created_iso = (
            dt.datetime.fromtimestamp(st.st_mtime, tz=dt.timezone.utc)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z")
        )
        entries.append(
            (
                (st.st_mtime, p.name),
                {
                    "name": p.name,
                    "size_kb": round(st.st_size / 1024.0, 2),
                    "created_at": created_iso,
                    "type": suffix.lstrip("."),
                },
            )
        )
    entries.sort(key=lambda item: item[0], reverse=True)
    return [item[1] for item in entries]


def validate_backup_filename(
    backup_dir: Path,
    raw_name: Any,
    *,
    allowed_suffixes: tuple[str, ...] = (".db",),
) -> tuple[Path | None, int, str]:
    """Validate a requested backup filename strictly against path traversal."""
    if not isinstance(raw_name, str) or not raw_name.strip():
        return None, 400, "اسم ملف النسخة الاحتياطية مطلوب."
    name = raw_name.strip()
    if "\x00" in name or "/" in name or "\\" in name or ".." in name:
        return None, 400, "اسم ملف غير صالح."
    if Path(name).name != name:
        return None, 400, "اسم ملف غير صالح."
    if Path(name).suffix.lower() not in allowed_suffixes:
        return None, 400, f"امتداد الملف غير مسموح به ({', '.join(allowed_suffixes)})."

    resolved_dir = Path(backup_dir).resolve()
    target = (resolved_dir / name).resolve()
    if target.parent != resolved_dir:
        return None, 400, "مسار الملف خارج مجلد النسخ الاحتياطي."
    if not target.is_file():
        return None, 404, f"ملف النسخة الاحتياطية غير موجود: {name}"
    return target, 200, ""


EXTERNAL_PORTAL_PAGES = frozenset({
    "teacher-portal.html",
    "parent-services.html",
    "complaint-form.html",
    "complaint-admin.html",
})

EXPORT_TEMPLATES: tuple[tuple[str, str], ...] = (
    ("templates", "TAP a.xlsx"),
    ("templates", "TAP b.xlsx"),
    ("templates", "GHONE.xlsm"),
    ("templates", "GHTWO.xlsm"),
    ("templates", "GHTHREE.xlsm"),
    ("templates", "agm.xlsm"),
    ("templates", "taqv2.xlsm"),
    ("templates", "stcv3.xlsm"),
    ("templates", "TADDST.xlsm"),
    ("TEAMEZAN", "agstm.xlsm"),
    ("TEAMEZAN", "ADD DATA AGR.pdf"),
)

EXPLICIT_MIME_TYPES: dict[str, str] = {
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ttf": "font/ttf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xlsm": "application/vnd.ms-excel.sheet.macroEnabled.12",
    ".pdf": "application/pdf",
}

# Ordered longest-match-first so pinned Chart.js URL rewrites before unpinned base URL.
ASSET_URL_REWRITES: tuple[tuple[str, str], ...] = (
    (
        "https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js",
        "/vendor/chart.umd.min.js",
    ),
    ("https://cdn.jsdelivr.net/npm/chart.js", "/vendor/chart.umd.min.js"),
    ("https://cdn.jsdelivr.net/npm/@supabase/supabase-js@2", "/vendor/supabase.min.js"),
    ("https://cdn.jsdelivr.net/npm/sweetalert2@11", "/vendor/sweetalert2.all.min.js"),
    ("https://cdn.tailwindcss.com", "/vendor/tailwind.min.js"),
    (
        "https://cdnjs.cloudflare.com/ajax/libs/xlsx/0.18.5/xlsx.full.min.js",
        "/vendor/xlsx.full.min.js",
    ),
    (
        "https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css",
        "/vendor/fontawesome/css/all.min.css",
    ),
    (
        "https://cdnjs.cloudflare.com/ajax/libs/html2canvas/1.4.1/html2canvas.min.js",
        "/vendor/html2canvas.min.js",
    ),
    (
        "https://cdnjs.cloudflare.com/ajax/libs/FileSaver.js/2.0.5/FileSaver.min.js",
        "/vendor/FileSaver.min.js",
    ),
    (
        "https://cdnjs.cloudflare.com/ajax/libs/jszip/3.10.1/jszip.min.js",
        "/vendor/jszip.min.js",
    ),
    (
        "https://cdnjs.cloudflare.com/ajax/libs/xlsx-populate/1.21.0/xlsx-populate.min.js",
        "/vendor/xlsx-populate.min.js",
    ),
    (
        "https://cdnjs.cloudflare.com/ajax/libs/exceljs/4.3.0/exceljs.min.js",
        "/vendor/exceljs.min.js",
    ),
    (
        "https://cdn-icons-png.flaticon.com/512/3135/3135715.png",
        "/vendor/default-avatar.png",
    ),
)

_CAIRO_URL_RE = re.compile(
    r"""https?://fonts\.googleapis\.com/css2\?family=Cairo[^"'`\s>)]*""",
    re.IGNORECASE,
)
_TEMPLATE_URL_RE = re.compile(
    r"""https?://[^"'`\s>)]+/storage/v1/object/public/(templates|TEAMEZAN)/([^"'`\s>)?]+)(?:\?nocache=(?:\$\{[^}]+\}|[^"'`\s>)]*))?""",
    re.IGNORECASE,
)


def rewrite_html_assets(html_text: str) -> str:
    """Rewrite CDN, Cairo font, default avatar, and Export Template URLs to /vendor/..."""
    rewritten = html_text
    for src, dst in ASSET_URL_REWRITES:
        rewritten = rewritten.replace(src, dst)
    rewritten = _CAIRO_URL_RE.sub("/vendor/fonts/cairo.css", rewritten)
    rewritten = _TEMPLATE_URL_RE.sub(lambda m: f"/vendor/{m.group(1)}/{m.group(2)}", rewritten)
    return rewritten


def render_external_portal_offline_notice(portal_name: str) -> bytes:
    """Return a clean RTL Arabic notice page for External Portals accessed offline on localhost."""
    safe_name = portal_name.replace("<", "&lt;").replace(">", "&gt;")
    html = f"""<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>خدمة تتطلب الاتصال بالإنترنت</title>
  <link rel="stylesheet" href="/vendor/fonts/cairo.css">
  <style>
    body {{
      margin: 0;
      min-height: 100vh;
      display: flex;
      align-items: center;
      justify-content: center;
      background: #f8fafc;
      color: #0f172a;
      font-family: "Cairo", Tahoma, Arial, sans-serif;
      padding: 24px;
      box-sizing: border-box;
    }}
    .card {{
      max-width: 540px;
      width: 100%;
      background: #ffffff;
      border: 1px solid #cbd5e1;
      border-top: 5px solid #dc2626;
      border-radius: 14px;
      padding: 28px 32px;
      text-align: center;
      box-shadow: 0 10px 25px rgba(15, 23, 42, 0.08);
    }}
    h1 {{ margin: 0 0 12px; font-size: 22px; color: #991b1b; }}
    p {{ margin: 0 0 18px; line-height: 1.8; color: #334155; font-size: 15px; }}
    .portal {{ font-family: monospace; background: #f1f5f9; padding: 2px 8px; border-radius: 6px; direction: ltr; display: inline-block; }}
    a {{
      display: inline-block;
      background: #1d4ed8;
      color: #ffffff;
      text-decoration: none;
      padding: 10px 22px;
      border-radius: 10px;
      font-weight: 700;
      font-size: 14px;
    }}
    a:hover {{ background: #1e40af; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>هذه البوابة تتطلب الاتصال بالإنترنت</h1>
    <p>
      الصفحة <span class="portal">{safe_name}</span> جزء من <strong>البوابة الخارجية</strong>، وهي تعمل عبر الإنترنت فقط وخارج نطاق وضع التشغيل المحلي الطارئ.
    </p>
    <p>
      يرجى توصيل الجهاز بالإنترنت أو فتح الرابط السحابي عند الحاجة، بينما تبقى جميع صفحات <strong>المنظومة الإدارية</strong> متاحة محلياً.
    </p>
    <a href="/index.html">العودة إلى الصفحة الرئيسية</a>
  </div>
</body>
</html>
"""
    return html.encode("utf-8")


def _has_valid_template_magic(filename: str, data: bytes) -> bool:
    if not data:
        return False
    lower = filename.lower()
    if lower.endswith(".pdf"):
        return data.startswith(b"%PDF-")
    if lower.endswith((".xlsx", ".xlsm")):
        return data.startswith(b"PK\x03\x04")
    return True


def refresh_export_templates(
    supabase_url: str,
    vendor_dir: Path,
    *,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Atomically download all 11 static Export Templates into vendor_dir."""
    base_url = supabase_url.rstrip("/")
    refreshed = 0
    errors: list[dict[str, str]] = []

    for bucket, filename in EXPORT_TEMPLATES:
        encoded = urllib.parse.quote(filename, safe="")
        url = f"{base_url}/storage/v1/object/public/{bucket}/{encoded}"
        dest_dir = Path(vendor_dir).resolve() / bucket
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_path = dest_dir / filename
        tmp_path = dest_dir / f".{filename}.{uuid.uuid4().hex[:8]}.tmp"

        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
            if not _has_valid_template_magic(filename, data):
                raise ValueError(f"Invalid file header returned for {bucket}/{filename}")
            tmp_path.write_bytes(data)
            os.replace(tmp_path, dest_path)
            refreshed += 1
        except Exception as exc:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            errors.append({"template": f"{bucket}/{filename}", "error": scrub_sensitive_text(str(exc))})

    return {
        "templates_refreshed": refreshed,
        "templates_total": len(EXPORT_TEMPLATES),
        "template_errors": errors,
    }


class LocalServer(http.server.ThreadingHTTPServer):
    """Threading HTTP server bound exclusively to 127.0.0.1."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_class: type[http.server.BaseHTTPRequestHandler],
        *,
        base_dir: Path,
        config: dict[str, Any],
        db: LocalDatabase,
        logger: logging.Logger,
        online_checker: Callable[[], bool] | None = None,
    ):
        if server_address[0] != LOOPBACK_HOST:
            raise ValueError(f"Server must bind to {LOOPBACK_HOST}, got {server_address[0]!r}")
        self.base_dir = base_dir.resolve()
        self.config = config
        self.db = db
        self.logger = logger
        self.online_checker = online_checker or (
            lambda: check_online_reachable(
                str(self.config.get("supabase_url", "")),
                timeout=float(self.config.get("online_check_timeout", 2.0)),
            )
        )
        super().__init__(server_address, handler_class)

    def server_close(self) -> None:
        try:
            super().server_close()
        finally:
            self.db.close()
            for handler in list(self.logger.handlers):
                self.logger.removeHandler(handler)
                handler.close()


class LocalRequestHandler(http.server.BaseHTTPRequestHandler):
    """HTTP router skeleton ready for Tickets 02–05 to extend."""

    server: LocalServer
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        self.server.logger.info("%s - %s", self.client_address[0], fmt % args)

    def _send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header(
            "Access-Control-Allow-Methods", "GET, HEAD, POST, PATCH, PUT, DELETE, OPTIONS"
        )
        self.send_header(
            "Access-Control-Allow-Headers",
            "Content-Type, Authorization, apikey, Prefer, Range, Accept, Accept-Profile, Content-Profile",
        )
        self.send_header("Access-Control-Expose-Headers", "Content-Range, Range-Unit")

    def _send_json(
        self,
        status: int,
        payload: Any,
        *,
        head_only: bool = False,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self._send_cors_headers()
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def _send_empty(
        self,
        status: int,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.close_connection = True
        self.send_response(status)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self._send_cors_headers()
        self.end_headers()

    def _build_health_payload(self, *, skip_online: bool = False) -> dict[str, Any]:
        try:
            stats = self.server.db.get_health_stats()
            ok = True
        except sqlite3.Error as exc:
            self.server.logger.error("Health check DB error: %s", exc)
            stats = {
                "db_ready": False,
                "roles_count": 0,
                "pending_sync": 0,
                "failed_sync": 0,
                "last_pull_at": None,
            }
            ok = False

        if skip_online:
            online = False
        else:
            try:
                online = bool(self.server.online_checker())
            except Exception:
                online = False

        return {
            "ok": ok,
            "mode": "local",
            "db_path": str(self.server.db.db_path),
            "db_ready": stats["db_ready"],
            "roles_count": stats["roles_count"],
            "pending_sync": stats["pending_sync"],
            "failed_sync": stats["failed_sync"],
            "last_pull_at": stats["last_pull_at"],
            "online_reachable": online,
        }

    def _handle_api_request(
        self, path: str, query: str = "", *, head_only: bool = False
    ) -> bool:
        if path == "/api/health":
            params = urllib.parse.parse_qs(query)
            skip_online_val = params.get("skip_online", ["0"])[0].strip().lower()
            skip_online = skip_online_val in ("1", "true", "yes")
            payload = self._build_health_payload(skip_online=skip_online)
            status = 200 if payload["ok"] else 503
            self._send_json(status, payload, head_only=head_only)
            return True
        if path == "/api/sync/status":
            try:
                payload = self.server.db.get_sync_status()
                self._send_json(200, payload, head_only=head_only)
            except sqlite3.Error as exc:
                self.server.logger.error("Sync status error: %s", exc)
                self._send_json(500, {"ok": False, "error": str(exc)}, head_only=head_only)
            return True
        if path == "/api/backup/list":
            backup_dir: Path = self.server.config["backup_dir_resolved"]
            files = list_backup_files(backup_dir)
            self._send_json(200, {"ok": True, "files": files}, head_only=head_only)
            return True
        if path == "/api/backup/download":
            params = urllib.parse.parse_qs(query)
            raw_name = params.get("filename", [""])[0]
            backup_dir = self.server.config["backup_dir_resolved"]
            target, err_code, err_msg = validate_backup_filename(
                backup_dir, raw_name, allowed_suffixes=(".db", ".json")
            )
            if target is None:
                self._send_json(err_code, {"ok": False, "error": err_msg}, head_only=head_only)
                return True
            data = target.read_bytes()
            ctype = "application/json; charset=utf-8" if target.suffix.lower() == ".json" else "application/octet-stream"
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Disposition", f'attachment; filename="{target.name}"')
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            self._send_cors_headers()
            self.end_headers()
            if not head_only:
                self.wfile.write(data)
            return True
        if path.startswith("/api/"):
            self._send_json(
                404,
                {"ok": False, "error": f"Unknown API endpoint: {path}"},
                head_only=head_only,
            )
            return True
        return False

    def _is_blocked_static_target(self, target: Path, rel_parts: tuple[str, ...]) -> bool:
        if not rel_parts:
            return True
        blocked_prefixes = {p.casefold() for p in BLOCKED_STATIC_PREFIXES}
        blocked_files = {f.casefold() for f in BLOCKED_STATIC_FILES}
        if rel_parts[0].casefold() in blocked_prefixes:
            return True
        if len(rel_parts) == 1 and rel_parts[0].casefold() in blocked_files:
            return True

        target_folded = str(target.resolve()).casefold()
        for cfg_key in ("db_path_resolved", "backup_dir_resolved", "log_path_resolved"):
            raw_protected = self.server.config.get(cfg_key)
            if not raw_protected:
                continue
            protected_resolved = Path(raw_protected).resolve()
            protected_folded = str(protected_resolved).casefold()
            if target_folded == protected_folded:
                return True
            if cfg_key == "backup_dir_resolved":
                prefix = protected_folded.rstrip(os.sep) + os.sep
                if target_folded.startswith(prefix):
                    return True
            else:
                # Also block SQLite WAL/SHM sidecars and rotated log files.
                if target_folded.startswith(protected_folded + "-") or target_folded.startswith(protected_folded + "."):
                    return True
        return False

    def _serve_static(self, raw_path: str, *, head_only: bool = False) -> None:
        rel_str = urllib.parse.unquote(raw_path).replace("\\", "/").lstrip("/") or "index.html"
        if any(part == ".." for part in Path(rel_str).parts):
            self._send_json(403, {"ok": False, "error": "Forbidden"}, head_only=head_only)
            return

        base_dir = self.server.base_dir.resolve()
        target = (base_dir / rel_str).resolve()
        try:
            rel_target = target.relative_to(base_dir)
        except ValueError:
            self._send_json(403, {"ok": False, "error": "Forbidden"}, head_only=head_only)
            return

        if self._is_blocked_static_target(target, rel_target.parts):
            self._send_json(403, {"ok": False, "error": "Forbidden"}, head_only=head_only)
            return

        if not target.is_file():
            if rel_str.casefold() == "favicon.ico":
                logo_path = base_dir / "logo.png"
                if logo_path.is_file():
                    data = logo_path.read_bytes()
                    self.close_connection = True
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Cache-Control", "public, max-age=86400")
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Connection", "close")
                    self._send_cors_headers()
                    self.end_headers()
                    if not head_only:
                        self.wfile.write(data)
                    return
                self.send_response(204)
                self._send_cors_headers()
                self.end_headers()
                return
            self._send_json(404, {"ok": False, "error": "Not found"}, head_only=head_only)
            return

        # Out-of-scope External Portals show an online-only notice on localhost when offline.
        if (
            len(rel_target.parts) == 1
            and rel_target.parts[0].casefold() in {p.casefold() for p in EXTERNAL_PORTAL_PAGES}
        ):
            try:
                online = bool(self.server.online_checker())
            except Exception:
                online = False
            if not online:
                notice = render_external_portal_offline_notice(target.name)
                self.close_connection = True
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(notice)))
                self.send_header("Connection", "close")
                self._send_cors_headers()
                self.end_headers()
                if not head_only:
                    self.wfile.write(notice)
                return

        suffix = target.suffix.lower()
        content_type = EXPLICIT_MIME_TYPES.get(suffix)
        if content_type is None:
            guessed, _ = mimetypes.guess_type(str(target))
            content_type = guessed or "application/octet-stream"
            if content_type.startswith("text/") or content_type in ("application/javascript", "application/json"):
                content_type = f"{content_type}; charset=utf-8"

        if (
            suffix == ".html"
            and not (
                len(rel_target.parts) == 1
                and rel_target.parts[0].casefold() in {p.casefold() for p in EXTERNAL_PORTAL_PAGES}
            )
        ):
            html_text = target.read_text(encoding="utf-8", errors="replace")
            data = rewrite_html_assets(html_text).encode("utf-8")
        else:
            data = target.read_bytes()

        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        if suffix == ".html":
            self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self._send_cors_headers()
        self.end_headers()
        if not head_only:
            self.wfile.write(data)

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._send_cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if self._handle_api_request(parsed.path, parsed.query, head_only=True):
            return
        if parsed.path.startswith("/rest/v1/"):
            self._handle_rest_request("HEAD", parsed.path, parsed.query, head_only=True)
            return
        self._serve_static(parsed.path, head_only=True)

    def _read_json_any(self) -> Any:
        raw_len = self.headers.get("Content-Length")
        if not raw_len:
            return None
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length header") from exc
        if length <= 0:
            return None
        raw = self.rfile.read(length).decode("utf-8")
        if not raw.strip():
            return None
        return json.loads(raw)

    def _read_json_body(self) -> dict[str, Any]:
        parsed = self._read_json_any()
        if parsed is None:
            return {}
        if not isinstance(parsed, dict):
            raise ValueError("Request body must be a JSON object")
        return parsed

    def _send_postgrest_error(self, status: int, code: str, message: str, *, details: str | None = None) -> None:
        self._send_json(
            status,
            {"code": code, "details": details, "hint": None, "message": message},
        )

    def _send_single_or_error(
        self,
        status: int,
        items: list[dict[str, Any]],
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        if len(items) != 1:
            self._send_postgrest_error(
                406,
                "PGRST116",
                "JSON object requested, multiple (or no) rows returned",
                details=f"The result contains {len(items)} rows",
            )
            return
        self._send_json(status, items[0], extra_headers=extra_headers)

    def _handle_rest_request(
        self,
        method: str,
        path: str,
        query: str,
        *,
        head_only: bool = False,
    ) -> None:
        table_name = urllib.parse.unquote(path[len("/rest/v1/"):]).strip("/")
        if not table_name or "/" in table_name:
            self._send_postgrest_error(404, "PGRST205", f"Could not find the table '{table_name}'")
            return
        if table_name not in self.server.db.system_tables:
            self._send_postgrest_error(
                404,
                "PGRST205",
                f"Could not find the table 'public.{table_name}' in the schema cache",
            )
            return

        query_params = urllib.parse.parse_qs(query, keep_blank_values=True)
        prefer = _parse_prefer_header(self.headers.get("Prefer"))
        accept = (self.headers.get("Accept") or "").lower()
        wants_single = "application/vnd.pgrst.object+json" in accept
        wants_rep = "return=representation" in prefer
        wants_count = "count=exact" in prefer or head_only
        select_param = query_params.get("select", ["*"])[0]

        try:
            if method in ("GET", "HEAD"):
                rows, total, start_idx = self.server.db.rest_select(
                    table_name,
                    query_params,
                    range_header=self.headers.get("Range"),
                )
                extra_headers: dict[str, str] = {}
                if wants_count or self.headers.get("Range"):
                    extra_headers["Content-Range"] = _format_content_range(
                        start_idx, len(rows), total
                    )
                if head_only:
                    self._send_empty(200, extra_headers=extra_headers)
                    return
                if wants_single:
                    self._send_single_or_error(200, rows, extra_headers=extra_headers)
                    return
                status = 206 if (self.headers.get("Range") and len(rows) < total) else 200
                self._send_json(status, rows, extra_headers=extra_headers)
                return

            if method == "POST":
                on_conflict_vals = query_params.get("on_conflict")
                if on_conflict_vals:
                    expected_pk = str(self.server.db.system_tables[table_name]["pk"])
                    requested_col = on_conflict_vals[0].strip()
                    if requested_col and requested_col != expected_pk:
                        raise ValueError(
                            f"Unsupported on_conflict column '{requested_col}' for table '{table_name}' (expected primary key '{expected_pk}')"
                        )
                raw_payload = self._read_json_any()
                if isinstance(raw_payload, dict):
                    records = [raw_payload]
                elif isinstance(raw_payload, list):
                    records = raw_payload
                else:
                    raise ValueError("POST payload must be a JSON object or array")
                merge_duplicates = "resolution=merge-duplicates" in prefer
                ignore_duplicates = "resolution=ignore-duplicates" in prefer
                saved = self.server.db.rest_insert_or_upsert(
                    table_name,
                    records,
                    merge_duplicates=merge_duplicates,
                    ignore_duplicates=ignore_duplicates,
                )
                projected = [_project_row(r, select_param) for r in saved]
                status = 200 if merge_duplicates else 201
                if wants_single:
                    self._send_single_or_error(status, projected)
                    return
                if wants_rep:
                    self._send_json(status, projected)
                    return
                self._send_empty(status)
                return

            if method == "PATCH":
                patch_fields = self._read_json_body()
                updated = self.server.db.rest_update(table_name, patch_fields, query_params)
                projected = [_project_row(r, select_param) for r in updated]
                if wants_single:
                    self._send_single_or_error(200, projected)
                    return
                if wants_rep:
                    self._send_json(200, projected)
                    return
                self._send_empty(204)
                return

            if method == "DELETE":
                deleted = self.server.db.rest_delete(table_name, query_params)
                projected = [_project_row(r, select_param) for r in deleted]
                if wants_rep:
                    self._send_json(200, projected)
                    return
                self._send_empty(204)
                return

            self._send_postgrest_error(405, "PGRST102", f"Unsupported method: {method}")
        except UnknownTableError as exc:
            self._send_postgrest_error(404, "PGRST205", str(exc))
        except DuplicateKeyError as exc:
            self._send_postgrest_error(409, "23505", str(exc))
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_postgrest_error(400, "22P02", str(exc))
        except sqlite3.Error as exc:
            self.server.logger.error("REST %s %s DB error: %s", method, path, exc)
            self._send_postgrest_error(500, "XX000", str(exc))

    def _handle_backup_pull(self) -> None:
        try:
            body = self._read_json_body()
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json(400, {"ok": False, "error": f"طلب غير صالح: {exc}"})
            return

        force_overwrite = bool(body.get("force_overwrite", False))
        refresh_templates = bool(body.get("refresh_templates", False))

        pending_sync, failed_sync = self.server.db.get_pending_and_failed_counts()
        if (pending_sync + failed_sync) > 0 and not force_overwrite:
            self._send_json(
                409,
                {
                    "ok": False,
                    "error": "توجد تعديلات محلية غير متزامنة في طابور المزامنة. نفّذ المزامنة التفاضلية أولاً أو فعّل الاستبدال القسري.",
                    "pending_sync": pending_sync,
                    "failed_sync": failed_sync,
                },
            )
            return

        supabase_url = str(self.server.config.get("supabase_url", "")).strip()
        anon_key = resolve_supabase_anon_key(self.server.config, self.server.base_dir)
        if not supabase_url or not anon_key:
            self._send_json(
                500,
                {"ok": False, "error": "إعدادات الاتصال بـ Supabase غير مكتملة."},
            )
            return

        # Fetch all 11 tables completely into memory BEFORE touching local SQLite or creating backups.
        missing_tables: list[str] = []
        try:
            snapshot = pull_all_tables(
                supabase_url,
                anon_key,
                self.server.db.system_tables,
                page_size=1000,
                timeout=30.0,
                missing_tables=missing_tables,
            )
        except Exception as exc:
            self.server.logger.error("Cloud pull failed before local commit: %s", exc)
            self._send_json(502, {"ok": False, "error": f"تعذر السحب من السحابة: {exc}"})
            return

        if missing_tables:
            self.server.logger.warning(
                "Skipped missing upstream Supabase tables during pull (PGRST205): %s",
                ", ".join(missing_tables),
            )

        backup_dir: Path = self.server.config["backup_dir_resolved"]
        retention = int(self.server.config.get("backup_retention", 20))
        pulled_at = utc_now_iso()

        try:
            backup_info = self.server.db.create_safety_backup(
                backup_dir,
                prefix="pre_pull",
                trigger_type="MANUAL_PULL",
                reason="force_overwrite" if force_overwrite else "manual_pull",
            )
            result = self.server.db.replace_all_tables(
                snapshot,
                clear_sync_queue=force_overwrite,
                pulled_at=pulled_at,
            )
        except Exception as exc:
            self.server.logger.error("Cloud pull local commit failed: %s", exc)
            self._send_json(500, {"ok": False, "error": f"فشل حفظ البيانات محلياً: {exc}"})
            return

        template_info: dict[str, Any] = {
            "templates_refreshed": 0,
            "templates_total": len(EXPORT_TEMPLATES),
            "template_errors": [],
        }
        if refresh_templates:
            template_info = refresh_export_templates(
                supabase_url,
                self.server.base_dir / "vendor",
                timeout=30.0,
            )

        pruned = prune_safety_backups(backup_dir, retention=retention)
        self.server.logger.info(
            "Cloud pull completed (total_rows=%d, backup=%s, pruned=%d, force_overwrite=%s, templates_refreshed=%d)",
            result["total_rows"],
            backup_info["filename"],
            len(pruned),
            force_overwrite,
            template_info["templates_refreshed"],
        )
        self._send_json(
            200,
            {
                "ok": True,
                "backup_file": backup_info["filename"],
                "pruned_backups": pruned,
                "tables": result["tables"],
                "total_rows": result["total_rows"],
                "pulled_at": result["pulled_at"],
                "refresh_templates_requested": refresh_templates,
                "templates_refreshed": template_info["templates_refreshed"],
                "templates_total": template_info["templates_total"],
                "template_errors": template_info["template_errors"],
                "queue_cleared": bool(force_overwrite and (pending_sync + failed_sync) > 0),
                "missing_tables": missing_tables,
            },
        )

    def _handle_sync_push(self) -> None:
        try:
            body = self._read_json_body()
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json(400, {"ok": False, "error": f"طلب غير صالح: {exc}"})
            return

        retry_failed_only = bool(body.get("retry_failed_only", False))

        # Check cloud reachability first — do not touch queue or create a backup while offline.
        try:
            online = bool(self.server.online_checker())
        except Exception:
            online = False
        if not online:
            self._send_json(
                503,
                {"ok": False, "error": "لا يمكن الوصول إلى السحابة حالياً. تحقق من اتصال الإنترنت ثم أعد المحاولة."},
            )
            return

        supabase_url = str(self.server.config.get("supabase_url", "")).strip()
        anon_key = resolve_supabase_anon_key(self.server.config, self.server.base_dir)
        if not supabase_url or not anon_key:
            self._send_json(
                500,
                {"ok": False, "error": "إعدادات الاتصال بـ Supabase غير مكتملة."},
            )
            return

        raw_rows = self.server.db.get_sync_queue_rows(failed_only=retry_failed_only)
        compacted = compact_sync_queue(raw_rows)
        if not compacted:
            self._send_json(
                200,
                {"ok": True, "synced": 0, "failed": 0, "backup_file": None, "errors": []},
            )
            return

        backup_dir: Path = self.server.config["backup_dir_resolved"]
        retention = int(self.server.config.get("backup_retention", 20))
        backup_info = self.server.db.create_safety_backup(
            backup_dir,
            prefix="pre_sync",
            trigger_type="PRE_SYNC",
            reason="retry_failed_only" if retry_failed_only else "delta_sync",
        )

        synced_count = 0
        failed_count = 0
        errors: list[dict[str, Any]] = []
        now_iso = utc_now_iso()

        # Group UPSERT entries by table (batches of 100); keep DELETE entries for explicit per-PK push.
        upserts_by_table: dict[str, list[dict[str, Any]]] = {}
        deletes: list[dict[str, Any]] = []
        for entry in compacted:
            if entry["operation"] == "UPSERT":
                upserts_by_table.setdefault(entry["table_name"], []).append(entry)
            else:
                deletes.append(entry)

        def _mark_failed(entry: dict[str, Any], err_text: str) -> None:
            nonlocal failed_count
            self.server.db.mark_sync_queue_status(
                entry["source_seqs"],
                status="failed",
                error_message=err_text,
            )
            failed_count += 1
            errors.append(
                {
                    "table_name": entry["table_name"],
                    "record_key": entry["record_pk"],
                    "operation": entry["operation"],
                    "error": scrub_sensitive_text(err_text),
                }
            )

        for table_name, entries in upserts_by_table.items():
            table_meta = self.server.db.system_tables.get(table_name)
            if not table_meta:
                for entry in entries:
                    _mark_failed(entry, f"Unknown system table: {table_name}")
                continue
            pk_col = str(table_meta["pk"])

            prepared: list[tuple[dict[str, Any], dict[str, Any]]] = []
            for entry in entries:
                try:
                    raw_obj = json.loads(entry["payload_json"] or "{}")
                    if not isinstance(raw_obj, dict):
                        raise ValueError("payload_json is not a JSON object")
                    clean = sanitize_record(table_name, raw_obj)
                    prepared.append((entry, clean))
                except Exception as exc:
                    _mark_failed(entry, f"Invalid queued payload: {exc}")

            for i in range(0, len(prepared), SYNC_BATCH_SIZE):
                batch = prepared[i : i + SYNC_BATCH_SIZE]
                records = [item[1] for item in batch]
                ok, http_code, err_text = push_upsert_batch_to_supabase(
                    supabase_url, anon_key, table_name, pk_col, records
                )
                if ok:
                    all_seqs = [seq for entry, _ in batch for seq in entry["source_seqs"]]
                    self.server.db.mark_sync_queue_status(
                        all_seqs, status="synced", synced_at=now_iso
                    )
                    synced_count += len(batch)
                elif len(batch) > 1 and http_code in (400, 404, 409, 422):
                    # Isolate bad row(s) so healthy siblings in the same batch still succeed.
                    for entry, clean_rec in batch:
                        r_ok, _, r_err = push_upsert_batch_to_supabase(
                            supabase_url, anon_key, table_name, pk_col, [clean_rec]
                        )
                        if r_ok:
                            self.server.db.mark_sync_queue_status(
                                entry["source_seqs"], status="synced", synced_at=now_iso
                            )
                            synced_count += 1
                        else:
                            _mark_failed(entry, r_err)
                else:
                    for entry, _ in batch:
                        _mark_failed(entry, err_text)

        for entry in deletes:
            table_name = entry["table_name"]
            table_meta = self.server.db.system_tables.get(table_name)
            if not table_meta:
                _mark_failed(entry, f"Unknown system table: {table_name}")
                continue
            pk_col = str(table_meta["pk"])
            ok, _, err_text = push_delete_to_supabase(
                supabase_url, anon_key, table_name, pk_col, entry["record_pk"]
            )
            if ok:
                self.server.db.mark_sync_queue_status(
                    entry["source_seqs"], status="synced", synced_at=now_iso
                )
                synced_count += 1
            else:
                _mark_failed(entry, err_text)

        self.server.db.set_sync_meta("last_push_at", now_iso)
        self.server.db.set_sync_meta(
            "last_push_summary",
            json.dumps(
                {"synced": synced_count, "failed": failed_count, "backup_file": backup_info["filename"]},
                ensure_ascii=False,
            ),
        )
        pruned = prune_safety_backups(backup_dir, retention=retention)
        self.server.logger.info(
            "Delta sync finished (synced=%d, failed=%d, backup=%s, retry_failed_only=%s)",
            synced_count,
            failed_count,
            backup_info["filename"],
            retry_failed_only,
        )

        if failed_count == 0:
            status_code = 200
        elif synced_count > 0:
            status_code = 207
        else:
            status_code = 502

        self._send_json(
            status_code,
            {
                "ok": failed_count == 0,
                "synced": synced_count,
                "failed": failed_count,
                "backup_file": backup_info["filename"],
                "pruned_backups": pruned,
                "errors": errors,
            },
        )

    def _handle_backup_export_json(self) -> None:
        backup_dir: Path = self.server.config["backup_dir_resolved"]
        backup_dir.mkdir(parents=True, exist_ok=True)
        tables_snapshot, total_rows = self.server.db.export_all_tables_snapshot()
        now_utc = dt.datetime.now(dt.timezone.utc)
        exported_at = now_utc.isoformat(timespec="seconds").replace("+00:00", "Z")
        backup_obj = {
            "app": "MR_ZEZO_SCHOOL",
            "version": "2026_2027",
            "source": "local",
            "exported_at": exported_at,
            "arabic_date": now_utc.strftime("%Y-%m-%d %H:%M:%S UTC"),
            "tables": tables_snapshot,
        }
        filename = f"zezo_full_backup_{now_utc.strftime('%Y%m%d_%H%M%S_%f')}.json"
        target = backup_dir / filename
        raw_bytes = json.dumps(backup_obj, ensure_ascii=False, indent=2).encode("utf-8")
        target.write_bytes(raw_bytes)
        self.server.db.record_backup_history(
            filename=filename,
            trigger_type="EXPORT_JSON",
            file_path=target,
            size_bytes=len(raw_bytes),
            total_rows=total_rows,
            reason="manual_export_json",
            created_at=exported_at,
        )
        self._send_json(
            200,
            {
                "ok": True,
                "filename": filename,
                "total_rows": total_rows,
                "backup": backup_obj,
            },
        )

    def _handle_backup_import_json(self) -> None:
        try:
            body = self._read_json_body()
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json(400, {"ok": False, "error": f"ملف JSON غير صالح: {exc}"})
            return

        tables_payload = body.get("tables")
        if not isinstance(tables_payload, dict) or not tables_payload:
            self._send_json(400, {"ok": False, "error": "يجب أن يحتوي الملف على كائن tables غير فارغ."})
            return

        unknown = [t for t in tables_payload if t not in self.server.db.system_tables]
        if unknown:
            self._send_json(
                400,
                {"ok": False, "error": f"جداول غير معتمدة في ملف النسخة الاحتياطية: {', '.join(unknown)}"},
            )
            return

        backup_dir: Path = self.server.config["backup_dir_resolved"]
        retention = int(self.server.config.get("backup_retention", 20))
        try:
            safety_info = self.server.db.create_safety_backup(
                backup_dir,
                prefix="pre_restore",
                trigger_type="PRE_IMPORT_JSON",
                reason="before_import_json",
            )
            counts = self.server.db.replace_selected_tables(tables_payload)
        except (ValueError, sqlite3.Error) as exc:
            self.server.logger.error("JSON backup import failed: %s", exc)
            self._send_json(400, {"ok": False, "error": f"فشل استيراد النسخة الاحتياطية: {exc}"})
            return

        pruned = prune_safety_backups(backup_dir, retention=retention)
        self._send_json(
            200,
            {
                "ok": True,
                "backup_file": safety_info["filename"],
                "pruned_backups": pruned,
                "tables": counts,
                "total_rows": sum(counts.values()),
            },
        )

    def _handle_backup_restore(self) -> None:
        try:
            body = self._read_json_body()
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json(400, {"ok": False, "error": f"طلب غير صالح: {exc}"})
            return

        backup_dir: Path = self.server.config["backup_dir_resolved"]
        retention = int(self.server.config.get("backup_retention", 20))
        target, err_code, err_msg = validate_backup_filename(
            backup_dir, body.get("filename"), allowed_suffixes=(".db",)
        )
        if target is None:
            self._send_json(err_code, {"ok": False, "error": err_msg})
            return

        try:
            result = self.server.db.restore_from_db_backup(
                target, backup_dir, retention=retention
            )
        except sqlite3.Error as exc:
            self.server.logger.error("DB restore failed: %s", exc)
            self._send_json(500, {"ok": False, "error": f"فشل استعادة قاعدة البيانات: {exc}"})
            return

        self._send_json(200, {"ok": True, **result})

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path.startswith("/rest/v1/"):
            self._handle_rest_request("POST", parsed.path, parsed.query)
            return
        if parsed.path == "/api/backup/pull":
            self._handle_backup_pull()
            return
        if parsed.path == "/api/sync/push":
            self._handle_sync_push()
            return
        if parsed.path == "/api/backup/export-json":
            self._handle_backup_export_json()
            return
        if parsed.path == "/api/backup/import-json":
            self._handle_backup_import_json()
            return
        if parsed.path == "/api/backup/restore":
            self._handle_backup_restore()
            return
        if parsed.path.startswith("/api/"):
            self._send_json(404, {"ok": False, "error": f"Unknown API endpoint: {parsed.path}"})
            return
        self._send_json(405, {"ok": False, "error": "Method not allowed"})

    def do_PATCH(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path.startswith("/rest/v1/"):
            self._handle_rest_request("PATCH", parsed.path, parsed.query)
            return
        self._send_json(405, {"ok": False, "error": "Method not allowed"})

    def do_DELETE(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path.startswith("/rest/v1/"):
            self._handle_rest_request("DELETE", parsed.path, parsed.query)
            return
        self._send_json(405, {"ok": False, "error": "Method not allowed"})

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if self._handle_api_request(parsed.path, parsed.query, head_only=False):
            return
        if parsed.path.startswith("/rest/v1/"):
            self._handle_rest_request("GET", parsed.path, parsed.query)
            return
        self._serve_static(parsed.path, head_only=False)


def create_server(
    base_dir: Path | str | None = None,
    config_path: Path | str | None = None,
    port: int | None = None,
    online_checker: Callable[[], bool] | None = None,
) -> LocalServer:
    resolved_base = Path(base_dir or Path(__file__).resolve().parent.parent).resolve()
    cfg_path = Path(config_path) if config_path is not None else None
    config = load_config(resolved_base, cfg_path)
    if port is not None:
        config["port"] = int(port)

    config["backup_dir_resolved"].mkdir(parents=True, exist_ok=True)
    logger = setup_logger(config["log_path_resolved"])
    db = LocalDatabase(config["db_path_resolved"], config["system_tables"])
    logger.info("Local server initialized (db=%s, port=%s)", db.db_path, config["port"])

    return LocalServer(
        (LOOPBACK_HOST, config["port"]),
        LocalRequestHandler,
        base_dir=resolved_base,
        config=config,
        db=db,
        logger=logger,
        online_checker=online_checker,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MR_ZEZO_SCHOOL local offline server")
    parser.add_argument("--port", type=int, default=None, help="Override listen port (default: config/3000)")
    parser.add_argument("--config", type=str, default=None, help="Path to config JSON file")
    args = parser.parse_args(argv)

    base_dir = Path(__file__).resolve().parent.parent
    server = create_server(base_dir=base_dir, config_path=args.config, port=args.port)
    host, port = server.server_address

    def _shutdown_handler(signum: int, _frame: Any) -> None:
        server.logger.info("Received signal %s; shutting down", signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _shutdown_handler)
        except (ValueError, OSError):
            pass

    print(f"MR_ZEZO_SCHOOL local server running at http://{host}:{port}/index.html")
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""fd-info：SQLite → 共享 PostgreSQL 幂等导入 + 行数/抽样对拍。

设计要点（与 ``scripts/pg_schema.sql`` / ``fd_info/storage.py`` 对齐）：
  · **幂等**：默认先 TRUNCATE 目标表再灌，重跑结果一致（不是追加）；
    ``--no-truncate`` 关闭清空（仅补灌空表场景）。
  · ``entities`` 在 PG 侧是 JSONB：SQLite 里的 JSON 文本先 ``json.loads`` 再以
    ``Json`` 包装传入，否则会被包成一层 JSONB 标量；空串按自然空值 ``[]``。
  · 时间戳保持 SQLite 原 ISO TEXT，不做时区转换，与源库同构。
  · 导入后逐表核对行数，并抽 ≤100 行按主键回读，字段级比对（JSON 归一后比较）。

用法::

    FD_INFO_PG_URI=postgresql://... \
        python scripts/import_sqlite_to_pg.py --sqlite /path/fd_info.db --apply-schema

    # 仅对拍（不写入库）
    python scripts/import_sqlite_to_pg.py --sqlite /path/fd_info.db --dry-run
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

import psycopg
from psycopg.types.json import Json

TABLES: dict[str, dict[str, Any]] = {
    "info_items": {
        "cols": ["item_id", "source", "source_id", "source_type", "published_at",
                 "ingested_at", "title", "summary", "url", "lang", "entities",
                 "raw_hash", "doc_id", "body_status", "withdrawn", "updated_at"],
        "json_cols": ["entities"],
        "pk": "item_id",
    },
    "source_state": {
        "cols": ["source", "watermark_published", "watermark_item_id",
                 "last_success_at", "last_error", "consecutive_failures",
                 "enabled", "cursor", "cursor_window"],
        "json_cols": [],
        "pk": "source",
    },
}

SCHEMA_SQL = Path(__file__).with_name("pg_schema.sql")
SAMPLE_SIZE = 100


def _parse_json(raw: Any) -> Any:
    if raw is None or raw == "":
        return []
    if isinstance(raw, (list, dict)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return []


def _normalize(value: Any, json_cols: list[str], column: str) -> Any:
    if column in json_cols:
        return _parse_json(value)
    return value


def _sqlite_rows(conn: sqlite3.Connection, cols: list[str], table: str) -> list[dict[str, Any]]:
    cur = conn.execute(f"SELECT {', '.join(cols)} FROM {table}")
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def _insert_rows(pg: psycopg.Connection, table: str, cols: list[str],
                 json_cols: list[str], rows: list[dict[str, Any]]) -> None:
    placeholders = ", ".join(["%s"] * len(cols))
    sql = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({placeholders})"
    batch: list[tuple[Any, ...]] = []
    for row in rows:
        values = []
        for col in cols:
            v = row[col]
            if col in json_cols:
                v = Json(_parse_json(v))
            values.append(v)
        batch.append(tuple(values))
    with pg.cursor() as cur:
        cur.executemany(sql, batch)


def _count(conn: Any, table: str) -> int:
    if isinstance(conn, sqlite3.Connection):
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    with conn.cursor() as cur:
        cur.execute(f"SELECT COUNT(*) FROM {table}")
        return int(cur.fetchone()[0])


def _fetch_pg(pg: psycopg.Connection, table: str, pk: str, cols: list[str],
             pks: list[Any]) -> dict[Any, dict[str, Any]]:
    if not pks:
        return {}
    with pg.cursor() as cur:
        cur.execute(
            f"SELECT {', '.join(cols)} FROM {table} WHERE {pk} = ANY(%s)", (pks,))
        out: dict[Any, dict[str, Any]] = {}
        for row in cur.fetchall():
            d = dict(zip(cols, row))
            out[d[pk]] = d
        return out


def _fetch_sqlite(conn: sqlite3.Connection, table: str, pk: str, cols: list[str],
                  pks: list[Any]) -> dict[Any, dict[str, Any]]:
    if not pks:
        return {}
    ph = ", ".join(["?"] * len(pks))
    cur = conn.execute(
        f"SELECT {', '.join(cols)} FROM {table} WHERE {pk} IN ({ph})", pks)
    out: dict[Any, dict[str, Any]] = {}
    for row in cur.fetchall():
        d = dict(zip(cols, row))
        out[d[pk]] = d
    return out


def _same(a: Any, b: Any) -> bool:
    if isinstance(a, (dict, list)) or isinstance(b, (dict, list)):
        return json.dumps(a, sort_keys=True, ensure_ascii=False, default=str) == \
            json.dumps(b, sort_keys=True, ensure_ascii=False, default=str)
    if a is None and b is None:
        return True
    return str(a) == str(b)


def compare_table(sqlite_conn: sqlite3.Connection, pg: psycopg.Connection,
                  table: str, meta: dict[str, Any]) -> dict[str, Any]:
    cols, json_cols, pk = meta["cols"], meta["json_cols"], meta["pk"]
    sqlite_pks = [r[0] for r in sqlite_conn.execute(f"SELECT {pk} FROM {table} ORDER BY {pk}")]
    pg_count = _count(pg, table)
    result: dict[str, Any] = {
        "table": table,
        "sqlite_rows": len(sqlite_pks),
        "pg_rows": pg_count,
        "rows_match": len(sqlite_pks) == pg_count,
        "sampled": 0,
        "mismatches": [],
    }
    if not sqlite_pks:
        return result
    step = max(1, len(sqlite_pks) // SAMPLE_SIZE)
    sample_pks = sqlite_pks[::step][:SAMPLE_SIZE]
    pg_rows = _fetch_pg(pg, table, pk, cols, sample_pks)
    sqlite_rows = _fetch_sqlite(sqlite_conn, table, pk, cols, sample_pks)
    for key in sample_pks:
        s, p = sqlite_rows.get(key), pg_rows.get(key)
        if s is None or p is None:
            result["mismatches"].append({"pk": key, "issue": "missing"})
            continue
        for col in cols:
            if not _same(_normalize(s[col], json_cols, col),
                         _normalize(p[col], json_cols, col)):
                result["mismatches"].append(
                    {"pk": key, "column": col, "sqlite": s[col], "pg": p[col]})
    result["sampled"] = len(sample_pks)
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description="fd-info SQLite → PG 导入并对拍")
    ap.add_argument("--sqlite", required=True, help="SQLite 快照路径（只读）")
    ap.add_argument("--pg", default=os.environ.get("FD_INFO_PG_URI", ""),
                    help="PG 连接串（缺省读 FD_INFO_PG_URI）")
    ap.add_argument("--tables", default="", help="逗号分隔；缺省全部表")
    ap.add_argument("--apply-schema", action="store_true", help="先执行 pg_schema.sql")
    ap.add_argument("--no-truncate", action="store_true", help="导入前不 TRUNCATE")
    ap.add_argument("--dry-run", action="store_true", help="只读 SQLite 打印行数")
    args = ap.parse_args()

    if not args.dry_run and not args.pg:
        ap.error("非 dry-run 必须提供 --pg 或设置 FD_INFO_PG_URI")

    wanted = [t for t in args.tables.split(",") if t] or list(TABLES)
    unknown = [t for t in wanted if t not in TABLES]
    if unknown:
        ap.error(f"未知表: {unknown}")

    sqlite_conn = sqlite3.connect(f"file:{args.sqlite}?mode=ro", uri=True)

    if args.dry_run:
        summary = [{"table": t, "sqlite_rows": _count(sqlite_conn, t)} for t in wanted]
        print(json.dumps({"dry_run": True, "tables": summary}, ensure_ascii=False, indent=2))
        return 0

    pg = psycopg.connect(args.pg)
    try:
        if args.apply_schema:
            pg.execute(SCHEMA_SQL.read_text(encoding="utf-8"))
            pg.commit()
        summary: list[dict[str, Any]] = []
        for table in wanted:
            meta = TABLES[table]
            rows = _sqlite_rows(sqlite_conn, meta["cols"], table)
            if not args.no_truncate:
                pg.execute(f"TRUNCATE TABLE {table} RESTART IDENTITY")
            _insert_rows(pg, table, meta["cols"], meta["json_cols"], rows)
            pg.commit()
            summary.append(compare_table(sqlite_conn, pg, table, meta))
    finally:
        pg.close()
        sqlite_conn.close()

    bad = [s for s in summary if not s["rows_match"] or s["mismatches"]]
    print(json.dumps({"tables": summary, "ok": not bad}, ensure_ascii=False, indent=2))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

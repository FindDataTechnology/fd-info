"""索引与来源状态存储（design D1/D2），**共享 PG 优先、显式 SQLite 回退**。

后端选择：
  · 设置 ``FD_INFO_PG_URI``（cheap-ts 共享 PG，role/db=fd_info）→ 走 PostgreSQL；
  · 未设置 → 回退 ``FD_INFO_DB`` 指向的 SQLite 文件（本地开发/测试原样可用）。

幂等由库层唯一约束保证：应用层"先查再插"在并发轮询下会漏，唯一索引不会。
游标翻页按 ``(published_at, item_id)`` 键集分页——不用 OFFSET，插入新条目
不会导致第二页重复或遗漏。

SQL 方言约定：语句统一写 ``%s`` 占位符；SQLite 后端把它改写成 ``?``，
PG 后端直用。SQLite 专有函数（``json_each`` / ``julianday`` / ``strftime``）
由后端方言表达式替换，业务方法不分支。
"""

from __future__ import annotations

import base64
import json
import logging
import os
import sqlite3
import threading
from pathlib import Path
from typing import Any

import psycopg
from psycopg.types.json import Json

from .models import InfoItem, utc_now

logger = logging.getLogger(__name__)

#: PG 连接串环境变量（共享 PG）。设置后读写一律走 Postgres；未设置回退 SQLite。
PG_URI_ENV = "FD_INFO_PG_URI"
LEGACY_DB_ENV = "FD_INFO_DB"

#: 带主体归属的来源集合（info-entity-attribution）。新增会为条目填 entities 的
#: 源时须同步此集合——它决定「该源不支持主体标注」空态的判定（本设计 D4）。
ENTITY_ATTRIBUTED_SOURCES = frozenset({"cninfo", "sse-interaction"})

# ── SQLite 结构 ──────────────────────────────────────────────────────

SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS info_items (
    item_id       TEXT PRIMARY KEY,
    source        TEXT NOT NULL,
    source_id     TEXT NOT NULL,
    source_type   TEXT NOT NULL,
    published_at  TEXT NOT NULL,
    ingested_at   TEXT NOT NULL,
    title         TEXT NOT NULL,
    summary       TEXT,
    url           TEXT,
    lang          TEXT NOT NULL DEFAULT 'zh',
    entities      TEXT NOT NULL DEFAULT '[]',
    raw_hash      TEXT NOT NULL,
    doc_id        TEXT,
    body_status   TEXT NOT NULL DEFAULT 'pending',
    withdrawn     INTEGER NOT NULL DEFAULT 0,
    updated_at    TEXT,
    UNIQUE (source, source_id)
);
CREATE INDEX IF NOT EXISTS idx_items_cursor
    ON info_items (published_at DESC, item_id DESC);
CREATE INDEX IF NOT EXISTS idx_items_source
    ON info_items (source, published_at DESC);
CREATE INDEX IF NOT EXISTS idx_items_body_status
    ON info_items (body_status);

CREATE TABLE IF NOT EXISTS source_state (
    source              TEXT PRIMARY KEY,
    watermark_published TEXT,
    watermark_item_id   TEXT,
    last_success_at     TEXT,
    last_error          TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    enabled             INTEGER NOT NULL DEFAULT 1,
    -- 断点续爬（大源支持）：分页游标 + 它所属的窗口（since|until）。
    -- 与 watermark 的区别：watermark 是「整轮结束」才推进，跨轮去重；
    -- cursor 是「一页结束」就推进，供**同一窗口内**挂了续抓，不重抓已落库的页。
    cursor              TEXT,
    cursor_window       TEXT
);
"""

# ── PostgreSQL 结构（幂等 DDL，与 SQLite 同构）─────────────────────────

PG_SCHEMA = """
CREATE TABLE IF NOT EXISTS info_items (
    item_id       TEXT PRIMARY KEY,
    source        TEXT NOT NULL,
    source_id     TEXT NOT NULL,
    source_type   TEXT NOT NULL,
    published_at  TEXT NOT NULL,
    ingested_at   TEXT NOT NULL,
    title         TEXT NOT NULL,
    summary       TEXT,
    url           TEXT,
    lang          TEXT NOT NULL DEFAULT 'zh',
    entities      JSONB NOT NULL DEFAULT '[]'::jsonb,
    raw_hash      TEXT NOT NULL,
    doc_id        TEXT,
    body_status   TEXT NOT NULL DEFAULT 'pending',
    withdrawn     SMALLINT NOT NULL DEFAULT 0,
    updated_at    TEXT,
    UNIQUE (source, source_id)
);
CREATE INDEX IF NOT EXISTS idx_items_cursor
    ON info_items (published_at DESC, item_id DESC);
CREATE INDEX IF NOT EXISTS idx_items_source
    ON info_items (source, published_at DESC);
CREATE INDEX IF NOT EXISTS idx_items_body_status
    ON info_items (body_status);

CREATE TABLE IF NOT EXISTS source_state (
    source              TEXT PRIMARY KEY,
    watermark_published TEXT,
    watermark_item_id   TEXT,
    last_success_at     TEXT,
    last_error          TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    enabled             SMALLINT NOT NULL DEFAULT 1,
    cursor              TEXT,
    cursor_window       TEXT
);
"""


class _SqliteBackend:
    """SQLite（stdlib sqlite3）后端。"""

    name = "sqlite"

    def __init__(self, path: str) -> None:
        self.raw: Any = sqlite3.connect(path, check_same_thread=False)
        self.raw.row_factory = sqlite3.Row
        self.raw.executescript(SQLITE_SCHEMA)
        self._migrate()
        self.raw.commit()

    def _migrate(self) -> None:
        """幂等加列（CREATE TABLE IF NOT EXISTS 不会给已存在的旧表补列）。

        生产库建于断点续爬之前，缺 cursor/cursor_window 两列；不补则读写这两列
        会 OperationalError（no such column）。
        """
        cols = {r[1] for r in self.raw.execute("PRAGMA table_info(source_state)")}
        for name, decl in (("cursor", "TEXT"), ("cursor_window", "TEXT")):
            if name not in cols:
                self.raw.execute(f"ALTER TABLE source_state ADD COLUMN {name} {decl}")

    @staticmethod
    def _placeholder(sql: str) -> str:
        return sql.replace("%s", "?")

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        cur = self.raw.execute(self._placeholder(sql), params)
        return [dict(r) for r in cur.fetchall()]

    def execute_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        row = self.raw.execute(self._placeholder(sql), params).fetchone()
        return dict(row) if row else None

    def execute_write(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        self.raw.execute(self._placeholder(sql), params)

    def commit(self) -> None:
        self.raw.commit()

    def close(self) -> None:
        self.raw.close()

    # 方言表达式 ────────────────────────────────────────────────────

    @property
    def now_expr(self) -> str:
        return "strftime('%Y-%m-%dT%H:%M:%SZ','now')"

    def json_membership(self, column: str, placeholders: str) -> str:
        return (
            f"EXISTS (SELECT 1 FROM json_each({column})"
            f" WHERE json_each.value IN ({placeholders}))"
        )

    @property
    def lag_expr(self) -> str:
        return "(julianday(ingested_at) - julianday(published_at)) * 86400.0"

    def adapt_entities(self, value: list[str]) -> Any:
        return json.dumps(value, ensure_ascii=False)

    @property
    def text_cast(self) -> str:
        """参数在只有 IS NULL 这类无类型上下文时追加的方言转换（SQLite 不需要）。"""
        return ""


class _PgBackend:
    """PostgreSQL（psycopg v3）后端。"""

    name = "postgresql"

    def __init__(self, uri: str) -> None:
        self.raw: Any = None
        self._conn = psycopg.connect(uri)
        with self._conn.cursor() as cur:
            cur.execute(PG_SCHEMA)
        self._conn.commit()

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self._conn.cursor() as cur:
            cur.execute(sql, params)
            cols = [d.name for d in cur.description]
            return [dict(zip(cols, row)) for row in cur.fetchall()]

    def execute_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        with self._conn.cursor() as cur:
            cur.execute(sql, params)
            row = cur.fetchone()
            if row is None:
                return None
            cols = [d.name for d in cur.description]
            return dict(zip(cols, row))

    def execute_write(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        with self._conn.cursor() as cur:
            cur.execute(sql, params)

    def commit(self) -> None:
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    # 方言表达式 ────────────────────────────────────────────────────

    @property
    def now_expr(self) -> str:
        return "to_char(now() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"')"

    def json_membership(self, column: str, placeholders: str) -> str:
        # je.value 是 jsonb，标量元素用 #>> '{}' 抽成 TEXT 再与字符串参数比，
        # 否则参数会按 jsonb 解析（报 invalid input syntax for type json）。
        return (
            f"EXISTS (SELECT 1 FROM jsonb_array_elements({column}::jsonb) AS je(value)"
            f" WHERE je.value #>> '{{}}' IN ({placeholders}))"
        )

    @property
    def lag_expr(self) -> str:
        return (
            "EXTRACT(EPOCH FROM ingested_at::timestamp)"
            " - EXTRACT(EPOCH FROM published_at::timestamp)"
        )

    def adapt_entities(self, value: list[str]) -> Any:
        return Json(value)

    @property
    def text_cast(self) -> str:
        # psycopg 对 ``%s IS NULL`` 里的裸参数推断不出类型
        # （IndeterminateDatatype: could not determine data type of parameter $N），
        # 需显式 ::text 给出类型上下文。
        return "::text"


class Store:
    def __init__(self, path: str | Path = "./fd_info.db") -> None:
        pg_uri = os.environ.get(PG_URI_ENV, "").strip()
        if pg_uri:
            self._backend: Any = _PgBackend(pg_uri)
            logger.info("fd-info DB backend=postgresql")
        else:
            sqlite_path = os.environ.get(LEGACY_DB_ENV, str(path))
            self._backend = _SqliteBackend(sqlite_path)
            logger.info("fd-info DB backend=sqlite path=%s", sqlite_path)
        self._lock = threading.Lock()
        # 向后兼容：仅 SQLite 后端暴露原生连接（既有测试直连断言用）；PG 后端为 None。
        self._conn = getattr(self._backend, "raw", None)

    @property
    def backend(self) -> str:
        return self._backend.name

    def close(self) -> None:
        self._backend.close()

    # ----- 写入 -------------------------------------------------------------

    def upsert(self, item: InfoItem) -> tuple[bool, bool, str]:
        """返回 ``(是否新建, 内容是否变化, item_id)``。内容不变时零副作用。"""
        row = item.to_row()
        entities = row["entities"]
        with self._lock:
            existing = self._backend.execute_one(
                "SELECT raw_hash, doc_id, body_status, withdrawn FROM info_items WHERE item_id=%s",
                (row["item_id"],),
            )
            if existing is None:
                self._backend.execute_write(
                    """INSERT INTO info_items
                    (item_id, source, source_id, source_type, published_at, ingested_at,
                     title, summary, url, lang, entities, raw_hash, doc_id, body_status,
                     withdrawn, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    (
                        row["item_id"], row["source"], row["source_id"], row["source_type"],
                        row["published_at"], row["ingested_at"], row["title"], row["summary"],
                        row["url"], row["lang"], self._backend.adapt_entities(entities),
                        row["raw_hash"], row["doc_id"], row["body_status"],
                        row["withdrawn"], row["updated_at"],
                    ),
                )
                self._backend.commit()
                return True, True, row["item_id"]
            if existing["raw_hash"] != row["raw_hash"]:
                # 内容变更：doc_id/body_status 的真值由 pipeline 正文落库后经
                # mark_body 回填；upsert 不把已存指针清掉（撤回场景无正文可写，
                # 指针必须保留——design D3：不物理删除，历史可查）。
                # updated_at：调用方给的优先，缺省盖变更时间戳（D3：另存 updated_at）。
                self._backend.execute_write(
                    f"""UPDATE info_items SET
                       title=%s, summary=%s, url=%s, lang=%s,
                       entities=%s, raw_hash=%s,
                       doc_id=COALESCE(%s, doc_id),
                       body_status=CASE WHEN %s{self._backend.text_cast} IS NULL
                                        THEN body_status ELSE %s END,
                       withdrawn=%s,
                       updated_at=COALESCE(%s, {self._backend.now_expr})
                       WHERE item_id=%s""",
                    (
                        row["title"], row["summary"], row["url"], row["lang"],
                        self._backend.adapt_entities(entities), row["raw_hash"],
                        row["doc_id"], row["doc_id"], row["body_status"],
                        row["withdrawn"], row["updated_at"], row["item_id"],
                    ),
                )
                self._backend.commit()
                return False, True, row["item_id"]
            if row["withdrawn"] != existing["withdrawn"]:
                self._backend.execute_write(
                    f"""UPDATE info_items SET withdrawn=%s,
                       updated_at=COALESCE(%s, {self._backend.now_expr})
                       WHERE item_id=%s""",
                    (row["withdrawn"], row["updated_at"], row["item_id"]),
                )
                self._backend.commit()
                return False, True, row["item_id"]
            return False, False, row["item_id"]

    def mark_body(self, item_id: str, *, doc_id: str | None, body_status: str) -> None:
        with self._lock:
            self._backend.execute_write(
                "UPDATE info_items SET doc_id=%s, body_status=%s WHERE item_id=%s",
                (doc_id, body_status, item_id),
            )
            self._backend.commit()

    def set_entities(self, item_id: str, entities: tuple[str, ...] | list[str]) -> bool:
        """回填主体归属（info-entity-attribution）。返回是否真的改了行。

        幂等：与现存 entities 相同则不写。仅用于历史回填——新入库在 fetcher
        处直写，不走此路径。
        """
        payload = list(entities)
        with self._lock:
            row = self._backend.execute_one(
                "SELECT entities FROM info_items WHERE item_id=%s", (item_id,)
            )
            if row is None:
                return False
            current = row["entities"]
            current_list = current if isinstance(current, list) else json.loads(current or "[]")
            if current_list == payload:
                return False
            self._backend.execute_write(
                "UPDATE info_items SET entities=%s WHERE item_id=%s",
                (self._backend.adapt_entities(payload), item_id),
            )
            self._backend.commit()
            return True

    def distinct_published_dates(self, source: str) -> list[str]:
        """某源已存条目的发布日期（YYYY-MM-DD）去重升序——回填重扫窗口用。"""
        rows = self._backend.execute(
            "SELECT DISTINCT substr(published_at, 1, 10) AS d FROM info_items"
            " WHERE source=%s ORDER BY d",
            (source,),
        )
        return [r["d"] for r in rows if r["d"]]

    def untagged_items_on_date(self, source: str, date: str) -> list[dict[str, Any]]:
        """某源某发布日、entities 为空的条目全量（回填用，不分页截断）。

        ``list_since`` 的 500 行上限会漏掉单日 800-1200 条里的大部分——回填
        要全量比对，故单独一条直查。date 为 ``YYYY-MM-DD``。
        """
        rows = self._backend.execute(
            "SELECT * FROM info_items WHERE source=%s AND substr(published_at,1,10)=%s"
            " AND (entities IS NULL OR entities='[]')",
            (source, date),
        )
        return [_decode(r) for r in rows]

    def set_source_state(
        self,
        source: str,
        *,
        ok: bool,
        error: str | None = None,
        watermark_published: str | None = None,
        watermark_item_id: str | None = None,
    ) -> None:
        with self._lock:
            self._backend.execute_write(
                "INSERT INTO source_state (source) VALUES (%s) ON CONFLICT(source) DO NOTHING",
                (source,),
            )
            if ok:
                self._backend.execute_write(
                    """UPDATE source_state SET
                       watermark_published=COALESCE(%s, watermark_published),
                       watermark_item_id=COALESCE(%s, watermark_item_id),
                       last_success_at=%s, last_error=NULL, consecutive_failures=0
                       WHERE source=%s""",
                    (watermark_published, watermark_item_id, utc_now(), source),
                )
            else:
                self._backend.execute_write(
                    """UPDATE source_state SET
                       last_error=%s, consecutive_failures=consecutive_failures+1
                       WHERE source=%s""",
                    (error or "unknown", source),
                )
            self._backend.commit()

    # ----- 断点续爬游标 -----------------------------------------------------

    def get_cursor(self, source: str, window: str) -> str | None:
        """读该源在该窗口下的续爬游标。

        仅当游标所属窗口 == 当前窗口时返回它；窗口变了（新的一天/新 since）
        游标作废，从该窗口起点重来——游标只在同一窗口内跨「进程重启」有意义。
        """
        row = self._backend.execute_one(
            "SELECT cursor, cursor_window FROM source_state WHERE source=%s", (source,)
        )
        if not row or row["cursor_window"] != window:
            return None
        return row["cursor"]

    def set_cursor(self, source: str, window: str, cursor: str | None) -> None:
        """推进/清除续爬游标。每抓完一页调用一次（与 upsert 的逐条 commit 独立）。"""
        with self._lock:
            self._backend.execute_write(
                "INSERT INTO source_state (source) VALUES (%s) ON CONFLICT(source) DO NOTHING",
                (source,),
            )
            self._backend.execute_write(
                "UPDATE source_state SET cursor=%s, cursor_window=%s WHERE source=%s",
                (cursor, window, source),
            )
            self._backend.commit()

    # ----- 读取 -------------------------------------------------------------

    def get_item(self, item_id: str) -> dict[str, Any] | None:
        row = self._backend.execute_one(
            "SELECT * FROM info_items WHERE item_id=%s", (item_id,)
        )
        return _decode(row) if row else None

    def list_since(
        self,
        *,
        cursor: str | None = None,
        sources: list[str] | None = None,
        source_types: list[str] | None = None,
        published_after: str | None = None,
        source_codes: list[str] | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        limit = max(1, min(int(limit), 500))
        where: list[str] = []
        params: list[Any] = []
        if sources:
            where.append(f"source IN ({','.join('%s' for _ in sources)})")
            params.extend(sources)
        if source_types:
            where.append(f"source_type IN ({','.join('%s' for _ in source_types)})")
            params.extend(source_types)
        if published_after:
            where.append("published_at >= %s")
            params.append(published_after)
        if source_codes:
            # 主体归属精确成员判定（jsonb_array_elements / json_each 防变长代码
            # 子串误命中），置于 cursor 条件之前——只收窄结果集，翻页语义不变。
            placeholders = ",".join("%s" for _ in source_codes)
            where.append(self._backend.json_membership("info_items.entities", placeholders))
            params.extend(source_codes)
        if cursor:
            pub, item = _decode_cursor(cursor)
            where.append("(published_at < %s OR (published_at = %s AND item_id < %s))")
            params.extend([pub, pub, item])
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        rows = self._backend.execute(
            f"""SELECT * FROM info_items{clause}
                ORDER BY published_at DESC, item_id DESC LIMIT %s""",
            (*params, limit + 1),
        )
        has_more = len(rows) > limit
        rows = rows[:limit]
        items = [_decode(r) for r in rows]
        next_cursor = (
            _encode_cursor(items[-1]["published_at"], items[-1]["item_id"])
            if has_more and items
            else None
        )
        result: dict[str, Any] = {"items": items, "next_cursor": next_cursor, "has_more": has_more}
        # 空态如实区分（info-entity-attribution）：提供了主体过滤但空结果时，
        # 说清是「该主体无条目」还是「限定源全不提供主体标注」。
        if source_codes and not items:
            result["empty_reason"] = empty_reason_for(sources, source_types)
        return result

    def health(self) -> list[dict[str, Any]]:
        rows = self._backend.execute("SELECT * FROM source_state ORDER BY source")
        out: list[dict[str, Any]] = []
        for row in rows:
            lag_rows = self._backend.execute(
                f"""SELECT {self._backend.lag_expr} AS lag
                   FROM info_items WHERE source=%s AND body_status!='failed'
                   ORDER BY ingested_at DESC LIMIT 200""",
                (row["source"],),
            )
            lags = sorted(float(r["lag"]) for r in lag_rows if r["lag"] is not None)
            p95 = lags[min(len(lags) - 1, int(len(lags) * 0.95))] if lags else None
            out.append(
                {
                    "source": row["source"],
                    "status": "ok"
                    if row["consecutive_failures"] == 0 and row["last_success_at"]
                    else "unavailable",
                    "watermark_published": row["watermark_published"],
                    "watermark_item_id": row["watermark_item_id"],
                    "last_success_at": row["last_success_at"],
                    "last_error": row["last_error"],
                    "consecutive_failures": row["consecutive_failures"],
                    "lag_p95_seconds": round(p95, 1) if p95 is not None else None,
                }
            )
        return out

    def fetch_failed_bodies(
        self, source_type: str | None, limit: int
    ) -> list[dict[str, Any]]:
        """待回填正文的失败条目（CLI 自愈路径用，后端无关只读查询）。"""
        sql = (
            "SELECT item_id, source, source_id, source_type, published_at, title,"
            " url, doc_id FROM info_items WHERE body_status='failed'"
        )
        params: list[Any] = []
        if source_type:
            sql += " AND source_type=%s"
            params.append(source_type)
        sql += " ORDER BY published_at DESC LIMIT %s"
        params.append(limit)
        return self._backend.execute(sql, tuple(params))


def _decode(row: dict[str, Any]) -> dict[str, Any]:
    data = dict(row)
    entities = data.get("entities")
    if isinstance(entities, str):
        data["entities"] = json.loads(entities or "[]")
    else:
        data["entities"] = entities or []
    data["withdrawn"] = bool(data.get("withdrawn"))
    return data


def empty_reason_for(
    sources: list[str] | None, source_types: list[str] | None
) -> str:
    """主体过滤空结果的如实原因（info-entity-attribution）。

    - ``sources_lack_entity_attribution``：被限定的源全在不带主体标注集合内——
      空是「该源无主体标注」而非「该主体无条目」。
    - ``no_items_for_subject``：其余情形——该主体在窗口内确实无条目。

    source_types 在此不参与判定（主体标注按源，不按类型）。
    """
    if sources and set(sources).isdisjoint(ENTITY_ATTRIBUTED_SOURCES):
        return "sources_lack_entity_attribution"
    return "no_items_for_subject"


def _encode_cursor(published_at: str, item_id: str) -> str:
    raw = json.dumps({"p": published_at, "i": item_id}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[str, str]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        raw = json.loads(base64.urlsafe_b64decode(padded.encode()))
        return str(raw["p"]), str(raw["i"])
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"游标不合法：{cursor!r}") from exc

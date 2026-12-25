"""PG 后端回归测试（默认跳过；指向一次性测试库再跑）：

    FD_INFO_TEST_PG_URI=postgresql://user:<pw>@host:5432/<testdb> pytest tests/test_storage_pg.py -q
"""

import os
import uuid

import pytest

from fd_info.models import InfoItem
from fd_info.storage import PG_URI_ENV, Store

PG_URI = os.environ.get("FD_INFO_TEST_PG_URI", "").strip()
pytestmark = pytest.mark.skipif(
    not PG_URI, reason="未设置 FD_INFO_TEST_PG_URI，跳过 PG 后端回归"
)


def _item(source_id: str, title: str = "公告一", **kw) -> InfoItem:
    return InfoItem(
        source="cninfo",
        source_id=source_id,
        source_type="announcement",
        published_at="2026-10-20",
        title=title,
        **kw,
    )


def test_content_change_update_paths(monkeypatch):
    """内容变更走 UPDATE 分支：body_status=CASE WHEN %s::text IS NULL ...

    回归：PG 对 IS NULL 里的裸 %s 推断不出参数类型，线上报
    IndeterminateDatatype: could not determine data type of parameter $8。
    """
    monkeypatch.setenv(PG_URI_ENV, PG_URI)
    store = Store()
    sid = f"pgtest-{uuid.uuid4().hex[:8]}"
    try:
        created, changed, item_id = store.upsert(_item(sid))
        assert (created, changed) == (True, True)

        # doc_id 为 None 的内容变更（fetch-news 常态）→ 触发 $8 那条 CASE
        created, changed, again = store.upsert(_item(sid, title="公告一（修订）"))
        assert (created, changed, again) == (False, True, item_id)
        row = store.get_item(item_id)
        assert row["title"] == "公告一（修订）"
        assert row["body_status"] == "pending"

        # doc_id 非空的内容变更 → 写回 doc_id / body_status
        created, changed, _ = store.upsert(
            _item(sid, title="公告一（修订2）", doc_id="doc-1", body_status="stored")
        )
        assert (created, changed) == (False, True)
        row = store.get_item(item_id)
        assert row["doc_id"] == "doc-1"
        assert row["body_status"] == "stored"

        # 撤稿分支（另一条 UPDATE）
        store.upsert(
            _item(sid, title="公告一（修订2）", doc_id="doc-1", body_status="stored", withdrawn=True)
        )
        assert store.get_item(item_id)["withdrawn"] is True
    finally:
        store._backend.execute_write("DELETE FROM info_items WHERE source_id = %s", (sid,))
        store._backend.commit()
        store.close()
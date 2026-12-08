"""存储层用例：去重、隔离、分页、检索、清理。"""

from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from history_store import HistoryStore


def _store(tmp_path):
    return HistoryStore(tmp_path / "hist.db")


def test_add_and_recent_roundtrip(tmp_path):
    store = _store(tmp_path)
    store.add_message("p", "s1", "user", "text", text="你好", sender_name="甲")
    store.add_message("p", "s1", "bot", "text", text="在的", sender_name="bot")

    rows = store.recent("s1", limit=10)

    assert [r["text"] for r in rows] == ["你好", "在的"], "必须按时间正序返回"
    assert rows[0]["kind"] == "text"
    assert store.count("s1") == 2
    store.close()


def test_session_isolation(tmp_path):
    """核心安全断言：查 s1 绝不能看到 s2 的消息。"""
    store = _store(tmp_path)
    store.add_message("p", "s1", "user", "text", text="群1的话")
    store.add_message("p", "s2", "user", "text", text="群2的话")

    assert [r["text"] for r in store.recent("s1")] == ["群1的话"]
    assert [r["text"] for r in store.recent("s2")] == ["群2的话"]
    assert store.search("s1", "群2") == []
    store.close()


def test_asset_dedup_by_sha(tmp_path):
    """同一张图（sha 相同）只占一行 asset。"""
    store = _store(tmp_path)
    a = store.add_asset("sha-aaa", phash=123, thumb_path="t/a.webp", nbytes=100)
    b = store.add_asset("sha-aaa", phash=123, thumb_path="t/a.webp", nbytes=100)

    assert a == b, "同 sha 必须复用同一行"
    assert store.stats()["assets"] == 1
    store.close()


def test_find_similar_by_phash(tmp_path):
    store = _store(tmp_path)
    base = 0b1010101010101010
    store.add_asset("sha-1", phash=base, thumb_path="t/1.webp")
    store.add_asset("sha-2", phash=base ^ 0b11, thumb_path="t/2.webp")   # 距离 2
    store.add_asset("sha-3", phash=base ^ 0xFFFF, thumb_path="t/3.webp")  # 距离 16

    hits = store.find_similar(base, max_distance=4)

    assert len(hits) == 2, hits
    assert hits[0]["distance"] == 0
    assert hits[-1]["distance"] == 2
    store.close()


def test_paging_with_before_id(tmp_path):
    store = _store(tmp_path)
    for i in range(5):
        store.add_message("p", "s", "user", "text", text="m%d" % i)

    page1 = store.recent("s", limit=2)
    page2 = store.recent("s", limit=2, before_id=page1[0]["id"])

    assert [r["text"] for r in page1] == ["m3", "m4"]
    assert [r["text"] for r in page2] == ["m1", "m2"]
    store.close()


def test_limit_is_capped(tmp_path):
    store = _store(tmp_path)
    for i in range(80):
        store.add_message("p", "s", "user", "text", text="m%d" % i)

    assert len(store.recent("s", limit=999)) == 50, "单次返回必须封顶 50 条"
    store.close()


def test_search_respects_time_window(tmp_path):
    store = _store(tmp_path)
    old = time.time() - 30 * 86400
    store.add_message("p", "s", "user", "text", text="旧消息 猫", created_at=old)
    store.add_message("p", "s", "user", "text", text="新消息 猫")

    recent_hits = store.search("s", "猫", days=7)
    all_hits = store.search("s", "猫", days=60)

    assert [r["text"] for r in recent_hits] == ["新消息 猫"]
    assert len(all_hits) == 2
    store.close()


def test_by_sender(tmp_path):
    store = _store(tmp_path)
    store.add_message("p", "s", "user", "text", text="甲说的", sender_name="甲", sender_id="u1")
    store.add_message("p", "s", "user", "text", text="乙说的", sender_name="乙", sender_id="u2")

    assert [r["text"] for r in store.by_sender("s", "甲")] == ["甲说的"]
    store.close()


def test_prune_before_and_orphan_assets(tmp_path):
    store = _store(tmp_path)
    aid = store.add_asset("sha-old", phash=1, thumb_path="t/old.webp")
    store.add_message("p", "s", "user", "image", text="图", asset_id=aid,
                      created_at=time.time() - 200 * 86400)
    store.add_message("p", "s", "user", "text", text="新")
    store.add_asset("sha-orphan", phash=2, thumb_path="t/orphan.webp")

    assert store.prune_before(time.time() - 180 * 86400) == 1
    assert store.prune_orphan_assets() == 2, "旧资源与孤儿资源都应清掉"
    assert store.stats()["assets"] == 0
    store.close()


def test_host_msg_id_is_unique(tmp_path):
    """迁移去重：同一宿主消息 id 不能插两次。"""
    store = _store(tmp_path)
    store.add_message("p", "s", "user", "text", text="a", host_msg_id=9527)
    try:
        store.add_message("p", "s", "user", "text", text="b", host_msg_id=9527)
    except Exception:
        pass
    assert store.count("s") == 1, "重复迁移必须被唯一索引挡住"
    store.close()


def test_unrecoverable_flag(tmp_path):
    store = _store(tmp_path)
    store.add_message("p", "s", "user", "image", text="[图片不可回溯]", unrecoverable=True)
    row = store.recent("s")[0]
    assert row["unrecoverable"] == 1
    assert row["asset_id"] is None
    store.close()

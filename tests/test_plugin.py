"""主体用例：入站落库、会话隔离、工具行为。"""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path

import numpy as np
from PIL import Image

from conftest import FakeEvent, make_plugin


def _png(size=(300, 300), seed=1) -> bytes:
    rng = np.random.default_rng(seed)
    grid = rng.integers(0, 255, (6, 6, 3), dtype=np.uint8)
    img = Image.fromarray(grid).resize(size, Image.Resampling.NEAREST)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _img_comp(tmp_path, name="a.png", data=None):
    from conftest import plugin_main

    path = tmp_path / name
    path.write_bytes(data if data is not None else _png())
    return plugin_main.Comp.Image(file=str(path))


def _payload(raw: str) -> dict:
    return json.loads(raw)


def test_text_message_is_recorded(tmp_path):
    plugin = make_plugin(tmp_path)
    from conftest import plugin_main

    event = FakeEvent("你好", chain=[plugin_main.Comp.Plain(text="你好")])
    asyncio.run(plugin.on_message(event))

    rows = plugin.store.recent("p:GroupMessage:g1")
    assert len(rows) == 1
    assert rows[0]["text"] == "你好"
    assert rows[0]["kind"] == "text"
    assert rows[0]["session_id"] == "p:GroupMessage:g1"
    assert rows[0]["sender_name"] == "甲"
    plugin.store.close()


def test_image_is_thumbnailed_and_deduped(tmp_path):
    plugin = make_plugin(tmp_path)
    from conftest import plugin_main

    data = _png(seed=3)
    comp = _img_comp(tmp_path, "x.png", data)
    event = FakeEvent("", chain=[comp])
    asyncio.run(plugin.on_message(event))

    rows = plugin.store.recent("p:GroupMessage:g1")
    assert len(rows) == 1
    assert rows[0]["kind"] == "image"
    asset = plugin.store.asset_of(rows[0]["asset_id"])
    assert asset is not None
    assert Path(asset["thumb_path"]).is_file(), "缩略图必须落盘"
    # 不能断言"缩略图比原图小"：低熵图（纯色块）PNG 压缩后本来就更小，
    # 缩略图的价值是尺寸受限，不是字节数必然更少
    assert asset["width"] <= 512 and asset["height"] <= 512
    assert asset["phash"] is not None

    # 同一张图再发一次：asset 不新增
    before = plugin.store.stats()["assets"]
    comp2 = _img_comp(tmp_path, "y.png", data)
    asyncio.run(plugin.on_message(FakeEvent("", chain=[comp2])))
    after = plugin.store.stats()
    assert after["assets"] == before, "同图必须复用 asset"
    assert after["messages"] == 2, "但消息本身要两条"
    plugin.store.close()


def test_broken_image_marks_unrecoverable(tmp_path):
    plugin = make_plugin(tmp_path)
    from conftest import plugin_main

    comp = plugin_main.Comp.Image(file=str(tmp_path / "missing.png"))
    asyncio.run(plugin.on_message(FakeEvent("", chain=[comp])))

    row = plugin.store.recent("p:GroupMessage:g1")[0]
    assert row["kind"] == "image"
    assert row["unrecoverable"] == 1
    assert "无法保存" in row["text"]
    plugin.store.close()


def test_session_isolation_blocks_cross_group(tmp_path):
    """核心安全断言：A 群查不到 B 群的消息，工具层也必须拒绝。"""
    plugin = make_plugin(tmp_path)
    from conftest import plugin_main

    plugin.store.add_message("p", "p:GroupMessage:g1", "user", "text", text="甲群秘密")
    plugin.store.add_message("p", "p:GroupMessage:g2", "user", "text", text="乙群消息")

    raw = asyncio.run(plugin.history_recent(FakeEvent(umo="p:GroupMessage:g1")))
    data = _payload(raw)

    assert data["ok"] is True
    assert "甲群秘密" in data["data"]["text"]
    assert "乙群消息" not in data["data"]["text"], "绝不能跨群读到 B 群"
    plugin.store.close()


def test_tools_report_unavailable_when_empty(tmp_path):
    plugin = make_plugin(tmp_path)

    raw = asyncio.run(plugin.history_recent(FakeEvent(umo="p:GroupMessage:none")))
    data = _payload(raw)

    assert data["ok"] is False
    assert data["error"]["code"] == "unavailable"
    assert "无法回溯" in data["error"]["message"]
    plugin.store.close()


def test_history_search_and_sender(tmp_path):
    plugin = make_plugin(tmp_path)

    plugin.store.add_message("p", "p:GroupMessage:g1", "user", "text", text="今天吃了拉面", sender_name="甲")
    plugin.store.add_message("p", "p:GroupMessage:g1", "user", "text", text="我想吃火锅", sender_name="乙")

    hit = _payload(asyncio.run(plugin.history_search(
        FakeEvent(umo="p:GroupMessage:g1"), keyword="火锅")))
    assert hit["ok"] is True
    assert "火锅" in hit["data"]["text"]
    assert "拉面" not in hit["data"]["text"]

    by = _payload(asyncio.run(plugin.history_by_sender(
        FakeEvent(umo="p:GroupMessage:g1"), sender="甲")))
    assert "拉面" in by["data"]["text"]

    miss = _payload(asyncio.run(plugin.history_search(
        FakeEvent(umo="p:GroupMessage:g1"), keyword="不存在的词")))
    assert miss["ok"] is False
    assert miss["error"]["code"] == "not_found"
    plugin.store.close()


def test_image_recall_and_similar(tmp_path):
    plugin = make_plugin(tmp_path)

    data = _png(seed=5)
    comp = _img_comp(tmp_path, "r.png", data)
    asyncio.run(plugin.on_message(FakeEvent("", chain=[comp], umo="p:GroupMessage:g1")))
    row = plugin.store.recent("p:GroupMessage:g1")[0]

    # 默认直接发送：拿到 ok 且真的调用了 event.send
    ev = FakeEvent(umo="p:GroupMessage:g1")
    recall = _payload(asyncio.run(plugin.image_recall(ev, msg_id=row["id"])))
    assert recall["ok"] is True
    assert recall["data"]["sent"] is True
    assert len(ev.sent) == 1, "默认应把图片发出去"
    assert len(ev.sent[0].chain) == 1
    # 必须断言"发的是图片"：把 Image 换成 Plain 时原用例 52 条全绿（审计一般 2）
    sent_comp = ev.sent[0].chain[0]
    assert type(sent_comp).__name__ == "Image", "发出去的必须是 Image，实际 %s" % type(sent_comp).__name__
    assert str(getattr(sent_comp, "file", "")).startswith("file://"), "应以 file:// URI 传入"

    # send=False 时只回路径，不发送
    ev2 = FakeEvent(umo="p:GroupMessage:g1")
    only_path = _payload(asyncio.run(
        plugin.image_recall(ev2, msg_id=row["id"], send=False)))
    assert only_path["ok"] is True
    assert only_path["data"]["sent"] is False
    assert Path(only_path["data"]["thumb_path"]).is_file()
    assert ev2.sent == []

    similar = _payload(asyncio.run(plugin.image_find_similar(
        FakeEvent(umo="p:GroupMessage:g1"), msg_id=row["id"])))
    assert similar["ok"] is True
    assert similar["data"]["count"] >= 1

    other = _payload(asyncio.run(plugin.image_recall(
        FakeEvent(umo="p:GroupMessage:g2"), msg_id=row["id"])))
    assert other["ok"] is False, "跨会话取图必须拒绝"
    plugin.store.close()


def test_webchat_is_skipped(tmp_path):
    plugin = make_plugin(tmp_path)
    from conftest import plugin_main

    asyncio.run(plugin.on_message(FakeEvent(
        "hi", umo="webchat:GroupMessage:w1", chain=[plugin_main.Comp.Plain(text="hi")],
        platform="webchat")))

    assert plugin.store.stats()["messages"] == 0
    plugin.store.close()


def test_oversized_image_is_rejected(tmp_path):
    plugin = make_plugin(tmp_path, config={"max_image_mb": 1})

    # 低熵图 PNG 压缩后很小（16KB），构造不了超限；用满噪声保证 >1MB
    rng = np.random.default_rng(9)
    noise = rng.integers(0, 255, (1200, 1200, 3), dtype=np.uint8)
    buf = io.BytesIO()
    Image.fromarray(noise).save(buf, format="PNG")
    big = buf.getvalue()
    assert len(big) > 1048576, "用例前提：样本必须真的超过 1MB，实际 %d" % len(big)
    comp = _img_comp(tmp_path, "big.png", big)
    asyncio.run(plugin.on_message(FakeEvent("", chain=[comp])))

    rows = plugin.store.recent("p:GroupMessage:g1")
    assert rows, "超限图片也要留下一条记录（标明不可回溯）"
    row = rows[0]
    assert row["unrecoverable"] == 1
    assert "上限" in row["text"]
    plugin.store.close()


def test_image_recall_reports_send_failure(tmp_path):
    """发送失败要如实回报 send_failed，而不是假装成功。"""
    plugin = make_plugin(tmp_path)

    data = _png(seed=11)
    comp = _img_comp(tmp_path, "f.png", data)
    asyncio.run(plugin.on_message(FakeEvent("", chain=[comp], umo="p:GroupMessage:g1")))
    row = plugin.store.recent("p:GroupMessage:g1")[0]

    class BrokenEvent(FakeEvent):
        async def send(self, chain):
            raise RuntimeError("平台拒绝发送")

    result = _payload(asyncio.run(plugin.image_recall(
        BrokenEvent(umo="p:GroupMessage:g1"), msg_id=row["id"])))

    assert result["ok"] is False
    assert result["error"]["code"] == "send_failed"
    assert "平台拒绝发送" in result["error"]["message"]
    plugin.store.close()


def test_image_recall_send_string_false_is_parsed(tmp_path):
    """模型常把布尔值写成字符串，send="false" 不能当成 true。"""
    plugin = make_plugin(tmp_path)

    comp = _img_comp(tmp_path, "s.png", _png(seed=13))
    asyncio.run(plugin.on_message(FakeEvent("", chain=[comp], umo="p:GroupMessage:g1")))
    row = plugin.store.recent("p:GroupMessage:g1")[0]

    ev = FakeEvent(umo="p:GroupMessage:g1")
    result = _payload(asyncio.run(
        plugin.image_recall(ev, msg_id=row["id"], send="false")))

    assert result["data"]["sent"] is False
    assert ev.sent == []
    plugin.store.close()

def test_image_recall_is_idempotent_per_event(tmp_path):
    """审计一般 1：同一事件里重复调用不能重复发图（会吃满被动回复配额）。"""
    plugin = make_plugin(tmp_path)

    comp = _img_comp(tmp_path, "i.png", _png(seed=21))
    asyncio.run(plugin.on_message(FakeEvent("", chain=[comp], umo="p:GroupMessage:g1")))
    row = plugin.store.recent("p:GroupMessage:g1")[0]

    ev = FakeEvent(umo="p:GroupMessage:g1")
    first = _payload(asyncio.run(plugin.image_recall(ev, msg_id=row["id"])))
    second = _payload(asyncio.run(plugin.image_recall(ev, msg_id=row["id"])))
    third = _payload(asyncio.run(plugin.image_recall(ev, msg_id=row["id"])))

    assert first["data"]["sent"] is True
    assert second["data"]["sent"] is False
    assert second["data"]["duplicate"] is True
    assert third["data"]["duplicate"] is True
    assert len(ev.sent) == 1, "同一事件只应发一次，实际 %d 次" % len(ev.sent)

    # 换一个事件（新的一轮）应能再发
    ev2 = FakeEvent(umo="p:GroupMessage:g1")
    again = _payload(asyncio.run(plugin.image_recall(ev2, msg_id=row["id"])))
    assert again["data"]["sent"] is True, "新的请求应能再次发送"
    plugin.store.close()
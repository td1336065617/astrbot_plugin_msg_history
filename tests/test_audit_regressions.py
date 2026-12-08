"""审计指出的两个测试盲区（正是它们让 S1 / S2 溜过去）。"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_plugin_imports_without_dir_on_sys_path():
    """审计 S1：宿主按 data.plugins.<dir>.main 包路径导入，插件目录不在 sys.path。

    用子进程隔离，避免被 conftest 里已有的 sys.path 注入掩盖。
    """
    script = (
        "import importlib.util, sys, pathlib\n"
        "root = pathlib.Path(%r)\n"
        "sys.path = [p for p in sys.path if pathlib.Path(p or \".\").resolve() != root]\n"
        "spec = importlib.util.spec_from_file_location(\"probe_main\", root / \"main.py\")\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "print(mod.VERSION)\n"
    ) % str(ROOT)
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr[-800:]
    # 不能写死版本号，否则每次发版这条用例都会假失败（本用例第一次跑就撞上 0.2.0）
    import re as _re

    declared = _re.search(r'VERSION = "([^"]+)"', (ROOT / "main.py").read_text(encoding="utf-8"))
    assert declared, "main.py 缺 VERSION"
    assert declared.group(1) in result.stdout


def test_phash_folding_roundtrip_and_similarity(tmp_path):
    """审计 S2：pHash 是 64bit 无符号，存库要折叠；比较时必须两边都还原。

    原用例只用 16bit 小整数，永远测不到符号折叠。
    """
    from history_store import HistoryStore
    import image_proc

    store = HistoryStore(tmp_path / "h.db")
    base = (1 << 63) + 0x0F0F0F0F0F0F0F0F   # 高位为 1，必须折叠成负数才存得进 SQLite
    near = base ^ 0b111                    # 距离 3
    far = base ^ 0xFFFFFFFF00000000        # 距离 32

    a = store.add_asset("sha-base", phash=base, thumb_path="t/a.webp")
    store.add_asset("sha-near", phash=near, thumb_path="t/b.webp")
    store.add_asset("sha-far", phash=far, thumb_path="t/c.webp")

    # 绝对值能存能取（往返无损）
    stored = store.asset_of(a)
    assert store._from_signed(stored["phash"]) == base, "折叠必须无损"

    # 用已折叠的值（asset 行里的）当入参，也要能正确比较
    hits = store.find_similar(int(stored["phash"]), max_distance=4)
    assert len(hits) == 2, "自己与距离 3 的都应命中，实测 %d" % len(hits)
    assert hits[0]["distance"] == 0, "自身距离必须为 0"
    assert hits[-1]["distance"] == 3, "近似图距离应为 3"
    store.close()


def test_find_similar_is_session_scoped(tmp_path):
    """审计 S3：asset 表没有会话维度，不加过滤会泄漏别的群用过的图。"""
    from history_store import HistoryStore

    store = HistoryStore(tmp_path / "h.db")
    phash = 0x1234567890ABCDEF
    a1 = store.add_asset("sha-a", phash=phash, thumb_path="t/a.webp")
    b1 = store.add_asset("sha-b", phash=phash, thumb_path="t/b.webp")
    store.add_message("p", "groupA", "user", "image", text="图", asset_id=a1)
    store.add_message("p", "groupB", "user", "image", text="图", asset_id=b1)

    only_a = store.find_similar(phash, session_id="groupA")
    only_b = store.find_similar(phash, session_id="groupB")
    unscoped = store.find_similar(phash)

    assert [h["id"] for h in only_a] == [a1], "A 群只能看到自己的资源"
    assert [h["id"] for h in only_b] == [b1]
    assert len(unscoped) == 2, "不传 session 时保持原行为"
    store.close()


def test_non_text_components_are_recorded(tmp_path):
    """审计 G4：表情/@/其它组件以前整条消息消失，现在要留痕。"""
    from conftest import FakeEvent, make_plugin, plugin_main
    import asyncio

    plugin = make_plugin(tmp_path)

    class Face:
        pass

    class At:
        qq = "12345"
        name = "某人"

    event = FakeEvent("", chain=[Face(), At()])
    asyncio.run(plugin.on_message(event))

    rows = plugin.store.recent("p:GroupMessage:g1")
    assert rows, "非文本消息也必须留下记录"
    assert "[表情]" in rows[0]["text"]
    assert "@" in rows[0]["text"]
    plugin.store.close()


def test_image_recall_rejects_non_image(tmp_path):
    """审计 G5：对文本消息调 image_recall 不该报"缩略图不存在"。"""
    from conftest import FakeEvent, make_plugin
    import asyncio
    import json

    plugin = make_plugin(tmp_path)
    plugin.store.add_message("p", "s1", "user", "text", text="只是文字")
    row = plugin.store.recent("s1")[0]

    result = json.loads(asyncio.run(plugin.image_recall(
        FakeEvent(umo="s1"), msg_id=row["id"])))

    assert result["ok"] is False
    assert result["error"]["code"] == "invalid_argument"
    plugin.store.close()

def test_prune_orphan_assets_actually_deletes_files(tmp_path):
    """复核指出的必修项：prune 只删 DB 行、磁盘文件永不消失。

    原用例只断言计数，所以 fetchall 缺失（游标被后续 DELETE 复位）完全测不出来。
    """
    import asyncio
    from pathlib import Path

    from conftest import make_plugin

    plugin = make_plugin(tmp_path)
    thumb = plugin.thumbs_dir / "ab" / "cd" / "x.webp"
    thumb.parent.mkdir(parents=True, exist_ok=True)
    thumb.write_bytes(b"fake-webp")
    plugin.store.add_asset("sha-orphan", phash=1, thumb_path=str(thumb), nbytes=9)

    stats = asyncio.run(plugin._enforce_retention())

    assert stats["orphan_assets"] == 1, "应删掉 1 个孤儿资源"
    assert plugin.store.stats()["assets"] == 0
    assert not thumb.exists(), "磁盘缩略图必须被真删掉，否则只增不减"
    plugin.store.close()


def test_prune_reports_paths_even_under_concurrent_writes(tmp_path):
    """游标复位问题的直接断言：返回的路径列表不能因为后续 DELETE 变成空。"""
    from history_store import HistoryStore

    store = HistoryStore(tmp_path / "h.db")
    store.add_asset("sha-1", phash=1, thumb_path="/tmp/a.webp")
    store.add_asset("sha-2", phash=2, thumb_path="/tmp/b.webp")

    removed = store.prune_orphan_assets()
    paths = store.orphan_thumb_paths()

    assert removed == 2
    assert sorted(paths) == ["/tmp/a.webp", "/tmp/b.webp"], paths
    store.close()


def test_stats_survive_concurrent_read_write(tmp_path):
    """复核风险项：stats/count 裸用共享连接时，读与写并发会 InterfaceError。"""
    import threading
    import time as _time

    from history_store import HistoryStore

    store = HistoryStore(tmp_path / "h.db")
    stop = threading.Event()
    errors = []

    def writer():
        i = 0
        while not stop.is_set():
            try:
                store.add_message("p", "s", "user", "text", text="m%d" % i)
                i += 1
            except Exception as exc:
                errors.append(("write", exc))
                return

    def reader():
        while not stop.is_set():
            try:
                store.stats()
                store.count("s")
            except Exception as exc:
                errors.append(("read", exc))
                return

    threads = [threading.Thread(target=writer), threading.Thread(target=reader)]
    for t in threads:
        t.start()
    _time.sleep(2.0)
    stop.set()
    for t in threads:
        t.join(timeout=5)

    assert not errors, "并发读写不得报错：%s" % errors[:2]
    store.close()
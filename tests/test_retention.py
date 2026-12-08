"""保留策略用例：按天数与总量上限清理。"""

from __future__ import annotations

import asyncio
import time

from conftest import make_plugin


def test_retention_removes_expired_messages(tmp_path):
    plugin = make_plugin(tmp_path, config={"retention_days": 30})
    old = time.time() - 60 * 86400
    plugin.store.add_message("p", "s", "user", "text", text="很旧", created_at=old)
    plugin.store.add_message("p", "s", "user", "text", text="新的")

    stats = asyncio.run(plugin._enforce_retention())

    assert stats["expired_messages"] == 1
    assert [r["text"] for r in plugin.store.recent("s")] == ["新的"]
    plugin.store.close()


def test_retention_removes_orphan_assets(tmp_path):
    plugin = make_plugin(tmp_path)
    plugin.store.add_asset("sha-left", phash=1, thumb_path="t/x.webp", nbytes=1024)

    stats = asyncio.run(plugin._enforce_retention())

    assert stats["orphan_assets"] == 1
    assert plugin.store.stats()["assets"] == 0
    plugin.store.close()


def test_retention_keeps_under_limit(tmp_path):
    plugin = make_plugin(tmp_path, config={"max_total_mb": 512})
    aid = plugin.store.add_asset("sha-a", phash=2, thumb_path="t/a.webp", nbytes=2048)
    plugin.store.add_message("p", "s", "user", "image", text="图", asset_id=aid)

    stats = asyncio.run(plugin._enforce_retention())

    assert stats["oversize_messages"] == 0
    assert plugin.store.stats()["messages"] == 1
    plugin.store.close()


def test_retention_disabled_does_not_delete(tmp_path):
    plugin = make_plugin(tmp_path, config={"retention_days": 0, "max_total_mb": 0})
    old = time.time() - 999 * 86400
    plugin.store.add_message("p", "s", "user", "text", text="远古", created_at=old)

    stats = asyncio.run(plugin._enforce_retention())

    assert stats["expired_messages"] == 0
    assert plugin.store.count("s") == 1
    plugin.store.close()

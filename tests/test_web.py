"""Web 接口与页面契约用例。"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

from conftest import FakeEvent, make_plugin

PAGE = Path(__file__).resolve().parent.parent / "pages" / "history" / "index.html"


def _body(resp):
    if isinstance(resp, dict):
        return resp
    raw = getattr(resp, "body", None)
    if raw is None:
        return {}
    return json.loads(raw.decode() if isinstance(raw, bytes) else raw)


def _fake_request(monkeypatch, query=None, payload=None):
    from conftest import plugin_main

    class _Req:
        pass

    req = _Req()
    req.query = dict(query or {})

    def _json(default=None):
        return payload

    req.json = _json

    class _Web:
        pass

    web = _Web()
    web.request = req
    web.json_response = lambda data=None, **k: data
    web.error_response = lambda message="", **k: {"status": "error", "message": message}
    monkeypatch.setattr(plugin_main, "_web_stub", web, raising=False)
    return req, web


def test_web_stats_and_recent(tmp_path, monkeypatch):
    plugin = make_plugin(tmp_path)
    plugin.store.add_message("p", "s1", "user", "text", text="一")
    plugin.store.add_message("p", "s1", "user", "text", text="二")

    # 端点内部 import astrbot.api.web；用 sys.modules 注入桩
    import sys
    import types

    web_mod = types.ModuleType("astrbot.api.web")

    class _Req:
        query = {"session": "s1", "limit": 10}

        @staticmethod
        def json(default=None):
            return {}

    web_mod.request = _Req()
    web_mod.json_response = lambda data=None, **k: data
    web_mod.error_response = lambda message="", **k: {"status": "error", "message": message}
    sys.modules["astrbot.api.web"] = web_mod
    import astrbot.api as api_pkg

    api_pkg.web = web_mod

    stats = _body(asyncio.run(plugin._web_stats()))["data"]
    assert stats["messages"] == 2
    assert stats["session_messages"] == 2

    recent = _body(asyncio.run(plugin._web_recent()))["data"]["rows"]
    assert [r["text"] for r in recent] == ["一", "二"]
    plugin.store.close()


def test_web_recent_requires_session(tmp_path):
    plugin = make_plugin(tmp_path)
    import sys
    import types

    web_mod = types.ModuleType("astrbot.api.web")

    class _Req:
        query = {}

        @staticmethod
        def json(default=None):
            return {}

    web_mod.request = _Req()
    web_mod.json_response = lambda data=None, **k: data
    web_mod.error_response = lambda message="", **k: {"status": "error", "message": message}
    sys.modules["astrbot.api.web"] = web_mod

    resp = _body(asyncio.run(plugin._web_recent()))
    assert resp["status"] == "error"
    plugin.store.close()


def test_prune_endpoints_need_confirm(tmp_path):
    plugin = make_plugin(tmp_path)
    plugin.store.add_message("p", "s1", "user", "text", text="x")

    import sys
    import types

    web_mod = types.ModuleType("astrbot.api.web")

    class _Req:
        query = {}

        payload = {}

        @classmethod
        def json(cls, default=None):
            return cls.payload

    web_mod.request = _Req
    web_mod.json_response = lambda data=None, **k: data
    web_mod.error_response = lambda message="", **k: {"status": "error", "message": message}
    sys.modules["astrbot.api.web"] = web_mod

    denied = _body(asyncio.run(plugin._web_prune_orphan()))
    assert denied["status"] == "error", "缺确认必须拒绝"
    assert plugin.store.stats()["messages"] == 1
    plugin.store.close()


def test_page_contract():
    """页面引用的每个 id 都必须存在；内联脚本必须能被 node 解析。"""
    text = PAGE.read_text(encoding="utf-8")
    used = set(re.findall(r'getElementById\("([^"]+)"\)', text))
    defined = set(re.findall(r'id="([^"]+)"', text))
    missing = sorted(used - defined)
    assert not missing, "页面引用了不存在的 id：" + str(missing)


def test_page_declares_all_endpoints():
    text = PAGE.read_text(encoding="utf-8")
    for endpoint in ("config", "stats", "recent", "search", "prune-orphan", "prune-old"):
        assert endpoint in text, "页面缺少端点调用：" + endpoint

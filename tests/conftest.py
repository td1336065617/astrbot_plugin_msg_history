"""测试夹具：不启动 AstrBot，用桩替换宿主依赖。"""

from __future__ import annotations

import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _install_astrbot_stubs() -> None:
    """把 astrbot.api 的最小表面塞进 sys.modules，供无宿主环境导入 main。"""
    if "astrbot" in sys.modules and hasattr(sys.modules["astrbot"], "__stub__"):
        return

    astrbot = types.ModuleType("astrbot")
    astrbot.__stub__ = True
    api = types.ModuleType("astrbot.api")
    api.logger = types.SimpleNamespace(
        info=lambda *a, **k: None,
        warning=lambda *a, **k: None,
        error=lambda *a, **k: None,
        debug=lambda *a, **k: None,
    )

    components = types.ModuleType("astrbot.api.message_components")

    class _Comp:
        def __init__(self, **kwargs):
            for key, value in kwargs.items():
                setattr(self, key, value)

    class Plain(_Comp):
        pass

    class Image(_Comp):
        async def convert_to_file_path(self):
            return getattr(self, "file", "")

        @staticmethod
        def fromFileSystem(path, **_):
            return Image(file=str(path), path=str(path))

    class Record(_Comp):
        async def convert_to_file_path(self):
            return getattr(self, "file", "")

    components.Plain = Plain
    components.Image = Image
    components.Record = Record

    event_mod = types.ModuleType("astrbot.api.event")

    class AstrMessageEvent:
        pass

    class _Filter:
        def event_message_type(self, *_a, **_k):
            return lambda fn: fn

        def llm_tool(self, *_a, **_k):
            return lambda fn: fn

    event_mod.AstrMessageEvent = AstrMessageEvent

    class MessageChain:
        def __init__(self, chain=None):
            self.chain = list(chain or [])

    event_mod.MessageChain = MessageChain
    event_mod.filter = _Filter()

    class _Bit:
        # 真实框架里 EventMessageType 是 IntFlag，支持按位或；桩要给同样能力
        def __init__(self, value):
            self.value = value

        def __or__(self, other):
            return _Bit(self.value | getattr(other, "value", 0))

    class EventMessageType:
        GROUP_MESSAGE = _Bit(1)
        PRIVATE_MESSAGE = _Bit(2)

_install_astrbot_stubs()

import main as plugin_main  # noqa: E402


def make_plugin(tmp_path, config=None):
    plugin = plugin_main.MsgHistoryPlugin.__new__(plugin_main.MsgHistoryPlugin)
    plugin.config = dict(config or {})
    plugin.data_dir = tmp_path / "data"
    plugin.data_dir.mkdir(parents=True, exist_ok=True)
    plugin.thumbs_dir = plugin.data_dir / "thumbs"
    plugin.thumbs_dir.mkdir(parents=True, exist_ok=True)
    from history_store import HistoryStore

    plugin.store = HistoryStore(plugin.data_dir / "history.db")
    plugin.context = None
    return plugin


class FakeEvent:
    def __init__(self, text="", umo="p:GroupMessage:g1", chain=None, sender="u1",
                 name="甲", group="g1", platform="p"):
        self.message_str = text
        self.unified_msg_origin = umo
        self.message_obj = types.SimpleNamespace(message=list(chain or []))
        self._sender = sender
        self._name = name
        self._group = group
        self._platform = platform
        self.sent = []
        self._extra = {}

    async def send(self, chain):
        self.sent.append(chain)

    def get_extra(self, key, default=None):
        return self._extra.get(key, default)

    def set_extra(self, key, value):
        self._extra[key] = value

    def get_sender_id(self):
        return self._sender

    def get_sender_name(self):
        return self._name

    def get_group_id(self):
        return self._group

    def get_platform_id(self):
        return self._platform

    def get_platform_name(self):
        return self._platform

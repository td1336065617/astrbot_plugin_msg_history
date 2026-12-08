"""消息历史插件：入站落库 + 给 agent 的查询工具。"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path
from typing import List, Optional

import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.event import MessageChain
from astrbot.api.star import Context, Star

# 宿主以 `data.plugins.<dir>.main` 的包路径导入本插件，插件目录不在 sys.path，
# 裸 `import image_proc` 会在真实部署里直接 ModuleNotFoundError（审计 S1）。
_PLUGIN_ROOT = str(Path(__file__).resolve().parent)
if _PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, _PLUGIN_ROOT)

import image_proc
from history_store import HistoryStore

PLUGIN_NAME = "msg_history"
VERSION = "0.2.4"

DEFAULTS = {
    "retention_days": 180,
    "max_total_mb": 512,
    "max_image_mb": 12,
    "enable_images": True,
    "enable_voice": True,
    "skip_webchat": True,
}

TOOL_MAX_ROWS = 50
TOOL_MAX_CHARS = 200


class MsgHistoryPlugin(Star):
    def __init__(self, context: Context, config: dict | None = None) -> None:
        super().__init__(context)
        self.context = context
        # 宿主只有在存在 _conf_schema.json 时才会传入 AstrBotConfig；
        # 否则 config 为 None，所有配置项会恒等于默认值（审计 S7）。
        self.config = config if isinstance(config, dict) else {}
        if config is not None and not isinstance(config, dict):
            try:
                self.config = dict(config)
            except Exception:
                self.config = {}

        data_dir = self._resolve_data_dir()
        self.data_dir = data_dir
        self.thumbs_dir = data_dir / "thumbs"
        self.thumbs_dir.mkdir(parents=True, exist_ok=True)
        self.store = HistoryStore(data_dir / "history.db")
        self._register_web()
        logger.info("[msg_history] 存储已就绪：%s", data_dir)

    def _resolve_data_dir(self) -> Path:
        try:
            from astrbot.core.utils.astrbot_path import get_astrbot_data_path

            base = Path(get_astrbot_data_path()) / "plugin_data" / PLUGIN_NAME
        except Exception:
            base = Path(__file__).resolve().parent / "data"
        base.mkdir(parents=True, exist_ok=True)
        return base

    def _opt(self, key: str):
        return self.config.get(key, DEFAULTS.get(key))

    # ---------------- 写入 ----------------
    @filter.event_message_type(
        filter.EventMessageType.GROUP_MESSAGE
        | filter.EventMessageType.PRIVATE_MESSAGE
    )
    async def on_message(self, event: AstrMessageEvent):
        try:
            await self._record(event)
        except Exception as exc:
            logger.warning("[msg_history] 记录消息失败：%s", exc)

    async def _record(self, event: AstrMessageEvent) -> None:
        platform = str(event.get_platform_id() or "")
        if self._opt("skip_webchat") and platform == "webchat":
            return

        session = str(getattr(event, "unified_msg_origin", "") or "")
        if not session:
            return

        chain = list(getattr(event.message_obj, "message", None) or [])
        text_parts: List[str] = []
        images: List[Comp.Image] = []
        voices: List[Comp.Record] = []
        extra_kinds = []
        for comp in chain:
            if isinstance(comp, Comp.Plain):
                text_parts.append(comp.text or "")
            elif isinstance(comp, Comp.Image):
                images.append(comp)
            elif isinstance(comp, Comp.Record):
                voices.append(comp)
            else:
                # 表情/@/卡片/合并转发等不进正文，但要留痕，否则这些消息整条消失（审计 G4）
                name = type(comp).__name__
                if name.lower() == "face":
                    extra_kinds.append("[表情]")
                elif getattr(comp, "qq", None) or name.lower() == "at":
                    extra_kinds.append("[@%s]" % getattr(comp, "name", "") or "[@]")
                else:
                    extra_kinds.append("[%s]" % name)

        sender_id = str(event.get_sender_id() or "")
        sender_name = ""
        try:
            sender_name = str(event.get_sender_name() or "")
        except Exception:
            sender_name = ""
        group_id = ""
        try:
            group_id = str(event.get_group_id() or "")
        except Exception:
            group_id = ""

        plain = "".join(text_parts).strip()
        if extra_kinds:
            plain = (plain + " " + "".join(extra_kinds)).strip()
        if plain:
            self.store.add_message(
                platform, session, "user", "text",
                text=plain, sender_id=sender_id, sender_name=sender_name,
                group_id=group_id,
            )

        if images and self._opt("enable_images"):
            for comp in images:
                await self._record_image(platform, session, comp,
                                          sender_id, sender_name, group_id)

        if voices and self._opt("enable_voice"):
            await self._record_voice(platform, session, voices[0],
                                     sender_id, sender_name, group_id)

    async def _record_image(
        self, platform: str, session: str, comp: Comp.Image,
        sender_id: str, sender_name: str, group_id: str,
    ) -> None:
        """图片必须在收到当下取字节：官方通道给的是会过期的 CDN URL。"""
        try:
            path = await comp.convert_to_file_path()
        except Exception as exc:
            logger.info("[msg_history] 取图失败（可能已过期）：%s", exc)
            self._record_unrecoverable_image(platform, session, sender_id,
                                             sender_name, group_id, "取图失败")
            return

        raw = Path(path)
        if not raw.is_file():
            self._record_unrecoverable_image(platform, session, sender_id,
                                             sender_name, group_id, "文件不存在")
            return

        limit = int(self._opt("max_image_mb")) * 1048576
        try:
            size = raw.stat().st_size
        except OSError:
            size = 0
        if limit and size > limit:
            self._record_unrecoverable_image(
                platform, session, sender_id, sender_name, group_id,
                "超过单图上限 %dMB" % (limit // 1048576),
            )
            return

        try:
            data = await asyncio.to_thread(raw.read_bytes)
            info = await asyncio.to_thread(image_proc.process_image, data, self.thumbs_dir)
        except Exception as exc:
            logger.warning("[msg_history] 图片处理失败：%s", exc)
            self._record_unrecoverable_image(platform, session, sender_id,
                                             sender_name, group_id, "处理失败")
            return

        if not info:
            self._record_unrecoverable_image(platform, session, sender_id,
                                             sender_name, group_id, "非有效图片")
            return

        asset_id = self.store.add_asset(
            info["sha256"], phash=info["phash"], thumb_path=info["thumb_path"],
            nbytes=info["bytes"], width=info["width"], height=info["height"],
            mime=info["mime"],
        )
        self.store.add_message(
            platform, session, "user", "image", text="[图片]",
            sender_id=sender_id, sender_name=sender_name, group_id=group_id,
            meta={
                "orig_bytes": info["orig_bytes"],
                "orig_width": info["orig_width"],
                "orig_height": info["orig_height"],
            },
            asset_id=asset_id,
        )

    def _record_unrecoverable_image(
        self, platform: str, session: str, sender_id: str, sender_name: str,
        group_id: str, reason: str,
    ) -> None:
        self.store.add_message(
            platform, session, "user", "image",
            text="[图片无法保存：%s]" % reason,
            sender_id=sender_id, sender_name=sender_name, group_id=group_id,
            meta={"unrecoverable_reason": reason},
            unrecoverable=True,
        )

    async def _record_voice(
        self, platform: str, session: str, comp: Comp.Record,
        sender_id: str, sender_name: str, group_id: str,
    ) -> None:
        transcript = ""
        try:
            provider = await self.context.get_using_stt_provider_async()
            if provider is not None:
                path = await comp.convert_to_file_path()
                transcript = str(await provider.get_text(str(path)) or "").strip()
        except Exception as exc:
            logger.info("[msg_history] 语音转写失败：%s", exc)

        if transcript:
            text = "[语音] " + transcript
            meta = {"transcript": transcript}
        else:
            text = "[语音]（未能转写）"
            meta = {"transcript": ""}
        self.store.add_message(
            platform, session, "user", "voice", text=text,
            sender_id=sender_id, sender_name=sender_name, group_id=group_id,
            meta=meta, unrecoverable=not transcript,
        )

    # ---------------- 工具辅助 ----------------
    @staticmethod
    def _session_of(event: AstrMessageEvent) -> str:
        """会话由事件推导，绝不让 LLM 传——手拼必错。"""
        return str(getattr(event, "unified_msg_origin", "") or "")

    def _format(self, rows: List[dict]) -> str:
        lines = []
        for row in rows:
            stamp = time.strftime("%m-%d %H:%M", time.localtime(row["created_at"]))
            who = row.get("sender_name") or row.get("sender_id") or "?"
            body = (row.get("text") or "").replace("\n", " ")
            if len(body) > TOOL_MAX_CHARS:
                body = body[:TOOL_MAX_CHARS] + "…"
            lines.append("#%d [%s] %s: %s" % (row["id"], stamp, who, body))
        return "\n".join(lines)

    def _guard(self, event: AstrMessageEvent) -> Optional[str]:
        session = self._session_of(event)
        if not session:
            return "无法确定当前会话"
        if self.store.count(session) == 0:
            return (
                "本会话还没有可查的历史（插件从安装后开始记录；"
                "官方通道的旧消息无法回溯）"
            )
        return None

    # ---------------- LLM 工具 ----------------
    @filter.llm_tool(name="history_recent")
    async def history_recent(self, event: AstrMessageEvent, **kwargs) -> str:
        """查询当前会话最近的消息历史（文本/图片/语音转写）。

        何时使用：需要回顾刚才聊了什么、谁说过什么、上一条消息内容。
        何时别用：要按关键词找用 history_search；要翻很久以前用 before_id 分页。

        Args:
            limit(number): 返回条数，默认 20，最多 50。
            before_id(number): 可选，只取该消息 id 之前的历史（翻页用）。
        """
        blocked = self._guard(event)
        if blocked:
            return self._fail("unavailable", blocked)

        try:
            limit = int((kwargs or {}).get("limit") or 20)
        except (TypeError, ValueError):
            limit = 20
        before_id = (kwargs or {}).get("before_id")
        try:
            before_id = int(before_id) if before_id is not None else None
        except (TypeError, ValueError):
            before_id = None

        rows = self.store.recent(self._session_of(event), limit=limit, before_id=before_id)
        if not rows:
            return self._fail("not_found", "没有更多历史了")
        return self._ok({"count": len(rows), "text": self._format(rows)})

    @filter.llm_tool(name="history_search")
    async def history_search(self, event: AstrMessageEvent, **kwargs) -> str:
        """在当前会话的历史里按关键词检索。

        何时使用：想找"之前谁提过 XX"、"那次说的那个东西"。
        何时别用：只是要看最近几条用 history_recent。

        Args:
            keyword(string): 必填，检索词。
            days(number): 可选，只搜最近多少天，默认 7。
            limit(number): 可选，返回条数，最多 50。
        """
        blocked = self._guard(event)
        if blocked:
            return self._fail("unavailable", blocked)

        keyword = str((kwargs or {}).get("keyword") or "").strip()
        if not keyword:
            return self._fail("invalid_argument", "缺少 keyword")
        try:
            days = int((kwargs or {}).get("days") or 7)
            limit = int((kwargs or {}).get("limit") or 20)
        except (TypeError, ValueError):
            days, limit = 7, 20

        rows = self.store.search(self._session_of(event), keyword, days=days, limit=limit)
        if not rows:
            return self._fail("not_found", "最近 %d 天没有匹配「%s」的消息" % (days, keyword))
        return self._ok({"count": len(rows), "text": self._format(rows)})

    @filter.llm_tool(name="history_by_sender")
    async def history_by_sender(self, event: AstrMessageEvent, **kwargs) -> str:
        """查当前会话里某个人说过的话。

        Args:
            sender(string): 必填，昵称或 ID 片段。
            days(number): 可选，默认 7。
            limit(number): 可选，最多 50。
        """
        blocked = self._guard(event)
        if blocked:
            return self._fail("unavailable", blocked)

        sender = str((kwargs or {}).get("sender") or "").strip()
        if not sender:
            return self._fail("invalid_argument", "缺少 sender")
        try:
            days = int((kwargs or {}).get("days") or 7)
            limit = int((kwargs or {}).get("limit") or 20)
        except (TypeError, ValueError):
            days, limit = 7, 20

        rows = self.store.by_sender(self._session_of(event), sender, days=days, limit=limit)
        if not rows:
            return self._fail("not_found", "没找到 %s 最近的发言" % sender)
        return self._ok({"count": len(rows), "text": self._format(rows)})

    @filter.llm_tool(name="image_recall")
    async def image_recall(self, event: AstrMessageEvent, **kwargs) -> str:
        """把历史里的某张图片重新发到当前会话（也可以只取路径）。

        何时使用：用户说"把刚才那张图再发一次"、"那张梗图呢"。
        send 默认 true，会把缩略图直接发出去；只想拿路径核对时传 send=false。

        Args:
            msg_id(number): 必填，历史消息 id（history_recent 里显示的 #N）。
            send(bool): 可选，是否直接把图片发出去，默认 true。
        """
        blocked = self._guard(event)
        if blocked:
            return self._fail("unavailable", blocked)

        raw_id = (kwargs or {}).get("msg_id")
        try:
            msg_id = int(raw_id)
        except (TypeError, ValueError):
            return self._fail("invalid_argument", "msg_id 必须是整数")

        row = self.store.get(msg_id)
        if not row or row["session_id"] != self._session_of(event):
            return self._fail("not_found", "没有这条消息，或它不属于当前会话")
        if row.get("kind") != "image":
            return self._fail("invalid_argument", "这条消息不是图片（kind=%s）" % row.get("kind"))
        if row.get("unrecoverable"):
            return self._fail("unavailable", "这条图片当时没有保存下来（%s）" % row.get("text"))
        asset = self.store.asset_of(row["asset_id"]) if row.get("asset_id") else None
        if not asset or not Path(asset["thumb_path"]).is_file():
            return self._fail("not_found", "缩略图已不存在")
        width = asset["width"]
        height = asset["height"]
        thumb = asset["thumb_path"]

        # 幂等：同一次事件里同一张图只发一次。LLM 一回合可能重复调用本工具，
        # 每次都发会占用 QQ 官方同一 msg_id 的被动回复配额（审计一般 1）。
        sent_key = "msg_history_sent_%d" % msg_id
        try:
            already = event.get_extra(sent_key)
        except Exception:
            already = None

        want_send = (kwargs or {}).get("send", True)
        if isinstance(want_send, str):
            want_send = want_send.strip().lower() not in ("false", "0", "no", "")
        if not want_send:
            return self._ok({
                "msg_id": msg_id,
                "thumb_path": thumb,
                "width": width,
                "height": height,
                "sent": False,
            })

        if already:
            return self._ok({
                "msg_id": msg_id,
                "sent": False,
                "duplicate": True,
                "note": "这次请求里已经发过这张图了，不要重复发送",
            })

        try:
            await event.send(
                MessageChain([Comp.Image.fromFileSystem(thumb)])
            )
            try:
                event.set_extra(sent_key, True)
            except Exception:
                pass
        except Exception as exc:
            logger.warning("[msg_history] 重发图片失败：%s", exc)
            return self._fail(
                "send_failed",
                "图片已找到但发送失败（%s）；路径：%s" % (exc, thumb),
            )

        return self._ok({
            "msg_id": msg_id,
            "sent": True,
            "width": width,
            "height": height,
        })

    @filter.llm_tool(name="image_find_similar")
    async def image_find_similar(self, event: AstrMessageEvent, **kwargs) -> str:
        """找与某张历史图片视觉相同的其它出现（同一张梗图被转发多次）。

        Args:
            msg_id(number): 必填，历史消息 id。
            max_distance(number): 可选，汉明距离阈值，默认 8。
        """
        blocked = self._guard(event)
        if blocked:
            return self._fail("unavailable", blocked)

        raw_id = (kwargs or {}).get("msg_id")
        try:
            msg_id = int(raw_id)
        except (TypeError, ValueError):
            return self._fail("invalid_argument", "msg_id 必须是整数")

        row = self.store.get(msg_id)
        if not row or row["session_id"] != self._session_of(event):
            return self._fail("not_found", "没有这条消息，或它不属于当前会话")
        asset = self.store.asset_of(row["asset_id"]) if row.get("asset_id") else None
        if not asset or asset.get("phash") is None:
            return self._fail("unavailable", "这条消息没有可比的图片指纹")

        try:
            max_distance = int((kwargs or {}).get("max_distance") or 8)
        except (TypeError, ValueError):
            max_distance = 8
        hits = self.store.find_similar(
            int(asset["phash"]), max_distance=max_distance,
            session_id=self._session_of(event),
        )
        return self._ok({"count": len(hits), "hits": hits})

    # ---------------- 保留策略 ----------------
    async def initialize(self) -> None:
        """启动后台清理任务：保留策略必须有调度点，否则只是死代码（审计 S4）。"""
        async def _loop() -> None:
            while True:
                try:
                    await self._enforce_retention()
                except Exception as exc:
                    logger.warning("[msg_history] 定期清理失败：%s", exc)
                await asyncio.sleep(6 * 3600)

        self._retention_task = asyncio.create_task(_loop())
        logger.info("[msg_history] 保留策略已启动（每 6 小时一次）")

    def _drop_thumbs(self, paths) -> int:
        removed = 0
        for path in paths or []:
            if image_proc.delete_thumb(path):
                removed += 1
        return removed

    async def _enforce_retention(self) -> dict:
        """按保留天数与总量上限清理；返回清理统计。"""
        removed_msgs = 0
        days = int(self._opt("retention_days"))
        if days > 0:
            cutoff = time.time() - days * 86400
            removed_msgs = self.store.prune_before(cutoff)

        removed_assets = self.store.prune_orphan_assets()
        self._drop_thumbs(self.store.orphan_thumb_paths())

        removed_by_size = 0
        limit_mb = int(self._opt("max_total_mb"))
        if limit_mb > 0:
            limit_bytes = limit_mb * 1048576
            guard = 0
            while self.store.stats()["asset_bytes"] > limit_bytes and guard < 200:
                guard += 1
                # 只删**带图片**的消息：删纯文本不会让 asset_bytes 下降，
                # 旧实现会白删 200 条文本后 break，仍然超限（审计 S6）。
                rows = self.store.conn.execute(
                    "SELECT id FROM msg WHERE asset_id IS NOT NULL ORDER BY id ASC LIMIT 200"
                ).fetchall()
                if not rows:
                    break
                ids = [row["id"] for row in rows]
                self.store.remove_messages(ids)
                removed_by_size += len(ids)
                removed_assets += self.store.prune_orphan_assets()
                self._drop_thumbs(self.store.orphan_thumb_paths())

        if removed_msgs or removed_assets or removed_by_size:
            logger.info(
                "[msg_history] 清理完成：过期 %d 条、超量 %d 条、孤儿资源 %d 个",
                removed_msgs, removed_by_size, removed_assets,
            )
        return {
            "expired_messages": removed_msgs,
            "oversize_messages": removed_by_size,
            "orphan_assets": removed_assets,
        }

    # ---------------- WebUI 端点 ----------------
    def _register_web(self) -> None:
        try:
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/config", self._web_config, ["GET"], "插件配置与版本",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/stats", self._web_stats, ["GET"], "历史与资源统计",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/recent", self._web_recent, ["GET"], "最近消息",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/search", self._web_search, ["GET"], "关键词检索",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/prune-orphan", self._web_prune_orphan, ["POST"],
                "清理孤儿缩略图（confirm=orphan）",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/prune-old", self._web_prune_old, ["POST"],
                "清理过期消息（confirm=old）",
            )
        except Exception as exc:
            logger.warning("[msg_history] 注册 Web 接口失败：%s", exc)

    async def _web_config(self):
        from astrbot.api.web import json_response

        return json_response({
            "status": "success",
            "data": {
                "version": VERSION,
                "retention_days": int(self._opt("retention_days")),
                "max_total_mb": int(self._opt("max_total_mb")),
                "max_image_mb": int(self._opt("max_image_mb")),
                "enable_images": bool(self._opt("enable_images")),
                "enable_voice": bool(self._opt("enable_voice")),
            },
        })

    async def _web_stats(self):
        from astrbot.api.web import error_response, json_response, request

        session = str((request.query or {}).get("session") or "")
        if not session:
            return error_response("缺少 session")
        stats = self.store.stats()
        stats["session_messages"] = self.store.count(session)
        return json_response({"status": "success", "data": stats})

    async def _web_recent(self):
        from astrbot.api.web import error_response, json_response, request

        query = request.query or {}
        session = str(query.get("session") or "")
        if not session:
            return error_response("缺少 session")
        try:
            limit = int(query.get("limit") or 30)
        except (TypeError, ValueError):
            limit = 30
        rows = self.store.recent(session, limit=limit)
        return json_response({"status": "success", "data": {"rows": rows}})

    async def _web_search(self):
        from astrbot.api.web import error_response, json_response, request

        query = request.query or {}
        session = str(query.get("session") or "")
        keyword = str(query.get("keyword") or "").strip()
        if not session or not keyword:
            return error_response("缺少 session 或 keyword")
        try:
            days = int(query.get("days") or 7)
        except (TypeError, ValueError):
            days = 7
        rows = self.store.search(session, keyword, days=days)
        return json_response({"status": "success", "data": {"rows": rows}})

    async def _payload(self):
        from astrbot.api.web import request

        try:
            payload = request.json(default=None)
        except TypeError:
            payload = request.json()
        if asyncio.iscoroutine(payload):
            payload = await payload
        return payload if isinstance(payload, dict) else {}

    async def _web_prune_orphan(self):
        from astrbot.api.web import error_response, json_response

        payload = await self._payload()
        if str(payload.get("confirm") or "") != "orphan":
            return error_response("需要二次确认（confirm=orphan）")
        removed = self.store.prune_orphan_assets()
        return json_response({"status": "success", "data": {"removed": removed}})

    async def _web_prune_old(self):
        from astrbot.api.web import error_response, json_response

        payload = await self._payload()
        if str(payload.get("confirm") or "") != "old":
            return error_response("需要二次确认（confirm=old）")
        days = int(self._opt("retention_days"))
        if days <= 0:
            # retention_days=0 表示永久保留；若照算 cutoff=now 会把全部消息删掉（审计 G2）
            return error_response("当前配置为永久保留（retention_days=0），不会清理")
        cutoff = time.time() - days * 86400
        removed = self.store.prune_before(cutoff)
        return json_response({"status": "success", "data": {"removed": removed}})

    # ---------------- 生命周期 ----------------
    async def terminate(self) -> None:
        try:
            self.store.close()
        except Exception:
            pass

    @staticmethod
    def _ok(payload: dict) -> str:
        import json

        return json.dumps({"ok": True, "data": payload}, ensure_ascii=False)

    @staticmethod
    def _fail(code: str, message: str) -> str:
        import json

        return json.dumps(
            {"ok": False, "error": {"code": code, "message": message}},
            ensure_ascii=False,
        )

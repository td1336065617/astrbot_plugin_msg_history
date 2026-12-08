"""消息历史存储层：SQLite 主表 + 资源去重表。"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import List, Optional

SCHEMA_VERSION = 1

DDL = """
CREATE TABLE IF NOT EXISTS asset (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sha256 TEXT NOT NULL,
    phash INTEGER,
    thumb_path TEXT,
    bytes INTEGER,
    width INTEGER,
    height INTEGER,
    mime TEXT,
    created_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_asset_sha ON asset(sha256);
CREATE INDEX IF NOT EXISTS ix_asset_phash ON asset(phash);

CREATE TABLE IF NOT EXISTS msg (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    group_id TEXT,
    sender_id TEXT,
    sender_name TEXT,
    role TEXT NOT NULL,
    kind TEXT NOT NULL,
    text TEXT,
    meta TEXT,
    asset_id INTEGER REFERENCES asset(id),
    unrecoverable INTEGER NOT NULL DEFAULT 0,
    host_msg_id INTEGER,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_msg_session_time ON msg(session_id, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_msg_group_time ON msg(group_id, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_msg_sender ON msg(sender_id, created_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS ux_msg_host ON msg(host_msg_id) WHERE host_msg_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS meta (
    k TEXT PRIMARY KEY,
    v TEXT
);
"""


class HistoryStore:
    """线程安全的消息历史库；写操作串行化。"""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(
            str(self.db_path), timeout=5.0, check_same_thread=False
        )
        self.conn.row_factory = sqlite3.Row
        with self._lock, self.conn:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.execute("PRAGMA busy_timeout=5000")
            self.conn.executescript(DDL)
            self.conn.execute(
                "INSERT INTO meta(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                ("schema_version", str(SCHEMA_VERSION)),
            )

    def _query(self, sql: str, args=()) -> list:
        """受锁的只读查询：共享单连接时，读也必须串行，否则与写并发会 InterfaceError（审计 G3）。"""
        with self._lock:
            return self.conn.execute(sql, list(args)).fetchall()

    def _one(self, sql: str, args=()):
        """受锁取单行：与 _query 同理，共享连接下读也要串行（审计复核第 2 项）。"""
        with self._lock:
            return self.conn.execute(sql, list(args)).fetchone()

    # ---------------- 资源 ----------------
    @staticmethod
    def _to_signed(phash: Optional[int]) -> Optional[int]:
        """pHash 是 64bit 无符号；SQLite INTEGER 只有有符号 64bit，必须折叠。

        直接存会报 "Python int too large to convert to SQLite INTEGER"。
        按补码折叠，读回时用 _from_signed 还原，往返无损。
        """
        if phash is None:
            return None
        value = int(phash)
        return value - (1 << 64) if value >= (1 << 63) else value

    @staticmethod
    def _from_signed(phash: Optional[int]) -> Optional[int]:
        if phash is None:
            return None
        value = int(phash)
        return value + (1 << 64) if value < 0 else value

    def add_asset(
        self,
        sha256: str,
        phash: Optional[int] = None,
        thumb_path: str = "",
        nbytes: int = 0,
        width: int = 0,
        height: int = 0,
        mime: str = "",
    ) -> int:
        """按 sha256 幂等：同一张图只占一行，返回 asset id。"""
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO asset(sha256, phash, thumb_path, bytes, width, height, mime, created_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(sha256) DO NOTHING",
                (sha256, self._to_signed(phash), thumb_path, nbytes, width, height, mime, time.time()),
            )
            row = self.conn.execute(
                "SELECT id FROM asset WHERE sha256=?", (sha256,)
            ).fetchone()
        return int(row["id"]) if row else 0

    def find_similar(
        self,
        phash: int,
        max_distance: int = 8,
        limit: int = 5,
        session_id: Optional[str] = None,
    ) -> List[dict]:
        """按 pHash 汉明距离找视觉相同的资源。

        session_id 不为空时只在该会话出现过的资源里找：asset 表本身没有会话维度，
        不加过滤会让 A 群查到 B 群用过的图（审计 S3）。
        """
        sql = (
            "SELECT DISTINCT a.id AS id, a.sha256 AS sha256, a.phash AS phash, "
            "a.thumb_path AS thumb_path FROM asset a "
        )
        args: list = []
        if session_id:
            sql += "JOIN msg m ON m.asset_id = a.id WHERE a.phash IS NOT NULL AND m.session_id = ?"
            args.append(session_id)
        else:
            sql += "WHERE a.phash IS NOT NULL"
        rows = self._query(sql, args)

        # 入参可能是已折叠的有符号值（来自 asset 行），统一还原成无符号再比
        target = self._from_signed(int(phash))
        hits = []
        for row in rows:
            dist = bin(self._from_signed(row["phash"]) ^ target).count("1")
            if dist <= max_distance:
                hits.append({
                    "id": row["id"],
                    "sha256": row["sha256"],
                    "thumb": row["thumb_path"],
                    "distance": dist,
                })
        hits.sort(key=lambda item: item["distance"])
        return hits[:limit]

    # ---------------- 消息 ----------------
    def add_message(
        self,
        platform_id: str,
        session_id: str,
        role: str,
        kind: str,
        text: str = "",
        sender_id: str = "",
        sender_name: str = "",
        group_id: str = "",
        meta: Optional[dict] = None,
        asset_id: Optional[int] = None,
        unrecoverable: bool = False,
        host_msg_id: Optional[int] = None,
        created_at: Optional[float] = None,
    ) -> int:
        with self._lock, self.conn:
            cursor = self.conn.execute(
                "INSERT INTO msg(platform_id, session_id, group_id, sender_id, sender_name, "
                "role, kind, text, meta, asset_id, unrecoverable, host_msg_id, created_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    platform_id, session_id, group_id, sender_id, sender_name,
                    role, kind, text,
                    json.dumps(meta or {}, ensure_ascii=False),
                    asset_id, 1 if unrecoverable else 0, host_msg_id,
                    created_at if created_at is not None else time.time(),
                ),
            )
        return int(cursor.lastrowid or 0)

    def recent(
        self, session_id: str, limit: int = 20, before_id: Optional[int] = None
    ) -> List[dict]:
        sql = "SELECT * FROM msg WHERE session_id=?"
        args: list = [session_id]
        if before_id:
            sql += " AND id < ?"
            args.append(int(before_id))
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(max(1, min(int(limit), 50)))
        rows = self._query(sql, args)
        return [self._row_to_dict(row) for row in reversed(rows)]

    def search(
        self, session_id: str, keyword: str, days: int = 7, limit: int = 20
    ) -> List[dict]:
        since = time.time() - max(1, int(days)) * 86400
        rows = self._query(
            "SELECT * FROM msg WHERE session_id=? AND created_at>=? AND text LIKE ? "
            "ORDER BY id DESC LIMIT ?",
            (session_id, since, "%" + keyword + "%", max(1, min(int(limit), 50))),
        )
        return [self._row_to_dict(row) for row in reversed(rows)]

    def by_sender(
        self, session_id: str, sender: str, days: int = 7, limit: int = 20
    ) -> List[dict]:
        since = time.time() - max(1, int(days)) * 86400
        rows = self._query(
            "SELECT * FROM msg WHERE session_id=? AND created_at>=? "
            "AND (sender_name LIKE ? OR sender_id LIKE ?) ORDER BY id DESC LIMIT ?",
            (
                session_id, since, "%" + sender + "%", "%" + sender + "%",
                max(1, min(int(limit), 50)),
            ),
        )
        return [self._row_to_dict(row) for row in reversed(rows)]

    def get(self, msg_id: int) -> Optional[dict]:
        row = self._one("SELECT * FROM msg WHERE id=?", (int(msg_id),))
        return self._row_to_dict(row) if row else None

    def asset_of(self, asset_id: int) -> Optional[dict]:
        row = self._one("SELECT * FROM asset WHERE id=?", (int(asset_id),))
        return dict(row) if row else None

    def stats(self) -> dict:
        # 一次查询取三项，且受锁：清理线程与写入并发时不再 InterfaceError
        row = self._one(
            "SELECT (SELECT COUNT(*) FROM msg) AS m, "
            "(SELECT COUNT(*) FROM asset) AS a, "
            "(SELECT COALESCE(SUM(bytes), 0) FROM asset) AS b"
        )
        total = row["m"] if row else 0
        assets = row["a"] if row else 0
        asset_bytes = row["b"] if row else 0
        return {
            "messages": int(total),
            "assets": int(assets),
            "asset_bytes": int(asset_bytes),
        }

    def count(self, session_id: str) -> int:
        row = self._one(
            "SELECT COUNT(*) AS n FROM msg WHERE session_id=?", (session_id,)
        )
        return int(row["n"]) if row else 0

    def remove_messages(self, ids) -> int:
        """按 id 批量删除消息；持锁，避免与写线程抢同一个连接（审计 S6）。"""
        values = [int(i) for i in (ids or [])]
        if not values:
            return 0
        placeholders = ",".join("?" for _ in values)
        with self._lock, self.conn:
            cursor = self.conn.execute(
                "DELETE FROM msg WHERE id IN (%s)" % placeholders, values
            )
        return int(cursor.rowcount or 0)

    def prune_before(self, cutoff: float) -> int:
        with self._lock, self.conn:
            cursor = self.conn.execute("DELETE FROM msg WHERE created_at < ?", (cutoff,))
        return int(cursor.rowcount or 0)

    def prune_orphan_assets(self) -> int:
        """删除无引用的资源行；同时返回其 thumb_path 供调用方删文件。"""
        # 必须 fetchall：游标在随后的 DELETE 里会被复位，惰性游标读到空列表（审计 S5）
        rows = self._query(
            "SELECT id, thumb_path FROM asset WHERE id NOT IN "
            "(SELECT asset_id FROM msg WHERE asset_id IS NOT NULL)"
        )
        if not rows:
            self.__dict__["last_orphan_thumbs"] = []
            return 0
        ids = [row["id"] for row in rows]
        paths = [row["thumb_path"] for row in rows if row["thumb_path"]]
        with self._lock:
            placeholders = ",".join("?" for _ in ids)
            with self.conn:
                self.conn.execute(
                    "DELETE FROM asset WHERE id IN (%s)" % placeholders, ids
                )
        self.__dict__["last_orphan_thumbs"] = paths
        return len(ids)

    def orphan_thumb_paths(self) -> List[str]:
        return list(self.__dict__.get("last_orphan_thumbs") or [])

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict:
        data = dict(row)
        try:
            data["meta"] = json.loads(data.get("meta") or "{}")
        except (TypeError, json.JSONDecodeError):
            data["meta"] = {}
        return data

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass

"""FreeCode 官方原生会话发现与逻辑会话分配。

FreeCode 云端只接受官方桌面端引擎（opencode）已经创建并实际跑过一轮的会话 ID；
插件自行随机生成的 ID 会被 403 拒绝。这里只读官方 opencode.db，优先借用最久未使用
的原生会话；找不到时按官方格式生成兜底会话（需先在官方窗口聊一句才会被云端登记）。
"""
import json
import os
import re
import sqlite3
import time
from collections import OrderedDict
from pathlib import Path
from urllib.parse import quote

from .relay import stable_hex

VALID_SESSION_ID = re.compile(r"^ses_freecode_chat_[a-f0-9]{32}$")
NATIVE_SESSION_TTL = 5.0
SESSION_DB_MAX_ENTRIES = 5000


def session_db_path() -> Path:
    override = os.environ.get("FREECODE_SESSION_DB", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".freecode" / "native" / "data" / "opencode" / "opencode.db"


def _readonly_connect(path: Path):
    uri = "file:" + quote(str(path).replace("\\", "/"), safe="/:") + "?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=1.0)


def read_native_sessions(file: str | Path | None = None) -> list[dict]:
    """返回当前账号下已实际跑过一轮的官方原生会话（最久未使用优先）。"""
    path = Path(file) if file is not None else session_db_path()
    try:
        if not path.is_file():
            return []
    except OSError:
        return []
    conn = None
    try:
        conn = _readonly_connect(path)
        rows = conn.execute(
            "select id, time_created, time_updated, time_busy, time_idle, tokens_input "
            "from session_v2 "
            "where id like 'ses_freecode_chat_%' "
            "and parent_id is null "
            "and coalesce(tokens_input, 0) > 0 "
            "order by time_updated asc"
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
    sessions = []
    for row in rows:
        try:
            session_id, time_created, _updated, time_busy, time_idle, _tokens = row
        except (TypeError, ValueError):
            continue
        sid = str(session_id or "")
        if not VALID_SESSION_ID.match(sid):
            continue
        if time_busy is not None and time_idle is not None:
            try:
                if float(time_idle) < float(time_busy):
                    continue
            except (TypeError, ValueError):
                continue
        sessions.append({
            "session_id": sid,
            "created_at": str(time_created if time_created is not None else int(time.time() * 1000)),
        })
    return sessions


class ConversationPool:
    """首条用户消息 → FreeCode 会话（sessionId + createdAt）的映射与轮转。"""

    def __init__(self, reader=read_native_sessions, ttl: float = NATIVE_SESSION_TTL,
                 max_entries: int = SESSION_DB_MAX_ENTRIES):
        self._reader = reader
        self._ttl = ttl
        self._max_entries = max_entries
        self._conversations: "OrderedDict[str, dict]" = OrderedDict()
        self._native: list[dict] = []
        self._loaded_at = 0.0
        self._cursor = 0
        self._turn = 0

    def reset(self) -> None:
        """测试用：清空全部状态。"""
        self._conversations.clear()
        self._native = []
        self._loaded_at = 0.0
        self._cursor = 0
        self._turn = 0

    def has_native(self) -> bool:
        return bool(self._native)

    def refresh_native(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and self._loaded_at and (now - self._loaded_at) < self._ttl:
            return
        try:
            rows = self._reader() or []
        except Exception:  # noqa: BLE001 - 读库失败时退回兜底会话
            rows = []
        valid = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            sid = str(row.get("session_id") or "")
            if not VALID_SESSION_ID.match(sid):
                continue
            valid.append({
                "session_id": sid,
                "created_at": str(row.get("created_at") if row.get("created_at") is not None
                                  else int(time.time() * 1000)),
            })
        self._native = valid
        self._loaded_at = now

    @staticmethod
    def conversation_key(messages: list) -> str:
        first_user = None
        for message in messages or []:
            if isinstance(message, dict) and message.get("role") == "user":
                first_user = message
                break
        if first_user is None and messages:
            first_user = messages[0]
        content = first_user.get("content") if isinstance(first_user, dict) else []
        raw = json.dumps(content if content is not None else [], ensure_ascii=False,
                         separators=(",", ":"), default=str)
        return stable_hex(f"fc-conv:{raw}", 32)

    def key_for_payload(self, payload: dict) -> str:
        return self.conversation_key(payload.get("messages") or [])

    def next_turn(self) -> int:
        self._turn += 1
        return self._turn

    def _new_conversation(self, key: str, *, next_round: bool = False) -> dict:
        if self._native:
            row = self._native[self._cursor % len(self._native)]
            self._cursor += 1
            return {"session_id": row["session_id"], "created_at": row["created_at"]}
        hex_id = stable_hex(
            f"fc-conv-fallback:{'next:' if next_round else ''}{key}:{self.next_turn()}", 32)
        return {
            "session_id": f"ses_freecode_chat_{hex_id}",
            "created_at": str(int(time.time() * 1000)),
        }

    def get(self, key: str) -> dict:
        self.refresh_native()
        conversation = self._conversations.get(key)
        if conversation is None:
            conversation = self._new_conversation(key)
            if len(self._conversations) >= self._max_entries:
                self._conversations.popitem(last=False)
            self._conversations[key] = conversation
        return conversation

    def rotate(self, key: str) -> dict:
        """云端把当前会话标成坏会话后，换一个全新会话并让该逻辑会话沿用下去。"""
        self.refresh_native()
        conversation = self._new_conversation(key, next_round=True)
        self._conversations.pop(key, None)
        self._conversations[key] = conversation
        return conversation


SESSIONS = ConversationPool()


def reset_sessions() -> None:
    """测试用：清空全局会话池。"""
    SESSIONS.reset()

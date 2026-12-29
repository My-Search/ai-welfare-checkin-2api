"""DevEco 进程外状态：账号停用 hold（JSON 文件）与 Chat-Id 会话表。

停用 hold 按 JWT 指纹存盘，进程重启不丢，避免反复向华为请求已被暂停的账号；
同一 JWT 续期保持有效，重新登录得到新 JWT 后自然失效（可立即再试）。
"""
import json
import os
import threading
import time
from collections import OrderedDict
from pathlib import Path

from app import config
from .protocol import hex32, suspended_key

_HOLD_LOCK = threading.RLock()
#: 每份数据文件路径 → 已加载的 hold 表（测试切换 DATA_DIR 时互不串台）
_holds_cache: dict[str, dict] = {}
_CHAT_LOCK = threading.Lock()
_CHAT_IDS: OrderedDict[str, str] = OrderedDict()
_CHAT_IDS_MAX = 500


def suspend_file() -> Path:
    return Path(config.DATA_DIR) / "deveco_suspended.json"


def _load_holds(path: Path) -> dict:
    key = str(path)
    with _HOLD_LOCK:
        cached = _holds_cache.get(key)
        if cached is not None:
            return cached
        loaded: dict = {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for sign_in, item in raw.items():
                    if (isinstance(item, dict)
                            and isinstance(item.get("until"), (int, float))
                            and isinstance(item.get("said"), str)):
                        loaded[sign_in] = {"said": item["said"],
                                           "until": float(item["until"])}
        except (OSError, ValueError, TypeError):
            pass
        _holds_cache[key] = loaded
        return loaded


def _save_holds(path: Path, holds: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(holds, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        # 写盘失败保留内存 hold（与上游同语义：不阻塞请求路径）
        pass


def get_hold(jwt: str, now: float | None = None) -> dict | None:
    """取当前 JWT 的停用记录；到期自动清掉并返回 None。"""
    if not jwt:
        return None
    path = suspend_file()
    with _HOLD_LOCK:
        holds = _load_holds(path)
        key = suspended_key(jwt)
        item = holds.get(key)
        if not item:
            return None
        now_ts = time.time() if now is None else float(now)
        if now_ts >= float(item["until"]):
            holds.pop(key, None)
            _save_holds(path, holds)
            return None
        return dict(item)


def add_hold(jwt: str, hold: dict) -> None:
    if not jwt or not isinstance(hold, dict):
        return
    path = suspend_file()
    with _HOLD_LOCK:
        holds = _load_holds(path)
        holds[suspended_key(jwt)] = {
            "said": str(hold.get("said") or ""),
            "until": float(hold.get("until") or 0),
        }
        _save_holds(path, holds)


def chat_id_for(session: str) -> str:
    """同一会话稳定复用一个 32 位 hex Chat-Id（会话表上限 500，FIFO 淘汰）。"""
    with _CHAT_LOCK:
        found = _CHAT_IDS.get(session)
        if found:
            _CHAT_IDS.move_to_end(session)
            return found
        chat_id = hex32()
        if len(_CHAT_IDS) >= _CHAT_IDS_MAX:
            _CHAT_IDS.popitem(last=False)
        _CHAT_IDS[session] = chat_id
        return chat_id


def reset_chat_ids() -> None:
    with _CHAT_LOCK:
        _CHAT_IDS.clear()


def clear_holds_cache() -> None:
    """测试用：丢掉内存缓存，强制下次从文件重读。"""
    with _HOLD_LOCK:
        _holds_cache.clear()
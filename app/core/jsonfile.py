"""原子 JSON 读写：临时文件 + ``os.replace``，读写失败给出明确默认值。"""
import contextlib
import json
import os
import time
import uuid
from pathlib import Path

#: Windows 上文件正被别的进程读 / 替换时会短暂报 PermissionError（共享冲突），
#: 稍等重试即可；连续失败这么多次才算真的操作不了。
_ATTEMPTS = 6


def _sharing_retry(action, *args, **kwargs):
    for attempt in range(_ATTEMPTS):
        try:
            return action(*args, **kwargs)
        except PermissionError:
            if attempt == _ATTEMPTS - 1:
                raise
            time.sleep(0.01 * (attempt + 1))


def read_text(path: Path) -> str:
    """读文本；共享冲突时重试，仍失败则原样抛出 ``OSError``。"""
    return _sharing_retry(path.read_text, encoding="utf-8")


def read_json(path: Path, default=None):
    """读取 JSON；文件缺失/损坏/不可读时返回 ``default``。"""
    try:
        raw = read_text(path)
    except (FileNotFoundError, OSError):
        return default
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


def write_json(path: Path, payload) -> None:
    """原子落盘：同目录临时文件写完再 ``os.replace``，中断不留下半份 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{uuid.uuid4().hex[:8]}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    try:
        _sharing_retry(os.replace, tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise

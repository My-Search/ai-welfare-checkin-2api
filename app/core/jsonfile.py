"""原子 JSON 读写：临时文件 + ``os.replace``，读写失败给出明确默认值。"""
import json
import os
import uuid
from pathlib import Path


def read_json(path: Path, default=None):
    """读取 JSON；文件缺失/损坏/不可读时返回 ``default``。"""
    try:
        raw = path.read_text(encoding="utf-8")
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
    os.replace(tmp, path)
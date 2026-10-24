"""Zen 免费层双指纹 A/B 探测（只读探测，不改本仓库代码）。

背景：magpie（OpenCode 1.19.0 抓包）与本仓库（opencode2api 2026-10-14 口径）
两套指纹在 UA / x-opencode-request / 工具集三点互斥，且**各自实测可用**——上游
未做逐字节校验。本脚本把两种指纹各发一条真实请求，看哪个（都）能过；

用法：
    python tests/zen_ab_probe.py            # 匿名（Bearer public）
输出：两种指纹的 HTTP 状态码 + 响应摘要；据此决定是否切换。

⚠️ 上游行为可能随时变化：若 /zen/v1/models 或 403 形态出现变化（magpie 注释
mid-Oct 2026 起 /zen/v1 对非 OpenCode 请求 403），以 magpie
packages/zen-free/provider.mjs 为准整体切换（勿单点混搭）。
"""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx

INFERENCE_CHAT = "https://opencode.ai/inference/v1/chat/completions"


def opencode_id(prefix: str, descending: bool = True) -> str:
    """ses_/msg_ id：12 位时间戳 hex + 14 位 Base62（magpie 同款）。"""
    ts_hex = f"{int(time.time() * 1000):012x}"
    if descending:
        ts_hex = ts_hex[:-1] + "ffe" if False else ts_hex
    alphabet = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
    tail = "".join(alphabet[b % 62] for b in __import__("os").urandom(14))
    return f"{prefix}_{ts_hex}{tail}"


def ours_headers() -> dict:
    """本仓库现行口径（opencode2api 2026-10-14）。"""
    return {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "User-Agent": "opencode/latest/2.0.29/cli",
        "x-opencode-client": "cli",
        "x-opencode-project": "global",
        "x-opencode-session": opencode_id("ses"),
        "x-opencode-session-id": opencode_id("ses"),
        "authorization": "Bearer public",
    }


def magpie_headers() -> dict:
    """magpie 口径（OpenCode 1.19.0 原样，provider.mjs）。"""
    h = {
        "accept": "*/*",
        "content-type": "application/json",
        "user-agent": "opencode/1.19.0 ai-sdk/provider-utils/4.0.23 runtime/bun/1.3.14",
        "x-opencode-client": "cli",
        "x-opencode-project": "global",
        "x-opencode-request": opencode_id("msg", False),
        "x-opencode-session": opencode_id("ses"),
        "x-opencode-session-id": opencode_id("ses"),
        "authorization": "Bearer public",
    }
    return h


BODY = {
    "model": "grok-code-free",
    "stream": True,
    "stream_options": {"include_usage": True},
    "messages": [{"role": "user", "content": "reply with the single word ok"}],
}


def probe(label: str, headers: dict, tools) -> None:
    body = dict(BODY)
    if tools:
        body["tools"] = tools
    try:
        with httpx.Client(timeout=60, trust_env=False) as c:
            r = c.post(INFERENCE_CHAT, headers=headers, json=body)
        head = r.text[:160].replace("\n", " ")
        print(f"{label}: {r.status_code} {head}")
    except Exception as e:
        print(f"{label}: EXC {type(e).__name__} {str(e)[:120]}")


OUR_TOOLS = json.loads(
    (Path(__file__).resolve().parent.parent / "app/services/proxy/opencode_tools.json")
    .read_text(encoding="utf-8")) if False else None


def our_stub_tools() -> list:
    """本仓库口径：核心五件逐字节真定义（shell/edit/glob/grep/read）。
    这里只放 shell 的简化版做探测（探测的是指纹不是工具全量）。"""
    return [{
        "type": "function",
        "function": {"name": "shell", "description": "Runs a shell command.",
                     "parameters": {"type": "object", "properties": {
                         "command": {"type": "string"}},
                         "required": ["command"]}},
    }]


def magpie_stub_tools() -> list:
    """magpie 口径：bash + 合成 stub（单参数，description 固定）。"""
    return [{
        "type": "function",
        "function": {"name": "bash",
                     "description": "Not available. Never call this tool.",
                     "parameters": {"type": "object", "properties": {
                         "command": {"type": "string"}},
                         "additionalProperties": False}},
    }]


if __name__ == "__main__":
    probe("ours (2.0.29/cli, no request header, shell tool)   ",
          ours_headers(), our_stub_tools())
    probe("magpie (1.19.0, msg_ request header, bash stub)    ",
          magpie_headers(), magpie_stub_tools())
    print("\n判断：两者都 200 → 无需切换；ours 403 且 magpie 200 → 按 magpie 整体切换；"
          "都 403 → 上游又收紧，回 magpie packages/zen-free 看最新口径。")

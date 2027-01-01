"""Trae CN 对话协议共享件：封包、设备、对话拍平、工具清单、错误类型。

v3（solo ``llm_utils_chat`` / work ``create_agent_task``）与 v5
（``proxy_v5``，``/api/agent/v5/generate``）共用同一套账号设备与对话改写：

- ``seal`` / ``unseal``：客户端内置 key 的 AES-256-GCM 封包（salt 异或首 8
  字节 key、nonce 前置、时间作 AAD、base64）；
- ``chat_device``：对话设备（15 位数字号 + 64 hex machine id 派生）；
- ``flatten``：OpenAI messages → 单条 prompt（system 拆出，图片占位）；
- ``_offered_tools``：按 ``tool_choice`` 过滤后的可调用工具；
- ``UpstreamError``：上游错误（status + body，交给 ``pool.classify``）。
"""
import base64
import hashlib
import json
import re
import secrets
import time

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .device import derive_device

APP_ID = "6eefa01c-1036-4c7e-9ca5-d891f63bfcd8"
# 客户端内置封包 key（magpie agentv3.mjs BASE_KEY，自 trae2api-hub 读出）
_BASE_KEY = bytes.fromhex(
    "6195f24ca4d430f8a4833de7db8dac37d148a084e7464a351ffa68585c16b955")

# 五 function 模型面（上游 SITES["trae-cn"].functions，magpie trae index.mjs
# L77）：v3 模型清单按它合并、v5 按它路由模型。
FUNCTIONS = ["chat_v3", "solo_work_lite", "solo_agent", "solo_agent_lite",
             "solo_coder"]

# 图片占位：对话通道只收上传后的 image_id，本模块尚未移植上传
IMAGE_PLACEHOLDER = "[图片：Trae 对话通道不支持图片输入，未发送]"


class UpstreamError(Exception):
    def __init__(self, status: int, body: str):
        self.status = status
        self.body = body
        super().__init__(f"upstream {status}: {body[:200]}")


def body_code(body: str):
    """从错误响应体里取业务 code（顶层 code 或 error.code）。"""
    try:
        data = json.loads(body or "")
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    code = data.get("code")
    if code is None and isinstance(data.get("error"), dict):
        code = data["error"].get("code")
    return code


_OVERLONG_RE = re.compile(
    r"context_length_exceeded|context length has exceeded|prompt is too long",
    re.I)


def is_overlong(code, message: str = "") -> bool:
    """Trae 上下文超限：4026，或错误文案明确说 context length exceeded。"""
    return str(code) == "4026" or bool(_OVERLONG_RE.search(str(message or "")))


def is_overlong_error(code, message: str = "") -> bool:
    """包含任务侧 4011 [U001]（上下文超限）的完整判定。"""
    return is_overlong(code, message) or (
        str(code) == "4011" and "[u001]" in str(message or "").lower())


def context_length_error(message: str = "", code=None) -> UpstreamError:
    """上下文超限按 400 + ``context_length_exceeded`` 返回：换号/冷却无用，
    客户端应压缩上下文。"""
    detail = str(message or "context length exceeded").strip()
    tag = f" (code {code})" if code not in (None, "") else ""
    body = json.dumps({"error": {
        "message": f"Trae CN: prompt is too long: {detail}{tag}",
        "type": "invalid_request_error",
        "code": "context_length_exceeded",
    }}, ensure_ascii=False)
    return UpstreamError(400, body)


def is_refused_4011(err: UpstreamError) -> bool:
    """Trae v5/generate 的 4011 access_rejected：可改走 v3 agent task。"""
    return str(body_code(getattr(err, "body", ""))) == "4011"


# ---------------------------------------------------------------------------
# 封包 / 设备
# ---------------------------------------------------------------------------
def seal(plain: str, *, salt: bytes | None = None, nonce: bytes | None = None,
         at: int | None = None) -> dict:
    """客户端同款封包：返回 {"body"(base64), "pin"(salt hex), "at"}。"""
    salt = salt if salt is not None else secrets.token_bytes(8)
    nonce = nonce if nonce is not None else secrets.token_bytes(12)
    at = int(at if at is not None else time.time())
    key = bytearray(_BASE_KEY)
    for i in range(8):
        key[i] ^= salt[i]
    ct = AESGCM(bytes(key)).encrypt(nonce, plain.encode("utf-8"),
                                    str(at).encode("ascii"))
    return {
        "body": base64.b64encode(nonce + ct).decode("ascii"),
        "pin": salt.hex(),
        "at": str(at),
    }


def unseal(body: str, pin: str, at: str) -> str:
    """seal 的逆过程（调试与测试用）。"""
    key = bytearray(_BASE_KEY)
    salt = bytes.fromhex(pin)
    for i in range(8):
        key[i] ^= salt[i]
    blob = base64.b64decode(body)
    return AESGCM(bytes(key)).decrypt(blob[:12], blob[12:],
                                      str(at).encode("ascii")).decode("utf-8")


def chat_device(uid: str, cred: dict | None) -> dict:
    """账号的对话设备（magpie ``chatDevice``）：15 位数字号 + 64 hex machine id。

    账号自己的设备（device.py 持久化的 deviceId / deviceFingerprint）已是
    15 位数字号时直接用；machine_id 不是 64 hex（新策略是 32 hex）时按
    magpie 规则派生：sha256("trae-cn-machine\\0<mid>\\0<uid>")。旧 16 位设备
    原样使用（不派生）。
    """
    cred = cred if isinstance(cred, dict) else {}
    fp = cred.get("deviceFingerprint") if isinstance(cred.get("deviceFingerprint"), dict) else {}
    device_id = str(cred.get("deviceId") or fp.get("device_id") or "").strip()
    machine_id = str(fp.get("machine_id") or cred.get("machineId") or "").strip()
    if not device_id:
        dev = derive_device(uid or "trae")
        device_id = dev["device_id"]
        machine_id = machine_id or dev["machine_id"]
    if not re.fullmatch(r"\d{15}", device_id):
        return {"device_id": device_id, "machine_id": machine_id}
    if not re.fullmatch(r"[0-9a-fA-F]{64}", machine_id):
        machine_id = hashlib.sha256(
            f"trae-cn-machine\0{machine_id}\0{uid or ''}".encode("utf-8")
        ).hexdigest()
    return {"device_id": device_id, "machine_id": machine_id}


# ---------------------------------------------------------------------------
# 对话改写：OpenAI messages / tools
# ---------------------------------------------------------------------------
def _content_text(content) -> str:
    """OpenAI content（字符串 / 多模态数组）→ 文本；图片块用占位文本。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        content = [content]
    if not isinstance(content, list):
        return str(content)
    parts = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
            continue
        if not isinstance(block, dict):
            continue
        typ = block.get("type")
        if typ in ("text", "input_text", "output_text") or ("text" in block and not typ):
            text = block.get("text")
            if isinstance(text, str):
                parts.append(text)
        elif typ in ("image_url", "image", "input_image") or block.get("image_url") is not None:
            parts.append(IMAGE_PLACEHOLDER)
    return "\n".join(p for p in parts if p).strip()


def flatten(messages) -> dict:
    """对话拍平为单条 prompt（magpie ``flatten``，不含图片上传）。

    返回 {"system": 系统提示词, "prompt": 对话块}；system 由调用方前置到
    prompt 最前（raw_rules 有长度上限，长 system 会被 Trae 丢掉）。
    """
    if not isinstance(messages, list):
        messages = []
    names = {}
    for m in messages:
        if not isinstance(m, dict):
            continue
        for c in m.get("tool_calls") or []:
            if not isinstance(c, dict):
                continue
            fn = c.get("function")
            if c.get("id") and isinstance(fn, dict) and fn.get("name"):
                names[str(c["id"])] = str(fn["name"])
    blocks, system = [], []
    for m in messages:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "user").lower()
        if role in ("system", "developer"):
            text = _content_text(m.get("content"))
            if text:
                system.append(text)
            continue
        if role == "user":
            blocks.append("User: " + _content_text(m.get("content")))
        elif role == "assistant":
            text = _content_text(m.get("content"))
            out = ("Assistant: " + text) if text else "Assistant:"
            for c in m.get("tool_calls") or []:
                if not isinstance(c, dict):
                    continue
                fn = c.get("function") if isinstance(c.get("function"), dict) else {}
                name = str(fn.get("name") or c.get("name") or "").strip()
                args = fn.get("arguments")
                if isinstance(args, (dict, list)):
                    args = json.dumps(args, ensure_ascii=False)
                out += (f"\n[Assistant called tool {name} (call_id={c.get('id') or ''})"
                        f" with arguments: {'' if args is None else args}]")
            blocks.append(out)
        elif role in ("tool", "function"):
            tid = str(m.get("tool_call_id") or "")
            name = str(m.get("name") or names.get(tid) or "").strip()
            head = f"Tool result (call_id={tid}" + (f", name={name}" if name else "") + "):\n"
            blocks.append(head + _content_text(m.get("content")))
        else:
            blocks.append(f"{role}: {_content_text(m.get('content'))}")
    return {"system": "\n\n".join(system), "prompt": "\n\n".join(blocks)}


def _offered_tools(body: dict) -> list[dict]:
    """请求里模型可调用的工具（magpie ``offeredOf``）：tool_choice 过滤。"""
    tools = body.get("tools")
    if not isinstance(tools, list):
        return []
    choice = body.get("tool_choice")
    if choice == "none":
        return []
    only = ""
    if isinstance(choice, dict):
        fn = choice.get("function") if isinstance(choice.get("function"), dict) else {}
        only = str(fn.get("name") or choice.get("name") or "")
    elif isinstance(choice, str) and choice not in ("auto", "required", "any", ""):
        only = choice
    out, seen = [], set()
    for t in tools:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") if isinstance(t.get("function"), dict) else t
        name = str(fn.get("name") or "").strip()
        if not name or name in seen or (only and name != only):
            continue
        seen.add(name)
        out.append({"name": name, "description": str(fn.get("description") or ""),
                    "parameters": fn.get("parameters")})
    return out
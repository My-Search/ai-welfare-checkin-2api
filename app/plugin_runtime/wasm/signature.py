"""Agent2Providers 插件包签名校验（Ed25519），规则对齐官方 ``plugin_host/install.rs``。

三态而不是布尔：``UNSIGNED``（没带适用于本平台的签名）允许安装并如实登记；
``INVALID``（带了但验不过）一律拒绝——算法不认识、公钥不在表里、签名与包内容
不匹配都算验不过。只校验 sha256 只能证明「下载没坏」，证不了「是谁发的」：
校验文件和包来自同一台服务器，一起被换掉是验不出来的。
"""
import base64
import hashlib
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

TARGET = "wasm32-unknown-unknown"
VERIFIED = "verified"
UNSIGNED = "unsigned"
INVALID = "invalid"

#: 官方公钥表（key id → 32 字节十六进制）。公钥只随本仓库发版更新：能被配置
#: 改掉的公钥等于没有签名。轮换时新公钥先加进来，旧包仍能验过。
OFFICIAL_PUBKEYS = {
    "official-2026":
        "7cdac378ff9bf23b72ae1b686f19859b3c802c26eed13c699f7df39f027352d6",
}


def _sha256_file(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def signing_payload(manifest: dict, target: str, binary_sha256: str) -> str:
    """官方 ``signing_payload`` 的逐字节重建：任何一行拼错，所有包都验不过。

    提供商按 ``id:order:default_enabled`` 排序，入口按 ``target=path`` 排序。
    WASM 包不允许携带 ui/，所以 ``ui=`` 恒为空；随后再追加 wasm.json 的摘要。
    """
    providers = sorted(
        f"{item.get('id')}:{int(item.get('order') or 0)}"
        f":{0 if item.get('default_enabled') is False else 1}"
        for item in manifest.get("providers") or [])
    entries = sorted(f"{name}={path}"
                     for name, path in (manifest.get("entry") or {}).items())
    return (
        f"agent2api-pack-v1\nid={manifest['id']}\nversion={manifest['version']}"
        f"\nprotocol={manifest['protocol']}\ntarget={target}"
        f"\nproviders={','.join(providers)}\nentry={','.join(entries)}"
        f"\nbinary={binary_sha256}\nui=\n")


def verify_signature(directory: Path, manifest: dict,
                     pubkeys: dict | None = None) -> tuple[str, str]:
    """验一份已解包目录的签名，返回 ``(状态, 失败原因)``；原因只在验不过时有值。"""
    keys = OFFICIAL_PUBKEYS if pubkeys is None else pubkeys
    signature = manifest.get("signature")
    if not isinstance(signature, dict) or signature.get("target") != TARGET:
        return UNSIGNED, ""
    if not str(signature.get("algorithm") or "").lower() == "ed25519":
        return INVALID, f"不支持的签名算法：{signature.get('algorithm')}"
    key_id = str(signature.get("keyId") or signature.get("key_id") or "")
    if key_id not in keys:
        return INVALID, (
            f"签名密钥 {key_id} 不在本版本的信任列表里（可能需要更新本系统）")
    entry = manifest.get("entry", {}).get(TARGET)
    binary_hash = _sha256_file(directory / entry) if entry else None
    if not binary_hash:
        return INVALID, "读不到入口二进制，无法验签"

    extra = [("wasm", "Wasm 权限清单不可读")]
    if (directory / "host.json").exists():
        extra.append(("host", "插件公共接口清单不可读"))
    lines = []
    for name, reason in extra:
        digest = _sha256_file(directory / f"{name}.json")
        if not digest:
            return INVALID, reason
        lines.append(f"{name}={digest}\n")
    try:
        payload = signing_payload(manifest, TARGET, binary_hash)
    except (KeyError, TypeError, ValueError):
        return INVALID, "清单字段无法解析，无法验签"
    payload += "".join(lines)

    try:
        raw = base64.b64decode(str(signature.get("value") or "").strip(),
                               validate=True)
        public = Ed25519PublicKey.from_public_bytes(bytes.fromhex(keys[key_id]))
        public.verify(raw, payload.encode("utf-8"))
    except (InvalidSignature, ValueError, TypeError):
        return INVALID, "签名与本包内容不匹配（包可能被改过，或不是它自称的发布者签的）"
    return VERIFIED, ""

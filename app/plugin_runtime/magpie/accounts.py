"""Magpie 授权槽位 → 账号的显式导入。

账号凭证以数据库为准，``magpie/auth.json`` 只作为运行时执行缓存与历史授权的
导入来源。导入只在「鉴权成功 / 安装 / 启用 / 用户点建账号」这些显式动作里发生，
不再后台全量扫描，也不再用墓碑状态决定账号生死。
"""
from ... import db, plugin_paths
# auth.json 落盘是密文（core/secrets.py）；secrets.read_json 兼容历史明文。
from ...core import secrets
from ..kinds import RUNTIME_MAGPIE
from . import credentials as cred_hooks


def credentials(provider: str, slot: str, auth: dict) -> dict:
    """插件鉴权 → 本系统账号凭证。"""
    auth = dict(auth or {})
    access = str(auth.get("access") or auth.get("key") or "").strip()
    uid = str(auth.get("uid") or auth.get("accountId") or "").strip()
    return {
        "accessToken": access or f"magpie:{slot}",
        cred_hooks.PROVIDER_KEY: provider,
        cred_hooks.ACCOUNT_KEY: slot,
        cred_hooks.AUTH_KEY: auth,
        cred_hooks.UID_KEY: uid,
    }


def auth_slots(provider: str) -> dict:
    raw = secrets.read_json(plugin_paths.magpie_auth_path(), {})
    slots = raw.get(provider) if isinstance(raw, dict) else None
    return slots if isinstance(slots, dict) else {}


def _platform_of(provider: str):
    from ... import platforms

    for p in platforms.available_platforms():
        extra = p.spec.extra or {}
        if (extra.get("pluginRuntime") == RUNTIME_MAGPIE
                and str(extra.get("pluginProvider") or "") == provider):
            return p
    return None


def _name_for(platform, uid: str, slot: str, name: str = "") -> str:
    name = str(name or "").strip()
    if name:
        return name[:64]
    label = str(getattr(platform.spec, "label", "") or platform.key)
    return f"{label}-{uid or slot}"[:64]


def import_slot(provider: str, slot: str, auth: dict, user_id: str, *,
                name: str = "", group_id: str = "", platform: str = "",
                checkin: bool = False,
                enable_existing: bool = False) -> dict | None:
    """把单个授权槽位幂等落成账号（同 uid 更新，不重复创建）。"""
    if not isinstance(auth, dict) or not auth:
        return None
    p = _platform_of(provider)
    if p is None or (platform and p.key != platform):
        return None
    creds = credentials(provider, slot, auth)
    uid = str(creds.get(cred_hooks.UID_KEY) or slot).strip()
    target_group = str(group_id or f"root:{p.key}")
    if target_group != f"root:{p.key}":
        g = db.get_group(target_group, user_id)
        if not g or g["platform"] != p.key:
            target_group = f"root:{p.key}"

    existed = db.find_account_by_uid(p.key, uid, user_id) if uid else None
    if existed:
        fields = {"credentials": creds}
        if enable_existing:
            fields["enabled"] = 1
        db.update_account(existed["id"], user_id, **fields)
        aid = existed["id"]
        created = False
    else:
        aid = db.create_account(
            user_id, p.key, _name_for(p, uid, slot, name), uid,
            creds, target_group)
        created = True

    if checkin and p.spec.has_checkin:
        try:
            from ...services import checkin_service
            checkin_service.run_account_async(aid, user_id)
        except Exception:
            pass
    return {"ok": True, "accountId": aid, "uid": uid, "created": created}


def import_provider(provider: str, user_id: str, *, checkin: bool = False,
                    enable_existing: bool = False) -> list[dict]:
    """导入一个 provider 当前的全部授权槽位。"""
    out: list[dict] = []
    for slot, auth in auth_slots(provider).items():
        if not isinstance(auth, dict) or not auth:
            continue
        result = import_slot(provider, str(slot), auth, user_id,
                             checkin=checkin,
                             enable_existing=enable_existing)
        if result:
            out.append(result)
    return out
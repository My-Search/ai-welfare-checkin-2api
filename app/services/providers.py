"""自定义提供商服务：树根/路由前缀/标签的统一入口。

数据模型：``custom_providers`` 表（name + base_url + slug + static_models），
账号落在 accounts 表、``platform = "custom:<providerId>"``，凭证 JSON
``{"apiKey", "baseUrl"}``——baseUrl 从提供商冗余进凭证，反代热路径免查库；
提供商改 baseUrl 时同步刷新其全部账号凭证（``sync_accounts_base_url``）。

路由前缀（slug）：``<slug>/<model>``，如 ``myrelay/gpt-x``；每用户唯一，
自动生成可手改。提供商标签供 catalog/tree/quota/logs 展示。

创建提供商时可**顺带批量添加初始账号**（``initialKeys``，每行一个 API Key）：
先并发测活（``GET {base}/models``，失败 Key 跳过并回报），再逐 Key 落账号
（``Key-01 ····abcd`` 命名，平台根分组，入库即后台刷额度）。

图标（favicon）自动抓取：建提供商/改 baseUrl 时后台从上游站点抓
``{root}/favicon.ico``（失败再解析首页 ``<link rel=icon>`` 与
``apple-touch-icon.png``），按内容嗅探扩展名存到 ``DATA_DIR/icons/``，
由 ``GET /api/providers/{id}/icon`` 提供；抓取失败前端回退通用图标，
图标接口在被访问且无缓存时也会限频懒重试（自愈）。
"""
import json
import re
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from .. import config, db
from ..clients.custom_provider import normalize_base_url

PREFIX = "custom:"


def is_custom(platform: str) -> bool:
    return isinstance(platform, str) and platform.startswith(PREFIX)


def provider_id_of(platform: str) -> str:
    return platform.split(":", 1)[1] if is_custom(platform) else ""


def platform_of(pid: str) -> str:
    return f"{PREFIX}{pid}"


# ---------------------------------------------------------------------------
# slug
# ---------------------------------------------------------------------------
def slugify(name: str) -> str:
    """从名称生成路由前缀：小写字母数字与连字符；全空则回退 ``custom-<短id>``。"""
    text = re.sub(r"[^a-z0-9]+", "-", str(name or "").lower()).strip("-")
    text = re.sub(r"-{2,}", "-", text)[:40].strip("-")
    return text or f"custom-{uuid.uuid4().hex[:6]}"


def _unique_slug(user_id: str, base: str, exclude_pid: str = "") -> str:
    slug = base
    n = 2
    while True:
        existed = db.find_custom_provider_by_slug(user_id, slug)
        if not existed or existed["id"] == exclude_pid:
            return slug
        slug = f"{base}-{n}"
        n += 1


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------
def _view(row: dict) -> dict:
    try:
        models = json.loads(row.get("static_models") or "[]")
    except (ValueError, TypeError):
        models = []
    if not isinstance(models, list):
        models = []
    return {
        "id": row["id"],
        "name": row["name"],
        "baseUrl": row["base_url"],
        "slug": row["slug"],
        "staticModels": [str(m) for m in models],
        "enabled": bool(row.get("enabled", 1)),
        "platform": platform_of(row["id"]),
        "created_at": row.get("created_at"),
    }


def list_providers(user_id: str) -> list[dict]:
    return [_view(r) for r in db.list_custom_providers(user_id)]


def get_provider(user_id: str, pid: str) -> dict | None:
    row = db.get_custom_provider(pid, user_id)
    return _view(row) if row else None


def resolve_slug(user_id: str, slug: str) -> dict | None:
    """路由前缀 → provider 视图；不存在返回 None（调用方回落默认平台）。"""
    slug = (slug or "").strip().lower()
    if not slug:
        return None
    row = db.find_custom_provider_by_slug(user_id, slug)
    return _view(row) if row else None


def create_provider(user_id: str, name: str, base_url: str,
                    slug: str = "", static_models=None) -> dict:
    name = str(name or "").strip()
    if not name:
        raise ValueError("提供商名称不能为空")
    if len(name) > 64:
        raise ValueError("提供商名称过长")
    base = normalize_base_url(str(base_url or ""))
    if not base:
        raise ValueError("baseUrl 不能为空")
    models = _clean_static_models(static_models)
    slug = _unique_slug(user_id, slugify(slug or name))
    row = db.create_custom_provider(user_id, name, base, slug,
                                    json.dumps(models, ensure_ascii=False))
    # 图标自动抓取（后台，失败不影响创建；icon 接口会懒重试自愈）
    fetch_icon_async(row["id"], user_id)
    return _view(row)


def update_provider(user_id: str, pid: str, name: str | None = None,
                    base_url: str | None = None, slug: str | None = None,
                    static_models=None) -> dict | None:
    row = db.get_custom_provider(pid, user_id)
    if not row:
        return None
    fields: dict = {}
    if name is not None:
        name = str(name).strip()
        if not name:
            raise ValueError("提供商名称不能为空")
        fields["name"] = name[:64]
    if base_url is not None:
        base = normalize_base_url(str(base_url))
        if not base:
            raise ValueError("baseUrl 不能为空")
        fields["base_url"] = base
    if slug is not None:
        want = slugify(slug)
        if want != row["slug"]:
            fields["slug"] = _unique_slug(user_id, want, exclude_pid=pid)
    if static_models is not None:
        fields["static_models"] = json.dumps(_clean_static_models(static_models),
                                             ensure_ascii=False)
    if fields:
        db.update_custom_provider(pid, user_id, **fields)
        # baseUrl 变了：同步刷该提供商全部账号凭证里的冗余 baseUrl，
        # 并重抓图标（旧图标属于旧站点，不复用）
        if "base_url" in fields:
            sync_accounts_base_url(user_id, pid, fields["base_url"])
            delete_icon(pid)
            fetch_icon_async(pid, user_id)
    return get_provider(user_id, pid)


def delete_provider(user_id: str, pid: str) -> bool:
    """删除提供商并级联删除其分组与账号（调用方负责向用户确认）。"""
    if not db.get_custom_provider(pid, user_id):
        return False
    db.delete_custom_provider(pid, user_id)
    delete_icon(pid)
    return True


def restore_provider(user_id: str, data: dict) -> str | None:
    """备份还原：按**原 id** 建/更新提供商（账号 platform=custom:<id> 引用它）。

    - id 已存在 → 原地更新字段（合并模式重复导入幂等）。
    - slug 与其它提供商冲突 → 自动让位（追加 -2/-3）。
    备份数据缺 id/baseUrl 时放弃该条（返回 None），由调用方决定是否提示。
    """
    pid = str(data.get("id") or "").strip()
    name = str(data.get("name") or "").strip()
    base = normalize_base_url(str(data.get("baseUrl") or ""))
    if not pid or not base:
        return None
    models = data.get("staticModels")
    static = json.dumps(_clean_static_models(models if isinstance(models, list) else []),
                        ensure_ascii=False)
    created = 0.0
    try:
        created = float(data.get("created_at") or 0)
    except (TypeError, ValueError):
        created = 0.0
    slug_base = slugify(str(data.get("slug") or name))
    existing = db.get_custom_provider(pid, user_id)
    if existing:
        slug = slug_base
        taken = db.find_custom_provider_by_slug(user_id, slug)
        if taken and taken["id"] != pid:
            slug = _unique_slug(user_id, slug_base, exclude_pid=pid)
        db.update_custom_provider(pid, user_id, name=name[:64] or existing["name"],
                                  base_url=base, slug=slug, static_models=static)
        # baseUrl 可能变了：同步该提供商账号凭证里的冗余值
        sync_accounts_base_url(user_id, pid, base)
        return pid
    slug = _unique_slug(user_id, slug_base)
    db.create_custom_provider(user_id, name or "导入的提供商", base, slug, static,
                              pid=pid, created_at=created or None)
    return pid


def sync_accounts_base_url(user_id: str, pid: str, base_url: str) -> None:
    """提供商 baseUrl 变更后，把新值刷进其全部账号的凭证 JSON。"""
    platform = platform_of(pid)
    for a in db.list_accounts(user_id):
        if a.get("platform") != platform:
            continue
        try:
            cred = json.loads(a.get("credentials") or "{}")
        except (ValueError, TypeError):
            continue
        if not isinstance(cred, dict) or cred.get("baseUrl") == base_url:
            continue
        cred["baseUrl"] = base_url
        db.update_account(a["id"], user_id, credentials=cred)


# ---------------------------------------------------------------------------
# 创建提供商时顺带批量添加账号（每行一个 API Key）
# ---------------------------------------------------------------------------
#: 批量测活的并发数与单 Key 超时（秒）。测活走 ``GET {base}/models``，与单
#: 账号添加前的 ``check-key`` 端点同一套判定；并发把 N 个 Key 的校验时长从
#: N × 超时压到 ⌈N/并发⌉ × 超时。
KEY_CHECK_CONCURRENCY = 10
KEY_CHECK_TIMEOUT = 15
#: 初始 Key 数量上限（防误粘贴超大文本把库撑爆；超出部分静默丢弃）
MAX_INITIAL_KEYS = 100


def parse_initial_keys(initial_keys) -> list[str]:
    """把「每行一个 Key」的文本/列表解析成去重保序的 Key 列表。"""
    if isinstance(initial_keys, str):
        parts = initial_keys.splitlines()
    elif isinstance(initial_keys, list):
        parts = [str(k) for k in initial_keys]
    else:
        parts = []
    out: list[str] = []
    for part in parts:
        key = part.strip()
        if key and key not in out:
            out.append(key)
    return out[:MAX_INITIAL_KEYS]


def _mask_key(key: str) -> str:
    """Key 的掩码展示（失败回报用，不完整回显明文）。"""
    key = str(key or "")
    if len(key) <= 12:
        return f"{key[:2]}···"
    return f"{key[:6]}···{key[-4:]}"


def check_keys_concurrent(base_url: str, keys: list[str]) -> dict[str, str]:
    """并发测活多个 API Key，返回 ``{key: 错误}``（通过为空串）。

    每个线程用 ``CustomProviderClient.fetch_models`` 实际请求一次
    ``{base}/models``；Key 失效 / 无权限 / 网络不可达都算失败。
    """
    from concurrent.futures import ThreadPoolExecutor
    from ..clients.custom_provider import CustomProviderClient
    from ..platforms.base import PlatformError

    def _one(key: str) -> tuple[str, str]:
        client = CustomProviderClient({"apiKey": key, "baseUrl": base_url})
        try:
            client.fetch_models(timeout=KEY_CHECK_TIMEOUT)
        except PlatformError as e:
            return key, str(e)
        except Exception as e:
            return key, f"{type(e).__name__}: {e}"
        return key, ""

    if len(keys) <= 1:
        return dict(_one(key) for key in keys)
    with ThreadPoolExecutor(max_workers=min(KEY_CHECK_CONCURRENCY, len(keys)),
                            thread_name_prefix="key-check") as executor:
        return dict(executor.map(_one, keys))


def create_initial_accounts(user_id: str, provider: dict, keys: list[str],
                            check: bool = True) -> dict:
    """把初始 API Key 落成该提供商的账号（「创建提供商」弹窗顺带添加）。

    - ``check=True``：先并发测活（``check_keys_concurrent``），失败的 Key
      不入库、在结果里回报掩码与原因；
    - 账号名 ``Key-01 ····abcd``（序号 + 尾段辨识），全部落平台根分组；
    - 入库后逐账号后台刷一次额度（与手动添加账号同一行为）。

    返回 ``{"created": n, "failed": [{"key", "error"}]}``。
    """
    if not keys:
        return {"created": 0, "failed": []}
    platform = platform_of(provider["id"])
    failed: list[dict] = []
    valid = list(keys)
    if check:
        errors = check_keys_concurrent(provider["baseUrl"], keys)
        valid = []
        for key in keys:
            error = errors.get(key) or ""
            if error:
                failed.append({"key": _mask_key(key), "error": error})
            else:
                valid.append(key)
    created = 0
    for i, key in enumerate(valid, 1):
        aid = db.create_account(user_id, platform,
                                f"Key-{i:02d} ····{key[-4:]}", "",
                                {"apiKey": key,
                                 "baseUrl": provider["baseUrl"]},
                                f"root:{platform}")
        created += 1
        from . import quota_service
        quota_service.refresh_account_async(aid, user_id)
    return {"created": created, "failed": failed}


# ---------------------------------------------------------------------------
# 展示辅助（catalog / quota / logs 用）
# ---------------------------------------------------------------------------
def label_of(user_id: str, platform: str) -> str:
    """``custom:<id>`` → 提供商名称；provider 已删除回退平台串本身。"""
    provider = get_provider(user_id, provider_id_of(platform)) if is_custom(platform) else None
    return str(provider["name"]) if provider else platform


def user_platform_ids(user_id: str) -> list[str]:
    """该用户的自定义提供商平台串列表（``custom:<id>``），树/目录遍历用。"""
    return [platform_of(p["id"]) for p in list_providers(user_id)]


def owns_platform(user_id: str, platform: str) -> bool:
    """平台串是否为该用户名下的自定义提供商平台。"""
    if not is_custom(platform):
        return False
    return db.get_custom_provider(provider_id_of(platform), user_id) is not None


def _clean_static_models(static_models) -> list[str]:
    """清洗手填静态模型表：去空去重、保序、截断长度。"""
    if isinstance(static_models, str):
        parts = re.split(r"[\s,]+", static_models)
    elif isinstance(static_models, list):
        parts = static_models
    else:
        parts = []
    out: list[str] = []
    for m in parts:
        mid = str(m or "").strip()
        if mid and mid not in out:
            out.append(mid[:120])
    return out[:200]


# ---------------------------------------------------------------------------
# 图标（favicon）自动抓取
# ---------------------------------------------------------------------------
ICON_DIR = config.DATA_DIR / "icons"
#: 内容上限（favicon 足够了）；下限过滤空响应/错误页
_ICON_MAX_BYTES = 512 * 1024
_ICON_MIN_BYTES = 24
#: 无缓存图标时，icon 接口的懒重试最小间隔（秒）
_ICON_LAZY_RETRY = 600

_EXT_CONTENT_TYPE = {
    "png": "image/png", "jpg": "image/jpeg", "webp": "image/webp",
    "gif": "image/gif", "ico": "image/x-icon", "svg": "image/svg+xml",
}

_icon_fetch_lock = threading.Lock()
_icon_fetching: set[str] = set()          # 正在后台抓取的 pid
_icon_last_attempt: dict[str, float] = {}  # pid -> 最近一次（懒）尝试时间

_LINK_TAG_RE = re.compile(r"<link\b[^>]*>", re.I)
_REL_ATTR_RE = re.compile(r"""rel\s*=\s*["']([^"']*)["']""", re.I)
_HREF_ATTR_RE = re.compile(r"""href\s*=\s*["']([^"']*)["']""", re.I)


def _sniff_ext(content: bytes) -> str | None:
    """按魔数嗅探图片类型；不认识的一律拒绝（错误页 HTML 不当图标）。"""
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if content.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if content.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if content.startswith(b"RIFF") and content[8:12] == b"WEBP":
        return "webp"
    if content[:4] == b"\x00\x00\x01\x00":
        return "ico"
    head = content[:512].lstrip().lower()
    if b"<svg" in head or (head.startswith(b"<?xml") and b"<svg" in content[:4096]):
        return "svg"
    return None


def site_root_of(base_url: str) -> str:
    """``https://host[:port]/v1`` → ``https://host[:port]``（图标抓取根）。"""
    parts = urlsplit(str(base_url or ""))
    if not parts.scheme or not parts.netloc:
        return ""
    return f"{parts.scheme}://{parts.netloc}"


def icon_path(pid: str) -> Path | None:
    """已缓存图标文件路径（按内容嗅探的扩展名存储，先扫到哪个用哪个）。"""
    if not re.fullmatch(r"[0-9a-f]{8,}", str(pid)):
        return None
    for ext in _EXT_CONTENT_TYPE:
        p = ICON_DIR / f"icon-{pid}.{ext}"
        if p.exists():
            return p
    return None


def icon_content_type(pid: str) -> str:
    p = icon_path(pid)
    return _EXT_CONTENT_TYPE.get(p.suffix.lstrip(".").lower(), "application/octet-stream") if p else ""


def delete_icon(pid: str) -> None:
    if not re.fullmatch(r"[0-9a-f]{8,}", str(pid)):
        return
    for ext in _EXT_CONTENT_TYPE:
        p = ICON_DIR / f"icon-{pid}.{ext}"
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass


def _save_icon(pid: str, content: bytes) -> bool:
    ext = _sniff_ext(content)
    if not ext:
        return False
    ICON_DIR.mkdir(parents=True, exist_ok=True)
    # 换扩展名时清掉旧文件（重抓后 png 变 ico 之类）
    delete_icon(pid)
    (ICON_DIR / f"icon-{pid}.{ext}").write_bytes(content)
    return True


def _icon_candidates(base_url: str) -> list[str]:
    """图标候选 URL：favicon.ico → 首页 <link rel=icon> 声明 → apple-touch-icon.png。"""
    root = site_root_of(base_url)
    if not root:
        return []
    out = [f"{root}/favicon.ico"]
    try:
        from .proxy.http import get_sync_client
        resp = get_sync_client().get(root, timeout=10, follow_redirects=True)
        html = resp.text[:262144] if resp.status_code == 200 else ""
    except Exception:
        html = ""
    for tag in _LINK_TAG_RE.findall(html):
        rel = _REL_ATTR_RE.search(tag)
        if not rel or "icon" not in rel.group(1).lower():
            continue
        href = _HREF_ATTR_RE.search(tag)
        if href and href.group(1).strip():
            url = urljoin(root + "/", href.group(1).strip())
            if url not in out:
                out.append(url)
    if f"{root}/apple-touch-icon.png" not in out:
        out.append(f"{root}/apple-touch-icon.png")
    return out


def fetch_icon_sync(pid: str, user_id: str) -> bool:
    """抓取并缓存该提供商的图标。任一候选命中即返回 True。"""
    row = db.get_custom_provider(pid, user_id)
    if not row:
        return False
    from .proxy.http import get_sync_client
    client = get_sync_client()
    for url in _icon_candidates(row["base_url"]):
        try:
            resp = client.get(url, timeout=10, follow_redirects=True)
        except Exception:
            continue
        content = resp.content or b""
        if resp.status_code != 200 or not (_ICON_MIN_BYTES <= len(content) <= _ICON_MAX_BYTES):
            continue
        ctype = (resp.headers.get("content-type") or "").lower()
        if ctype and not (ctype.startswith("image/") or "svg" in ctype):
            continue
        if _save_icon(pid, content):
            return True
    return False


def fetch_icon_async(pid: str, user_id: str) -> None:
    """后台抓图标（建提供商/改 baseUrl 后调用；同 pid 防重入）。

    ⚠️ 限频时间戳在抓取**完成时**记录而不是启动时：否则首次失败（如上游
    暂时不可达）会把懒重试也堵住 ``_ICON_LAZY_RETRY`` 秒，自愈失效。
    """
    with _icon_fetch_lock:
        if pid in _icon_fetching:
            return
        _icon_fetching.add(pid)

    def _worker():
        try:
            fetch_icon_sync(pid, user_id)
        except Exception:
            pass
        finally:
            with _icon_fetch_lock:
                _icon_fetching.discard(pid)
                _icon_last_attempt[pid] = time.time()

    threading.Thread(target=_worker, daemon=True).start()


def lazy_fetch_if_stale(pid: str, user_id: str) -> bool:
    """icon 接口发现无缓存时调用：限频触发后台补抓（自愈），立即返回是否有缓存。"""
    if icon_path(pid):
        return True
    now = time.time()
    with _icon_fetch_lock:
        if now - _icon_last_attempt.get(pid, 0.0) < _ICON_LAZY_RETRY:
            return False
        _icon_last_attempt[pid] = now
    if not db.get_custom_provider(pid, user_id):
        return False
    fetch_icon_async(pid, user_id)
    return False

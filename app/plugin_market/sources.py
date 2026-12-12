"""市场目录源：本仓库平台、Magpie 官方分发、GitHub topic、Agent2Providers WASM。

设计要点：
- **网络失败不阻塞页面**：优先用 TTL 内缓存；失败回退旧缓存并给出 warning；
  本地源（本仓库平台）永不失败。
- **目录只读元数据，不执行包代码**：权限/能力按包自述文本推断，页面标注
  「按包描述推断」；真正的执行边界在运行时与管理員安装门。
- **只读公开发行索引，不连任何外部 Agent2API 进程**：Agent2Providers 目录只
  提供 wasm 发行包的下载地址，插件最终由本仓库自研的 wasm 宿主执行。
"""
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

import httpx

from .. import config
from . import model, store
from .store import cache_get, cache_put, version_key

UA = "ai-welfare-checkin-plugin-market/1.0"
_GITHUB_API = "https://api.github.com"

_SOURCE_LABELS = {
    "native": "本仓库",
    "magpie": "Magpie",
    "github": "GitHub",
    "agent2api-wasm": "Agent2Providers",
}


def source_labels() -> dict:
    return dict(_SOURCE_LABELS)


def _fetch_json(urls: list[str], cache_name: str, force: bool = False,
                ttl: int | None = None,
                timeout: float = 8.0) -> tuple[object | None, list[str]]:
    """依次尝试 URL；成功写缓存，失败回退旧缓存。返回值 + warnings。"""
    cached, fresh = cache_get(cache_name, ttl)
    if cached is not None and fresh and not force:
        return cached, []
    warnings: list[str] = []
    headers = {"User-Agent": UA, "Accept": "application/json"}
    if config.GITHUB_TOKEN and any("github.com" in u for u in urls):
        headers["Authorization"] = f"Bearer {config.GITHUB_TOKEN}"
    for url in [u for u in urls if u]:
        try:
            with httpx.Client(follow_redirects=True, timeout=timeout) as client:
                resp = client.get(url, headers=headers)
            if resp.status_code >= 400:
                warnings.append(f"{url} → HTTP {resp.status_code}")
                continue
            if len(resp.content) > 32 * 1024 * 1024:
                warnings.append(f"{url} → 响应过大")
                continue
            data = resp.json()
            if not isinstance(data, (dict, list)):
                warnings.append(f"{url} → 不是 JSON 对象")
                continue
            cache_put(cache_name, data)
            return data, warnings
        except Exception as exc:  # 网络/解析都可能失败，逐源降级
            warnings.append(f"{url} → {type(exc).__name__}: {str(exc)[:160]}")
    if cached is not None:
        warnings.append("目录刷新失败，已回退上次缓存")
        return cached, warnings
    return None, warnings


# ---------------------------------------------------------------------------
# 本仓库平台
# ---------------------------------------------------------------------------
def native_entries() -> list[model.MarketEntry]:
    from .. import platforms as registry
    from ..platforms import installed as installed_store

    chosen = set(installed_store.load_installed() or [])
    out = []
    for p in registry.available_platforms():
        spec = p.spec
        # 动态插件平台（Magpie / WASM）由插件市场映射出来，
        # 市场里已有各自的条目；再把它们伪装成 native 平台会重复一条目录项。
        if (spec.extra or {}).get("pluginRuntime"):
            continue
        capabilities = ["auth"]
        if spec.static_models or spec.models_fetch != "none":
            capabilities.append("models")
        if spec.proxy_module:
            capabilities.append("chat")
        if spec.has_checkin:
            capabilities.append("checkin")
        if spec.credit_parser:
            capabilities.append("usage")
        permissions = ["server-code"]
        external = bool(getattr(p, "external", False))
        entry = model.MarketEntry(
            id=f"native:{spec.key}",
            name=spec.key,
            title=spec.label,
            version="",
            source="native",
            runtime=model.RUNTIME_NATIVE,
            kind="platform",
            description=(f"{spec.label} 平台包（进程内 Python 插件）"
                         + ("；外部安装" if external else "；随仓库分发")),
            publisher="local",
            providers=[spec.key],
            capabilities=capabilities,
            permissions=permissions,
            compatibility=model.COMPAT_FULL,
            compatibility_note="进程内执行；安装即启用，卸载只隐藏入口，账号数据保留。",
            icon=spec.logo or "",
            installable=True,
            source_ref={"kind": "native", "key": spec.key},
            meta={"order": int(spec.add_order or 100)},
        )
        entry.installed = spec.key in chosen
        entry.enabled = entry.installed
        entry.external = external
        out.append(entry)
    return out


# ---------------------------------------------------------------------------
# Magpie 分发索引 + registry
# ---------------------------------------------------------------------------
def _registry_map(payload) -> dict[str, dict]:
    """兼容 registry.json 的两种形态：``plugins: []`` / ``packages: {}``。"""
    if not isinstance(payload, dict):
        return {}
    items = payload.get("plugins")
    if isinstance(items, list):
        out = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            name = str(item.get("package") or item.get("name") or "").strip()
            if name:
                out[name] = item
        return out
    packages = payload.get("packages")
    if isinstance(packages, dict):
        return {str(k): v for k, v in packages.items() if isinstance(v, dict)}
    return {}


def _pick_text(value, locale_order=("zh", "zh-CN", "en")) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        for key in locale_order:
            text = value.get(key)
            if isinstance(text, str) and text.strip():
                return text.strip()
        for text in value.values():
            if isinstance(text, str) and text.strip():
                return text.strip()
    return ""


def _repo_of(manifest: dict) -> str:
    repo = manifest.get("repository") if isinstance(manifest, dict) else None
    if isinstance(repo, dict):
        repo = repo.get("url") or repo.get("repository")
    if not isinstance(repo, str):
        return ""
    text = repo.strip()
    text = text.removeprefix("git+")
    if text.startswith("git@github.com:"):
        text = "https://github.com/" + text[len("git@github.com:"):]
    if text.startswith("https://github.com/"):
        return text.rstrip("/").removesuffix(".git")
    return ""


def _version_of(entry: dict, latest: str) -> tuple[str, dict]:
    versions = entry.get("versions")
    if not isinstance(versions, dict) or not versions:
        return latest, {}
    if latest and isinstance(versions.get(latest), dict):
        return latest, versions[latest]
    best = max(versions, key=version_key)
    release = versions.get(best)
    return best, release if isinstance(release, dict) else {}


def parse_magpie(dist_payload, registry_payload) -> list[model.MarketEntry]:
    """把 Magpie distribution + registry 归一成 MarketEntry（纯函数，便于测试）。"""
    if not isinstance(dist_payload, dict):
        return []
    packages = dist_payload.get("packages")
    if not isinstance(packages, dict):
        return []
    reg = _registry_map(registry_payload)
    out: list[model.MarketEntry] = []
    for package, raw in packages.items():
        if not isinstance(package, str) or not isinstance(raw, dict):
            continue
        latest = str(raw.get("latest") or "").strip()
        version, release = _version_of(raw, latest)
        manifest = release.get("manifest") if isinstance(release, dict) else {}
        if not isinstance(manifest, dict):
            manifest = {}
        if not version:
            version = str(manifest.get("version") or "").strip()
        info = reg.get(package) or {}
        providers = info.get("providers")
        if not isinstance(providers, list):
            providers = []
        providers = [str(p) for p in providers if isinstance(p, str) and p.strip()]
        summary = info.get("summary")
        description = (_pick_text(summary)
                       or str(manifest.get("description") or "").strip())[:1500]
        readme = raw.get("readme") if isinstance(raw.get("readme"), str) else ""
        title = str(info.get("name") or "").strip()
        if not title:
            title = package.rsplit("/", 1)[-1].removeprefix("opencode-").removesuffix("-auth")
        publisher = "community" if info.get("community") else "third-party"
        if info.get("recommended"):
            publisher = "recommended"
        if info.get("official"):
            publisher = "official"
        file = str(release.get("file") or "").strip() if isinstance(release, dict) else ""
        integrity = str(release.get("integrity") or "").strip() if isinstance(release, dict) else ""
        repo = _repo_of(manifest)
        homepage = ""
        if isinstance(manifest.get("homepage"), str):
            homepage = manifest["homepage"].strip()
        supported = bool(providers)
        entry = model.MarketEntry(
            id=f"magpie:{package}",
            name=package,
            title=title,
            version=version,
            source="magpie",
            runtime=model.RUNTIME_MAGPIE,
            kind="provider" if supported else "plugin",
            description=description,
            publisher=publisher,
            providers=providers,
            capabilities=model.infer_capabilities(description, readme[:6000], providers),
            permissions=model.infer_permissions(description, readme[:6000], repo),
            compatibility=model.COMPAT_PARTIAL if supported else model.COMPAT_UNSUPPORTED,
            compatibility_note=(
                "由本地 Bun/Node sidecar 加载：支持 config / auth / provider.models / "
                "chat / usage / checkin 子集；浏览器验证码、桌面凭据、本地进程、"
                "WebSocket、tool/event 钩子暂不承诺。"
                if supported else
                "不是 provider 插件（页面 / 工具 / 网关中间件 / 提示词库等），"
                "本地 sidecar 不提供对应宿主能力，故不提供安装。"
            ),
            homepage=homepage,
            repository=repo,
            icon=str(info.get("icon") or ""),
            installable=bool(file and integrity and supported),
            source_ref={
                "kind": "magpie",
                "package": package,
                "version": version,
                "manifestVersion": str(manifest.get("version") or ""),
                "file": file,
                "integrity": integrity,
                "repository": repo,
            },
            meta={
                "readme": readme[:1600],
                "summary": summary if isinstance(summary, dict) else {},
                "npm": manifest.get("name") or package,
                "permissionsInferred": True,
            },
        )
        entry.update_available = False
        if not entry.installable:
            entry.compatibility_note += " 当前索引没有可校验的 tgz/完整性值，暂不可安装。"
        out.append(entry)
    out.sort(key=lambda e: (e.publisher != "official",
                            e.publisher != "recommended",
                            e.title.lower()))
    return out


def magpie_entries(force: bool = False) -> tuple[list[model.MarketEntry], list[str]]:
    # 两份索引并发：raw.githubusercontent 在部分网络很慢，串行会把首屏拖到
    # 几十秒。任一份失败都可回退缓存/镜像。
    with ThreadPoolExecutor(max_workers=2) as pool:
        dist_future = pool.submit(
            _fetch_json,
            [config.PLUGIN_MARKET_MAGPIE_INDEX,
             config.PLUGIN_MARKET_MAGPIE_INDEX_FALLBACK],
            "magpie-index", force)
        reg_future = pool.submit(
            _fetch_json,
            [config.PLUGIN_MARKET_MAGPIE_REGISTRY,
             config.PLUGIN_MARKET_MAGPIE_REGISTRY_FALLBACK],
            "magpie-registry", force)
        dist, warnings = dist_future.result()
        reg, reg_warnings = reg_future.result()
    warnings.extend(reg_warnings)
    return parse_magpie(dist, reg), warnings


# ---------------------------------------------------------------------------
# GitHub topic（第三方 Magpie 包）
# ---------------------------------------------------------------------------
def _github_repo_entry(repo: dict) -> model.MarketEntry:
    full_name = str(repo.get("full_name") or "").strip()
    if not full_name or full_name.count("/") != 1:
        return None
    description = str(repo.get("description") or "").strip()
    title = str(repo.get("name") or full_name).strip()
    ref = str(repo.get("default_branch") or "main").strip()
    return model.MarketEntry(
        id=f"github:{full_name}",
        name=full_name,
        title=title,
        version=str(repo.get("pushed_at") or "")[:10],
        source="github",
        runtime=model.RUNTIME_MAGPIE,
        kind="plugin",
        description=description,
        publisher="third-party",
        providers=[],
        capabilities=model.infer_capabilities(description),
        permissions=model.infer_permissions(description, "", full_name),
        compatibility=model.COMPAT_PARTIAL,
        compatibility_note=(
            "第三方 GitHub 仓库：安装时读取 package.json 并按 Magpie 包处理；"
            "兼容性取决于该包实际使用的宿主钩子。"
        ),
        homepage=str(repo.get("homepage") or ""),
        repository=str(repo.get("html_url") or ""),
        installable=True,
        source_ref={"kind": "github", "repository": full_name, "ref": ref,
                    "pushedAt": str(repo.get("pushed_at") or "")},
        meta={"stars": repo.get("stargazers_count") or 0,
              "topic": config.PLUGIN_MARKET_GITHUB_TOPIC},
    )


def github_entries(force: bool = False) -> tuple[list[model.MarketEntry], list[str]]:
    if not config.PLUGIN_MARKET_GITHUB_ENABLED:
        return [], []
    topic = quote(config.PLUGIN_MARKET_GITHUB_TOPIC)
    url = f"{_GITHUB_API}/search/repositories?q=topic:{topic}&sort=stars&per_page=30"
    data, warnings = _fetch_json([url], "github-topic", force=force,
                                 ttl=12 * 3600, timeout=5.0)
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return [], warnings
    out = []
    for repo in items:
        if not isinstance(repo, dict):
            continue
        entry = _github_repo_entry(repo)
        if entry is not None:
            out.append(entry)
    return out, warnings


def github_repo_entries(repos: list[str],
                        force: bool = False) -> tuple[list[model.MarketEntry], list[str]]:
    """按仓库全称逐个查 GitHub API：已装三方包不依赖 topic 榜单，跌出前 30 也能检测更新。

    只查已安装的仓库，数量可控；每仓库一个请求，失败回退缓存并记 warning。
    """
    if not config.PLUGIN_MARKET_GITHUB_ENABLED:
        return [], []
    out: list[model.MarketEntry] = []
    warnings: list[str] = []
    for full_name in repos:
        full_name = str(full_name or "").strip()
        if not full_name or full_name.count("/") != 1:
            continue
        url = f"{_GITHUB_API}/repos/{quote(full_name, safe='')}"
        data, w = _fetch_json([url], f"github-repo-{full_name}",
                              force=force, ttl=12 * 3600, timeout=5.0)
        warnings.extend(w)
        if not isinstance(data, dict):
            continue
        entry = _github_repo_entry(data)
        if entry is not None:
            out.append(entry)
    return out, warnings


# ---------------------------------------------------------------------------
# Agent2Providers 官方商店（WASM provider 插件）
# ---------------------------------------------------------------------------
# 只读它的**目录与发行包**，插件装进我们自己的数据卷，由自研 wasm 宿主执行；
# 不连任何 Agent2API 进程。装完就是一个 wasm-<provider> 平台，和本仓库平台同源。
#
# 目录格式（官方 plugin_host::update::read_index_result）：
#   {schema: 1, plugins: [{id, name, description, category, tagTemplate,
#     assetTemplate, repository, homepage, icon, releases: [{tag_name,
#     published_at, assets: [{name, browser_download_url}]}]}]}
#
# 只收 ``entry.wasm32-unknown-unknown`` 的包；原生 exe 包（网页提供商那类
# 多平台二进制）不在我们宿主的能力范围内，如实标成不可安装。
def _a2p_target_asset(release: dict) -> dict | None:
    """从 release 资产里挑 wasm32 包（附带可选的 .sha256 旁挂文件）。"""
    assets = release.get("assets") if isinstance(release, dict) else None
    if not isinstance(assets, list):
        return None
    wasm = None
    digest = None
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "")
        url = str(asset.get("browser_download_url") or "")
        if not url:
            continue
        if name.endswith(".zip") and "wasm32" in name:
            wasm = {"name": name, "url": url}
        elif name.endswith(".zip.sha256"):
            digest = {"name": name, "url": url}
    if wasm is None:
        return None
    if digest:
        wasm["sha256"] = digest["url"]
    return wasm


def parse_agent2providers(payload) -> list[model.MarketEntry]:
    """把官方 plugins/catalog.json 归一成 MarketEntry（纯函数，便于测试）。"""
    if not isinstance(payload, dict):
        return []
    items = payload.get("plugins")
    if not isinstance(items, list):
        return []
    out: list[model.MarketEntry] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        plugin_id = str(item.get("id") or "").strip()
        if not plugin_id or item.get("enabled") is False:
            continue
        releases = item.get("releases")
        if not isinstance(releases, list) or not releases:
            continue
        # 跳过 prerelease/draft，取最新一条正式版；目录里的 releases 顺序不保证，
        # 按发布时间排序取最新，避免取到旧版本。
        stable = [r for r in releases if isinstance(r, dict)
                  and not r.get("prerelease") and not r.get("draft")]
        pool = stable or [r for r in releases if isinstance(r, dict)]
        release = max(pool, key=lambda r: str(r.get("published_at") or ""))
        tag = str(release.get("tag_name") or "").strip()
        version = ""
        if "-v" in tag:
            version = tag.rsplit("-v", 1)[-1]
        asset = _a2p_target_asset(release)
        description = str(item.get("description") or "").strip()[:1500]
        title = str(item.get("name") or plugin_id).strip()
        homepage = str(item.get("homepage") or "").strip()
        repository = str(item.get("repository") or "").strip()
        icon = str(item.get("icon") or "").strip()
        if icon.startswith("/"):
            icon = "https://agent2api.dev" + icon
        category = str(item.get("category") or "").strip()
        providers = [plugin_id.removeprefix("agent2api-wasm-")]
        installable = asset is not None
        note = ("由本仓库自研 WASM 宿主执行（不依赖 Agent2API 进程）：支持账号、"
                "模型、额度、签到与对话；桌面凭据、本机进程、协议互转等高危能力"
                "不提供。")
        if not installable:
            note = ("该条目没有 wasm32 发行包（多为原生多平台二进制），"
                    "本仓库宿主只能执行 WASM 插件，故不提供安装。")
        entry = model.MarketEntry(
            id=f"agent2api-wasm:{plugin_id}",
            name=plugin_id,
            title=title,
            version=version,
            source="agent2api-wasm",
            runtime=model.RUNTIME_WASM,
            kind="provider",
            description=description,
            publisher="official",
            providers=providers,
            capabilities=model.infer_capabilities(description, "", providers),
            permissions=["network"],
            compatibility=(model.COMPAT_PARTIAL if installable
                           else model.COMPAT_UNSUPPORTED),
            compatibility_note=note,
            homepage=homepage,
            repository=f"https://github.com/{repository}" if repository else "",
            icon=icon,
            installable=installable,
            source_ref={
                "kind": "agent2api-wasm",
                "plugin": plugin_id,
                "version": version,
                "tag": tag,
                "asset": (asset or {}).get("url", ""),
                "assetName": (asset or {}).get("name", ""),
                "sha256": (asset or {}).get("sha256", ""),
            },
            meta={"category": category,
                  "downloads": item.get("downloads") or 0,
                  "releaseNotes": str(release.get("body") or "")[:1600],
                  "publishedAt": release.get("published_at") or ""},
        )
        out.append(entry)
    out.sort(key=lambda e: (-int(e.meta.get("downloads") or 0), e.title.lower()))
    return out


def agent2providers_entries(
        force: bool = False) -> tuple[list[model.MarketEntry], list[str]]:
    """拉 Agent2Providers 官方目录（CDN 优先，官网接口兜底）。"""
    payload, warnings = _fetch_json(
        [config.PLUGIN_MARKET_AGENT2PROVIDERS_INDEX,
         config.PLUGIN_MARKET_AGENT2PROVIDERS_INDEX_FALLBACK],
        "agent2providers-index", force=force, ttl=6 * 3600, timeout=12.0)
    return parse_agent2providers(payload), warnings

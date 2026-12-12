"""市场目录源：本仓库平台、Magpie 官方分发 + npm、GitHub topic、Agent2Providers WASM。

设计要点：
- **网络失败不阻塞页面**：优先用 TTL 内缓存；失败回退旧缓存并给出 warning；
  本地源（本仓库平台）永不失败。
- **目录只读元数据，不执行包代码**：权限/能力按包自述文本推断，页面标注
  「按包描述推断」；真正的执行边界在运行时与管理员安装门。
- **只读公开发行索引，不连任何外部 Agent2API 进程**：Agent2Providers 目录只
  提供 wasm 发行包的下载地址，插件最终由本仓库自研的 wasm 宿主执行。
- **WASM 条目的兼容性按插件声明的能力实算**：同一个发行包地址的内容不会变，
  所以按地址缓存每个包的 wasm.json，只为目录里新出现的版本再读一次。
"""
import json
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

from .. import config
from ..core import download, remote_zip
from ..plugin_runtime.wasm import capabilities as wasm_capabilities
from . import model, security, store
from .store import cache_get, cache_put, version_key

UA = security.UA
_GITHUB_API = "https://api.github.com"
#: 一份目录索引的上限；超过说明对面返回的不是目录。
_CATALOG_MAX = 32 * 1024 * 1024
_NPM_REGISTRY = config.PLUGIN_MARKET_NPM_REGISTRY
#: npm 精简元数据：只有版本、tarball 地址与完整性值，体积比完整文档小一个量级。
_NPM_ACCEPT = "application/vnd.npm.install-v1+json"
_MANIFEST_CACHE = "agent2providers-manifests"
#: 发行包读不到时多久之内不再重试：目录刷新失败不该每次打开页面都等一轮超时。
_MANIFEST_RETRY_SECONDS = 30 * 60

_SOURCE_LABELS = {
    "native": "本仓库",
    "magpie": "Magpie",
    "github": "GitHub",
    "agent2api-wasm": "Agent2Providers",
}


def source_labels() -> dict:
    return dict(_SOURCE_LABELS)


def _fetch_json(urls: list[str], cache_name: str, force: bool = False,
                ttl: int | None = None, timeout: float = 8.0,
                accept: str = "application/json") -> tuple[object | None, list[str]]:
    """依次尝试 URL；成功写缓存，失败回退旧缓存。返回值 + warnings。

    请求走 ``core.download``：令牌只发给 GitHub 自家域名、逐跳重定向校验、
    流式限长，和插件包下载是同一套规则。
    """
    cached, fresh = cache_get(cache_name, ttl)
    if cached is not None and fresh and not force:
        return cached, []
    warnings: list[str] = []
    for url in [u for u in urls if u]:
        try:
            # 目录地址由部署方配置，自建镜像可能走 http，这里不强制 https。
            _status, _headers, body = download.request(
                url, label="目录", user_agent=UA, timeout=timeout,
                extra_headers={"Accept": accept}, max_bytes=_CATALOG_MAX,
                allow_http=True)
            data = json.loads(body)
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
# Magpie：分发索引 + registry + npm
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
    """分发描述里取「最新且可用」的版本：优先 latest，其次版本号最大的。"""
    versions = entry.get("versions")
    if not isinstance(versions, dict) or not versions:
        return latest, {}
    if latest and isinstance(versions.get(latest), dict):
        return latest, versions[latest]
    best = max(versions, key=version_key)
    release = versions.get(best)
    return best, release if isinstance(release, dict) else {}


def _magpie_entry(package: str, info: dict, release: dict, *,
                  channel: str) -> model.MarketEntry:
    """一条 Magpie 条目。``release`` 是分发描述（latest / versions / readme），
    ``channel`` 是取包渠道：``magpie``（dist 分发索引）或 ``npm``（npm 官方源）。"""
    version, current = _version_of(
        release, str(release.get("latest") or "").strip())
    manifest = current.get("manifest") if isinstance(current, dict) else {}
    manifest = manifest if isinstance(manifest, dict) else {}
    if not version:
        version = str(manifest.get("version") or "").strip()
    providers = info.get("providers")
    if not isinstance(providers, list):
        providers = []
    providers = [str(p) for p in providers if isinstance(p, str) and p.strip()]
    summary = info.get("summary")
    description = (_pick_text(summary)
                   or str(manifest.get("description") or "").strip())[:1500]
    readme = release.get("readme") if isinstance(release.get("readme"), str) else ""
    title = str(info.get("name") or "").strip()
    if not title:
        title = package.rsplit("/", 1)[-1].removeprefix("opencode-").removesuffix("-auth")
    publisher = "community" if info.get("community") else "third-party"
    if info.get("recommended"):
        publisher = "recommended"
    if info.get("official"):
        publisher = "official"
    file = str(current.get("file") or "").strip() if isinstance(current, dict) else ""
    integrity = str(current.get("integrity") or "").strip() if isinstance(current, dict) else ""
    repo = _repo_of(manifest)
    homepage = ""
    if isinstance(manifest.get("homepage"), str):
        homepage = manifest["homepage"].strip()
    supported = bool(providers)
    note = ("由本地 Bun/Node sidecar 加载：支持 config / auth / provider.models / "
            "chat / usage / checkin 子集；浏览器验证码、桌面凭据、本地进程、"
            "WebSocket、tool/event 钩子暂不承诺。"
            if supported else
            "不是 provider 插件（页面 / 工具 / 网关中间件 / 提示词库等），"
            "本地 sidecar 不提供对应宿主能力，故不提供安装。")
    installable = bool(file and integrity and supported)
    if supported and not installable:
        note += " 当前索引没有可校验的 tgz/完整性值，暂不可安装。"
    return model.MarketEntry(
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
        compatibility_note=note,
        homepage=homepage,
        repository=repo,
        icon=str(info.get("icon") or ""),
        installable=installable,
        source_ref={
            "kind": channel,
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


def _npm_as_release(doc: dict) -> dict:
    """npm 元数据 → 与分发索引同构的描述（``latest`` + ``versions[v]{file, integrity}``）。"""
    versions = doc.get("versions") if isinstance(doc.get("versions"), dict) else {}
    releases = {}
    for version, meta in versions.items():
        dist = meta.get("dist") if isinstance(meta, dict) else None
        if isinstance(dist, dict) and dist.get("tarball"):
            releases[version] = {"file": str(dist["tarball"]),
                                 "integrity": str(dist.get("integrity") or "")}
    if not releases:
        return {}
    tags = doc.get("dist-tags") if isinstance(doc.get("dist-tags"), dict) else {}
    latest = str(tags.get("latest") or "")
    if latest not in releases:
        latest = max(releases, key=version_key)
    return {"latest": latest, "versions": releases}


def _npm_only_packages(dist, reg: dict[str, dict]) -> list[str]:
    """registry 里有、分发索引里没有的提供商包——它们只发在了 npm 上。"""
    packages = dist.get("packages") if isinstance(dist, dict) else None
    packages = packages if isinstance(packages, dict) else {}
    return [name for name, info in reg.items()
            if name not in packages
            and isinstance(info.get("providers"), list) and info["providers"]]


def parse_magpie(dist_payload, registry_payload,
                 npm_metadata: dict[str, dict] | None = None) -> list[model.MarketEntry]:
    """把 Magpie distribution + registry（+ npm 元数据）归一成 MarketEntry（纯函数）。"""
    packages = {}
    if isinstance(dist_payload, dict):
        raw = dist_payload.get("packages")
        if isinstance(raw, dict):
            packages = raw
    reg = _registry_map(registry_payload)
    npm_metadata = npm_metadata or {}
    out: list[model.MarketEntry] = []
    for package, release in packages.items():
        if not isinstance(package, str) or not isinstance(release, dict):
            continue
        out.append(_magpie_entry(package, reg.get(package) or {}, release,
                                 channel="magpie"))
    for package in _npm_only_packages(dist_payload, reg):
        out.append(_magpie_entry(
            package, reg[package],
            _npm_as_release(npm_metadata.get(package) or {}), channel="npm"))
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
    # 只在 npm 发布的提供商包（官方脚本宿主的 npm 源）：逐个取版本与完整性值。
    npm_only = _npm_only_packages(dist, _registry_map(reg))
    npm, npm_warnings = npm_metadata(npm_only, force)
    warnings.extend(npm_warnings)
    return parse_magpie(dist, reg, npm), warnings


def npm_metadata(names: list[str], force: bool = False) -> tuple[dict[str, dict], list[str]]:
    """并发取 npm 元数据（按包缓存 6 小时）。失败只汇总成一条告警，不逐个刷屏。"""
    if not names:
        return {}, []

    def fetch(name: str):
        url = f"{_NPM_REGISTRY}/{quote(name, safe='')}"
        data, _warnings = _fetch_json(
            [url], f"npm-{store.safe_package_dir(name)}", force=force,
            ttl=6 * 3600, accept=_NPM_ACCEPT)
        return name, data if isinstance(data, dict) and "error" not in data else None

    with ThreadPoolExecutor(max_workers=8) as pool:
        rows = list(pool.map(fetch, names))
    missing = [name for name, data in rows if data is None]
    warnings = ([f"{len(missing)} 个仅在 npm 发布的 Magpie 插件暂时取不到版本信息"]
                if missing else [])
    return {name: data for name, data in rows if data is not None}, warnings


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
#   {schema: 1, plugins: [{id, name, description, category, requireSigned,
#     repository, homepage, icon, releases: [{tag_name, published_at,
#     prerelease, assets: [{name, browser_download_url, digest?}]}]}]}
#
# 目录里除提供商（agent / web）还并列着本机采集插件和定时任务脚本：它们也叫
# wasm32 / 也带发行包，必须按 category 分流，不能一律当成提供商展示。
#: 官方归一口径：缺省与 "provider" 都算 agent。
_PROVIDER_CATEGORIES = ("agent", "web")
#: 其余两类本系统不执行，如实说明原因。
_OTHER_KINDS = {
    "local_collector": "本机采集插件：它读取本机 IDE / CLI 的用量数据库，不是提供商插件，本系统不支持。",
    "scheduled_task": "定时任务脚本插件：它运行在官方的脚本沙箱里，本系统不支持。",
}
_HOST_NOTE = "由本仓库自研 WASM 宿主执行（不依赖 Agent2API 进程）。"


def _category_of(item: dict) -> str:
    category = str(item.get("category") or "").strip().lower()
    return "agent" if category in ("", "provider") else category


def _stable_release(item: dict) -> dict | None:
    """跳过 prerelease/draft 取最新正式版；目录里的 releases 顺序不保证，按发布时间排。"""
    releases = item.get("releases")
    if not isinstance(releases, list):
        return None
    rows = [r for r in releases if isinstance(r, dict)]
    stable = [r for r in rows if not r.get("prerelease") and not r.get("draft")]
    return max(stable or rows, key=lambda r: str(r.get("published_at") or ""),
               default=None)


def _wasm_asset(release: dict | None) -> dict | None:
    """从 release 资产里挑 wasm32 包；摘要有就用目录自带的，否则用旁挂的 .sha256。"""
    assets = release.get("assets") if isinstance(release, dict) else None
    if not isinstance(assets, list):
        return None
    wasm = None
    sidecar = ""
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "")
        url = str(asset.get("browser_download_url") or "")
        if not url:
            continue
        if name.endswith(".zip") and "wasm32" in name:
            digest = str(asset.get("digest") or "").strip()
            wasm = {"name": name, "url": url,
                    "sha256": digest.removeprefix("sha256:")}
        elif name.endswith(".zip.sha256"):
            sidecar = url
    if wasm is None:
        return None
    # 摘要留空时退回校验文件地址：安装器两种形态都认。
    wasm["sha256"] = wasm["sha256"] or sidecar
    return wasm


def _compatibility(asset: dict | None, requires: list[str] | None,
                   ) -> tuple[str, str, bool]:
    """(兼容性, 说明, 可否安装)——按插件声明的宿主能力实算。"""
    if asset is None:
        return (model.COMPAT_UNSUPPORTED,
                "该条目没有 wasm32 发行包（多为原生多平台二进制），"
                "本仓库宿主只能执行 WASM 插件，故不提供安装。",
                False)
    if requires is None:
        return (model.COMPAT_PARTIAL,
                _HOST_NOTE + "尚未读到该插件声明的宿主能力，兼容性待分析。", True)
    unknown = [cap for cap in requires
               if cap not in wasm_capabilities.official()]
    if unknown:
        return (model.COMPAT_UNSUPPORTED,
                "插件与当前软件版本不兼容（不支持能力 "
                + "、".join(unknown) + "），请先更新插件或升级本系统。", False)
    level = (model.COMPAT_FULL
             if wasm_capabilities.analyze(requires)["level"] == "full"
             else model.COMPAT_PARTIAL)
    return level, _HOST_NOTE + wasm_capabilities.compat_note(requires), True


def parse_agent2providers(payload, manifests: dict[str, list[str]] | None = None
                          ) -> list[model.MarketEntry]:
    """把官方 plugins/catalog.json 归一成 MarketEntry（纯函数，便于测试）。

    ``manifests`` 是各发行包的能力声明（``{发行包地址: requires}``），由
    ``agent2providers_entries`` 预取；缺了它条目仍可安装，只是兼容性待分析。
    """
    if not isinstance(payload, dict):
        return []
    items = payload.get("plugins")
    if not isinstance(items, list):
        return []
    manifests = manifests or {}
    out: list[model.MarketEntry] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        plugin_id = str(item.get("id") or "").strip()
        category = _category_of(item)
        if not plugin_id or item.get("enabled") is False \
                or category not in (*_PROVIDER_CATEGORIES, *_OTHER_KINDS):
            continue  # 未知类别整条丢弃（官方同口径）
        description = str(item.get("description") or "").strip()[:1500]
        icon = str(item.get("icon") or "").strip()
        if icon.startswith("/"):
            icon = "https://agent2api.dev" + icon
        repository = str(item.get("repository") or "").strip()
        common = dict(
            id=f"agent2api-wasm:{plugin_id}", name=plugin_id,
            title=str(item.get("name") or plugin_id).strip(),
            source="agent2api-wasm", runtime=model.RUNTIME_WASM,
            description=description, publisher="official", permissions=["network"],
            homepage=str(item.get("homepage") or "").strip(),
            repository=f"https://github.com/{repository}" if repository else "",
            icon=icon,
        )
        meta = {"category": category, "downloads": item.get("downloads") or 0}
        if category in _OTHER_KINDS:
            out.append(model.MarketEntry(
                **common, kind="plugin", providers=[], capabilities=[],
                compatibility=model.COMPAT_UNSUPPORTED,
                compatibility_note=_OTHER_KINDS[category], installable=False,
                source_ref={"kind": "agent2api-wasm", "plugin": plugin_id},
                meta=meta))
            continue
        release = _stable_release(item)
        if release is None:
            continue
        asset = _wasm_asset(release)
        url = str((asset or {}).get("url") or "")
        requires = manifests.get(url)
        compatibility, note, installable = _compatibility(asset, requires)
        tag = str(release.get("tag_name") or "").strip()
        version = tag.rsplit("-v", 1)[-1] if "-v" in tag else ""
        analysis = (wasm_capabilities.analyze(requires)
                    if requires is not None else {})
        out.append(model.MarketEntry(
            **common,
            version=version,
            kind="provider",
            providers=[plugin_id.removeprefix("agent2api-wasm-")],
            capabilities=model.infer_capabilities(description, "", [plugin_id]),
            compatibility=compatibility, compatibility_note=note,
            installable=installable,
            source_ref={
                "kind": "agent2api-wasm", "plugin": plugin_id, "version": version,
                "tag": tag, "asset": url,
                "assetName": (asset or {}).get("name", ""),
                "sha256": (asset or {}).get("sha256", ""),
                "requireSigned": bool(item.get("requireSigned")),
            },
            meta={**meta,
                  "requires": list(requires or []),
                  "capabilityAnalyzed": requires is not None,
                  "missingCapabilities": wasm_capabilities.labels(analysis.get("missing", [])),
                  "degradedCapabilities": wasm_capabilities.labels(analysis.get("degraded", [])),
                  "releaseNotes": str(release.get("body") or "")[:1600],
                  "publishedAt": release.get("published_at") or ""},
        ))
    out.sort(key=lambda e: (-int(e.meta.get("downloads") or 0), e.title.lower()))
    return out


def _provider_assets(payload) -> list[str]:
    """目录里全部提供商条目的发行包地址（去重，保持目录顺序）。"""
    items = payload.get("plugins") if isinstance(payload, dict) else None
    out = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or _category_of(item) not in _PROVIDER_CATEGORIES:
            continue
        url = str((_wasm_asset(_stable_release(item)) or {}).get("url") or "")
        if url and url not in out:
            out.append(url)
    return out


def _read_requires(url: str) -> list[str] | None:
    """只读取发行包里的 wasm.json，拿插件声明的宿主能力。"""
    try:
        raw = remote_zip.read_member_fallback(
            url, "wasm.json", user_agent=UA,
            trusted_hosts=security.trusted_hosts(), timeout=8.0)
        spec = json.loads(raw.decode("utf-8"))
    except (ValueError, OSError):
        return None
    requires = spec.get("requires") if isinstance(spec, dict) else None
    if not isinstance(requires, list):
        return None
    return [str(cap) for cap in requires if isinstance(cap, str)]


def _wasm_manifests(payload) -> dict[str, list[str]]:
    """目录里各发行包的能力声明，按发行包地址缓存（地址不变内容就不变，不过期）。

    读不到的记一笔 30 分钟内不重试：目录刷新失败时，不该每次打开页面都把
    每个包的超时重走一遍。缓存只保留当前目录里还存在的发行包。
    """
    cached, _fresh = cache_get(_MANIFEST_CACHE, ttl=0)
    known = {url: row for url, row in (cached or {}).items()
             if isinstance(row, dict)} if isinstance(cached, dict) else {}
    urls = _provider_assets(payload)
    now = time.time()
    wanted = [url for url in urls
              if "requires" not in known.get(url, {})
              and known.get(url, {}).get("retryAt", 0) <= now]
    if wanted:
        with ThreadPoolExecutor(max_workers=8) as pool:
            found = dict(zip(wanted, pool.map(_read_requires, wanted)))
        for url in wanted:
            requires = found.get(url)
            known[url] = ({"requires": requires} if requires is not None
                          else {"retryAt": now + _MANIFEST_RETRY_SECONDS})
    known = {url: row for url, row in known.items() if url in urls}
    if wanted:
        cache_put(_MANIFEST_CACHE, known)
    return {url: row["requires"] for url, row in known.items()
            if isinstance(row.get("requires"), list)}


def agent2providers_entries(
        force: bool = False) -> tuple[list[model.MarketEntry], list[str]]:
    """拉 Agent2Providers 官方目录（CDN 优先，官网接口兜底）。"""
    payload, warnings = _fetch_json(
        [config.PLUGIN_MARKET_AGENT2PROVIDERS_INDEX,
         config.PLUGIN_MARKET_AGENT2PROVIDERS_INDEX_FALLBACK],
        "agent2providers-index", force=force, ttl=6 * 3600, timeout=12.0)
    if not isinstance(payload, dict):
        return [], warnings
    return parse_agent2providers(payload, _wasm_manifests(payload)), warnings

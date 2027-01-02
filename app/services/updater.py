"""应用版本检查与面板内一键更新（参考 ZJPanel 的做法）。

两套部署形态：

- **容器模式**（docker-compose 单容器）：镜像里带 docker CLI + compose 插件，
  compose 挂载 ``/var/run/docker.sock`` 与部署目录（容器内路径 ``/deploy``）。
  更新流程：拉取新镜像 → 把 compose 里的 ``image:`` 原地改成新版本号（保留
  ``.bak`` 备份）→ 用一次性 helper 容器执行 ``docker compose up -d --no-build``
  重建服务；旧容器（本进程）被替换，新容器启动时由 :func:`on_boot` 依据持久化
  在数据目录里的 ``update-state.json`` 判定「更新完成」并展示结果。
- **本机源码模式**：仅支持「检查更新 / 查看更新内容」，不支持面板内一键更新
  （避免猜测用户的启动方式/虚拟环境，给出明确提示由用户 ``git pull`` 后重启）。

更新进度与结果统一落在 ``DATA_DIR/update-state.json``，重启不丢；前端重启期间
轮询公开接口 ``GET /api/update/status`` 直到状态变为 ``done`` 或 ``failed``。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import httpx

from .. import config, version

#: 同步文件/镜像标签校验（只接受 vX.Y.Z 或 X.Y.Z 形式）
_TAG_RE = re.compile(r"^v?(\d+(?:\.\d+){1,3})(?:[-+][0-9A-Za-z.\-]+)?$")
_IMAGE_SAFE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]*$")
_COMPOSE_IMAGE_RE = re.compile(
    r"^(\s*image:\s*)(\S+)(\s*(?:#.*)?(?:\r?\n)?)$")

_API_TIMEOUT = 15.0
_PULL_TIMEOUT = 900
_COMPOSE_TIMEOUT = 600

_state_lock = threading.Lock()
_worker: threading.Thread | None = None
_cache_lock = threading.Lock()
_cache: dict[str, Any] = {"at": 0.0, "url": "", "info": None}


class UpdateError(Exception):
    """更新相关错误（消息可直接展示给用户）。"""


# ---------------------------------------------------------------------------
# 版本号
# ---------------------------------------------------------------------------
def current_version() -> str:
    return version.current_version()


def parse_version(text: str) -> tuple[int, ...] | None:
    m = _TAG_RE.match(str(text or "").strip())
    if not m:
        return None
    parts = [int(x) for x in m.group(1).split(".")]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def normalize_version(text: str) -> str:
    parts = parse_version(text)
    if parts is None:
        return ""
    return ".".join(str(x) for x in parts[:3])


def same_version(a: str, b: str) -> bool:
    pa, pb = parse_version(a), parse_version(b)
    return pa is not None and pa == pb


def is_newer(latest: str, current: str) -> bool:
    """latest 是否严格新于 current；current 非版本号（dev 构建）视为可更新。"""
    lv = parse_version(latest)
    if lv is None:
        return False
    cv = parse_version(current)
    if cv is None:
        return True
    return lv > cv


# ---------------------------------------------------------------------------
# GitHub Release 查询（latest + 介于当前与最新之间的变更记录）
# ---------------------------------------------------------------------------
def _api_get(url: str) -> Any:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "ai-welfare-checkin-updater",
    }
    token = (config.UPDATE_GITHUB_TOKEN or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        with httpx.Client(timeout=_API_TIMEOUT, follow_redirects=False) as client:
            resp = client.get(url, headers=headers)
    except httpx.TimeoutException:
        raise UpdateError("检查更新超时，请稍后重试") from None
    except httpx.HTTPError:
        raise UpdateError("无法连接更新服务（GitHub），请检查网络或代理设置") from None
    if resp.status_code == 404:
        raise UpdateError("仓库尚未发布任何 Release 版本")
    if resp.status_code in (403, 429):
        raise UpdateError(
            "GitHub API 访问受限（可能触发了匿名限流），请稍后再试或配置 UPDATE_GITHUB_TOKEN")
    if resp.status_code != 200:
        raise UpdateError(f"检查更新失败（GitHub 返回 {resp.status_code}）")
    try:
        return resp.json()
    except ValueError:
        raise UpdateError("检查更新失败：返回内容格式异常") from None


def _parse_release(data: Any) -> dict:
    if not isinstance(data, dict):
        raise UpdateError("检查更新失败：Release 数据格式异常")
    tag = str(data.get("tag_name") or "").strip()
    ver = normalize_version(tag)
    if not ver:
        raise UpdateError(f"最新 Release 的标签格式无法识别：{tag or '（空）'}")
    return {
        "tag": tag,
        "version": ver,
        "name": str(data.get("name") or tag),
        "notes": str(data.get("body") or "").strip(),
        "url": str(data.get("html_url") or ""),
        "publishedAt": str(data.get("published_at") or ""),
    }


def _fetch_latest_from_list(base: str) -> dict:
    """从 Releases 列表挑出最新主体正式版（跳过桌面版/插件版等独立发版）。"""
    sep = "&" if "?" in base else "?"
    data = _api_get(f"{base}{sep}per_page=100")
    if not isinstance(data, list):
        raise UpdateError("检查更新失败：Release 列表格式异常")
    for raw in data:
        if not isinstance(raw, dict) or raw.get("draft") or raw.get("prerelease"):
            continue
        tag = str(raw.get("tag_name") or "").strip()
        if parse_version(tag) is None:
            continue
        return _parse_release(raw)
    raise UpdateError("仓库尚未发布任何主体 Release 版本")


def fetch_latest(force: bool = False) -> dict:
    """取最新主体 Release（带内存缓存，失败不缓存）。

    主体版本检查以 ``/releases/latest`` 为首选；但桌面版、插件版等独立发版
    线也会产生 GitHub Release，若某一独立发版被标成 Latest，直接解析会报
    「标签格式无法识别」并让整个主体更新检查失败。此时回退到 Releases 列表，
    只认标签可解析为主体版本号的正式版。
    """
    url = config.UPDATE_URL
    now = time.time()
    with _cache_lock:
        if (not force and _cache["info"] and _cache["url"] == url
                and now - _cache["at"] < config.UPDATE_CHECK_TTL):
            return dict(_cache["info"])
    raw = _api_get(url)
    tag = str(raw.get("tag_name") or "").strip() if isinstance(raw, dict) else ""
    if isinstance(raw, dict) and parse_version(tag) is not None:
        info = _parse_release(raw)
    else:
        try:
            info = _fetch_latest_from_list(_releases_base(url))
        except UpdateError:
            # 列表回退也失败时，把真正导致失败的 Latest 标签原样报给用户
            if isinstance(raw, dict):
                raise UpdateError(
                    f"最新 Release 的标签格式无法识别：{tag or '（空）'}") from None
            raise
    with _cache_lock:
        _cache.update(at=time.time(), url=url, info=dict(info))
    return info


def clear_cache() -> None:
    with _cache_lock:
        _cache.update(at=0.0, url="", info=None)


def _releases_base(latest_url: str) -> str:
    """由 latest 接口推导 releases 列表接口（兼容镜像/自建 API）。"""
    url = latest_url.rstrip("/")
    marker = "/releases"
    idx = url.find(marker)
    if idx >= 0:
        return url[:idx] + marker
    return url


def fetch_changelog(current: str | None = None, latest: dict | None = None) -> list[dict]:
    """当前版本（不含）到最新版本（含）之间的所有 Release，按新→旧排列。"""
    cur = current or current_version()
    info = latest or fetch_latest()
    if not is_newer(info["version"], cur):
        return []
    base = _releases_base(config.UPDATE_URL)
    items: list[dict] = []
    seen: set[str] = set()
    reached_current = False
    try:
        for page in range(1, 6):
            sep = "&" if "?" in base else "?"
            data = _api_get(f"{base}{sep}per_page=30&page={page}")
            if not isinstance(data, list) or not data:
                break
            for raw in data:
                if not isinstance(raw, dict) or raw.get("draft") or raw.get("prerelease"):
                    continue
                tag = str(raw.get("tag_name") or "").strip()
                ver = normalize_version(tag)
                if not ver or ver in seen:
                    continue
                if not is_newer(ver, cur):
                    reached_current = True
                    break
                if parse_version(ver) > parse_version(info["version"]):
                    continue
                seen.add(ver)
                items.append(_parse_release(raw))
            if reached_current or len(data) < 30:
                break
    except UpdateError:
        # 列表接口失败（限流/404 等）时至少把最新一版的内容展示出来
        return [info]
    if not items:
        items = [info]
    return items


# ---------------------------------------------------------------------------
# 运行环境探测（容器 / 本机）
# ---------------------------------------------------------------------------
def in_container() -> bool:
    if Path("/.dockerenv").exists() or Path("/run/.containerenv").exists():
        return True
    try:
        text = Path("/proc/1/cgroup").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    return bool(re.search(r"[0-9a-f]{64}", text))


def _deliverable_compose_candidates() -> list[Path]:
    out: list[Path] = []
    if config.UPDATE_COMPOSE_FILE:
        out.append(Path(config.UPDATE_COMPOSE_FILE))
    out.extend([Path("/deploy/docker-compose.yml"), Path("/deploy/compose.yml"),
                Path("/deploy/compose.yaml")])
    return out


def _run_cmd(cmd: list[str], timeout: int = _COMPOSE_TIMEOUT) -> subprocess.CompletedProcess:
    """执行外部命令（测试可替换）。统一捕获超时/找不到命令为 UpdateError。"""
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise UpdateError(f"找不到命令：{cmd[0]}") from None
    except subprocess.TimeoutExpired:
        raise UpdateError(f"命令执行超时：{' '.join(cmd[:3])} …") from None
    except OSError as exc:
        raise UpdateError(f"命令执行失败：{exc}") from None


def _cmd_tail(proc: subprocess.CompletedProcess) -> str:
    text = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()
    lines = [ln for ln in text.splitlines() if ln.strip()]
    return "；".join(lines[-3:])[:300]


def _docker_preflight() -> str:
    binary = shutil.which("docker")
    if not binary:
        raise UpdateError("当前镜像未包含 docker 客户端，无法在面板内更新（请使用新版镜像）")
    docker_host = os.environ.get("DOCKER_HOST", "").strip()
    if not docker_host and not Path("/var/run/docker.sock").exists():
        raise UpdateError("未挂载 docker.sock，无法在面板内更新（请检查 docker-compose.yml 挂载）")
    proc = _run_cmd([binary, "version", "--format", "{{.Server.Version}}"], timeout=15)
    if proc.returncode != 0:
        detail = _cmd_tail(proc)
        raise UpdateError(f"无法访问 Docker 守护进程：{detail or proc.returncode}")
    return binary


def _inspect_container(binary: str, ref: str) -> dict | None:
    proc = _run_cmd([binary, "inspect", ref], timeout=15)
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return None
    if isinstance(data, list) and data and isinstance(data[0], dict):
        return data[0]
    return None


def _self_inspect(binary: str) -> dict | None:
    """检查自身容器：优先 compose 服务名容器名，再退回 cgroup 里的容器 id。"""
    refs = []
    if config.UPDATE_CONTAINER_NAME:
        refs.append(config.UPDATE_CONTAINER_NAME)
    try:
        cgroup = Path("/proc/self/cgroup").read_text(encoding="utf-8", errors="ignore")
        m = re.search(r"[0-9a-f]{64}", cgroup)
        if m:
            refs.append(m.group(0))
    except OSError:
        pass
    hostname = os.environ.get("HOSTNAME", "").strip()
    if hostname:
        refs.append(hostname)
    for ref in refs:
        info = _inspect_container(binary, ref)
        if info:
            return info
    return None


def _resolve_host_dir(compose_file: Path, binary: str) -> tuple[str, str]:
    """返回（宿主机部署目录, 宿主机 compose 文件路径）。"""
    host_dir = (config.UPDATE_HOST_DEPLOY_DIR or "").strip()
    if not host_dir:
        info = _self_inspect(binary) or {}
        labels = (info.get("Config") or {}).get("Labels") or {}
        host_dir = str(labels.get("com.docker.compose.project.working_dir") or "").strip()
        if not host_dir:
            cfg_files = str(labels.get("com.docker.compose.project.config_files") or "").strip()
            if cfg_files:
                host_dir = str(Path(cfg_files.split(",")[0].strip()).parent)
    if not host_dir:
        raise UpdateError("无法确定宿主机部署目录，请在 docker-compose.yml 为服务设置 UPDATE_HOST_DEPLOY_DIR")
    host_compose = str(Path(host_dir) / compose_file.name)
    return host_dir, host_compose


def container_context() -> dict:
    """探测容器内更新所需的资源；缺任何一项都抛 UpdateError 说明原因。"""
    binary = _docker_preflight()
    compose_file = next((p for p in _deliverable_compose_candidates() if p.is_file()), None)
    if compose_file is None:
        raise UpdateError("容器内未找到 docker-compose.yml（需将部署目录挂载到容器 /deploy）")
    host_dir, host_compose = _resolve_host_dir(compose_file, binary)
    old_info = _self_inspect(binary) or {}
    image_id = str(old_info.get("Image") or "").strip()
    return {
        "mode": "container",
        "docker": binary,
        "compose_file": str(compose_file),
        "host_deploy_dir": host_dir,
        "host_compose_file": host_compose,
        "image_id": image_id,
    }


def detect_environment() -> dict:
    """返回 {mode, can_update, reason}。绝不抛异常，供状态接口直接展示。"""
    if not in_container():
        return {
            "mode": "local", "can_update": False,
            "reason": "当前为本机源码运行，不支持面板一键更新；可先查看更新内容，再 git pull 并重启服务",
        }
    try:
        container_context()
    except UpdateError as exc:
        return {"mode": "container", "can_update": False, "reason": str(exc)}
    return {"mode": "container", "can_update": True, "reason": ""}


# ---------------------------------------------------------------------------
# compose image 行原地改写（容器内通过 bind mount 改宿主机文件）
# ---------------------------------------------------------------------------
def read_compose_image(compose_file: str) -> str:
    try:
        text = Path(compose_file).read_text(encoding="utf-8")
    except OSError:
        return ""
    for line in text.splitlines():
        m = _COMPOSE_IMAGE_RE.match(line + "\n")
        if m and not m.group(2).startswith("${"):
            return m.group(2)
    return ""


def pin_compose_image(compose_file: str, repo: str, new_image: str) -> bool:
    """把 compose 中属于本项目的 image 行原地改成 ``new_image``。

    - 只改第一处匹配 ``<repo>:...`` 的 image 行，且**原地写**（保持 inode，避免
      破坏单文件 bind mount；写临时文件 + rename 会让容器里看到的还是旧内容）。
    - 改动前保留 ``<compose>.bak``，供更新失败回滚。
    返回是否发生了改动；找不到目标行抛 UpdateError。
    """
    if not _IMAGE_SAFE_RE.match(new_image or ""):
        raise UpdateError("新镜像引用格式异常")
    path = Path(compose_file)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise UpdateError(f"读取 compose 文件失败：{exc}") from None
    lines = text.splitlines(keepends=True)
    replaced = False
    changed = False
    for i, line in enumerate(lines):
        raw = line if line.endswith("\n") else line + "\n"
        m = _COMPOSE_IMAGE_RE.match(raw)
        if not m:
            continue
        current = m.group(2)
        if not current.startswith(repo + ":"):
            continue
        replaced = True
        if current != new_image:
            lines[i] = f"{m.group(1)}{new_image}{m.group(3)}"
            if not line.endswith("\n"):
                lines[i] = lines[i].rstrip("\n")
            changed = True
        break
    if not replaced:
        raise UpdateError(f"compose 文件中未找到 image: {repo}:* 行，无法固定版本")
    if changed:
        try:
            Path(str(path) + ".bak").write_text(text, encoding="utf-8")
            with open(path, "w", encoding="utf-8", newline="") as fh:
                fh.write("".join(lines))
        except OSError as exc:
            raise UpdateError(f"写入 compose 文件失败：{exc}") from None
    return changed


def rollback_compose_image(compose_file: str) -> None:
    bak = Path(str(compose_file) + ".bak")
    if not bak.is_file():
        return
    try:
        text = bak.read_text(encoding="utf-8")
        with open(compose_file, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# 状态机（持久化到 DATA_DIR/update-state.json）
# ---------------------------------------------------------------------------
def _state_path() -> Path:
    return Path(config.DATA_DIR) / "update-state.json"


def _default_state() -> dict:
    return {
        "state": "idle", "phase": "", "target": "", "target_version": "",
        "error": "", "started_at": 0, "updated_at": 0, "before_version": "",
    }


def load_state() -> dict:
    state = _default_state()
    try:
        raw = json.loads(_state_path().read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for k in state:
                if k in raw:
                    state[k] = raw[k]
    except (OSError, ValueError):
        pass
    if state["state"] not in ("idle", "running", "done", "failed"):
        state["state"] = "idle"
    return state


def _save_state(state: dict) -> None:
    try:
        path = _state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def status() -> dict:
    """公开状态（/api/update/status）：当前版本 + 持久化更新进度。"""
    out = load_state()
    out["current"] = current_version()
    return out


def on_boot() -> dict:
    """服务启动时收敛上次更新状态：版本已变 = 成功；否则把「更新中」判为失败。"""
    cur = current_version()
    with _state_lock:
        st = load_state()
        changed = False
        prev = st["state"]
        if prev == "running":
            if st.get("target") and same_version(cur, st["target"]):
                st.update(state="done", phase="更新完成", error="")
            else:
                st.update(
                    state="failed", phase="更新失败",
                    error=st.get("error") or f"服务已重启，但当前版本仍为 {cur}，未达到目标 {st.get('target')}")
            changed = True
        elif prev == "done" and st.get("target") and not same_version(cur, st["target"]):
            st.update(state="idle", phase="", error="", target="", target_version="")
            changed = True
        if changed:
            st["updated_at"] = int(time.time())
            _save_state(st)
        st["current"] = cur
        if st["state"] == "done":
            print(f"[更新] 已从 {st.get('before_version') or '旧版本'} 更新到 {cur}")
        elif st["state"] == "failed":
            print(f"[更新] {st.get('error') or '更新失败'}")
        return st


def ack() -> bool:
    """确认本次更新结果（清掉 done/failed 提示）。更新进行中不可确认。"""
    with _state_lock:
        st = load_state()
        if st["state"] == "running":
            return False
        _save_state(_default_state())
        return True


def _set_state(**fields) -> dict:
    with _state_lock:
        st = load_state()
        st.update(fields)
        st["updated_at"] = int(time.time())
        _save_state(st)
        return st


def _fail(message: str) -> None:
    _set_state(state="failed", phase="更新失败", error=message)


def _worker_alive() -> bool:
    return _worker is not None and _worker.is_alive()


def _begin_update(target: str = "", target_version: str = "") -> bool:
    global _worker
    with _state_lock:
        st = load_state()
        if st["state"] == "running" and _worker_alive():
            return False
        if st["state"] == "running" and not _worker_alive():
            # 进程重启后遗留的 running（正常情况下 on_boot 已收敛）
            pass
        now = int(time.time())
        _save_state({
            **_default_state(),
            "state": "running", "phase": "准备更新 …", "target": target,
            "target_version": target_version, "started_at": now,
            "updated_at": now, "before_version": current_version(),
        })
        return True


# ---------------------------------------------------------------------------
# 检查 / 一键更新
# ---------------------------------------------------------------------------
def check_updates(force: bool = False) -> dict:
    info = fetch_latest(force=force)
    cur = current_version()
    env = detect_environment()
    out: dict[str, Any] = {
        "current": cur,
        "latest": info["version"],
        "latestTag": info["tag"],
        "updateAvailable": is_newer(info["version"], cur),
        "releaseName": info["name"],
        "releaseUrl": info["url"],
        "publishedAt": info["publishedAt"],
        "notes": info["notes"],
        "changelog": [],
        "mode": env["mode"],
        "canUpdate": bool(env["can_update"]),
        "reason": env["reason"],
    }
    if out["updateAvailable"]:
        out["changelog"] = fetch_changelog(cur, info)
    return out


def apply_update() -> dict:
    """校验环境并启动后台更新任务，立即返回（更新过程由 /status 轮询跟踪）。"""
    env = detect_environment()
    if not env["can_update"]:
        raise UpdateError(env["reason"] or "当前环境不支持面板内一键更新")
    # 环境探测之后才进入状态机，避免环境不满足时把状态卡在 running
    try:
        ctx = container_context()
    except UpdateError as exc:
        raise UpdateError(str(exc)) from None
    if not _begin_update():
        raise UpdateError("已有更新任务正在进行，请稍候")
    global _worker

    def _runner() -> None:
        try:
            _run_update(ctx)
        except UpdateError as exc:
            _fail(str(exc))
        except Exception as exc:  # noqa: BLE001 - 后台线程兜底，错误必须落状态
            _fail(f"更新失败：{exc}")

    _worker = threading.Thread(target=_runner, daemon=True, name="panel-update")
    _worker.start()
    return {"ok": True, "message": "更新任务已启动"}


def _run_update(ctx: dict) -> None:
    info = fetch_latest(force=True)
    cur = current_version()
    if not is_newer(info["version"], cur):
        _set_state(state="idle", phase="已是最新版本", target="", target_version="",
                   error="", started_at=0)
        return
    tag = info["tag"]
    image = f"{config.UPDATE_IMAGE_REPO}:{tag}"
    docker = ctx["docker"]
    _set_state(phase=f"正在拉取新镜像 {tag} …", target=tag,
               target_version=info["version"])

    proc = _run_cmd([docker, "pull", image], timeout=_PULL_TIMEOUT)
    if proc.returncode != 0:
        raise UpdateError(f"拉取镜像失败：{_cmd_tail(proc) or proc.returncode}")

    _set_state(phase="正在固定 compose 中的镜像版本 …")
    compose_file = ctx["compose_file"]
    old_image = read_compose_image(compose_file)
    changed = pin_compose_image(compose_file, config.UPDATE_IMAGE_REPO, image)
    recreated = False
    try:
        # 只清理 :latest 悬空标签，不删旧版本镜像：重建容器要用它作 carrier，
        # 也便于更新失败时手动回滚。
        latest_ref = f"{config.UPDATE_IMAGE_REPO}:latest"
        if image != latest_ref:
            _run_cmd([docker, "rmi", "-f", latest_ref], timeout=120)

        _set_state(phase="正在重建容器，服务即将重启 …")
        carrier = ctx.get("image_id") or old_image
        if not carrier:
            raise UpdateError("无法确定当前容器所用镜像，无法启动重建容器")
        host_dir = ctx["host_deploy_dir"]
        host_compose = ctx["host_compose_file"]
        argv = [
            docker, "run", "--rm",
            "--entrypoint", "docker",
            "-v", "/var/run/docker.sock:/var/run/docker.sock",
            "-v", f"{host_dir}:{host_dir}",
            "-w", host_dir,
            carrier,
            "compose", "-f", host_compose,
            "up", "-d", "--remove-orphans", "--no-build",
        ]
        proc2 = _run_cmd(argv, timeout=_COMPOSE_TIMEOUT)
        if proc2.returncode != 0:
            raise UpdateError(f"重建容器失败：{_cmd_tail(proc2) or proc2.returncode}")
        recreated = True
        # 正常情况下本进程会随旧容器被停止而终止；若还活着说明重建可能没替换成功，
        # 给新容器一点启动时间后再核对版本。
        time.sleep(8)
        if same_version(current_version(), info["version"]):
            _set_state(state="done", phase="更新完成", error="")
            return
        _set_state(phase="已触发容器重建，等待新版本接管 …")
        time.sleep(20)
        if not same_version(current_version(), info["version"]):
            raise UpdateError("已执行重建但服务仍运行旧版本，请查看 docker compose 日志")
    except Exception:
        # 重建命令已成功执行时不回滚 compose：新容器可能正在启动，回滚反而会让
        # 下次拉取/重建退回旧版本；只有重建尚未成功时才恢复原 compose。
        if changed and not recreated:
            rollback_compose_image(compose_file)
        raise
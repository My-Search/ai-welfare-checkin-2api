"""平台客户端公共工具：HTTP 封装 + 凭证基类。

移植自 auto-checkin-master/checkin.py，行为保持一致。
"""
import base64
import hashlib
import json
import threading
import time
import urllib.error
import urllib.request

from .. import config

# 直连 opener：忽略系统/IE 代理设置。
# 平台域名（codebuddy.cn / trae.cn / api.trae.com.cn）均为国内直连可达；
# 若系统代理（如 Clash 127.0.0.1:7890）已开启但代理进程掉线，urllib 默认
# 会走代理并报 10061「目标计算机积极拒绝」，这里强制直连避免该问题。
# 如确需经代理访问平台，可设环境变量 CHECKIN_FORCE_PROXY=http://127.0.0.1:7890
_direct_opener: urllib.request.OpenerDirector | None = None
_env_proxy_opener: urllib.request.OpenerDirector | None = None


def _get_opener() -> urllib.request.OpenerDirector:
    global _direct_opener
    if _direct_opener is None:
        import os
        forced = os.environ.get("CHECKIN_FORCE_PROXY", "").strip()
        if forced:
            handler = urllib.request.ProxyHandler({
                "http": forced, "https": forced,
            })
        else:
            handler = urllib.request.ProxyHandler({})  # 空 = 直连
        _direct_opener = urllib.request.build_opener(handler)
    return _direct_opener


def _get_env_proxy_opener() -> urllib.request.OpenerDirector:
    """使用系统/环境代理（HTTP_PROXY / HTTPS_PROXY）的 opener。

    少数上游（如 AutoClaw 国际站）在当前网络下直连会被边缘风控返回 405，
    走环境代理才正常；需要时由调用方显式选择，不影响默认直连行为。
    """
    global _env_proxy_opener
    if _env_proxy_opener is None:
        _env_proxy_opener = urllib.request.build_opener()
    return _env_proxy_opener


class PlatformError(Exception):
    """平台接口调用失败。"""


# 同一账号的刷新互斥：额度刷新 / 反代 / 签到 / 保活可能同时拿同一份 refreshToken
# 去换新。上游普遍是轮换语义（旧 refreshToken 换完即作废），并发刷新会互相顶掉，
# 后到的写入还会覆盖先到的新凭证。这里按账号串行化刷新。
_refresh_locks: dict[str, threading.Lock] = {}
_refresh_locks_guard = threading.Lock()


def refresh_lock(key: str) -> threading.Lock:
    with _refresh_locks_guard:
        lock = _refresh_locks.get(key)
        if lock is None:
            # RLock：同一线程内 ensure_token → 刷新回调可能再次进入（可重入）。
            lock = _refresh_locks[key] = threading.RLock()
        return lock


# 一次性 refreshToken 的「继任者」缓存。
#
# 上游是轮换语义：旧 refreshToken 换过一次就永久作废。如果换回来的新凭证
# **没能落库**（Windows 上库文件被别的程序占用、写盘失败），或本进程读到的
# 还是旧凭证，下一次刷新就会拿已作废的 token 再换一次 → ``invalid_grant``
# → 账号被登出。这里把「花掉的 token → 换回来的凭证」在进程内记住 30 天，
# 后来的请求直接接班、不再重复花同一个 token（对齐 magpie minimax 0.2.10
# 的 ``KEEP_RENEWED_MS``）。
_ROTATIONS: dict[str, tuple[dict, float]] = {}
_ROTATIONS_LOCK = threading.Lock()
_ROTATIONS_MAX = 512
ROTATION_TTL = 30 * 24 * 3600


def remember_rotation(key: str, credentials: dict, ttl: float | None = None) -> None:
    """记住某个**已被花掉**的 refreshToken 换回来的凭证。"""
    if not key:
        return
    now = time.time()
    ttl = ROTATION_TTL if ttl is None else float(ttl)
    with _ROTATIONS_LOCK:
        _ROTATIONS[key] = (dict(credentials), now + ttl)
        if len(_ROTATIONS) > _ROTATIONS_MAX:
            for k, (_, exp) in sorted(_ROTATIONS.items(), key=lambda kv: kv[1][1])[:64]:
                _ROTATIONS.pop(k, None)
        for k in [k for k, (_, exp) in _ROTATIONS.items() if exp <= now]:
            _ROTATIONS.pop(k, None)


def recall_rotation(key: str) -> dict | None:
    """取某个 refreshToken 换回来的凭证（过期返回 None）。"""
    if not key:
        return None
    now = time.time()
    with _ROTATIONS_LOCK:
        hit = _ROTATIONS.get(key)
        if hit is None:
            return None
        if hit[1] <= now:
            _ROTATIONS.pop(key, None)
            return None
        return dict(hit[0])


def forget_rotation(key: str) -> None:
    """凭证被明确拒绝时丢掉继任者，避免拿同一份死凭证反复接班。"""
    if not key:
        return
    with _ROTATIONS_LOCK:
        _ROTATIONS.pop(key, None)


def credential_fingerprint(credentials) -> str:
    """凭证指纹：``accessToken|refreshToken`` 的短哈希。

    写进「登录已失效」快照，保活巡检据此判断「当前凭证是否还是当初被拒的那份」：
    指纹变了（其它路径刚换过新凭证）就重新评估，避免一次瞬时 401 把账号钉死。
    """
    if isinstance(credentials, str):
        try:
            data = json.loads(credentials or "{}")
        except (ValueError, TypeError):
            data = {}
    elif isinstance(credentials, dict):
        data = credentials
    else:
        data = {}
    # 没有标准 token 字段的凭证（自定义提供商 apiKey、插件私有结构）：
    # 只哈希两个空串会得到所有账号相同的常量，等于指纹失效。改按整份
    # 凭证的规范化 JSON 哈希；插件平台另有更精确的钩子（见 PlatformSpec）。
    if not data.get("accessToken") and not data.get("refreshToken"):
        raw = json.dumps(data, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"))
    else:
        raw = f"{data.get('accessToken') or ''}|{data.get('refreshToken') or ''}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def http_request(method: str, url: str, headers: dict, body: dict | bytes | None = None,
                 timeout: int = 30, include_status: bool = False,
                 use_env_proxy: bool = False) -> dict:
    """极简 urllib 封装，统一返回 dict。网络失败抛 PlatformError。

    ``body`` 支持 dict（自动 JSON 序列化）或 bytes（用于需要按字节签名的载荷——
    签名覆盖的载荷哈希必须与实际发出的字节一致）。

    ``include_status=True`` 时**成功响应也带** ``_status``。默认关闭是为了不改变
    既有调用方语义（很多地方用「有 _status 且非 200」判错误）；需要区分 2xx
    具体状态（如 OAuth 轮询的 202 = 用户还没登完）的调用方显式打开。

    ``use_env_proxy=True`` 改走系统/环境代理（默认直连，忽略系统代理）。
    """
    data = None
    hdrs = dict(headers)
    # 统一兜底 UA：部分上游（AutoClaw 国际版的阿里云边缘）会拦截
    # python-httpx / Python-urllib 这类库默认 UA，直接回 405。调用方显式设置的
    # UA（WorkBuddy / Trae / Qoder / ZCode）保持不变。
    if not any(str(k).lower() == "user-agent" for k in hdrs):
        hdrs["User-Agent"] = config.UPSTREAM_USER_AGENT
    if isinstance(body, (bytes, bytearray)):
        data = bytes(body)
        hdrs.setdefault("Content-Type", "application/json")
        hdrs.setdefault("Content-Length", str(len(data)))
    elif body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
        hdrs.setdefault("Content-Length", str(len(data)))

    req = urllib.request.Request(url, data=data, method=method)
    for k, v in hdrs.items():
        req.add_header(k, v)

    try:
        opener = _get_env_proxy_opener() if use_env_proxy else _get_opener()
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                result = json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                return {"_raw": raw, "_status": resp.status}
            if include_status:
                if isinstance(result, dict):
                    result.setdefault("_status", resp.status)
                    return result
                return {"_data": result, "_status": resp.status}
            return result
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace") if e.fp else ""
        try:
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            body = {"_raw": raw}
        if not isinstance(body, dict):
            body = {"_data": body}
        # 关键：非 2xx 时**始终**带上 _status。上游错误体多为合法 JSON
        # （如 Qoder 401 {"code":"TOKEN_EXPIRE",...}），此前直接返回解析结果
        # 会丢掉 HTTP 状态，调用方（qoder/workbuddy/trae 的鉴权判定、
        # credit_parse/quota_service 的失效判定）会把它当成正常业务响应，
        # 表现为「活动列表格式异常」这类误报而不是「登录已失效」。
        body["_status"] = e.code
        # 重定向（301/302/303/307/308）时把 Location 带出去：urllib 不会自动
        # 跟随 POST 的 307/308（会抛 HTTPError），调用方需要自己重发。
        location = e.headers.get("Location") if e.headers else None
        if location:
            body["_location"] = location
        return body
    except urllib.error.URLError as e:
        raise PlatformError(f"网络请求失败: {e.reason}") from e
    except Exception as e:
        raise PlatformError(f"网络请求失败: {e}") from e


def user_id_from_jwt(token: str) -> str:
    """从 Cloud-IDE-JWT payload.data.id 提取用户 ID。"""
    if not token or "." not in token:
        return ""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        obj = json.loads(base64.urlsafe_b64decode(payload))
        data = obj.get("data") if isinstance(obj, dict) else None
        uid = ""
        if isinstance(data, dict):
            uid = data.get("id") or data.get("UserID") or ""
        if not uid and isinstance(obj, dict):
            uid = obj.get("UserID") or obj.get("userId") or ""
        return str(uid) if uid else ""
    except Exception:
        return ""


class BaseClient:
    """平台客户端基类：管理 token 刷新与凭证读写。"""

    platform = "base"
    display_name = "Base"

    #: 账号 ID：由 checkin_service.make_client 注入，用于同账号刷新互斥。
    account_id = ""
    #: 临期窗口（秒）；None = ``config.REFRESH_MARGIN``。AutoClaw 的 accessToken
    #: 只有 24 小时寿命，套用 24 小时全局窗口等于「签发即临期」，必须按平台收窄。
    refresh_margin = None
    #: 强制刷新间隔（秒）：>0 时即使未临期也轮换一次，保持 refreshToken 活跃。
    #: 只在低频保活巡检（``refresh_due``）里生效，不能进 ``needs_refresh``，
    #: 否则退化成每个请求都刷。
    forced_refresh_seconds = 0
    #: 由 make_client 注入：从库里重读同一账号的最新凭证（并发刷新单飞用）。
    reload = None

    def __init__(self, credentials: dict, on_credentials_change=None):
        self.cred = dict(credentials)
        self.on_credentials_change = on_credentials_change  # 回调：凭证被刷新时持久化

    # 子类实现 ---------------------------------------------------------------
    def refresh(self) -> bool:  # pragma: no cover - 抽象
        raise NotImplementedError

    def run_checkin(self) -> dict:  # pragma: no cover - 抽象
        raise NotImplementedError

    def run_claim(self) -> dict:
        """领取活动福利。默认等同签到；插件平台覆盖成自己的 claim 钩子。"""
        return self.run_checkin()

    def query_credits_only(self) -> str:
        return ""

    def probe(self) -> dict:
        """保存前测活：凭证是否可用。失败抛 :class:`PlatformError`。

        默认只做「确保 token 可用」——不额外打上游：对 OAuth 平台，登录
        流程已经验过身份；对粘贴平台，子类应覆盖本方法做一次最便宜的鉴权
        请求（余额 / 用户信息），把拼错、过期、缺关键键挡在入库之前。
        成功返回可入库的凭证（可能含刷新后的新 token）。
        """
        if not self.ensure_token():
            raise PlatformError("登录态已失效，请重新登录")
        return self.to_cred()

    def primary_token(self) -> str:
        """反代/需鉴权场景用的主 token。

        默认取 ``accessToken``；各平台可覆盖（如 Qoder 用 deviceToken）。
        """
        return str(self.cred.get("accessToken") or "")

    # 公共 -------------------------------------------------------------------
    @property
    def expires_at(self) -> float:
        return float(self.cred.get("expiresAt", 0) or 0)

    @property
    def refresh_margin_seconds(self) -> float:
        margin = self.refresh_margin
        return float(config.REFRESH_MARGIN if margin is None else margin)

    def needs_refresh(self) -> bool:
        return self.expires_at - time.time() < self.refresh_margin_seconds

    def _issued_at(self) -> float:
        """accessToken 的签发时刻（Unix 秒），未知返回 0。"""
        try:
            return float(self.cred.get("issuedAt") or 0)
        except (TypeError, ValueError):
            return 0.0

    def refresh_due(self) -> bool:
        """保活巡检用：临期，或超过强制刷新间隔（保持 refreshToken 活跃）。"""
        if self.needs_refresh():
            return True
        interval = float(self.forced_refresh_seconds or 0)
        if interval <= 0:
            return False
        issued = self._issued_at()
        return issued > 0 and time.time() - issued >= interval

    def reload_credentials(self) -> bool:
        """从数据库重读最新凭证；有变化返回 True。

        等刷新锁期间，另一个线程/进程可能已经轮换过 token。重读后再判定，
        避免拿着已被取代的 refreshToken 再刷一次。
        """
        if not self.reload:
            return False
        try:
            return bool(self.reload(self))
        except Exception:
            return False

    def token_dead(self) -> bool:
        """token 已过期且刷新被明确拒绝。"""
        return self.cred.get("_refresh_rejected") and self.expires_at <= time.time()

    @property
    def access_expired(self) -> bool:
        """accessToken 是否已经过期。

        到期时间未知（``expiresAt`` 为 0，如 ZCode 的 JWT 口径）返回 False：
        未知不等于过期，不能拿它去判「账号失效」。
        """
        exp = self.expires_at
        return exp > 0 and exp <= time.time()

    def ensure_token(self) -> bool:
        """确保 accessToken 可用：临期则刷新并持久化。

        返回 True 表示 token 可用（可能刚刷新）；False 表示刷新被明确拒绝
        且 token 已过期，需要重新登录。额度/反代等只读场景使用。

        两层保护（任何平台通用）：
        - **继任者缓存**：refreshToken 轮换后若落库失败，下一请求会读到被花掉
          的旧 token；这里按「平台 + 账号 + 凭证指纹」记住它换回来的那份，
          直接接班，绝不再花第二次。
        - **落库失败不炸请求**：``_persist`` 抛异常（库被占用/写盘失败）只记日志，
          本次请求仍用内存里的新凭证；缓存负责让后续请求接力。
        """
        if not self.needs_refresh():
            return True
        with refresh_lock(self.account_id or f"client:{id(self)}"):
            self.reload_credentials()
            if not self.needs_refresh():
                return True
            if self.refresh_with_cache():
                self._persist_safely()
                return True
            # 刷新失败：未过期仍可继续用旧 token，已过期且被拒绝则不可用
            return not self.token_dead()

    def refresh_with_cache(self) -> bool:
        """带继任者缓存的刷新（刷新锁外不要直接调用 ``refresh()``）。

        ``refresh()`` 自身会花掉当前 refreshToken。上一次刷新成功但落库失败时，
        库里/内存里还是那份被花掉的 token，直接再刷就是第二次消费 → 平台回
        「refresh token 已被使用」→ 账号被登出。所有主动刷新入口（``ensure_token``、
        保活巡检）都必须走这里：先查继任者缓存，命中就接班，不命中才真刷。

        调用方负责持 ``refresh_lock`` 与落库（``_persist_safely``）。
        """
        key = self.rotation_key()
        cached = recall_rotation(key)
        if cached is not None:
            self._adopt_rotation(cached)
            return True
        if self.refresh():
            remember_rotation(key, self.to_cred())
            return True
        return False

    def refresh_now(self) -> bool:
        """强制刷新一次，不等到期——上游已经用 401 拒绝过当前 token 时用。

        ``needs_refresh()`` 只看 ``expiresAt``（可能为 0 = 未知，或与上游有时钟
        偏差），所以「被拒」不等于「临期」。这条路径必须与 ``ensure_token`` 共用
        同一套保护，否则会绕开单飞锁与继任者缓存，重复消费一次性 refreshToken：

        - 先持账号刷新锁，再重读库里的最新凭证：别的线程/进程刚换过 token 时
          直接接班，不再花一次；
        - 没换过才真刷，刷新结果进继任者缓存并落库（落库失败只记日志）。
        """
        with refresh_lock(self.account_id or f"client:{id(self)}"):
            before = self.primary_token()
            self.reload_credentials()
            if self.primary_token() and self.primary_token() != before:
                return True
            if self.refresh_with_cache():
                self._persist_safely()
                return True
            return False

    def rotation_key(self) -> str:
        """当前凭证（即将被花掉的那份）的继任者缓存键。"""
        return (f"{self.platform}:{self.account_id or 'anon'}:"
                f"{credential_fingerprint(self.cred)}")

    def _adopt_rotation(self, got: dict) -> None:
        """接班：用继任者凭证替换内存凭证，保留 ``_`` 开头的运行时标记。"""
        keep = {k: v for k, v in self.cred.items() if k.startswith("_")}
        self.cred.clear()
        self.cred.update(got)
        self.cred.update(keep)
        self.cred["_refresh_rejected"] = False

    def _persist_safely(self) -> None:
        """落库失败只记日志：凭据已在内存生效，缓存负责后续接力。

        写盘偶发失败（库被短暂占用、杀软锁文件）先做两次短退避重试再认输：
        落库晚成功一次，就能省掉一次「靠继任者缓存接力」的机会成本。
        """
        last: Exception | None = None
        for attempt in range(3):
            try:
                self._persist()
                return
            except Exception as exc:  # noqa: BLE001 - 写盘失败不该炸掉在途请求
                last = exc
                if attempt < 2:
                    time.sleep(0.2 * (attempt + 1))
        print(f"[token] 凭证落库失败（{type(last).__name__}: {last}），"
              "本次沿用内存凭证，后续由继任者缓存接力", flush=True)

    def mark_refresh_rejected(self, val: bool = True) -> None:
        """只记在内存，**不落库**。

        刷新被拒时客户端里仍是旧凭证；落库会把这份旧凭证原样写回，覆盖掉
        其它线程刚轮换成功的新 accessToken/refreshToken。失效状态由调用方
        写入额度快照（见 scheduler._mark_account_expired）。
        """
        self.cred["_refresh_rejected"] = val

    def _persist(self) -> None:
        if self.on_credentials_change:
            self.on_credentials_change(self.to_cred())

    def to_cred(self) -> dict:
        out = {k: v for k, v in self.cred.items() if not k.startswith("_")}
        return out

    @staticmethod
    def _fmt_ts(ts: float) -> str:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def creds_of(account_or_cred) -> dict:
    """账号 dict / 凭证 JSON 串 → 凭证 dict（异常返回空 dict）。"""
    import json
    if isinstance(account_or_cred, dict):
        cred = account_or_cred.get("credentials")
        if cred is None:
            return account_or_cred
        try:
            parsed = json.loads(cred) if isinstance(cred, str) else cred
            return parsed if isinstance(parsed, dict) else {}
        except (ValueError, TypeError):
            return {}
    try:
        parsed = json.loads(str(account_or_cred or "{}"))
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        return {}


def mask_secret(token: str) -> str:
    """日志/展示用：token 只显示前缀（原 qoder_client.mask_token，公共工具上提）。"""
    token = token or ""
    if len(token) <= 12:
        return token
    return f"{token[:10]}…{token[-4:]}"

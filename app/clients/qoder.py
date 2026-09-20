"""Qoder 平台客户端 + 设备码（PKCE）授权。

Qoder 有两代协议（见 QoderGateway docs/qoder-protocol-research.md）：老版走
`center.qoder.sh` + COSY 签名（自定义 base64 编码 + RSA/AES 会话），新版走
`api2-v2.qoder.sh/model/v1/chat/completions` —— **本身即 OpenAI 兼容接口，
只需 `Authorization: Bearer <dt->`，无任何签名**。本项目取新版协议，因此这个
客户端只承担「拿 token + 续 token + 查额度」，推理协议的适配在
`services/proxy/qoder_chat.py`。

凭证（accounts.credentials）：
    {uid, accessToken: "dt-…", refreshToken: "drt-…", expiresAt: <epoch 秒>,
     name, email}

- accessToken（`dt-`）约 30 天有效，用 refreshToken（`drt-`）到
  `deviceToken/refresh` 续期；PAT 兑换出的 `jrt-` 走 `jobToken/refresh`。
- 额度：`GET /api/v2/quota/usage`（Bearer），返回含 `isQuotaExceeded` 与
  `userQuota.remaining/total`。
- Qoder 没有「每日签到」这种领取动作，`run_checkin` 退化为**保活**：临期续
  token + 查一次额度，让定时任务仍能维持账号可用并更新快照。

参考：QoderGateway src/qoder2api/{bridge,tokens,auth}.py、
qoder-proxy clean/models.js。
"""
import base64
import hashlib
import secrets
import time
import urllib.parse
import uuid

from .base import BaseClient, PlatformError, http_request
from .credit_parse import parse_ts
from . import qoder_cosy  # COSY signature for /algo/* endpoints (model list)

OPENAPI_BASE = "https://openapi.qoder.sh"
# 推理（新版协议）与鉴权不同主机
CHAT_BASE = "https://api2-v2.qoder.sh"
CHAT_URL = f"{CHAT_BASE}/model/v1/chat/completions"
# 授权页与 client_id 取自 QoderGateway 实测可用的 device flow
DEVICE_AUTH_URL = "https://qoder.com/device/selectAccounts"
CLIENT_ID = "e883ade2-e6e3-4d6d-adf7-f92ceff5fdcb"

UA = "qoder/1.1.16"
API3_BASE = "https://api3.qoder.sh"  # COSY signed endpoints (model list)

# PKCE verifier 合法字符集（qoderclicn bundle 解出的 66 字符集）
_VERIFIER_ALPHABET = ("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
                      "0123456789-._~")
_VERIFIER_LEN = 64

# token 剩余有效期少于此值即用 refreshToken 续期（BaseClient.ensure_token 用）
REFRESH_MARGIN_OVERRIDE = 12 * 3600


def _json_headers(token: str = "") -> dict:
    headers = {
        "User-Agent": UA,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


# ---------------------------------------------------------------------------
# PKCE device flow
# ---------------------------------------------------------------------------
def new_pkce() -> tuple[str, str, str]:
    """生成 (verifier, challenge, nonce)。

    challenge = BASE64URL(SHA256(verifier))（无 padding），服务端在 poll 时
    校验 SHA256(verifier)==challenge，所以 verifier 只能留在本机/库里。
    """
    rnd = secrets.SystemRandom()
    verifier = "".join(rnd.choice(_VERIFIER_ALPHABET) for _ in range(_VERIFIER_LEN))
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge, str(uuid.uuid4())


def build_authorize_url(challenge: str, nonce: str,
                        machine_id: str = "") -> str:
    """构造浏览器授权 URL：用户登录 → 选账号 → 同意，服务端绑定 challenge↔nonce。

    URL 里只给 challenge（SHA256 承诺值）；verifier 是秘密，留在 poll 阶段提交。
    """
    params = {
        "challenge": challenge,
        "challenge_method": "S256",
        "nonce": nonce,
        "client_id": CLIENT_ID,
        "machine_id": machine_id or str(uuid.uuid4()),
    }
    return f"{DEVICE_AUTH_URL}?{urllib.parse.urlencode(params)}"


def poll_device_token(verifier: str, nonce: str) -> dict:
    """轮询授权结果。

    状态码语义（对齐 CLI 实现，**404 是「等待用户授权」而非错误**）：
    - ``pending``  404，用户尚未完成授权，调用方继续轮询
    - ``done``     200 且返回 token，携带 credentials
    - ``failed``   其它非 2xx / 响应无 token
    """
    params = urllib.parse.urlencode({"nonce": nonce, "verifier": verifier,
                                     "challenge_method": "S256"})
    try:
        resp = http_request("GET", f"{OPENAPI_BASE}/api/v1/deviceToken/poll?{params}",
                            {"User-Agent": UA, "Accept": "application/json"})
    except PlatformError as e:
        # 网络抖动按「等待中」处理，避免用户授权过程中被判定失败
        return {"status": "pending", "error": str(e)}

    status = resp.get("_status")
    if status == 404:
        return {"status": "pending"}
    if status and status >= 400:
        return {"status": "failed",
                "error": f"HTTP {status}: {str(resp.get('_raw') or '')[:200]}"}

    token = str(resp.get("token") or "")
    if not token:
        return {"status": "pending" if not status else "failed",
                "error": "响应中没有 token"}

    expires_at = parse_ts(resp.get("expires_at")) or (time.time() + 30 * 86400)
    uid = str(resp.get("user_id") or "")
    credentials = {
        "uid": uid,
        "accessToken": token,
        "refreshToken": str(resp.get("refresh_token") or ""),
        "expiresAt": expires_at,
    }
    # poll 响应里只有 user_id 没有展示名；补齐邮箱便于前端命名账号
    info = get_userinfo(token)
    uid = uid or str(info.get("id") or "")
    credentials["uid"] = uid
    credentials["name"] = str(info.get("name") or resp.get("name") or "")
    credentials["email"] = str(info.get("email") or "")
    return {"status": "done", "uid": uid, "credentials": credentials,
            "name": credentials["name"]}


def get_userinfo(token: str) -> dict:
    """取账号展示信息（uid/name/email），失败返回空 dict（仅用于命名，不影响可用性）。"""
    try:
        resp = http_request("GET", f"{OPENAPI_BASE}/api/v1/userinfo",
                            _json_headers(token))
    except PlatformError:
        return {}
    return resp if isinstance(resp, dict) else {}


# ---------------------------------------------------------------------------
# 客户端
# ---------------------------------------------------------------------------
class QoderClient(BaseClient):
    platform = "qoder"
    display_name = "Qoder"

    def refresh(self) -> bool:
        """用 refreshToken 续期 accessToken 并回写凭证。

        `drt-` → deviceToken/refresh（字段 device_token），
        `jrt-` → jobToken/refresh（字段 token）。
        """
        rt = str(self.cred.get("refreshToken") or "")
        if not rt:
            return False
        if rt.startswith("jrt-"):
            url, token_key = f"{OPENAPI_BASE}/api/v1/jobToken/refresh", "token"
        else:
            url, token_key = f"{OPENAPI_BASE}/api/v1/deviceToken/refresh", "device_token"

        try:
            resp = http_request("POST", url, _json_headers(),
                                {"refresh_token": rt})
        except PlatformError:
            return False

        new_access = str(resp.get(token_key) or resp.get("token") or "").strip()
        if not new_access:
            # 明确被拒（refresh_token 失效）才打标记；网络类失败留待下轮重试
            if resp.get("_status") in (400, 401, 403):
                self.mark_refresh_rejected(True)
            return False

        self.cred["accessToken"] = new_access
        self.cred["refreshToken"] = str(resp.get("refresh_token") or rt)
        self.cred["expiresAt"] = (parse_ts(resp.get("expires_at"))
                                 or time.time() + 30 * 86400)
        self.cred["_refresh_rejected"] = False
        return True

    def needs_refresh(self) -> bool:
        return self.expires_at - time.time() < REFRESH_MARGIN_OVERRIDE

    # --- 额度 ---------------------------------------------------------------
    def query_credits_detail(self) -> dict:
        return http_request("GET", f"{OPENAPI_BASE}/api/v2/quota/usage",
                            _json_headers(self.cred.get("accessToken", "")))

    def query_credits(self) -> dict:
        return self.query_credits_detail()

    def query_credits_only(self) -> str:
        from .credit_parse import parse
        try:
            res = parse("qoder", self.query_credits_detail())
        except PlatformError:
            return ""
        return f"当前额度: {res['remaining']}" if res.get("ok") else ""


    # --- 模型清单（COSY 签名，api3） -------------------------------------------
    def fetch_models(self) -> list[dict]:
        """从 api3 获取可用模型列表（scene=app 默认场景）。

        返回 [{id, name, context_length}]；空列表表示失败或账号不可用。
        """
        creds = dict(self.cred)
        machine = creds.get("machine", None)
        if not machine:
            mid, mtoken, mtype = qoder_cosy.new_machine()
            creds["machine"] = {"id": mid, "token": mtoken, "type": mtype}
            if self.on_credentials_change: self.on_credentials_change(dict(creds))
        else:
            mid, mtoken, mtype = machine["id"], machine["token"], machine["type"]
        identity = {
            "name": creds.get("name", ""),
            "uid": creds.get("uid", ""),
            "user_type": creds.get("user_type", "personal_standard"),
            "accessToken": creds.get("accessToken", ""),
            "refreshToken": creds.get("refreshToken", ""),
        }
        session = qoder_cosy.new_session(identity, mid, mtoken, mtype)
        url = f"{API3_BASE}/algo/api/v2/model/list?scene=app"
        headers = qoder_cosy.signed_headers(session, url, body="", accept="application/json")
        import httpx
        try:
            resp = httpx.get(url, headers=headers, timeout=15)
            data = resp.json()
        except Exception:
            return []
        scene = data.get("app") or data.get("chat") or []
        return [
            {"id": m["key"], "name": m.get("display_name", m["key"]),
             "context_length": m.get("max_input_tokens")}
            for m in scene if m.get("enable")
        ]

    # --- 保活（Qoder 无签到动作） -------------------------------------------
    def run_checkin(self) -> dict:
        result = {"platform": "qoder", "uid": self.cred.get("uid", "")}

        if self.needs_refresh():
            if not self.refresh():
                if self.token_dead():
                    result.update(ok=False, status="登录已失效，请重新授权")
                    return result
            else:
                self._persist()

        try:
            quota = self.query_credits_detail()
        except PlatformError as e:
            result.update(ok=False, status=f"额度查询失败: {e}", credits="")
            return result

        if quota.get("_status") in (401, 403):
            result.update(ok=False, status="登录已失效，请重新授权", credits="")
            return result

        from .credit_parse import parse
        parsed = parse("qoder", quota)
        if parsed.get("ok"):
            remaining = parsed["remaining"]
            exceeded = bool(quota.get("isQuotaExceeded")) or remaining <= 0
            result.update(
                ok=not exceeded,
                status=("保活正常" if not exceeded else "额度已用尽（无签到动作）"),
                credits=f"当前额度: {remaining}",
            )
        else:
            result.update(ok=False, status=f"额度接口异常: {parsed.get('error')}",
                          credits="")
        return result

    def to_cred(self) -> dict:
        return {
            "uid": self.cred.get("uid", ""),
            "accessToken": self.cred.get("accessToken", ""),
            "refreshToken": self.cred.get("refreshToken", ""),
            "expiresAt": self.cred.get("expiresAt", 0),
            "name": self.cred.get("name", ""),
            "email": self.cred.get("email", ""),
        }

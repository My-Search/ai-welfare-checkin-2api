"""Qoder cosy 签名 HTTP 请求（同步，供客户端/额度/模型清单使用）。

移植自 qoder2api（https://github.com/Zhengyuuuui/qoder2api，
本地副本 ``三方项目参考/qoder2api/``）的 ``internal/bridge/client.go`` ``BearerClient``：
- 每次请求构造签名头（cosy-date / signature / authorization=Bearer COSY...）；
- body 为自定义 base64 ``Encode`` 后的字符串（GET 时为空串参与签名）；
- GET 用于模型清单等只读接口，POST 用于 PAT 交换等。

反代（流式聊天）走 httpx 异步实现，见 ``app/services/proxy/qoder_chat.py``；
本模块只服务同步上下文（与 clients/base.http_request 同层）。
"""
import json
import urllib.error
import urllib.request

from . import cosy, fingerprint
from .region import COSY_CLIENT_TYPE, MODEL_LIST_URL

# 直连 opener（忽略系统代理），与 clients/base 的策略一致
_opener: urllib.request.OpenerDirector | None = None


def _get_opener() -> urllib.request.OpenerDirector:
    global _opener
    if _opener is None:
        import os
        forced = os.environ.get("CHECKIN_FORCE_PROXY", "").strip()
        handler = (urllib.request.ProxyHandler({"http": forced, "https": forced})
                   if forced else urllib.request.ProxyHandler({}))
        _opener = urllib.request.build_opener(handler)
    return _opener


class CosyError(Exception):
    """cosy 请求失败（网络/非 200）。"""

    def __init__(self, message: str, status: int = 0, body: str = ""):
        self.status = status
        self.body = body
        super().__init__(message)


def build_session(identity: cosy.AuthIdentity, uid: str, credential: str = ""):
    """按 uid（缺失退回凭证）派生稳定指纹并建立 cosy 会话。"""
    dev = fingerprint.derive_device(uid, credential)
    return cosy.Session(identity, dev["machine_id"], dev["machine_token"],
                        dev["machine_type"])


def build_headers(session: cosy.Session, path_sig: str, body: str,
                  accept: str = "application/json",
                  extra: dict | None = None) -> dict:
    """构造 cosy 签名请求头。"""
    payload_b64 = session.build_payload_b64()
    date = str(cosy.unix_sec())
    sig = cosy.sign_request(payload_b64, session.cosy_key, date, body, path_sig)
    bearer = session.compose_bearer(payload_b64, sig)
    h = {
        "cosy-data-policy": "agree",
        "content-type": "application/json",
        "cosy-machinetype": session.machine_type,
        "cosy-clienttype": COSY_CLIENT_TYPE,
        "cosy-date": date,
        "cosy-user": session.identity.uid,
        "cosy-key": session.cosy_key,
        "cache-control": "no-cache",
        "accept": accept,
        "authorization": bearer,
        "cosy-version": cosy.COSY_VERSION,
        "cosy-machineid": session.machine_id,
        "cosy-machinetoken": session.machine_token,
        "login-version": "v2",
        "user-agent": "Qoder/3.8.0 (Windows NT 10.0; Win64; x64)",
        "cosy-scene": "assistant",
        "cosy-business-product": "ide",
        "cosy-business-type": "agent",
    }
    if extra:
        h.update(extra)
    return h


def _do(method: str, url: str, session: cosy.Session, json_body=None,
        accept: str = "application/json", timeout: int = 30,
        extra: dict | None = None) -> dict:
    path_sig = cosy.path_sig_from(url)
    body_str = ""
    data = None
    if json_body is not None:
        plain = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        body_str = cosy.encode(plain)
        data = body_str.encode("utf-8")

    headers = build_headers(session, path_sig, body_str, accept, extra)
    if data is not None:
        headers["content-length"] = str(len(data))

    req = urllib.request.Request(url, data=data, method=method)
    for k, v in headers.items():
        req.add_header(k, v)

    try:
        with _get_opener().open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace") if e.fp else ""
        raise CosyError(f"HTTP {e.code}", status=e.code, body=body) from e
    except urllib.error.URLError as e:
        raise CosyError(f"网络请求失败: {e.reason}") from e
    except Exception as e:
        raise CosyError(f"网络请求失败: {e}") from e

    if not raw:
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        raise CosyError("响应不是合法 JSON", status=200, body=raw[:500]) from None


def call_get(url: str, session: cosy.Session, timeout: int = 30) -> dict:
    """cosy 签名 GET（body 空串参与签名）。"""
    return _do("GET", url, session, None, timeout=timeout)


def call_post(url: str, session: cosy.Session, json_body=None,
              timeout: int = 30) -> dict:
    """cosy 签名 POST（body 经自定义 base64 编码）。"""
    return _do("POST", url, session, json_body, timeout=timeout)


def fetch_model_list_raw(session: cosy.Session, timeout: int = 15) -> dict:
    """拉取上游模型清单原始响应。"""
    return call_get(MODEL_LIST_URL, session, timeout=timeout)


# ---------------------------------------------------------------------------
# 纯 Bearer 请求（openapi.qoder.com.cn 的 userinfo / plan / quota）
# ---------------------------------------------------------------------------
# 关键区别（实测 2026-09）：``openapi.qoder.com.cn`` 下的 userinfo / plan /
# quota 端点只认 **普通 Bearer device token**，加 cosy 签名反而 401
# ``TOKEN_INVALID``。cosy 签名仅用于 ``gateway.qoder.com.cn/algo`` 的
# 模型清单 / 聊天 / jobToken。参考 qoder2api account/oauth.go FetchQuota。
def bearer_get(url: str, device_token: str, timeout: int = 30,
               extra: dict | None = None) -> dict:
    """普通 Bearer 鉴权的 GET（不签名）。非 200 抛 CosyError。

    ``extra``：附加头（新额度端点 sash v2 usage 要 Cosy-ClientType: 10 与
    UA "Qoder"，见 region.QUOTA_URL_V2 注释）。
    """
    req = urllib.request.Request(url, method="GET")
    req.add_header("Authorization", f"Bearer {device_token}")
    req.add_header("accept", "application/json")
    if extra:
        for k, v in extra.items():
            req.add_header(k, v)
    try:
        with _get_opener().open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace") if e.fp else ""
        raise CosyError(f"HTTP {e.code}", status=e.code, body=body) from e
    except urllib.error.URLError as e:
        raise CosyError(f"网络请求失败: {e.reason}") from e
    except Exception as e:
        raise CosyError(f"网络请求失败: {e}") from e
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        raise CosyError("响应不是合法 JSON", status=200, body=raw[:500]) from None

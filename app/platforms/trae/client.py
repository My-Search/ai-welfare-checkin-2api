"""Trae (字节 Trae Work 积分) 客户端。

移植自 auto-checkin-master/checkin.py 的 Trae 类，逻辑保持一致：
- 鉴权头 Authorization: Cloud-IDE-JWT + x-device-id + X-User-Region
- 1001 认证失败自动刷新重试；9074 服务端限流自动重试

设备号（x-device-id）：
  签到按设备号去重（同一设备号每天只能领一次），因此**每个账号一个独立随机
  设备号**，生成后写入凭证 ``deviceId`` 持久化。
  ⚠️ 不要改回「读本机 Trae 客户端 Aha 号」/「按 uid 派生」：
  前者会让所有账号共用一个设备号，第 2 个账号起必然返回
  「今日已领取 (当前设备今日已经签到，请明日再来哦～)」；
  后者会让「重置设备号」算回同一个值。详见 trae_device.py。

9074 二次领取（对齐 magpie trae checkin，index.mjs L3330-3348）：
  claim 9074 且账号不骑本机客户端设备时，立即用 clientShape 形态（trae-mate /
  providers-hub / wild-work 三件签到工具同款请求）再 claim 一次：body {}、
  设备号/市场号/会话号全部由 uid 派生（15 位设备号是 Trae 判定的关键，
  plugins#709 实测 16 位拒、15 位收）。9074 表示上游没入账，二次不会重复
  领取；仍 9074 才算当日终结。
"""
import hashlib
import time
import secrets
import uuid
from pathlib import Path

from ..base import BaseClient, PlatformError, http_request, user_id_from_jwt
from .device import get_trae_device, new_device_id

BASE = "https://api.trae.cn"
AUTH_BASE = "https://api.trae.com.cn"
UA = "Trae/0.1.43"
# 签到（ug）接口的 Electron 形态 UA：Bun/原生 UA 实测必 9074（magpie #808/#1920）
UG_APP_VERSION = "0.1.69"
UG_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
         "(KHTML, like Gecko) TRAE-SOLO-CN/0.1.69 Chrome/120.0.6099.291 "
         "Electron/28.2.10 Safari/537.36")
CLIENT_ID = "en1oxy7wnw8j9n"

# 额度/签到类接口（api.trae.cn）的客户端指纹 UA 与版本。
# 实测：2026-09 起新签发 JWT 会校验设备指纹，仅带 Authorization 会 401，
# 必须携带完整指纹头（见 TraeWorkAssistant src-tauri/commands/accounts.rs）。
QUOTA_UA = "VSCode 1.107.1 (TRAE SOLO CN)"
QUOTA_APP_VERSION = "0.1.45"

CLAIM_RETRIES = 3

# 设备绑定刷新的客户端身份（magpie 实证：先 SOLO_PC 再 IDE_PC）
DEVICE_EXCHANGE_AS = (
    ("en1oxy7wnw8j9n", "SOLO_PC", "0.1.64"),
    ("ono9krqynydwx5", "IDE_PC", "3.3.99"),
)

# 历史遗留：旧版本会把本机 Trae 客户端的 Aha 设备号写进凭证，导致多账号共用。
# 这些值在首次取用时会迁移为各自独立的随机设备号（见 TraeClient._resolve_device_id）。
LEGACY_SHARED_DEVICE_IDS = {
    "283013457438795",
}

# 本机 Trae 客户端 storage.json 目录（仅用于识别/迁移历史共用号，不再作为设备号来源）
_storage_candidates = [
    Path.home() / "AppData" / "Roaming" / "TRAE SOLO CN",
    Path.home() / "AppData" / "Roaming" / "Trae CN",
    Path.home() / "AppData" / "Roaming" / "Trae",
]

# ---------------------------------------------------------------------------
# clientShape：无客户端签到工具（trae-mate / providers-hub / wild-work）的
# 请求形态，逐头对齐 magpie trae clientShapeHeaders（index.mjs L823-895）。
# 设备/市场/会话号全部由 uid 派生（seeded：sha256(salt:seed + 计数器) 级联），
# 与那三件工具同源，账号因此落在「它们一直在用的那台设备」上。
# ---------------------------------------------------------------------------


def _seeded(seed: str, salt: str, n: int) -> bytes:
    """上游 seeded（index.mjs L842-849）：sha256(salt:seed ‖ BE32 计数器) 级联取 n 字节。"""
    out = bytearray()
    i = 0
    while len(out) < n:
        h = hashlib.sha256()
        h.update(f"{salt}:{seed}".encode())
        h.update(i.to_bytes(4, "big"))
        out.extend(h.digest())
        i += 1
    return bytes(out[:n])


def shape_device(uid: str) -> str:
    """上游 shapeDevice：uid 派生 15 位数字设备号（15 收、16 拒，plugins#709）。"""
    return "".join(str(b % 10) for b in _seeded(str(uid), "devid", 15))


def shape_market_user(uid: str) -> str:
    """上游 shapeMarketUser：uid 派生 UUID v4 形态的市场用户号。"""
    b = bytearray(_seeded(str(uid), "market", 16))
    b[6] = (b[6] & 0x0F) | 0x40
    b[8] = (b[8] & 0x3F) | 0x80
    h = bytes(b).hex()
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


def shape_session(uid: str) -> str:
    """上游 clientShapeHeaders 的 vscode-sessionid：uid 派生 32 字节 hex。"""
    return _seeded(str(uid), "sess", 32).hex()


class TraeClient(BaseClient):
    platform = "trae"
    display_name = "Trae"

    def __init__(self, credentials: dict, on_credentials_change=None):
        super().__init__(credentials, on_credentials_change)
        self.user_id = self.cred.get("userId", "") or ""
        if not self.user_id:
            self.user_id = user_id_from_jwt(self.cred.get("accessToken", ""))
        self.refresh_rejected = False
        # 设备号：每账号独立随机（凭证已有则复用），不再读本机客户端 / 不按 uid 派生
        self.device_id = self._resolve_device_id()

    def _resolve_device_id(self) -> str:
        """解析本账号的设备号，必要时迁移旧值并写回凭证。

        规则：
          1. 凭证已有非空 ``deviceId``：若为历史共用号（LEGACY_SHARED_DEVICE_IDS）
             或格式非法，则重新随机生成，避免与其它账号撞号；
          2. 凭证没有：随机生成一个 Aha 形态的 15 位数字设备号。
        新设备号与 deviceFingerprint 一起写回 ``cred``（随 _persist 落库）。
        """
        current = str(self.cred.get("deviceId") or "").strip()
        # 先判「历史共用号」：这些号本身是合法 15 位数字，必须排在格式校验之前
        if current in LEGACY_SHARED_DEVICE_IDS:
            current = ""
        need_new = (
            not current
            or not (current.isdigit() and 14 <= len(current) <= 16)
        )
        if need_new:
            current = new_device_id()
        self.cred["deviceId"] = current
        # 与指纹对齐（顺带迁移缺失/旧代次指纹），保证签到与额度同号
        get_trae_device(self.cred)
        return current

    # --- token 刷新 ---------------------------------------------------------
    def _device_keypair(self) -> tuple[str, str]:
        """凭证里的设备 P-256 密钥对（SPKI 公钥 / PKCS8 私钥 PEM）；缺失则生成。"""
        pub = str(self.cred.get("devicePublicKey") or "").strip()
        priv = str(self.cred.get("devicePrivateKey") or "").strip()
        if pub and priv:
            return pub, priv
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives import serialization
        key = ec.generate_private_key(ec.SECP256R1())
        pub = key.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo).decode()
        priv = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()).decode()
        self.cred["devicePublicKey"] = pub
        self.cred["devicePrivateKey"] = priv
        return pub, priv

    def _device_bound_exchange(self) -> dict | None:
        """客户端同款**设备绑定刷新**（magpie boundExchange 实证）。

        ``POST /trae/api/v3/oauth/ExchangeToken`` + DeviceProof（ECDSA-SHA256
        签 ``POST
{path}
{ClientID}
{refreshToken}
{ts}
{nonce}``，逐行）。
        ⚠️ /cloudide 路径刷出的 JWT「不带设备」，签到 claim 恒 9074（magpie #808
        并排实测）——这是 9074 的根因。依次试 SOLO_PC、IDE_PC 两个客户端身份；
        失败返回 None 由调用方回退旧路径。设备密钥随凭证持久化，下次同钥续签。
        """
        import base64 as _b64
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import (
            encode_dss_signature)

        pub, priv = self._device_keypair()
        try:
            key = serialization.load_pem_private_key(priv.encode(), password=None)
        except (ValueError, TypeError):
            self.cred.pop("devicePrivateKey", None)
            self.cred.pop("devicePublicKey", None)
            return None
        refresh = self.cred.get("refreshToken", "")
        path = "/trae/api/v3/oauth/ExchangeToken"
        for client_id, platform_code, ide_ver in DEVICE_EXCHANGE_AS:
            ts = int(time.time())
            nonce = secrets.token_hex(16)
            text = "\n".join(["POST", path, client_id, refresh,
                              str(ts), nonce]).encode()
            sig = key.sign(text, ec.ECDSA(hashes.SHA256()))
            # cryptography 的 sign(data, ECDSA) 默认已输出 DER 编码
            sig_der = sig
            body = {
                "ClientID": client_id,
                "ClientSecret": "",
                "RefreshToken": refresh,
                "DeviceInfo": {
                    "DeviceID": self.device_id,
                    "MachineID": str(self.cred.get("machineId") or self.device_id),
                    "PlatformCode": platform_code,
                    "DeviceType": "PC",
                    "DeviceName": "",
                    "DeviceModel": "",
                    "ClientVersion": ide_ver,
                    "DevicePublicKey": pub,
                    "DeviceBrand": "TRAE",
                    "DeviceCPU": "AMD",
                    "OSInfo": "Windows",
                    "OSVersion": "10.0.22631",
                },
                "DeviceProof": {"Signature": _b64.b64encode(sig_der).decode(),
                                "Timestamp": ts, "Nonce": nonce},
                "IDEVersion": ide_ver,
            }
            headers = {"Content-Type": "application/json"}
            token = str(self.cred.get("accessToken") or "").strip()
            if token:
                headers["Authorization"] = f"Cloud-IDE-JWT {token}"
            try:
                data = http_request("POST", f"{AUTH_BASE}{path}", headers, body)
            except PlatformError:
                continue
            result = data.get("Result") or data.get("data") or {}
            new_access = result.get("Token") or result.get("AccessToken")
            if not new_access:
                continue
            return {
                "token": new_access,
                "refresh": result.get("RefreshToken") or refresh,
                "expire_at": result.get("TokenExpireAt"),
            }
        return None

    def refresh(self) -> bool:
        self.refresh_rejected = False
        # 先走设备绑定刷新（9074 根因修复）；被拒/未实现再回退 /cloudide。
        # refresh_token 被拒时两种路径都会报错，统一落 refresh_rejected。
        try:
            bound = self._device_bound_exchange()
        except Exception:
            bound = None
        if bound:
            self.cred["accessToken"] = bound["token"]
            self.cred["refreshToken"] = bound["refresh"]
            expire_at = bound.get("expire_at")
            if expire_at:
                self.cred["expiresAt"] = expire_at / 1000 if expire_at > 1e12 else expire_at
            else:
                self.cred["expiresAt"] = time.time() + 3600
            self.cred["_refresh_rejected"] = False
            self._persist()
            return True

        headers = {"Content-Type": "application/json"}
        body = {
            "ClientID": CLIENT_ID,
            "RefreshToken": self.cred.get("refreshToken", ""),
            "ClientSecret": "-",
            "UserID": self.user_id or "",
        }
        try:
            data = http_request(
                "POST", f"{AUTH_BASE}/cloudide/api/v3/trae/oauth/ExchangeToken",
                headers, body)
        except PlatformError:
            return False

        result = data.get("Result") or data.get("data") or {}
        new_access = result.get("Token") or result.get("AccessToken") \
            or result.get("access_token")
        new_refresh = result.get("RefreshToken") or result.get("refresh_token") \
            or self.cred.get("refreshToken")
        expire_at = result.get("TokenExpireAt") or result.get("expiresAt")

        if not new_access:
            err = ((data.get("ResponseMetadata") or {}).get("Error") or {}).get("Code")
            if err:
                self.refresh_rejected = True
                self.mark_refresh_rejected(True)
            return False

        self.cred["accessToken"] = new_access
        self.cred["refreshToken"] = new_refresh
        if expire_at:
            self.cred["expiresAt"] = expire_at / 1000 if expire_at > 1e12 else expire_at
        else:
            self.cred["expiresAt"] = time.time() + 3600
        self.cred["_refresh_rejected"] = False
        return True

    # --- 业务接口 -----------------------------------------------------------
    def _auth_headers(self) -> dict:
        return {
            "Content-Type": "application/json",
            "Authorization": f"Cloud-IDE-JWT {self.cred.get('accessToken', '')}",
            "x-device-id": self.device_id,
            "X-User-Region": "CN",
            "User-Agent": UA,
        }

    def _ug_headers(self) -> dict:
        """签到（growth/ug）接口的客户端形态（对齐 magpie ugHeaders 实证）。

        旧指纹（Trae/0.1.43 裸 UA + 无设备头族）属 magpie 实测的 9074 高危形态：
        IDE 网页端发的是 Electron UA + x-device-brand/type/os-version/app-version
        五件套，且不带 chat 的 token/版本头。
        """
        return {
            "Content-Type": "application/json",
            "Authorization": f"Cloud-IDE-JWT {self.cred.get('accessToken', '')}",
            "User-Agent": UG_UA,
            "x-device-id": self.device_id,
            "x-device-brand": "TRAE",
            "x-device-type": "Windows",
            "x-os-version": "10.0.22631",
            "x-app-version": UG_APP_VERSION,
            "X-User-Region": "CN",
        }

    def check_status(self) -> dict:
        return http_request(
            "POST", f"{BASE}/trae/api/v2/ug/checkin_credits/status",
            self._ug_headers(), body={"req_source": 1})

    def _client_shape_headers(self) -> dict:
        """clientShape（trae-mate 等）形态请求头——逐头对齐上游
        clientShapeHeaders（magpie trae index.mjs L858-880），值以它为准：
        UA "VSCode 1.107.1 (TRAE SOLO CN)"、x-market-client-id 是**不带平台
        后缀**的 "VSCode 1.107.1"、设备/市场/会话号由 uid 派生、body 另发 {}。
        """
        uid = str(self.user_id or "")
        at = self.cred.get("accessToken", "")
        return {
            "accept": "*/*",
            "accept-language": "zh-CN",
            "content-type": "application/json",
            "authorization": f"Cloud-IDE-JWT {at}",
            "user-agent": QUOTA_UA,                    # "VSCode 1.107.1 (TRAE SOLO CN)"
            "x-market-client-id": "VSCode 1.107.1",
            "x-market-user-id": shape_market_user(uid),
            "x-user-region": "CN",
            "x-device-id": shape_device(uid),
            "x-lgw-req-sdk-type": "3",
            "package-type": "stable_cn",
            "x-lscbd-aid": "787976",
            "x-lscbd-platform": "windows",
            "app-version": QUOTA_APP_VERSION,          # "0.1.45"
            "x-tt-trace-id": f"00-{uuid.uuid4().hex[:16]}-01",
            "vscode-sessionid": shape_session(uid),
            "x-request-id": uuid.uuid4().hex,
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "no-cors",
            "sec-fetch-site": "none",
        }

    def _client_shape_reclaim(self) -> dict | None:
        """9074 后以 clientShape 形态补一发 claim（上游 L3330-3348）。

        返回上游响应 dict；没发（缺 uid）或网络失败返回 None（调用方按原
        9074 终结处理）。上游还有「本机客户端正登录该号则跳过」的判定
        （clientDevice）：我方设备号一律是账号独立随机值（旧共用号已迁移，
        见 _resolve_device_id），不存在骑本机客户端设备的情况，故不做该判定。
        """
        if not str(self.user_id or "").strip():
            return None
        try:
            return http_request(
                "POST", f"{BASE}/trae/api/v2/ug/checkin_credits/claim",
                self._client_shape_headers(), body={})
        except PlatformError:
            return None

    def do_claim(self) -> dict:
        return http_request(
            "POST", f"{BASE}/trae/api/v2/ug/checkin_credits/claim",
            self._ug_headers(), body={"req_source": 1})

    def query_credits(self) -> dict:
        return http_request(
            "POST", f"{BASE}/trae/api/v2/pay/ide_user_ent_usage",
            self._auth_headers(), body={})

    # --- 额度明细（结构化，供可视化） ---------------------------------------
    def _quota_headers(self) -> dict:
        """额度/签到类接口所需的完整客户端指纹头。

        api.trae.cn 会校验设备指纹，缺头会 401。设备三元组为账号独立随机值，
        首次生成后写入凭证并跨重启稳定（见 trae_device.get_trae_device）。
        """
        dev = get_trae_device(self.cred)
        at = self.cred.get("accessToken", "")
        return {
            "accept": "*/*",
            "accept-language": "zh-CN",
            "authorization": f"Cloud-IDE-JWT {at}",
            "content-type": "application/json",
            "user-agent": QUOTA_UA,
            "x-market-client-id": QUOTA_UA,
            "x-market-user-id": dev["market_user_id"],
            "x-user-region": "CN",
            "x-device-id": dev["device_id"],
            "x-lgw-req-sdk-type": "3",
            "package-type": "stable_cn",
            "x-request-id": uuid.uuid4().hex,
            "x-lscbd-aid": "787976",
            "x-lscbd-platform": "windows",
            "app-version": QUOTA_APP_VERSION,
            "x-tt-trace-id": f"00-{uuid.uuid4().hex[:16]}-01",
            "vscode-sessionid": dev["session_id"],
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "no-cors",
            "sec-fetch-site": "none",
        }

    def query_credits_detail(self) -> dict:
        """查询额度明细，返回平台原始响应。

        必须带 ``{"require_usage": true, "req_source": 2}`` 请求体与完整指纹头。
        """
        return http_request(
            "POST", f"{BASE}/trae/api/v2/pay/ide_user_ent_usage",
            self._quota_headers(), body={"require_usage": True, "req_source": 2})

    # --- 主流程 -------------------------------------------------------------
    def run_checkin(self) -> dict:
        result = {"platform": "trae", "userId": self.user_id}

        if self.needs_refresh():
            if self.refresh():
                if not self.user_id:
                    self.user_id = user_id_from_jwt(self.cred["accessToken"])
                self._persist()
            elif self.refresh_rejected and self.cred.get("expiresAt", 0) <= time.time():
                result["ok"] = False
                result["status"] = "token 失效，请重新登录"
                return result
            elif self.refresh_rejected:
                # refreshToken 已失效，但 accessToken 尚未过期：继续用旧 token
                self._persist()
            else:
                self._persist()
        else:
            self._persist()

        # 先查状态（免费请求）。已签到立即收手，不消耗 claim。
        try:
            st = self.check_status()
        except PlatformError as e:
            result["ok"] = False
            result["status"] = f"查询状态失败: {e}"
            return result

        if st.get("code") == 1001:
            fail = self._handle_auth_failure("查询状态")
            if fail:
                result["ok"] = False
                result["status"] = fail
                return result
            try:
                st = self.check_status()
            except PlatformError as e:
                result["ok"] = False
                result["status"] = f"查询状态失败: {e}"
                return result
            if st.get("code") == 1001:
                result["ok"] = False
                result["status"] = "认证失败，无法确认领取状态"
                return result

        if st.get("checked_in"):
            cr = st.get("credits", 0)
            result["status"] = "今日已领取（status 确认）"
            if cr:
                result["status"] += f" +{cr}"
            result["ok"] = True
            self._query_credits_safe(result)
            return result

        # 活动未开启（上游 checkin：!body.enable → outcome "inactive"，
        # magpie trae index.mjs L3316）：不是失败，当天也不会再有。
        if st.get("enable") is False:
            result["ok"] = False
            result["status"] = "签到活动未开启（inactive，今日不再重试）"
            self._query_credits_safe(result)
            return result

        # 领取积分（服务端可能限流返回 9074，重试几次）
        r = None
        auth_retried = False
        status = None
        for attempt in range(1, CLAIM_RETRIES + 1):
            try:
                if attempt > 1:
                    st2 = self.check_status()
                    if st2 and st2.get("checked_in"):
                        result["status"] = "今日已领取（重试前确认）"
                        result["ok"] = True
                        self._query_credits_safe(result)
                        return result
                r = self.do_claim()
                code = r.get("code")
                # 9074（参与用户太多）/9095（本设备今日已签）都是**当日终结态**：
                # 9074 多为指纹/名额问题，sleep 重试无效（magpie 实证「当天不再问」）；
                # 9095 按码判断，不再靠消息关键词。
                if code == 9074:
                    # 上游 L3330-3348：9074 且账号不骑本机客户端设备时，立即
                    # 用 clientShape 形态（trae-mate 等三件工具同款请求）再
                    # claim 一次——plugins#709/#722 实测全收；9074 表示上游
                    # 没入账，二次不会重复领取。仍 9074 才算当日终结。
                    r2 = self._client_shape_reclaim()
                    if r2 is None or r2.get("code") == 9074:
                        result["ok"] = False
                        result["status"] = "9074 参与用户太多（含 clientShape 二次领取，当日不再重试，明日再试或到客户端签到）"
                        self._query_credits_safe(result)
                        return result
                    r = r2  # 二次结果按常规解析（code 0 仍须回读确认，见下）
                    code = r.get("code")
                if code == 9095:
                    result["ok"] = True
                    result["status"] = "今日已领取（9095 本设备已签）"
                    self._query_credits_safe(result)
                    return result
                if code == 1001 and not auth_retried:
                    fail = self._handle_auth_failure("领取")
                    if fail:
                        result["ok"] = False
                        result["status"] = fail
                        return result
                    auth_retried = True
                    continue
                break
            except PlatformError as e:
                result["ok"] = False
                result["status"] = f"领取请求失败: {e}"
                return result

        # 上游 checkin（magpie trae index.mjs L3376-3397）：真 claim 只回
        # {"code":0,"message":"success"} 无 credits，且 code 0 也可能什么都没
        # 登记——成功以 claim 后**回读 status** 的 checked_in 为准；未入账
        # 按 ineligible 处理（当天不再重试，claim 已发出，不能再补领）。
        if self._claim_says_ok(r):
            try:
                back = self.check_status()
            except PlatformError:
                back = {}
            if not (isinstance(back, dict) and back.get("checked_in")):
                result["ok"] = False
                result["status"] = "上游回成功但未入账，今日不再重试"
                self._query_credits_safe(result)
                return result
            credit = self._claim_credit(r, back)
            result["ok"] = True
            result["status"] = f"领取成功 +{credit}" if credit else "领取成功（status 回读确认）"
            self._query_credits_safe(result)
            return result

        result["status"] = self._parse_claim_result(r)
        result["ok"] = ("领取成功" in result["status"]) or ("今日已领取" in result["status"])

        self._query_credits_safe(result)
        return result

    @staticmethod
    def _claim_says_ok(r: dict | None) -> bool:
        """claim 响应自称成功（code 0/200 / success 标记）——还不算数，须回读。"""
        if not isinstance(r, dict):
            return False
        data = r.get("data") or r.get("Result") or {}
        return r.get("code") in (0, 200) or bool(r.get("success")) \
            or bool(isinstance(data, dict) and data.get("success"))

    @staticmethod
    def _claim_credit(r: dict, back: dict) -> int:
        """入账积分（上游 L3394-3397）：answer.credits || answer.extra_credits
        || status.credits（不叠加——credits 与 extra_credits 实测同为 100，
        实得 100；10-25 有用户按相加显示 200 的教训）。"""
        ans = {}
        if isinstance(r, dict):
            ans = r.get("data") or r.get("Result") or r
            if not isinstance(ans, dict):
                ans = {}

        def n(v):
            try:
                return int(v) if v is not None and str(v).strip() != "" else 0
            except (TypeError, ValueError):
                return 0

        return n(ans.get("credits")) or n(ans.get("extra_credits")) or n(back.get("credits"))

    def _handle_auth_failure(self, where: str) -> str | None:
        """1001 时刷新一次。返回 None 表示刷新成功可重试；返回字符串表示应结束。"""
        if self.refresh_rejected:
            return "token 失效，请重新登录"
        if self.refresh():
            if not self.user_id:
                self.user_id = user_id_from_jwt(self.cred["accessToken"])
            self._persist()
            return None
        if self.refresh_rejected:
            return "token 失效，请重新登录"
        return f"认证失败，无法确认领取状态（{where}刷新未成功）"

    def _query_credits_safe(self, result: dict) -> None:
        try:
            parsed = self._parse_credits(self.query_credits())
            if str(parsed).startswith("当前积分"):
                result["credits"] = parsed
        except PlatformError as e:
            result["credits"] = f"查询积分失败: {e}"

    def query_credits_only(self) -> str:
        try:
            parsed = self._parse_credits(self.query_credits())
            return parsed if str(parsed).startswith("当前积分") else ""
        except PlatformError:
            return ""

    @staticmethod
    def _parse_claim_result(r: dict) -> str:
        if not r:
            return "领取请求无响应"
        code = r.get("code")
        msg = r.get("message") or r.get("Message") or ""
        data = r.get("data") or r.get("Result") or {}
        if code in (0, 200) or r.get("success") or data.get("success"):
            return "领取成功"
        if code == 9074:
            return f"服务端限流，领取失败 ({msg})"
        if code == 9095:
            return "今日已领取 (9095 本设备已签)"
        for kw in ("已签到", "已领取", "明日再来", "already", "checked", "claimed"):
            if kw in str(msg) or kw in str(r):
                return f"今日已领取 ({msg})"
        if code == 1001:
            return f"认证失败，无法确认领取状态 ({msg})"
        return f"领取结果: code={code} msg={msg}"

    @staticmethod
    def _parse_credits(r: dict) -> str:
        if r.get("_status"):
            return ""
        packs = r.get("user_entitlement_pack_list") or []
        if packs:
            total = 0
            parts = []
            for pk in packs:
                quota = (pk.get("entitlement_base_info") or {}).get("quota") \
                    or pk.get("quota") or {}
                limit = quota.get("credits_limit") or 0
                if limit:
                    name = pk.get("group_name") or pk.get("display_desc") or ""
                    parts.append(f"{name}={limit}")
                    total += limit
            if parts:
                return f"当前积分: {total} ({', '.join(parts[:3])})"
            return str(packs[0])[:120]
        data = r.get("data") or r.get("Result") or {}
        credits = (data.get("credits") or data.get("balance")
                   or data.get("totalCredits") or data.get("workCredits"))
        if credits is None:
            return ""
        return f"当前积分: {credits}"

    def to_cred(self) -> dict:
        out = {
            "userId": self.user_id,
            "accessToken": self.cred.get("accessToken", ""),
            "refreshToken": self.cred.get("refreshToken", ""),
            "expiresAt": self.cred.get("expiresAt", 0),
            # 本账号独立随机设备号（签到去重维度，跨重启稳定）
            "deviceId": self.device_id,
            "screenName": self.cred.get("screenName", ""),
        }
        # 额度/反代用的稳定设备指纹，需随凭证一起持久化
        fp = self.cred.get("deviceFingerprint")
        if isinstance(fp, dict) and fp:
            out["deviceFingerprint"] = fp
        return out

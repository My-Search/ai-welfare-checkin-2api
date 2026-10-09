"""敏感操作的二次校验（step-up）：导出/导入备份前重核登录密码。

为什么需要：会话 Cookie 只证明「浏览器里有个登录态」。导出会一次性吐出
**全部账号凭证**，覆盖导入会**清空并重写**全部账号——这两件事都不该只靠一个
可能被 XSS 窃取、被 CSRF 借用或从旧设备残留的 Cookie 放行。导出/导入前要求
重输一次登录密码，把「持有会话」提升为「确实知道密码」。

为什么要限速：重输密码等于给攻击者一个「用失窃 Cookie 在线爆破登录密码」的
预言机（真/假由状态码直接回答，无需先登录）。因此按用户维度记失败次数，
连续失败到阈值后临时锁定——把在线爆破拉回到与登录接口同等的代价。

单进程内存态：与服务器其它状态一致（`start.bat` / Dockerfile 都是单进程
uvicorn），重启即清空。多 worker 部署需换成共享存储，届时同步改这里。
"""
import threading
import time

from fastapi import HTTPException

from .security import verify_password

# 连续失败上限与锁定窗口：5 次 / 15 分钟。阈值取「够宽容手动输错、够窄堵爆破」。
MAX_FAILS = 5
LOCK_SECONDS = 15 * 60

_lock = threading.Lock()
_fails: dict[str, list[float]] = {}


def _prune(now: float, stamps: list[float]) -> list[float]:
    return [t for t in stamps if now - t < LOCK_SECONDS]


def locked_seconds(user_id: str) -> int:
    """处于锁定窗口内则返回剩余秒数，否则 0。"""
    now = time.time()
    with _lock:
        stamps = _prune(now, _fails.get(user_id, []))
        _fails[user_id] = stamps
        if len(stamps) >= MAX_FAILS:
            return max(1, int(LOCK_SECONDS - (now - stamps[0])))
    return 0


def _record_failure(user_id: str) -> int:
    """记一次失败并返回「剩余可尝试次数」（可能为 0）。"""
    now = time.time()
    with _lock:
        stamps = _prune(now, _fails.get(user_id, []))
        stamps.append(now)
        _fails[user_id] = stamps
        return max(0, MAX_FAILS - len(stamps))


def _clear(user_id: str) -> None:
    with _lock:
        _fails.pop(user_id, None)


def verify_or_raise(user, password: str) -> None:
    """核对登录密码；不通过抛 HTTPException（400 未填 / 401 错误 / 429 锁定）。

    ``user`` 为 db 的用户行（需含 ``id`` 与 ``password_hash``）。
    """
    wait = locked_seconds(user["id"])
    if wait:
        raise HTTPException(
            429, f"登录密码错误次数过多，请 {wait // 60 + 1} 分钟后再试")
    if not password:
        raise HTTPException(400, "请输入登录密码")
    if not verify_password(password, user["password_hash"]):
        left = _record_failure(user["id"])
        if left <= 0:
            raise HTTPException(
                429, f"登录密码错误次数过多，请 {LOCK_SECONDS // 60} 分钟后再试")
        raise HTTPException(401, f"登录密码错误（还可尝试 {left} 次）")
    _clear(user["id"])

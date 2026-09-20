import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

# 数据文件
DATA_DIR = Path(os.environ.get("DATA_DIR", BASE_DIR / "data"))
AUTHS_DIR = Path(os.environ.get("AUTHS_DIR", BASE_DIR / "auths"))
LOG_DIR = Path(os.environ.get("LOG_DIR", BASE_DIR / "logs"))
for _d in (DATA_DIR, AUTHS_DIR, LOG_DIR):
    _d.mkdir(parents=True, exist_ok=True)

DB_PATH = Path(os.environ.get("DB_PATH", DATA_DIR / "checkin.db"))

# 安全
SECRET_KEY = os.environ.get("SECRET_KEY", "") or None   # None -> 自动生成并持久化
SESSION_TTL_HOURS = int(os.environ.get("SESSION_TTL_HOURS", "168"))  # 会话有效期，默认 7 天

# 签到调度
CHECKIN_SCHEDULE = os.environ.get("CHECKIN_SCHEDULE", "05 9 * * *")  # 默认每天 09:05
# 随机偏移（分钟）：在 cron 时间基础上随机提前（负）/延后（正），0 表示不随机。
# 默认提前 30 分钟内随机。随机量按「日期」确定性生成，同一天内固定，
# 容器重启不会改变当天已定的时刻。
try:
    CHECKIN_SCHEDULE_OFFSET = int(os.environ.get("CHECKIN_SCHEDULE_OFFSET", "-30"))
except ValueError:
    CHECKIN_SCHEDULE_OFFSET = -30
TZ_NAME = os.environ.get("TZ", "Asia/Shanghai")

# Token 临期刷新余量（秒）
REFRESH_MARGIN = 24 * 3600

# Token 保活巡检间隔（小时）：后台线程每轮遍历**全部**账号（含禁用），
# accessToken 进入临期窗口才用 refreshToken 换新并落库，保证禁用账号
# 重新启用时登录仍有效。设为 0 关闭巡检。
TOKEN_KEEPALIVE_HOURS = int(os.environ.get("TOKEN_KEEPALIVE_HOURS", "6"))

# 日志保留天数（默认值）：超过保留期的签到日志与反代调用日志由后台定时任务
# 清理。用户可在「设置 → 日志清理」中按用户覆盖；0 表示永不清理。
try:
    LOG_RETENTION_DAYS = int(os.environ.get("LOG_RETENTION_DAYS", "1"))
except ValueError:
    LOG_RETENTION_DAYS = 1

# 额度全量刷新的并发数。串行刷新在账号多时（如刚导入几十个）耗时过长，
# 前端会误以为"额度刷不出来"；提高到 4 并发可在不触发平台风控的前提下大幅缩短耗时。
QUOTA_REFRESH_WORKERS = int(os.environ.get("QUOTA_REFRESH_WORKERS", "4"))

# Trae OAuth 本地回调服务。
# Trae 授权页校验回调地址，必须与官方客户端/auto-checkin-master 相同：
# http://127.0.0.1:18080/authorize 。Docker 部署时 HOST 设 0.0.0.0 并映射端口。
TRAE_CALLBACK_HOST = os.environ.get("TRAE_CALLBACK_HOST", "127.0.0.1")
TRAE_CALLBACK_PORT = int(os.environ.get("TRAE_CALLBACK_PORT", "18080"))

# ---------------------------------------------------------------------------
# OpenAI 兼容反代
# ---------------------------------------------------------------------------
def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off", "")

# 是否启用 /v1 反代接口
PROXY_ENABLED = _env_bool("PROXY_ENABLED", True)
# 是否强制校验 API Key（关闭后任何请求都放行，仅建议本机调试）
PROXY_REQUIRE_KEY = _env_bool("PROXY_REQUIRE_KEY", True)
# 模型名未带平台前缀时的默认平台（workbuddy | trae | qoder）
PROXY_DEFAULT_PLATFORM = os.environ.get("PROXY_DEFAULT_PLATFORM", "workbuddy").strip().lower()
# 上游请求超时（秒）：短请求总超时；流式仅限制首字节
PROXY_TIMEOUT = int(os.environ.get("PROXY_TIMEOUT", "120"))
# 流式请求的「空闲读超时」（秒）：不限制整条流的时长（长回答可以跑很久），
# 只限制两个数据块之间的等待。上游返回 200 后静默（网关黑洞 / 内容过滤挂起）
# 时按此超时中断，避免请求永久挂起（表现为页面卡死、只能重启服务）。
# 0 表示关闭（回到旧行为：一直等）。
try:
    PROXY_STREAM_IDLE_TIMEOUT = int(os.environ.get("PROXY_STREAM_IDLE_TIMEOUT", "180"))
except ValueError:
    PROXY_STREAM_IDLE_TIMEOUT = 180

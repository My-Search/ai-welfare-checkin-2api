"""Qoder 端点配置（仅 CN 国内站）。

对齐 qoder2api（https://github.com/Zhengyuuuui/qoder2api）的 ``account/region.go``
endpointsCN。本项目按用户选择
只接 **CN 国内站（qoder.com.cn）**；如后续要接 Global，在此补一套端点即可。
"""

# 签到域名（抓包确认 openapi.qoder.com.cn）
CHECKIN_HOST = "openapi.qoder.com.cn"

# 桌面端签到请求头
CHECKIN_USER_AGENT = "Qoder/3.8.0 (Windows NT 10.0; Win64; x64)"
CHECKIN_CLIENT_TYPE = "10"

# cosy 签名接口所需头
COSY_CLIENT_TYPE = "5"

# 聊天（反代）+ 模型清单 + jobToken 统一走 gateway.qoder.com.cn/algo
CHAT_STREAM_URL = ("https://gateway.qoder.com.cn/algo/api/v2/service/pro/"
                   "sse/agent_chat_generation?FetchKeys=llm_model_result"
                   "&AgentId=agent_common&Encode=1")
# 排队租约释放：10605 入列后上游按 request_set_id 占着队列位，正常结束/放弃
# 时要显式 finish，否则租约一直挂到 TTL（magpie QUEUE_FINISH_PATH 同款）。
QUEUE_FINISH_URL = ("https://gateway.qoder.com.cn/algo/api/v2/service/"
                    "ask/finish?Encode=1")
MODEL_LIST_URL = "https://gateway.qoder.com.cn/algo/api/v2/model/list?Encode=1"
JOB_TOKEN_URL = "https://gateway.qoder.com.cn/algo/api/v3/user/jobToken?Encode=1"

# 账号信息 / 套餐 / 额度（openapi.qoder.com.cn，Bearer deviceToken）
USERINFO_BASE = "https://openapi.qoder.com.cn/api/v1/userinfo"
PLAN_URL = "https://openapi.qoder.com.cn/api/v2/user/plan"
QUOTA_URL = "https://openapi.qoder.com.cn/api/v2/quota/usage"

# 额度新端点（上游已迁移，magpie qoder index.mjs L2479-2500 fetchUsage）：
#   GET /sash/api/v2/me/usage —— Bearer + Cosy-ClientType: 10 + UA "Qoder"，
#   信封 {displayMode, qoderUsage}。旧端点灰度期仍可用，双读兼容：先新端点，
#   404/形态不符回落 QUOTA_URL。
QUOTA_URL_V2 = "https://openapi.qoder.com.cn/sash/api/v2/me/usage"
QUOTA_USAGE_UA = "Qoder"
QUOTA_USAGE_CLIENT_TYPE = "10"

# OAuth 设备授权（PKCE）
DEVICE_LOGIN_BASE = "https://qoder.com.cn/device/selectAccounts"
POLL_ENDPOINT = "https://openapi.qoder.com.cn/api/v1/deviceToken/poll"

# device token / refresh token 续期（实测 2026-09-30 可用）：
#   POST body {"refresh_token": "drt-..."}，普通 JSON，无需 cosy 签名。
#   响应 {"device_token":"dt-...","refresh_token":"drt-...","expires_at":...}，
#   每次调用二者都会轮换（旧 refresh_token 一段时间内仍可用，但仍应立刻落库）。
DEVICE_REFRESH_URL = "https://openapi.qoder.com.cn/api/v1/deviceToken/refresh"

# OAuth 客户端 ID（与官方桌面端一致）
OAUTH_CLIENT_ID = "e883ade2-e6e3-4d6d-adf7-f92ceff5fdcb"

# 签到（campaigns）接口前缀
SASH_BASE = f"https://{CHECKIN_HOST}/sash/api/v1/me"

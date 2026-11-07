"""WorkBuddy 聊天链路「客户端身份」共享生成器（国内 / 国际两 build 共用）。

上游真相源：magpie workbuddy 0.2.24 ``packages/workbuddy/index.mjs`` ——
SITES(L62-109)、cliAgent(L365-372)、sign(L343-363)、chatHeaders(L388-401)。
文件头注释(L8-10)：**UA 不以 ``WorkBuddy/<版本>`` 开头回 error 10085**。

两个 build 的桌面客户端同版本（5.9.3.42398134，分别为 2026-10-28 / 10-29 更新
源的当前包），仅 CLI 的 product.json applicationName 不同（国内 ``WorkBuddy`` /
国际 ``workbuddy-ai``），故 UA 三段式 ``WorkBuddy/<app> <appName>/<app>
CLI/<cli>``（cliAgent L370-372），其余身份头两 build 一致。

官方聊天链路**不带** ``x-codebuddy-request: 1``（那是网页 / 旧网关特征；magpie
sign() + chatHeaders 的头集合里没有它），本模块生成的头集合不再包含。

调用方（``workbuddy.proxy._endpoint`` / ``workbuddy_intl.client.chat_headers``）
自行补账号侧头：``Authorization``、``X-User-Id``、``X-Domain`` 与会话头族
（X-Conversation-ID 等五件套）。
"""
import platform as _platform

# 桌面 app 与其捆绑 CLI（@genie/agent-cli）的版本（SITES L74-75：app: "5.9.3"、
# cli: "2.165.0"，两 build 相同）。
APP_VERSION = "5.9.3"
CLI_VERSION = "2.165.0"

# CLI 聊天走其捆绑的 OpenAI Node SDK 6.25.0，跑在 Electron 37.10.3 的
# Node v22.21.1 上（chatHeaders 上方注释 L374-378）。
SDK_VERSION = "6.25.0"
NODE_VERSION = "v22.21.1"

# CLI 的 product.json applicationName（SITES L76 / L101）。
APP_NAME_CN = "WorkBuddy"
APP_NAME_INTL = "workbuddy-ai"

# 5.9 的 CLI 在每次聊天上声明 agent 运行位置；桌面自己的是 "local-agent"
# （SITES L77-79：X-Agent-Runtime，5.8 没有）。
AGENT_RUNTIME = "local-agent"

_SDK_OS = {"Darwin": "MacOS", "Windows": "Windows", "Linux": "Linux"}
_SDK_ARCH = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}


def identity_os() -> str:
    """``X-Stainless-OS`` 取值（OpenAI SDK 的 process.platform 语义）。"""
    name = _platform.system() or "Linux"
    return _SDK_OS.get(name, f"Other:{name.lower()}")


def identity_arch() -> str:
    """``X-Stainless-Arch`` 取值（process.arch 语义）。"""
    machine = (_platform.machine() or "").lower()
    return _SDK_ARCH.get(machine, "x64")


def cli_agent(app_name: str) -> str:
    """官方桌面 CLI 的 User-Agent（cliAgent L370-372 的三段式）。"""
    return f"WorkBuddy/{APP_VERSION} {app_name}/{APP_VERSION} CLI/{CLI_VERSION}"


def stainless_headers() -> dict:
    """OpenAI Node SDK 的 ``X-Stainless-*`` 指纹族（chatHeaders L393-400）。"""
    return {
        "X-Stainless-Retry-Count": "0",
        "X-Stainless-Timeout": "1200",
        "X-Stainless-Lang": "js",
        "X-Stainless-Package-Version": SDK_VERSION,
        "X-Stainless-OS": identity_os(),
        "X-Stainless-Arch": identity_arch(),
        "X-Stainless-Runtime": "node",
        "X-Stainless-Runtime-Version": NODE_VERSION,
    }


def chat_identity_headers(app_name: str) -> dict:
    """聊天身份头 = sign(L354-361) + chatHeaders(L388-401) 的合集。

    - 客户端归属（使用端归因，缺失时记到「无客户端」名下）：X-IDE-Type/Name
      ``WorkBuddy``、X-IDE-Version、X-Product ``SaaS``、X-Requested-With、
      X-Agent-Intent ``craft``、X-Agent-Purpose ``conversation``；
    - agent 头：X-Agent-Type ``main``、X-Agent-Runtime ``local-agent``（5.9 新增）；
    - x-stainless 整族（SDK 指纹，缺了被当成非官方 SDK）；
    - 官方聊天**不带** ``x-codebuddy-request``。

    账号侧（Authorization / X-User-Id / X-Domain / 会话头族）由调用方补。
    """
    headers = {
        "User-Agent": cli_agent(app_name),
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-Product": "SaaS",
        "X-IDE-Type": "WorkBuddy",
        "X-IDE-Name": "WorkBuddy",
        "X-IDE-Version": APP_VERSION,
        "X-Requested-With": "XMLHttpRequest",
        "X-Agent-Intent": "craft",
        "X-Agent-Purpose": "conversation",
        "X-Agent-Type": "main",
        "X-Agent-Runtime": AGENT_RUNTIME,
    }
    headers.update(stainless_headers())
    return headers

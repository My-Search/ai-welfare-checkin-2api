"""服务入口：按环境变量决定是否由 uvicorn 直接终止 TLS。

`start.bat` / Dockerfile 用的是 `uvicorn app.main:app` 命令行形式，无法把
`TLS_CERTFILE` / `TLS_KEYFILE` 这两个配置传进去；此入口把两者接上，使
「无反向代理也能安全暴露」这条路径真正可用：

    # 明文（本机自用，默认）
    python run.py

    # 直接开 HTTPS（自签或正式证书均可）
    TLS_CERTFILE=D:\\certs\\fullchain.pem TLS_KEYFILE=D:\\certs\\privkey.pem python run.py

为何要有这条路径：备份口令、登录密码、账号凭证都在浏览器 ↔ 本服务之间传输，
只有 TLS 能整体覆盖；配不上反代时，这里是唯一的加密通道。
"""
import os
import sys

import uvicorn

from app import config

HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8765"))


def main() -> None:
    kwargs: dict = {}
    if config.TLS_CERTFILE and config.TLS_KEYFILE:
        kwargs["ssl_certfile"] = config.TLS_CERTFILE
        kwargs["ssl_keyfile"] = config.TLS_KEYFILE
    elif config.TLS_CERTFILE or config.TLS_KEYFILE:
        # 只配一半是最常见的手误：静默退回 HTTP 会让人误以为已在加密链路上。
        print("[启动] TLS_CERTFILE 与 TLS_KEYFILE 必须成对设置（当前只配了一个），"
              "已按明文 HTTP 启动。", file=sys.stderr)
    scheme = "https" if kwargs else "http"
    print(f"[启动] 监听 {scheme}://{HOST}:{PORT}")
    uvicorn.run("app.main:app", host=HOST, port=PORT, **kwargs)


if __name__ == "__main__":
    main()

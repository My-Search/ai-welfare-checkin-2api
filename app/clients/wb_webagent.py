"""把一条网页端（云 agent）会话真正驱动起来（ACP over streamable HTTP）。

WorkBuddy 国际版的「每日活跃」奖励按**网页端会话**计数：`POST /console/as/
conversations/` 只是把会话**排队**，agent 要等客户端接上这条会话的沙箱
（`GET /console/as/conversations/{id}/session` 返回的 ``link``）并请求这一轮
才会真跑。只建会话不接沙箱，会话会永远停在 CREATING、没有任何输出，也就拿不到
活跃积分。网页端就是这么做的：

  1. ``GET <link>``，``Accept: text/event-stream`` —— 服务端返回 SSE 流，响应头
     里带 ``Acp-Connection-Id``；
  2. ``POST <link>``（带 ``Acp-Connection-Id``、``Content-Type: application/json``），
     body 是 JSON-RPC 请求：``initialize`` → ``session/load`` → ``session/prompt``；
  3. 服务端把 ``session/update`` 通知推回 SSE 流里，直到这一轮结束。

这里只实现打卡需要的那点协议：不带工具、不接终端、不回调文件系统。

移植自 wb-proxy（WorkBuddy2API-Hub）的 ``wb_webagent.py``。
"""
import base64
import http.client
import json
import os
import queue
import threading
import time
import urllib.parse

PROTOCOL_VERSION = 1

#: 打卡只需要 agent 自己把话说完，不需要客户端提供文件系统/终端能力。
CLIENT_CAPABILITIES = {
    "fs": {"readTextFile": False, "writeTextFile": False},
    "terminal": False,
}


class AcpError(Exception):
    """驱动失败时抛这个（调用方转成可读的错误文本）。"""


def _proxy_parts(proxy_url: str) -> tuple:
    """解析代理 URL → (host, port, CONNECT 头)。

    支持 ``http://user:pass@host:port`` 与无 scheme 的 ``user:pass@host:port``。
    凭据取值口径与 urllib 的 ProxyHandler 一致（先 unquote 再 base64），
    这样同一个代理 URL 在 urllib 通道与 http.client 通道上生成同一份凭据。
    """
    raw = str(proxy_url or "").strip()
    parsed = urllib.parse.urlparse(raw)
    host, port = parsed.hostname, parsed.port
    user, password = parsed.username, parsed.password
    if not host:
        # 无 scheme 的写法 urlparse 认不出来（``user:pass@h:p`` 会被当成 scheme）
        authority = raw.split("://")[-1].split("/")[0]
        userinfo, _, hostport = authority.rpartition("@")
        host, _, port_text = hostport.rpartition(":")
        if not host:
            host, port_text = hostport, ""
        try:
            port = int(port_text) if port_text else None
        except ValueError:
            port = None
        if userinfo:
            user, _, password = userinfo.partition(":")
    headers = {}
    if user and password:
        creds = "%s:%s" % (urllib.parse.unquote(user), urllib.parse.unquote(password))
        headers["Proxy-Authorization"] = "Basic " + base64.b64encode(
            creds.encode("utf-8")).decode("ascii")
    return host, port, headers


def _env_proxy() -> str:
    """与 clients.base 同源：CHECKIN_FORCE_PROXY 指定出口代理（空 = 直连）。"""
    return os.environ.get("CHECKIN_FORCE_PROXY", "").strip()


class AcpChannel:
    """ACP 的 streamable-HTTP 传输：一条 SSE 收事件，POST 发请求。"""

    def __init__(self, link: str, token: str, user_agent: str, proxy: str = "",
                 timeout: int = 30):
        self.link = link
        self.token = token
        self.user_agent = user_agent
        self.proxy = proxy or ""
        self.timeout = timeout
        self.connection_id = ""
        self.events: queue.Queue = queue.Queue()
        self.updates = 0
        self.chunks = 0
        self._conn = None
        self._reader = None
        self._stop = threading.Event()

    # ---- 连接 ----------------------------------------------------------
    def _target(self):
        parsed = urllib.parse.urlparse(self.link)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise AcpError(f"沙箱地址不可用: {self.link!r}")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        return parsed, port

    def _path(self) -> str:
        """请求行用的 path：沙箱 link 可能带 query，丢掉会连不上。"""
        parsed, _port = self._target()
        path = parsed.path or "/"
        return f"{path}?{parsed.query}" if parsed.query else path

    def _connect(self):
        parsed, port = self._target()
        cls = (http.client.HTTPSConnection if parsed.scheme == "https"
               else http.client.HTTPConnection)
        conn = cls(parsed.hostname, port, timeout=self.timeout)
        if self.proxy:
            # 走 CONNECT：凭据必须显式塞进隧道头。urllib 的 ProxyHandler 会替我们
            # 加 Proxy-Authorization，裸 http.client + set_tunnel 不会，缺了它
            # 认证代理一律回 407（桌面通道正常、网页通道 407 就是这个原因）。
            host, proxy_port, tunnel_headers = _proxy_parts(self.proxy)
            conn = cls(host, proxy_port or 8080, timeout=self.timeout)
            conn.set_tunnel(parsed.hostname, port, headers=tunnel_headers)
        return conn

    def open(self) -> str:
        """建立 SSE 通道，返回服务端给的 Acp-Connection-Id。"""
        conn = self._connect()
        conn.putrequest("GET", self._path())
        conn.putheader("Accept", "text/event-stream")
        conn.putheader("Authorization", "Bearer " + self.token)
        conn.putheader("User-Agent", self.user_agent)
        conn.endheaders()
        resp = conn.getresponse()
        if resp.status != 200:
            conn.close()
            raise AcpError(f"SSE 通道返回 HTTP {resp.status}")
        connection_id = resp.getheader("Acp-Connection-Id") or ""
        if not connection_id:
            conn.close()
            raise AcpError("SSE 通道没有返回 Acp-Connection-Id")
        self._conn = conn
        self.connection_id = connection_id
        self._reader = threading.Thread(target=self._read_events, args=(resp,),
                                        daemon=True)
        self._reader.start()
        return connection_id

    def _read_events(self, resp) -> None:
        """把 SSE 流解析成 JSON-RPC 消息，塞进 self.events。"""
        try:
            while not self._stop.is_set():
                line = resp.fp.readline()
                if not line:
                    break
                text = line.decode("utf-8", "replace").strip()
                if not text.startswith("data:"):
                    continue
                payload = text[5:].strip()
                if not payload or payload == "[DONE]":
                    continue
                try:
                    message = json.loads(payload)
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                if message.get("method") == "session/update":
                    update = (message.get("params") or {}).get("update") or {}
                    self.updates += 1
                    if update.get("sessionUpdate") == "agent_message_chunk":
                        self.chunks += 1
                self.events.put(message)
        except Exception as e:      # 连接被关掉、超时等
            self.events.put({"__stream_error__": f"{type(e).__name__}: {e}"})
        finally:
            self.events.put(None)   # 流结束的哨兵

    def request(self, method: str, params: dict, request_id: int) -> int:
        """发一个 JSON-RPC 请求；返回 HTTP 状态码（正常是 202）。"""
        body = json.dumps({"jsonrpc": "2.0", "id": request_id,
                           "method": method, "params": params}).encode("utf-8")
        conn = self._connect()
        try:
            conn.putrequest("POST", self._path())
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Accept", "application/json, text/event-stream")
            conn.putheader("Acp-Connection-Id", self.connection_id)
            conn.putheader("Authorization", "Bearer " + self.token)
            conn.putheader("User-Agent", self.user_agent)
            conn.putheader("Content-Length", str(len(body)))
            conn.endheaders()
            conn.send(body)
            resp = conn.getresponse()
            resp.read()
            status = resp.status
        finally:
            conn.close()
        if status not in (200, 202):
            raise AcpError(f"{method} 返回 HTTP {status}")
        return status

    def close(self) -> None:
        self._stop.set()
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def run_turn(link: str, token: str, session_id: str, cwd: str, prompt: str,
             user_agent: str, poll_status=None, wait_seconds: int = 120,
             poll_interval: int = 3, proxy: str = "") -> dict:
    """接上沙箱、把这一轮跑完。

    ``poll_status`` 是调用方给的「这条会话现在什么状态」（查 console API）；
    看到 completed 就算跑完，failed/error 直接停。返回结果带事件数与输出段数，
    方便在签到结果里一眼看出到底跑没跑。
    """
    started = time.time()
    proxy = proxy or _env_proxy()
    channel = AcpChannel(link, token, user_agent, proxy=proxy)
    status = ""
    error = ""
    finished = False
    try:
        channel.open()
        channel.request("initialize",
                        {"protocolVersion": PROTOCOL_VERSION,
                         "clientCapabilities": CLIENT_CAPABILITIES}, 1)
        channel.request("session/load",
                        {"sessionId": session_id, "cwd": cwd or "/workspace",
                         "mcpServers": []}, 2)
        channel.request("session/prompt",
                        {"sessionId": session_id,
                         "prompt": [{"type": "text", "text": prompt}]}, 3)
        deadline = time.time() + max(1, int(wait_seconds))
        while time.time() < deadline:
            if poll_status is not None:
                try:
                    status = str(poll_status() or "")
                except Exception:
                    pass
                if status == "completed":
                    finished = True
                    break
                if status in ("failed", "error"):
                    error = f"会话状态={status}"
                    break
            if poll_interval:
                time.sleep(poll_interval)
    except AcpError as e:
        error = str(e)
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
    finally:
        channel.close()
    elapsed_ms = int((time.time() - started) * 1000)
    if not status and poll_status is not None:
        try:
            status = str(poll_status() or "")
        except Exception:
            pass
    if not finished and not error:
        error = f"会话在 {wait_seconds}s 内没有跑完（状态={status or '未知'}）"
    ok = finished and not error
    return {"ok": ok, "status": status, "events": channel.updates,
            "chunks": channel.chunks, "elapsed_ms": elapsed_ms, "error": error}

"""成功/失败结果的投递与记账：日志、成员统计、流向与错误口径。

``service`` 只负责选成员与重试；一旦有结果（或全部失败），交给这里统一
落日志、更新成员健康统计、收尾 flow 事件，并保证流式/非流式两条路径给
客户端的错误口径一致。
"""
import asyncio
import time

from ... import db
from . import flow as flow_bus, member_stats, pool
from .accounting import (_out_tokens, _result_text_chars, _short, _speed_tps,
                         _stream_text_chars)
from .dispatch import ProxyError

async def _logged_stream(gen, user_id, key_id, key_name, account, model,
                         member_model="", route_source="", flow_rec=None,
                         entry_id="", member_id="", ttfb_ms=None):
    """包装流式生成器：流结束后按实际结果补写日志与成员统计。

    流中途失败的场景（HTTP 200 已发出、无法换号）：模块把错误写入
    ``account["_stream_error"]``，这里记为 error 而不是 ok。
    客户端在首个内容前断开（没收到任何东西）也记为 error，避免"客户端拿到
    错误但日志是成功"。正常输出完的流则不因客户端提前停止读取而误报。

    成员统计（``entry_id``/``member_id`` 非空时）：这里才有完整的生成时长与
    usage，因此输出速度（token/s）在流结束时计算并记账；``ttfb_ms`` 由上层
    在首 chunk 到达时测得，原样透传。
    """
    error = ""
    completed = False
    canceled = False
    yield_count = 0
    chars = 0
    started = time.monotonic()
    try:
        async for item in gen:
            yield_count += 1
            chars += _stream_text_chars(item)
            yield item
        completed = True
    except (GeneratorExit, asyncio.CancelledError):
        # 客户端主动断开（浏览器关闭、上层取消）：不是成员的成败，不记统计。
        canceled = True
        raise
    except Exception as e:  # 上游异常：先记日志，再让异常继续抛给下游
        error = f"{type(e).__name__}: {e}"
        raise
    finally:
        elapsed_ms = (time.monotonic() - started) * 1000
        err = error or str(account.get("_stream_error") or "")
        if not err and not completed and yield_count == 0:
            err = "客户端在返回内容前断开"
        if entry_id and member_id and not canceled:
            if err:
                member_stats.note_result(user_id, entry_id, member_id, ok=False,
                                         error=_short(err, 200))
            else:
                usage = account.get("_stream_usage") or {}
                # usage 缺失时按文本量估算（bytes/4）；完全没有输出内容
                # （如只有 [DONE] 的空流）就不产出速度样本，避免 1 token 的
                # 假样本把 EWMA 拉偏。
                tokens = _out_tokens(usage) or (chars // 4 if chars else 0)
                # 输出速度只看生成阶段：本包装器从**第一个 chunk 已到手之后**
                # 才开始计时（首 chunk 由 _run_once 提前取出），elapsed_ms 本身
                # 就不含排队与首字等待，不能再扣 ttfb。首字慢、出字快的成员
                # 因此不会被误判成出字慢。
                speed = _speed_tps(tokens, elapsed_ms)
                member_stats.note_result(user_id, entry_id, member_id, ok=True,
                                         ttfb_ms=ttfb_ms, speed_tps=speed)
        if err:
            _log(user_id, key_id, key_name, account, model, "error", True,
                 {"error": _short(err, 200)}, route_source, member_model)
            if flow_rec is not None:
                flow_bus.finish(user_id, flow_rec, False, _short(err, 120))
        else:
            usage = account.get("_stream_usage") or {}
            _log(user_id, key_id, key_name, account, model, "ok", True,
                 {"result": {"usage": usage}}, route_source, member_model)
            if flow_rec is not None:
                flow_bus.finish(user_id, flow_rec, True)


def _deliver(user_id, key_id, key_name, outcome, stream, requested, member_model,
             route_source, flow_rec=None, entry_id="", member_id="",
             ttfb_ms=None):
    """把成功结果交给调用方：流式延后写日志，非流式立即写。

    ``entry_id``/``member_id`` 非空时同时记录成员统计：非流式在这里拿到
    完整结果（usage + 总耗时），流式把首字节耗时交给 ``_logged_stream``，
    由它在流结束时补上输出速度。
    """
    account = outcome.get("account")
    if outcome.get("stream") is not None:
        return {"stream": _logged_stream(outcome["stream"], user_id, key_id,
                                         key_name, account, requested,
                                         member_model, route_source, flow_rec,
                                         entry_id, member_id, ttfb_ms)}
    if entry_id and member_id:
        usage = {}
        if isinstance(outcome.get("result"), dict):
            usage = outcome["result"].get("usage") or {}
        # 非流式没有首字节：完整耗时即快慢样本；速度按输出 token / 总耗时。
        # 上游不报 usage 时与流式一样按文本量估算（bytes/4），否则这类成员
        # 的速度会永远是「暂无数据」。
        duration = ttfb_ms or 0
        tokens = _out_tokens(usage)
        if not tokens:
            chars = _result_text_chars(outcome.get("result"))
            tokens = chars // 4 if chars else 0
        member_stats.note_result(user_id, entry_id, member_id, ok=True,
                                 ttfb_ms=duration,
                                 speed_tps=_speed_tps(tokens, duration))
    _log(user_id, key_id, key_name, account, requested, "ok", stream, outcome,
         route_source, member_model)
    if flow_rec is not None:
        flow_bus.finish(user_id, flow_rec, True)
    return {"result": outcome["result"]}


def _failure_verdict(last: dict | None, user_id: str) -> tuple[str, str, int]:
    """全部尝试失败后给客户端的 (reason, code, status)。

    ``_raise_all_failed``（非流式抛错）与 ``_entry_stream``（流式收尾帧）共用，
    保证两条路径对客户端的错误口径一致。``last`` 为最后一个成员/账号的失败
    摘要；一个账号都没选到（全部冷却/未启用）时用池状态解释原因。
    """
    last = last or {}
    platform = last.get("platform") or ""
    reason = last.get("error") or "没有可用账号"
    last_kind = last.get("kind")
    last_account = last.get("account")
    if last_kind == pool.ERR_RESTRICTED:
        # 风控说明必须盖掉上游原始 JSON（里面只有 requestId，用户看不懂，还会
        # 误以为要重新授权）。措辞对齐参考实现：别换号、别高频重试、去申诉。
        # ⚠️ 不要写死某家的业务码：WorkBuddy 是 403/11140「账号存在异常行为」，
        # ZCode 是 405/3012「unusual activity」（2026-10-24 实证与领取活动套餐
        # 相关），写死会误导排障。
        reason = ("上游对该账号做了账号级风控限制（账号存在异常行为 / unusual activity）。"
                  "请勿换号或高频重试，按官方渠道申诉或等待解除；其它账号不受影响。")
    if last_kind == pool.ERR_APP_REFUSED:
        # Trae CN 的 access_rejected（magpie 0.2.97，#2998）：措辞要同时否掉
        # 三个误解——不是限流（别等）、不是凭证坏了（别重登）、不是这个号
        # 的事（别换号）；正确动作是改用其它平台。
        reason = ("Trae CN 对非官方 App 的请求回 access_rejected [U002]（code 4011）："
                  "这不是限流，等待不会恢复；重新登录或换用其它 Trae CN 账号也无效"
                  "（2026-12-26 起所有账号皆如此）。请改用其它平台的模型。")
    if not last_kind and not last_account and platform:
        # 一个账号都没选到（都在冷却/未启用）：用池状态解释原因
        last_kind = pool.blocking_reason(
            platform, user_id, model=str(last.get("model") or ""))
        if last_kind == pool.ERR_RESTRICTED:
            reason = ("所有账号都被上游风控限制（unusual activity / 账号存在异常行为）。"
                      "请停止高频重试，等待解除或按官方渠道申诉。")
        elif last_kind == pool.ERR_PLAN_LIMIT:
            reason = "所有账号在该模型上额度/权益不足，请稍后再试"
        elif last_kind == pool.ERR_APP_REFUSED:
            reason = ("Trae CN 对非官方 App 的请求回 access_rejected（不是限流，"
                      "等待/重新登录/换号都无用）。请改用其它平台的模型。")
        elif last_kind == pool.ERR_SOFT_RATE:
            reason = "所有账号在该模型上触发限流，请稍后再试"
        elif last_kind == pool.ERR_SESSION_DEAD:
            reason = "所有账号登录已失效，请重新授权"

    code = "no_healthy_account"
    status = 502
    if last_kind == pool.ERR_RESTRICTED:
        # 上游明确拒绝且不是本网关故障：429 比 502 诚实（客户端/上层会退避而不是
        # 以为网关挂了），code 让调用方能区分「风控」与「额度用尽」。
        code = "account_restricted"
        status = 429
    elif last_kind == pool.ERR_APP_REFUSED:
        # 与上游同口径：429 + 30 分钟（Retry-After 1800）。账号是好的，别让
        # 调用方以为网关挂了或去重新授权；code 让上层能识别「换平台」。
        code = "app_access_refused"
        status = 429
    elif last_kind == pool.ERR_SESSION_DEAD:
        code = "account_expired"
    elif last_kind == pool.ERR_PLAN_LIMIT:
        # 全部账号额度耗尽：对客户端是「配额用尽」而非网关错误
        code = "insufficient_quota"
        status = 429
    elif last_kind == pool.ERR_SOFT_RATE:
        status = 429
    elif last_kind in (pool.ERR_CLIENT, pool.ERR_NOT_FOUND):
        # 请求本身的问题（参数/模型名/路径）：透传上游状态码，别伪装成 502
        code = "invalid_request"
        upstream_status = int(last.get("status") or 400)
        status = upstream_status if 400 <= upstream_status < 500 else 400
    return reason, code, status


def _raise_all_failed(user_id, key_id, key_name, last, stream, requested,
                      member_model, route_source, flow_rec=None):
    """全部尝试失败：写错误日志并抛出带分类的 ProxyError。"""
    last = last or {}
    reason, code, status = _failure_verdict(last, user_id)
    last_account = last.get("account")
    _log(user_id, key_id, key_name, last_account, requested, "error", stream,
         {"error": reason if not last_account else last.get("error", "")},
         route_source, member_model)
    if flow_rec is not None:
        flow_bus.finish(user_id, flow_rec, False, reason)
    raise ProxyError(reason, status=status, code=code)


def _log(user_id, key_id, key_name, account, model, status, stream, outcome,
         route_source="", member_model=""):
    try:
        usage = {}
        if isinstance(outcome.get("result"), dict):
            usage = outcome["result"].get("usage") or {}
        db.add_proxy_log(
            user_id, key_id, key_name,
            account["id"] if account else "",
            account["name"] if account else "",
            account["platform"] if account else "",
            model, status, stream,
            usage.get("prompt_tokens"), usage.get("completion_tokens"),
            _short(outcome.get("error", ""), 200),
            route_source, member_model,
        )
        # 模型用量统计：账号级日聚合（仅成功请求计入 token；失败请求没有
        # usage，只会在 proxy_logs 里留失败记录，不进统计表）
        if status == "ok" and account:
            db.bump_usage_daily(
                user_id, account.get("platform") or "",
                account.get("id") or "",
                account.get("name") or "",
                member_model or model,
                int(usage.get("prompt_tokens") or 0),
                int(usage.get("completion_tokens") or 0),
            )
    except Exception:
        pass

"""ZCode 额度快照的时间过滤回归（不联网，纯解析）。

背景（magpie index.mjs:189-225 startPlan / 599-688 giftOf，以 server_time 为
基准）：场次制活动下，过期桶 / 已结束 plan 的桶 / starts_at 在未来的桶都不
能计入 total/remaining——不过滤会让快照虚高，反代据此漏判「确凿零额度」。

回归点：过期整组剔除 / 桶级过期跳过 / 未开始场次单列 pending 不计数 /
server_time 基准 / quota_parsed 语义与 loose 配额不受影响 / parse_zcode 透传。
"""
import pytest

from app.clients import credit_parse
from app.platforms.zcode.protocol import billing

# 统一的时间基准：2026-11-07 12:00:00 UTC（Unix 秒）
NOW = 1792651200.0


def _plan(pid="p1", status="active", starts_at=None, ends_at=None, name="套餐一"):
    return {"plan_id": pid, "status": status, "name": name,
            "starts_at": starts_at, "ends_at": ends_at}


def _bucket(pid="p1", total=100.0, used=40.0, remaining=60.0,
            expires_at=None, user_plan_id=None, show_name="GLM-5.3-Flash"):
    b = {"plan_id": pid, "total_units": total, "used_units": used,
         "remaining_units": remaining, "show_name": show_name}
    if expires_at is not None:
        b["expires_at"] = expires_at
    if user_plan_id is not None:
        b["user_plan_id"] = user_plan_id
    return b


def test_expired_plan_group_is_dropped():
    """plan ends_at <= now：整组剔除（该组 balances 一并不计，giftOf:609）。"""
    root = {"server_time": NOW,
            "plans": [_plan(ends_at=NOW - 100)],
            "balances": [_bucket(total=100, used=40, remaining=60)]}
    data = billing.normalize_balance(root, now=NOW)
    assert data["total"] == 0.0 and data["used"] == 0.0 and data["remaining"] == 0.0
    assert data["items"] == [] and data["plan_slots"] == []
    assert data["pending"] == []
    # quota_parsed 语义不变：balances 键真实存在（哪怕内容被过滤干净）
    assert data["quota_parsed"] is True


def test_status_expired_group_is_dropped():
    """status == expired 的 plan：同样整组剔除（上游 notStarted 只豁免 expired）。"""
    root = {"plans": [_plan(status="expired", ends_at=NOW + 10000)],
            "balances": [_bucket()]}
    data = billing.normalize_balance(root, now=NOW)
    assert data["remaining"] == 0.0
    assert data["plan_slots"] == []


def test_expired_bucket_is_skipped():
    """桶 expires_at <= now：跳过该桶；同组未过期桶照常计数（giftOf:654）。"""
    root = {"plans": [_plan(ends_at=NOW + 100000)],
            "balances": [_bucket(expires_at=NOW - 1, remaining=60),
                         _bucket(expires_at=NOW + 5000, remaining=30)]}
    data = billing.normalize_balance(root, now=NOW)
    assert data["remaining"] == 30.0
    assert [s["remaining"] for s in data["items"]] == [30.0]


def test_pending_plan_is_excluded_and_listed():
    """plan starts_at > now（未开始的场次）：桶不计入，plan 单列 pending。"""
    root = {"server_time": NOW,
            "plans": [_plan("p-live", ends_at=NOW + 100000, name="在场场次"),
                      _plan("p-next", starts_at=NOW + 7200,
                            ends_at=NOW + 200000, name="下一场次")],
            "balances": [_bucket("p-live", remaining=60),
                         _bucket("p-next", remaining=500)]}
    data = billing.normalize_balance(root, now=NOW)
    assert data["remaining"] == 60.0            # 未开场次的桶不计入
    assert data["total"] == 100.0
    assert [slot["plan_id"] for slot in data["plan_slots"]] == ["p-live"]
    assert data["pending"] == [{"name": "下一场次", "starts_at": NOW + 7200}]


def test_pending_plans_sorted_by_start():
    """pending 按开场时间升序（giftOf:629）。"""
    root = {"plans": [_plan("b", starts_at=NOW + 9000, name="晚场"),
                      _plan("a", starts_at=NOW + 1000, name="早场")],
            "balances": []}
    data = billing.normalize_balance(root, now=NOW)
    assert [p["name"] for p in data["pending"]] == ["早场", "晚场"]


def test_server_time_is_the_basis(monkeypatch):
    """时间基准优先 server_time：本机时间漂移不影响判定（startPlan:193）。"""
    # ends_at 在本机时间之后、但在 server_time 之前 → 视为已结束
    root = {"server_time": NOW + 3600,
            "plans": [_plan(ends_at=NOW + 1800)],
            "balances": [_bucket()]}
    data = billing.normalize_balance(root)      # 不传 now：吃 server_time
    assert data["remaining"] == 0.0
    # 无 server_time 时回退本机时间：未开始的 starts_at 正常判 pending
    root2 = {"plans": [_plan(starts_at=NOW + 999999999)],
             "balances": [_bucket()]}
    data2 = billing.normalize_balance(root2)
    assert data2["remaining"] == 0.0
    assert data2["pending"] and data2["pending"][0]["name"] == "套餐一"


def test_user_plan_id_pairing_drops_group():
    """桶只有 user_plan_id 与 plan 配对时（上游 same 的优先键），整组剔除同样生效。"""
    root = {"plans": [{"user_plan_id": "up-1", "plan_id": "plan-x",
                       "status": "active", "ends_at": NOW - 50}],
            "balances": [{"user_plan_id": "up-1", "total_units": 100,
                          "used_units": 0, "remaining_units": 100}]}
    data = billing.normalize_balance(root, now=NOW)
    assert data["remaining"] == 0.0
    assert data["items"] == []


def test_loose_and_missing_balances_keep_old_semantics():
    """配不上 plan 的桶照常计入（loose）；balances 键缺失 → quota_parsed False。"""
    root = {"plans": [_plan(ends_at=NOW + 100000)],
            "balances": [_bucket("p1", remaining=60), _bucket("other", remaining=40)]}
    data = billing.normalize_balance(root, now=NOW)
    assert data["remaining"] == 100.0
    assert len(data["items"]) == 2
    assert data["quota_parsed"] is True

    data2 = billing.normalize_balance({"plans": []}, now=NOW)   # balances 键缺失
    assert data2["quota_parsed"] is False
    assert data2["remaining"] == 0.0


def test_parse_zcode_passes_filtered_totals_through():
    """credit_parse.parse_zcode 透传链：过滤后的 total/remaining 原样生效。"""
    root = {"server_time": NOW,
            "plans": [_plan("p-live", ends_at=NOW + 100000),
                      _plan("p-next", starts_at=NOW + 7200)],
            "balances": [_bucket("p-live", total=100, used=40, remaining=60),
                         _bucket("p-next", total=500, used=0, remaining=500)]}
    parsed = credit_parse.parse_zcode(billing.normalize_balance(root, now=NOW))
    assert parsed["ok"] is True
    assert parsed["remaining"] == 60.0
    assert parsed["quota_parsed"] is True
    # 已过滤的桶不出现在明细分片里（快照不再虚高）
    assert all(seg.get("remaining") <= 60.0 for seg in parsed.get("segments") or [])

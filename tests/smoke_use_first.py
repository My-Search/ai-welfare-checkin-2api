"""账号级「优先使用该账号」选号冒烟：分层 / 回落 / 切回 / 粘性改绑 / 额度判据。

运行：python -m tests.smoke_use_first

全程不联网：只用内存状态机 + 落库的额度快照。
"""
import json
import os
import sys
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="usefirst-smoke-"))
os.environ["DATA_DIR"] = str(TMP)
os.environ["DB_PATH"] = str(TMP / "t.db")
os.environ["AUTHS_DIR"] = str(TMP / "auths")
os.environ["LOG_DIR"] = str(TMP / "logs")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db  # noqa: E402

db.init_db()

from app.services.proxy import pool  # noqa: E402

MODEL = "glm-5.3"
failures: list[str] = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
        print(f"  ✗ {msg}")
    else:
        print(f"  ✓ {msg}")


def reset_state():
    """清空内存状态机与粘性表（每个用例从干净状态开始）。"""
    with pool._lock:
        pool._entries.clear()
        pool._work_entries.clear()
        for store in pool._model_entries.values():
            store.clear()
        pool._affinity.clear()


def set_quota(aid: str, *, platform: str = "workbuddy", remaining: float = 0,
              capacity: float = 0, used: float = 0, parsed: bool = True,
              unlimited: bool = False):
    """写额度快照（等价于一次额度刷新落库的结果形状）。"""
    snap = {"ok": True, "remaining": remaining, "capacity": capacity,
            "used": used, "unlimited": unlimited}
    if parsed:
        snap["quota_parsed"] = True
    db.set_account_quota(aid, json.dumps(snap))


def cool(aid: str, seconds: float = 3600, channel: str = pool.CH_SOLO,
         model: str = MODEL):
    """给账号的某个模型打一段冷却（模型级，不影响同账号其它模型）。"""
    with pool._lock:
        e = pool._model_entry(aid, channel, model)
        e["until"] = pool.time.time() + seconds
        e["reason"] = "测试冷却"
        e["kind"] = pool.ERR_PLAN_LIMIT


def new_account(uid: str, name: str, *, platform: str = "workbuddy",
                use_first: bool = False, enabled: int = 1,
                proxy_enabled: int = 1) -> str:
    aid = db.create_account(uid, platform, name, name, {"accessToken": "t"}, None,
                            enabled=enabled)
    if use_first:
        db.update_account(aid, uid, use_first=1)
    if not proxy_enabled:
        db.update_account(aid, uid, proxy_enabled=0)
    return aid


def main() -> int:
    db.create_user("usefirst", "x", is_admin=1)
    with db.db() as c:
        uid = c.execute("SELECT id FROM users WHERE username='usefirst'").fetchone()["id"]

    # ---- 1. 没有账号勾选 → 行为与历史一致（按额度占比评分，高额度者胜出） ----
    reset_state()
    a1 = new_account(uid, "plain-low")
    a2 = new_account(uid, "plain-high")
    set_quota(a1, capacity=100, remaining=10, used=90)
    set_quota(a2, capacity=100, remaining=90, used=10)
    picked = pool.pick("workbuddy", user_id=uid, model=MODEL)
    check(picked and picked["id"] == a2, "无勾选：仍按既有评分选号（高额度普通账号胜出）")

    # ---- 2. 勾选低额度账号 → 硬分层，勾选者优先，不被高额度普通账号抢走 ----
    reset_state()
    db.update_account(a1, uid, use_first=1)
    picked = pool.pick("workbuddy", user_id=uid, model=MODEL)
    check(picked and picked["id"] == a1, "有勾选：高额度普通账号不抢占勾选账号")

    # ---- 3. 勾选账号额度快照为 0 → 不再触发冷却/回落，仍先试它 ----
    reset_state()
    set_quota(a1, capacity=100, remaining=0, used=100)      # 快照显示用完
    picked = pool.pick("workbuddy", user_id=uid, model=MODEL)
    check(picked and picked["id"] == a1,
          "勾选账号额度快照为 0 → 不再作为冷却依据，仍先试它（只有真实调用失败才冷却）")

    # ---- 4. 勾选账号额度「查不到」（空壳快照）→ 仍先试它（未知≠用完） ----
    reset_state()
    set_quota(a1, capacity=0, remaining=0, used=0, parsed=False)  # 字段漂移空壳
    picked = pool.pick("workbuddy", user_id=uid, model=MODEL)
    check(picked and picked["id"] == a1, "勾选账号额度查不到（空壳快照）→ 仍先试它")

    # ---- 5. 无快照（从未刷新）→ 仍先试勾选账号 ----
    reset_state()
    db.set_account_quota(a1, "", None)
    picked = pool.pick("workbuddy", user_id=uid, model=MODEL)
    check(picked and picked["id"] == a1, "勾选账号无额度快照 → 仍先试它")

    # ---- 6. 勾选账号冷却中 → 回落到普通账号 ----
    reset_state()
    set_quota(a1, capacity=100, remaining=50, used=50)
    cool(a1)
    picked = pool.pick("workbuddy", user_id=uid, model=MODEL)
    check(picked and picked["id"] == a2, "勾选账号冷却中 → 回落到普通账号")

    # ---- 7. 冷却解除 → 自动切回勾选账号 ----
    # 不重置状态机：要验的正是「刚才那段冷却被 reset 清掉后，选号切回勾选账号」
    check(pool.reset(a1), "手动恢复清掉了勾选账号的冷却")
    picked = pool.pick("workbuddy", user_id=uid, model=MODEL)
    check(picked and picked["id"] == a1, "勾选账号恢复可用 → 自动切回")

    # ---- 8. 勾选账号停用 / 不参与反代 → 不算可用，回落 ----
    reset_state()
    db.update_account(a1, uid, enabled=0)
    picked = pool.pick("workbuddy", user_id=uid, model=MODEL)
    check(picked and picked["id"] == a2, "勾选账号停用 → 回落到普通账号")
    db.update_account(a1, uid, enabled=1, proxy_enabled=0)
    picked = pool.pick("workbuddy", user_id=uid, model=MODEL)
    check(picked and picked["id"] == a2, "勾选账号不参与反代 → 回落到普通账号")
    db.update_account(a1, uid, proxy_enabled=1)

    # ---- 9. 多个勾选账号 → 只在勾选集合里选，普通账号仍靠后 ----
    reset_state()
    a3 = new_account(uid, "first-2", use_first=True)
    set_quota(a1, capacity=100, remaining=5, used=95)
    set_quota(a3, capacity=100, remaining=80, used=20)
    picked = pool.pick("workbuddy", user_id=uid, model=MODEL)
    check(picked and picked["id"] in (a1, a3), "多个勾选账号：只在勾选集合内选号")
    check(picked and picked["id"] == a3, "多个勾选账号之间沿用既有评分（额度高者优先）")

    # ---- 10. 粘性会话：勾选账号可用时改绑过去（优先账号优先于粘性） ----
    reset_state()
    db.update_account(a3, uid, use_first=0)         # 只留 a1 勾选
    picked = pool.pick("workbuddy", session_key="sess-1", user_id=uid, model=MODEL)
    check(picked and picked["id"] == a1, "新会话先落到勾选账号")
    # 模拟「会话原本粘在普通账号上」：直接把粘性表指向 a2
    pool._affinity["sess-2"] = (a2, pool.time.time())
    picked = pool.pick("workbuddy", session_key="sess-2", user_id=uid, model=MODEL)
    check(picked and picked["id"] == a1,
          "粘性指向普通账号 → 勾选账号可用时改绑（粘性不架空优先级）")
    # 勾选账号冷却时，粘性会话仍可用普通账号
    cool(a1)
    picked = pool.pick("workbuddy", session_key="sess-2", user_id=uid, model=MODEL)
    check(picked and picked["id"] == a2, "勾选账号冷却 → 粘性会话回落到原普通账号")

    # ---- 11. 勾选账号全部不可用且普通账号也只剩一个 → 仍能选出（不空手） ----
    reset_state()
    set_quota(a1, capacity=100, remaining=0, used=100)
    set_quota(a2, capacity=100, remaining=0, used=100)
    picked = pool.pick("workbuddy", user_id=uid, model=MODEL)
    check(picked is not None,
          "全部账号额度快照都确凿为 0 → 仍退回未剔除集合（快照可能过期，不空手）")

    # ---- 12. 模型清单拉取（ignore_cooldown）：0 额度账号也参与，勾选者优先 ----
    reset_state()
    cool(a1)
    picked = pool.pick("workbuddy", user_id=uid, ignore_cooldown=True, model=MODEL)
    check(picked and picked["id"] == a1,
          "拉清单（ignore_cooldown）：勾选账号冷却也优先返回真实模型表")

    # ---- 13. Trae 双通道：勾选账号通用积分 0、Work 池有额度 → 走 work 通道 ----
    reset_state()
    t1 = new_account(uid, "trae-first", platform="trae", use_first=True)
    t2 = new_account(uid, "trae-plain", platform="trae")
    db.set_account_quota(t1, json.dumps({
        "ok": True, "remaining": 0, "general": 0, "work": 300,
        "general_parsed": True, "work_parsed": True, "quota_parsed": True,
        "capacity": 300, "used": 0}), db.now_ts())
    db.set_account_quota(t2, json.dumps({
        "ok": True, "remaining": 300, "general": 300, "work": 0,
        "general_parsed": True, "work_parsed": False, "quota_parsed": True,
        "capacity": 300, "used": 0}), db.now_ts())
    picked = pool.pick("trae", user_id=uid, model=MODEL)
    check(picked and picked["id"] == t1 and picked.get("_channel") == pool.CH_WORK,
          "Trae 勾选账号通用积分用尽 → 先走它自己的 Work 通道，而非换号")

    print()
    if failures:
        print(f"FAILED: {len(failures)} 项")
        for f in failures:
            print(" -", f)
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())

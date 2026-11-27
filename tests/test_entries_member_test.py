"""聚合路由「单独测成员」的接口与前端接线回归。

背景：成员区原来只有批量测活（对入口下全部成员并发发请求），用户想只测
其中一个成员时，不得不连带消耗其它成员的额度。这里锁住：单成员测试接口
存在、复用同一套测试参数，前端每个成员行都有独立「测活」按钮，结果只更新
该行，批量测活与单成员测活互斥。
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _text(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_router_has_single_member_test_endpoint():
    src = _text("app/routers/entry_router.py")
    assert '@router.post("/{eid}/members/{mid}/test")' in src
    assert "service.test_entry_member(member, uid)" in src
    # 批量与单成员测活共用入口级互斥锁，避免同一请求被打两遍
    assert "_TESTING_MEMBERS" in src
    assert "def _entry_test_busy(eid: str)" in src
    assert "该入口模型正在测活中，请稍候" in src


def test_service_reuses_single_member_probe():
    src = _text("app/services/proxy/service.py")
    assert "async def test_entry_member(member: dict, user_id: str)" in src
    # 批量测试逐个调用单成员测试，口径（status/latency/account）保持一致
    assert "return await test_entry_member(member, user_id)" in src
    assert "TEST_MAX_ACCOUNTS" in src


def test_member_row_has_individual_test_button():
    js = _text("static/entries.js")
    assert "MEMBER_ONE_TEST_TIP" in js
    assert 'data-member-test="${m.id}"' in js
    assert "memberTestActionHtml(m)" in js
    assert "async testMember(mid)" in js
    # 只打当前成员接口；批量入口仍然是 /api/entries/{eid}/test
    assert "/api/entries/${e.id}/members/${mid}/test" in js
    assert "this.testMember(b.dataset.memberTest)" in js
    # 单成员结果只替换该行，不影响其它成员
    assert 'row.querySelector(".member-test")' in js
    assert 'action.insertAdjacentElement("afterend", fresh)' in js

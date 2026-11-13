"""ZCode Start Plan 着装链路回归（3.17.2 口径，不联网）。

背景（2026-11-07 着装包升级）：Start Plan 着装从 ZCode 3.14.3 口径整体切到
3.17.2 口径（上游 zai-org/ZCode@a9fe401，经 magpie 插件 packages/zcode 的
prompt.mjs / index.mjs dress() 逐字节照抄）。上游风控对 Start Plan 做 body
深度审查，文本差一个空格/标点都可能被 405/3012 拒——本文件把上游
start.test.mjs 的字段级 SHA-256 前 16 位断言移植过来钉住 zcode_prompt.json。

覆盖：
- zcode_prompt.json 与上游 3.17.2 官方文本逐字节一致（SHA + 长度）；
- dress_plan_body 新结构：system-reminder 只剩当日日期一行、三段 system、
  动态段顺序（dynamicBehavior → Skill 条件段 → #Environment → poweredBy
  独立段 → contextManagement → agent 自带 system）、untrustedNote 存在、
  缓存标记只在三段 system 与最后一个 turn 块上；
- x-session-id 会话稳定：session_uuid 对齐上游 sessionOf/uuidOf（参考值由
  上游 index.mjs 实跑得出），plan_source_headers / api_key_trace_headers /
  metadata.user_id.session_id 三处同源。
"""
import hashlib
import json
import re

from app.platforms.zcode.protocol import identity
from app.platforms.zcode.proxy import (_context_prefix_turn,
                                       _environment_block, _prompt,
                                       dress_plan_body, prepare_plan_body)

# 上游 start.test.mjs / prompt.mjs 头注释里的 SHA-256 前 16 hex 位（3.17.2）
_UPSTREAM_SHA = {
    "cliPrefix": "7779642ea44a4696",
    "stableSections[0]": "aac4ba4cc7b555b3",
    "stableSections[1]": "86e0396775d5ed0e",
    "stableSections.join": "8eaf38ce3f1f2f15",
    "dynamicBehavior": "7d843753f3adae93",
    "sessionGuidance": "6596a0131800c779",
    "contextManagement": "406a0480d88086cd",
}
# 上游 start.test.mjs 同步钉住的字节长度
_UPSTREAM_LEN = {"stableSections[0]": 1229, "stableSections[1]": 1377,
                 "stableSections.join": 2608, "dynamicBehavior": 975,
                 "sessionGuidance": 163, "contextManagement": 559}

# 上游会话 UUID 的 v4 形态门（session.test.mjs 同款）
_V4 = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}"
                 r"-[0-9a-f]{12}$")
# 上游 magpie 插件 index.mjs sessionOf() 实跑参考值（同 seed 恒同 UUID）
_DEVICE = "11111111-2222-4333-8444-555555555555"
_SESSION_OF = {
    ("magpie-0123456789abcdef01234567", ""):
        "e2120550-a0b8-45d6-8f50-7178df3ea5ec",
    ("", _DEVICE): "2a1455ba-aecd-4de7-80d6-1f026a9aa4b0",
    ("ses_k3f2a9c1b7e", ""): "5aa751f3-aaf4-47b3-9502-9ace0db52ed0",
}


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]


def _body(**over) -> dict:
    """一个典型 agent 请求体（OpenCode 形态，带工具与自带 system）。"""
    body = {
        "model": "GLM-5.3-Flash",
        "max_tokens": 8,
        "system": [{"type": "text", "text": "You are opencode, an agent."}],
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [{"name": "read", "description": "Read a file",
                   "input_schema": {"type": "object"}}],
        "metadata": {"other": "kept"},
    }
    body.update(over)
    return body


def test_prompt_json_is_upstream_3_17_2():
    """zcode_prompt.json 与上游 3.17.2 文本逐字节一致（SHA 前 16 位 + 长度）。"""
    p = _prompt()
    assert p["cliPrefix"] == "You are ZCode, an interactive agent"
    assert len(p["stableSections"]) == 2
    assert _sha(p["cliPrefix"]) == _UPSTREAM_SHA["cliPrefix"]
    assert _sha(p["stableSections"][0]) == _UPSTREAM_SHA["stableSections[0]"]
    assert _sha(p["stableSections"][1]) == _UPSTREAM_SHA["stableSections[1]"]
    joined = "\n\n".join(p["stableSections"])
    assert _sha(joined) == _UPSTREAM_SHA["stableSections.join"]
    assert _sha(p["dynamicBehavior"]) == _UPSTREAM_SHA["dynamicBehavior"]
    assert _sha(p["sessionGuidance"]) == _UPSTREAM_SHA["sessionGuidance"]
    assert _sha(p["contextManagement"]) == _UPSTREAM_SHA["contextManagement"]
    assert len(p["stableSections"][0]) == _UPSTREAM_LEN["stableSections[0]"]
    assert len(p["stableSections"][1]) == _UPSTREAM_LEN["stableSections[1]"]
    assert len(joined) == _UPSTREAM_LEN["stableSections.join"]
    assert len(p["dynamicBehavior"]) == _UPSTREAM_LEN["dynamicBehavior"]
    assert len(p["sessionGuidance"]) == _UPSTREAM_LEN["sessionGuidance"]
    assert len(p["contextManagement"]) == _UPSTREAM_LEN["contextManagement"]
    # 模板占位符与上游一致
    assert p["poweredBy"] == "You are powered by the model named {provider}/{model}."
    assert p["context"]["currentDateLine"] == "Today's date is {date}."
    assert p["environment"]["untrustedNote"]
    # 上游行尾带一个空格（着装里原样拼行，丢了这个空格就是另一段文本）
    assert p["environment"]["invokedLine"].endswith("environment: ")


def test_context_prefix_turn_is_date_line_only():
    """首个 <system-reminder> turn 只剩当日日期一行（旧 intro/标题/outro 已去）。"""
    turn = _context_prefix_turn()
    assert turn["role"] == "user"
    text = turn["content"][0]["text"]
    assert re.fullmatch(r"<system-reminder>Today's date is \d{4}-\d{2}-\d{2}\."
                        r"</system-reminder>", text)


def test_environment_block_shape():
    """# Environment 段：bullet 前导一个空格、末行 untrustedNote、无 powered-by。"""
    blk = _environment_block(None)
    lines = blk.split("\n")
    p = _prompt()
    assert lines[0] == "# Environment"
    assert lines[1] == p["environment"]["invokedLine"]
    for line in lines[2:]:
        assert line.startswith(" - "), f"bullet 缺前导空格: {line!r}"
    assert lines[-1] == " - " + p["environment"]["untrustedNote"]
    assert " - Platform: win32" in lines
    assert " - OS Version: win32 10.0.26200 x64" in lines
    assert "powered by" not in blk   # powered-by 已改为独立动态段


def test_dressed_system_three_blocks_and_dynamic_order():
    """三段 system；动态段顺序与 poweredBy 独立段、agent 自带 system 收尾。"""
    out = dress_plan_body(_body(), _DEVICE)
    p = _prompt()
    assert [b.get("cache_control") for b in out["system"]] == \
        [{"type": "ephemeral"}] * 3
    assert out["system"][0]["text"] == p["cliPrefix"]
    assert out["system"][1]["text"] == "\n\n".join(p["stableSections"])
    dyn = out["system"][2]["text"]
    assert dyn.startswith("\n\n" + p["dynamicBehavior"] + "\n\n# Environment\n")
    powered = "You are powered by the model named zai-api/GLM-5.3-Flash."
    assert "\n\n" + powered + "\n\n" + p["contextManagement"] in dyn
    assert "- You are powered by" not in dyn   # 无 "- " 前缀（旧口径）
    assert dyn.endswith(p["contextManagement"] + "\n\nYou are opencode, an agent.")
    # 无 Skill 工具：不注入 slash-skill 指引
    assert p["sessionGuidance"] not in dyn
    # 无空段残留（旧 beforeEnvironment/afterEnvironment 键已不存在）
    assert "Communicating with the user" not in dyn


def test_skill_tool_brings_session_guidance():
    """请求 tools 里存在名为 "Skill" 的工具时，sessionGuidance 插到
    dynamicBehavior 与 #Environment 之间（上游 dress() 的 skill 条件）。"""
    body = _body(tools=[{"name": "read", "input_schema": {"type": "object"}},
                        {"name": "Skill", "input_schema": {"type": "object"}}])
    p = _prompt()
    dyn = dress_plan_body(body, _DEVICE)["system"][2]["text"]
    assert dyn.startswith("\n\n" + p["dynamicBehavior"] + "\n\n"
                          + p["sessionGuidance"] + "\n\n# Environment\n")


def test_cache_marks_only_on_system_and_last_turn_block():
    """缓存标记恰好 4 处：三段 system + 最后一个非 system 消息的末块；
    中间 turn 与工具定义上一律不带（上游 dress() 口径）。"""
    body = _body(messages=[
        {"role": "user",
         "content": [{"type": "text", "text": "hi",
                      "cache_control": {"type": "ephemeral"}}]},
        {"role": "assistant", "content": "hello"},
    ])
    out = dress_plan_body(body, _DEVICE)
    assert json.dumps(out, ensure_ascii=False).count("cache_control") == 4
    assert out["messages"][0]["content"][0].get("cache_control") is None
    assert out["messages"][1]["content"][0].get("cache_control") is None
    assert out["messages"][2]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert all("cache_control" not in t for t in out["tools"])


def test_session_uuid_matches_upstream_and_is_stable():
    """session_uuid 对齐上游 sessionOf/uuidOf：UUID 直通小写、其余派生稳定、
    异键异值、v4 形态。"""
    for (key, device), want in _SESSION_OF.items():
        assert identity.session_uuid(key, device) == want
    agent_uuid = "01A17286-ABCD-4EF0-9123-456789ABCDEF"
    assert identity.session_uuid(agent_uuid, _DEVICE) == agent_uuid.lower()
    assert identity.session_uuid("abc") == identity.session_uuid("abc")
    assert identity.session_uuid("abc") != identity.session_uuid("abd")
    assert identity.session_uuid("") == identity.session_uuid("")  # 无会话退设备也稳定
    # 有会话键时设备号不参与派生（上游 seed 只含键），无会话键才退设备
    assert identity.session_uuid("abc", "d1") == identity.session_uuid("abc", "d2")
    assert identity.session_uuid("", "d1") != identity.session_uuid("", "d2")
    assert _V4.match(identity.session_uuid("abc"))


def test_plan_source_headers_session_stable():
    """Plan 通道头集含 x-session-id：同会话键同值、异会话键异值、每请求仍带
    全新 x-request-id / x-zcode-trace-id。"""
    h1 = identity.plan_source_headers(None, session_key="s1")
    h2 = identity.plan_source_headers(None, session_key="s1")
    h3 = identity.plan_source_headers(None, session_key="s2")
    assert h1["x-session-id"] == h2["x-session-id"]
    assert h1["x-session-id"] == identity.session_uuid("s1", "")
    assert h1["x-session-id"] != h3["x-session-id"]
    for k in ("x-request-id", "x-zcode-session-type", "x-zcode-trace-id",
              "x-zcode-query-source"):
        assert k in h1
    assert identity.plan_source_headers(None, session_key="s1")["x-request-id"] \
        != h1["x-request-id"]


def test_api_key_trace_headers_session_stable():
    """API Key 通道 x-session-id 不再每请求随机：会话键派生优先，无会话键退
    设备派生（同设备恒同值），两者皆缺才随机兜底。"""
    a = identity.api_key_trace_headers(session_key="s1", device="dev-1")
    b = identity.api_key_trace_headers(session_key="s1", device="dev-1")
    assert a["x-session-id"] == b["x-session-id"]
    assert a["x-session-id"] == identity.session_uuid("s1", "dev-1")
    c1 = identity.api_key_trace_headers(device="dev-1")
    c2 = identity.api_key_trace_headers(device="dev-1")
    assert c1["x-session-id"] == c2["x-session-id"] == identity.session_uuid("", "dev-1")
    assert identity.api_key_trace_headers(session_key="s1",
                                          device="dev-1")["x-session-id"] \
        != c1["x-session-id"]   # 会话键优先于设备
    assert identity.api_key_trace_headers()["x-session-id"] \
        != identity.api_key_trace_headers()["x-session-id"]   # 兜底随机


def test_metadata_user_id_carries_session():
    """metadata.user_id 形状照上游 userIdOf（紧凑 JSON）；session_id 与
    x-session-id 同源，同会话键稳定、异会话键不同；既有 metadata 保留。"""
    out = dress_plan_body(_body(), _DEVICE, session_key="s1")
    uid = json.loads(out["metadata"]["user_id"])
    assert uid == {"device_id": _DEVICE, "account_uuid": "",
                   "session_id": identity.session_uuid("s1", _DEVICE)}
    assert " " not in out["metadata"]["user_id"]   # JSON.stringify 同款紧凑形态
    assert out["metadata"]["other"] == "kept"
    again = dress_plan_body(_body(), _DEVICE, session_key="s1")
    other = dress_plan_body(_body(), _DEVICE, session_key="s2")
    assert json.loads(again["metadata"]["user_id"])["session_id"] == uid["session_id"]
    assert json.loads(other["metadata"]["user_id"])["session_id"] != uid["session_id"]


def test_prepare_plan_body_passes_session_key_through():
    """prepare_plan_body 把 session_key 透传进 dress（service 层链路入口）。"""
    out = prepare_plan_body(_body(), device_mid=_DEVICE, session_key="s1")
    uid = json.loads(out["metadata"]["user_id"])
    assert uid["session_id"] == identity.session_uuid("s1", _DEVICE)


def test_plan_x_title_electron():
    """0.1.55：Plan 通道 X-Title 跟桌面端用 ``Z Code@electron``——3.17.2 的
    zcode-protocol-entrypoint 传 sourceTitle "electron"，@cli 只是命令行专属。"""
    h = identity.plan_source_headers(None)
    assert h["X-Title"] == "Z Code@electron"


def test_query_id_per_turn_stable():
    """0.1.55 queryOf：x-query-id 按最后一条文本用户消息派生——同一「问」
    （含其后的工具调用轮）恒同值，新一问换新；无文本轮不发。"""
    turn1 = [{"role": "user", "content": "帮我看看这个文件"},
             {"role": "assistant", "content": "好的"},
             {"role": "user", "content": [{"type": "tool_result", "content": "x"}]}]
    turn2 = turn1 + [{"role": "user", "content": "再帮我改一下"}]
    q1a = identity.query_id_of(turn1, session_key="s1", device=_DEVICE)
    q1b = identity.query_id_of(turn1, session_key="s1", device=_DEVICE)
    q2 = identity.query_id_of(turn2, session_key="s1", device=_DEVICE)
    assert q1a == q1b               # 轮内稳定
    assert q2 != q1a                # 新一问换新
    assert identity.query_id_of([{"role": "user",
                                  "content": [{"type": "tool_result",
                                               "content": "only"}]}]) == ""
    assert identity.query_id_of([]) == ""
    assert identity.query_id_of(None) == ""
    # Plan 通道头：带 messages 才带 x-query-id；不带则无（官方同款）
    h = identity.plan_source_headers(None, session_key="s1",
                                     messages=turn1, device=_DEVICE)
    assert h["x-query-id"] == q1a
    assert "x-query-id" not in identity.plan_source_headers(None, session_key="s1")
    # 分段数组带 text 段也算文本轮
    h2 = identity.plan_source_headers(
        None, session_key="s1",
        messages=[{"role": "user",
                   "content": [{"type": "text", "text": "你好"}]}],
        device=_DEVICE)
    assert identity.session_uuid  # 占位引用
    assert len(h2["x-query-id"]) == 36


def test_api_key_trace_query_id_per_turn():
    """API Key 通道 x-query-id 同步轮次口径：传消息→轮次稳定值；不传→不发
    （原「每请求随机」是每请求一问的异常画像）。"""
    msgs = [{"role": "user", "content": "hi"}]
    a = identity.api_key_trace_headers(session_key="s1", device="d1",
                                       messages=msgs)
    b = identity.api_key_trace_headers(session_key="s1", device="d1",
                                       messages=msgs)
    assert a["x-query-id"] == b["x-query-id"]
    assert "x-query-id" not in identity.api_key_trace_headers(session_key="s1")

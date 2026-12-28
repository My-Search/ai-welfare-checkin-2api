"""Trae Kimi/Moonshot 工具 schema 重写的防放大（对齐 magpie trae 0.2.102）.

上游提交 bab2d78e：``$defs`` 里三个字段各指下一个 ``$def`` 的链过去会按
3 → 9 → 27 倍展开（2 KB schema 吃满内存、卡死宿主线程）；分支套分支的 type
推断也会按 6^n 重算。现在一次请求的所有工具共享一份重写预算（默认 16M 字符），
超出预算后 ``$ref`` 旁不再写出 type、目标补 type 按“说不出”处理，$ref 原样保留。
"""
import json
import time

from app.platforms.trae import proxy_solo as tsolo


def _pack(schemas):
    """把一组 parameters 塞进 tools，走 _normalize_tools(moonshot=True) 后解回 dict。"""
    tools = [{"type": "function", "function": {"name": f"f{i}", "parameters": s}}
             for i, s in enumerate(schemas)]
    obj = {"tools": tools}
    tsolo._normalize_tools(obj, moonshot=True)
    return [json.loads(t["function"]["parameters"]) for t in obj["tools"]]


def _has_type_beside_ref(node):
    """遍历 JSON：是否存在同时带 $ref 与 type 的对象（Kimi 会拒的形态）。"""
    if isinstance(node, dict):
        if "$ref" in node and "type" in node:
            return True
        return any(_has_type_beside_ref(v) for v in node.values())
    if isinstance(node, list):
        return any(_has_type_beside_ref(v) for v in node)
    return False


def _refs(node):
    """收集 schema 里所有 $ref 字符串。"""
    out = []

    def walk(n):
        if isinstance(n, dict):
            if isinstance(n.get("$ref"), str):
                out.append(n["$ref"])
            for v in n.values():
                walk(v)
        elif isinstance(n, list):
            for v in n:
                walk(v)

    walk(node)
    return out


def _chain_schema(levels=11):
    """``$defs`` d0…d11：dN 的三个字段各指 d(N+1)；逆序放入 $defs（与上游测试同形）。"""
    def level(ref):
        return {"type": "object", "properties": {
            f"p{i}": {"type": "object", **ref} for i in range(3)}}

    last = {"type": "object", "properties": {"z": {"type": "string"}}}
    chain = {f"d{i}": level({"$ref": f"#/$defs/d{i + 1}"}) for i in range(levels)}
    chain[f"d{levels}"] = last
    defs = dict(reversed(list(chain.items())))
    return {"type": "object", "$defs": defs,
            "properties": {"a": {"type": "object", "$ref": "#/$defs/d0"}}}


def test_moonshot_schema_ref_chain_is_bounded():
    """$def 链不再按 3^n 写出：输出有界，超预算后保留 $ref 且不带 type。"""
    s = _chain_schema()
    started = time.time()
    outs = _pack([s])
    assert time.time() - started < 10  # 修复前这条链要跑分钟级

    out = outs[0]
    text = json.dumps(out, ensure_ascii=False)
    assert len(text) < (1 << 20)
    # $ref 还在（没有全量展开），且没有任何 $ref 与 type 并存的节点
    assert _refs(out), "预算耗尽后应保留 $ref"
    assert not _has_type_beside_ref(out)
    # 根上的 $ref 还在，只是 type 被拿掉
    assert out["properties"]["a"] == {"$ref": "#/$defs/d0"}


def test_moonshot_schema_room_is_shared_by_tools_of_one_request():
    """同一请求的工具共享预算：前面的巨型工具吃过量后，小工具仍有自己的额度。"""
    def big():
        props = {f"r{i}": {"type": "object", "$ref": "#/$defs/big"}
                 for i in range(1500)}
        return {"type": "object", "properties": props,
                "$defs": {"big": {"type": "object", "description": "x" * 30000}}}

    small = {"type": "object",
             "properties": {"a": {"type": "object", "$ref": "#/$defs/o"}},
             "$defs": {"o": {"type": "object", "description": "kept"}}}
    schemas = [big() for _ in range(6)] + [small]
    started = time.time()
    outs = _pack(schemas)
    assert time.time() - started < 20

    assert len(outs) == 7
    total = sum(len(json.dumps(o, ensure_ascii=False)) for o in outs)
    src_total = sum(len(json.dumps(o, ensure_ascii=False)) for o in schemas[:6])
    assert total < (16 << 20) + 6 * src_total
    # 小工具排在后面也仍能把小 $def 内联出来
    assert outs[-1]["properties"]["a"] == {"type": "object", "description": "kept"}


def test_moonshot_schema_type_inference_memoized():
    """分支经 $ref 重读按 6^n 增长的 type 推断，靠缓存压回线性（上游 msSchemaTypes）。"""
    # 浅链：d0 → d1 → d2，d2 能说出 object，一层层传回 d0
    shallow = {"d2": {"properties": {"z": {"type": "string"}}},
               "d1": {"oneOf": [{"$ref": "#/$defs/d2"}] * 2},
               "d0": {"oneOf": [{"$ref": "#/$defs/d1"}] * 2}}
    root = {"type": "object", "$defs": shallow,
            "properties": {"a": {"$ref": "#/$defs/d0"}}}
    tsolo.moonshot_schema(root)
    assert root["$defs"]["d0"].get("type") == "object"
    assert root["$defs"]["d1"].get("type") == "object"

    # 深链：10 层 × 6 分支，不缓存要算 6^8 次
    levels = 10
    defs = {"d10": {"properties": {"z": {"type": "string"}}}}
    for i in range(levels - 1, -1, -1):
        defs[f"d{i}"] = {"oneOf": [{"$ref": f"#/$defs/d{i + 1}"} for _ in range(6)]}
    deep = {"type": "object", "$defs": defs,
            "properties": {"a": {"$ref": "#/$defs/d0"}}}
    started = time.time()
    tsolo.moonshot_schema(deep)
    assert time.time() - started < 5
"""数据层：账号（凭证密文存取 / 删除级联 / 孤儿清理）。

连接与凭据编解码见 ``core.py``；本模块只做该领域的 SQL，不反向依赖
上层（``app.db`` 包在 ``__init__`` 汇总导出）。
"""
import json

from .core import (_account_row, _open_credentials, _seal_credentials,
                   db, new_id, now_ts)
from .groups import list_groups
from .sync import (_account_row_key, _clear_deletes, _group_keys_of,
                   _record_deletes)


def list_accounts(user_id: str) -> list:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM accounts WHERE user_id=? ORDER BY created_at",
            (user_id,)
        ).fetchall()
        return [_account_row(r) for r in rows]


def get_account(aid: str, user_id: str):
    with db() as conn:
        r = conn.execute("SELECT * FROM accounts WHERE id=? AND user_id=?",
                         (aid, user_id)).fetchone()
        return _account_row(r)


def get_account_by_id(aid: str):
    """按全局唯一 id 取账号行（不按 user_id 作用域）。

    供反代账号池在冷却判定等内部路径读账号（如余额快照），不做跨用户暴露。
    """
    with db() as conn:
        r = conn.execute("SELECT * FROM accounts WHERE id=?", (aid,)).fetchone()
        return _account_row(r)


def find_account_by_uid(platform: str, uid: str, user_id: str):
    """按 平台+用户ID 查**该用户**已有账号（用于 OAuth 重复添加去重）。"""
    with db() as conn:
        r = conn.execute(
            "SELECT * FROM accounts WHERE platform=? AND uid=? AND user_id=? "
            "ORDER BY created_at LIMIT 1", (platform, uid, user_id)).fetchone()
        return _account_row(r)


def create_account(user_id: str, platform: str, name: str, uid: str,
                   credentials: dict, group_id: str | None,
                   aid: str | None = None,
                   created_at: float | None = None,
                   enabled: int = 1,
                   max_concurrency: int | None = None) -> str:
    """新增账号。``max_concurrency``：None=跟随平台插件默认，0=不限，>0=硬上限。"""
    aid = aid or new_id()
    with db() as conn:
        conn.execute(
            "INSERT INTO accounts(id, user_id, platform, group_id, name, uid, "
            "credentials, created_at, enabled, max_concurrency) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (aid, user_id, platform, group_id, name, uid,
             _seal_credentials(credentials),
             created_at if created_at is not None else now_ts(),
             enabled, max_concurrency),
        )
    # 账号复活（重新添加 / 同步拉回 / 撤销快照）：作废同键的旧删除意图
    _clear_deletes(user_id, [_account_row_key({"id": aid, "platform": platform,
                                               "uid": uid, "credentials": credentials},
                                              user_id)])
    return aid


def wipe_accounts_and_groups(user_id: str) -> None:
    """清空**该用户**的全部账号与分组（不含签到日志、用户等）。用于覆盖导入。

    覆盖导入是有意图的整体替换：被清掉的记录全部写入删除意图日志（origin
    取当前上下文——覆盖导入时为 ``restore``），同步据此把删除传播到远端。
    """
    groups = list_groups(user_id)
    keys = _group_keys_of(user_id, groups)
    for a in list_accounts(user_id):
        keys.append(_account_row_key(a, user_id))
    _record_deletes(user_id, keys)
    with db() as conn:
        conn.execute("DELETE FROM accounts WHERE user_id=?", (user_id,))
        conn.execute("DELETE FROM groups_ WHERE user_id=?", (user_id,))


def update_account(aid: str, user_id: str, **fields) -> None:
    if not fields:
        return
    sets, vals = [], []
    for k, v in fields.items():
        sets.append(f"{k}=?")
        if k == "credentials":
            v = _seal_credentials(v)
        vals.append(v)
    vals.extend([aid, user_id])
    with db() as conn:
        conn.execute(
            f"UPDATE accounts SET {', '.join(sets)} WHERE id=? AND user_id=?", vals)


def update_account_credentials_if_current(aid: str, user_id: str, credentials,
                                         expected: str) -> str | None:
    """比较-再写凭证：库里仍是 ``expected`` 时才写入。

    返回实际写入的**明文**文本；不匹配（其它线程/进程已轮换）返回 None。
    防的是「拿着被取代的旧 refreshToken 刷新失败后，把旧凭证原样写回，
    覆盖掉刚轮换成功的新凭证」这类 last-writer-wins 事故。

    加密后的库值每次写入都不同，所以比较在明文层面做；写回时再按刚读到的
    密文做一次条件更新（期间被别的写者改过就放弃），CAS 语义不因加密而丢失。
    """
    plain = credentials if isinstance(credentials, str) else json.dumps(
        credentials, ensure_ascii=False)
    expected_text = expected if isinstance(expected, str) else json.dumps(
        expected, ensure_ascii=False) if expected else ""
    with db() as conn:
        row = conn.execute(
            "SELECT credentials FROM accounts WHERE id=? AND user_id=?",
            (aid, user_id)).fetchone()
        if row is None:
            return None
        current = _open_credentials(row["credentials"])
        if current != expected_text:
            return None
        cur = conn.execute(
            "UPDATE accounts SET credentials=? "
            "WHERE id=? AND user_id=? AND COALESCE(credentials,'')=?",
            (_seal_credentials(plain), aid, user_id, row["credentials"] or ""))
        if cur.rowcount != 1:
            return None
        return plain


def delete_account(aid: str, user_id: str) -> None:
    """删除账号（含签到日志）。删除意图记入日志，同步据此传播到远端。"""
    row = None
    with db() as conn:
        r = conn.execute("SELECT * FROM accounts WHERE id=? AND user_id=?",
                         (aid, user_id)).fetchone()
        row = _account_row(r)
    if row is None:
        return
    _record_deletes(user_id, [_account_row_key(row, user_id)])
    with db() as conn:
        conn.execute("DELETE FROM accounts WHERE id=? AND user_id=?", (aid, user_id))
        conn.execute("DELETE FROM checkin_logs WHERE account_id=? AND user_id=?",
                     (aid, user_id))


def list_orphan_accounts(user_id: str, supported: tuple[str, ...]) -> list:
    """该用户下「不会出现在账号管理树里」的账号（孤儿账号）。

    账号管理树只渲染 ``supported`` 这些平台，并且只从每个平台根
    （``root:<platform>``）出发、沿已有分组的 parent 链向下遍历。因此一个账号
    只要满足下面任一条件，就永远不可见、用户也无法在界面上删除它：

    1. 所属 ``platform`` 不在 ``supported`` 里 —— 例如平台下线后残留的行
       （``workbuddy-intl`` 这类历史平台）。这类行通常挂在
       ``root:workbuddy-intl`` 这样已不存在的平台根下，树根本不会读取该根。
    2. ``group_id`` 指向的分组已被删除（悬空引用），使得账号不可达。

    这里逐条判断可达性，判定规则与 ``tree_router._build_platform_tree`` 保持一致，
    避免数据库层重复维护一份会与树漂移的规则。
    """
    if not supported:
        return []
    supported = tuple(supported)
    groups = {g["id"]: g for g in list_groups(user_id)}

    def reachable(acct: dict) -> bool:
        platform = acct.get("platform")
        if platform not in supported:
            return False
        gid = acct.get("group_id")
        if gid in (None, ""):
            return False
        # 顶层账号必须挂在「受支持平台」的虚拟根下
        if str(gid).startswith("root:"):
            return gid == f"root:{platform}"
        # 分组账号：沿 parent 链上溯，必须能走到 root:<platform>
        seen = set()
        cur = gid
        while True:
            if cur in seen:      # 分组数据有环 → 不可达
                return False
            seen.add(cur)
            g = groups.get(cur)
            if not g:
                return False     # 分组已被删除 → 悬空引用
            parent = g.get("parent_id")
            if parent in (None, ""):
                return False
            if str(parent).startswith("root:"):
                return parent == f"root:{platform}"
            cur = parent

    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM accounts WHERE user_id=? ORDER BY platform, created_at",
            (user_id,),
        ).fetchall()
    return [row for row in (_account_row(r) for r in rows)
            if not reachable(row)]


def delete_orphan_accounts(user_id: str, supported: tuple[str, ...]) -> list[dict]:
    """删除该用户下的全部孤儿账号（含签到日志），返回被删账号的行。

    与 ``delete_account`` 一致：账号行与其签到日志一并清除；分组不动。
    清理孤儿账号是显式操作，同样记入删除意图日志。
    """
    orphans = list_orphan_accounts(user_id, supported)
    if not orphans:
        return []
    _record_deletes(user_id, [_account_row_key(a, user_id) for a in orphans])
    ids = [a["id"] for a in orphans]
    marks = ",".join("?" * len(ids))
    with db() as conn:
        conn.execute(f"DELETE FROM checkin_logs WHERE user_id=? AND account_id IN ({marks})",
                     (user_id, *ids))
        conn.execute(f"DELETE FROM accounts WHERE user_id=? AND id IN ({marks})",
                     (user_id, *ids))
    return orphans


def delete_platform_data(platform: str) -> int:
    """删除**全部用户**在某平台上的账号（含签到日志）与分组，返回删除账号数。

    插件强制卸载用：安装状态是全局的，卸载时残留账号对所有用户不可见，
    由管理员显式选择一并删除。分组挂在 root:<platform> 下，随账号一并清除。

    删除意图按受影响用户逐个记录（各用户的同步独立判定）。
    """
    with db() as conn:
        acct_rows = [_account_row(r) for r in conn.execute(
            "SELECT * FROM accounts WHERE platform=?", (platform,)).fetchall()]
        group_rows = [dict(r) for r in conn.execute(
            "SELECT * FROM groups_ WHERE platform=?", (platform,)).fetchall()]
        ids = [r["id"] for r in acct_rows]
        if ids:
            marks = ",".join("?" * len(ids))
            conn.execute(
                f"DELETE FROM checkin_logs WHERE account_id IN ({marks})", ids)
        conn.execute("DELETE FROM accounts WHERE platform=?", (platform,))
        conn.execute("DELETE FROM groups_ WHERE platform=?", (platform,))
    keys_by_user: dict[str, list[str]] = {}
    for a in acct_rows:
        keys_by_user.setdefault(a["user_id"], []).append(
            _account_row_key(a, a["user_id"]))
    for user_id in {g["user_id"] for g in group_rows}:
        keys_by_user.setdefault(user_id, []).extend(_group_keys_of(
            user_id, [g for g in group_rows if g["user_id"] == user_id]))
    for uid, keys in keys_by_user.items():
        _record_deletes(uid, keys)
    return len(ids)


def set_account_result(aid: str, ok: bool, status: str, credits: str) -> None:
    """落最近一次签到结果（last_ok 为真实布尔，供状态接口直接读取，
    避免前端用 last_status 文案关键字猜成败——ZCode 成功文案不含关键字）。"""
    with db() as conn:
        conn.execute(
            "UPDATE accounts SET last_checkin_at=?, last_status=?, last_credits=?, "
            "last_ok=? WHERE id=?",
            (now_ts(), status, credits, 1 if ok else 0, aid),
        )


def set_account_quota(aid: str, quota_json: str, updated_at: float | None = None) -> None:
    """写入账号额度快照（JSON 字符串）。"""
    with db() as conn:
        conn.execute(
            "UPDATE accounts SET quota_json=?, quota_updated_at=? WHERE id=?",
            (quota_json, updated_at if updated_at is not None else now_ts(), aid),
        )



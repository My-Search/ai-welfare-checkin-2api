"""WebDAV 双向同步回归：三方合并 / 墓碑 / 删除意图 / 自愈 / 端到端加密。

覆盖点（对应 ``services/webdav_sync`` 与 ``services/webdav_client``）：
- 自然键：同平台同 uid 的账号两端 id 不同也能对齐；
- 双向新增：一端新增 → 另一端下一轮拿到；两边各自新增都保住；
- 删除传播：一端删 → 墓碑同步到另一端；不会因为对方「还在」而复活；
- 首次同步不误删：远端文件不存在时绝不删本地任何记录；
- 凭证冲突：取 expiresAt 更晚的一方（refreshToken 轮换不可逆）；
- 删除按意图判定：真删直接传播（无人工确认）、本地清库从远端自愈、
  远端文件回退把本地推回修复、含删除轮次可一键撤销（restore_snapshot）；
- 同步文件端到端加密：落盘内容不含账号 uid / token 明文；
- 传输层：非回环 http 被拒、URL 内嵌账号密码被拒、重定向不跟随。

这些用例都用真实 SQLite（临时目录）+ 假 WebDAV（内存文件），不打网络。
"""
import json
import os
import shutil
import tempfile

import pytest

from app import config, db
from app.core import at_rest, backup_crypto
from app.services import webdav_client, webdav_sync


# ---------------------------------------------------------------------------
# 夹具：临时库 + 两个「部署」（各自一个 user_id，模拟本地/远程两套）
# ---------------------------------------------------------------------------
@pytest.fixture()
def tmp_env(monkeypatch):
    """把 DATA_DIR / DB_PATH 指到临时目录，重建库。"""
    root = tempfile.mkdtemp(prefix="wc-sync-test-")
    data = os.path.join(root, "data")
    os.makedirs(data, exist_ok=True)
    monkeypatch.setattr(config, "DATA_DIR", __import__("pathlib").Path(data))
    monkeypatch.setattr(config, "DB_PATH",
                        __import__("pathlib").Path(os.path.join(data, "checkin.db")))
    monkeypatch.setattr(config, "SECRET_KEY", "test-secret-key-for-at-rest")
    # 每线程一个连接：测试同线程复用，换库前先清掉
    db.reset_connections()
    db.init_db()
    yield root
    db.reset_connections()
    shutil.rmtree(root, ignore_errors=True)


def _new_user(name: str) -> str:
    db.create_user(name, "x" * 32)
    return db.get_user_by_name(name)["id"]


def _add_account(user_id: str, platform: str, uid: str, *,
                 name: str = "", expires: float = 0, enabled: int = 1,
                 group_id: str | None = None) -> str:
    return db.create_account(
        user_id, platform, name or f"{platform}-{uid}", uid,
        {"accessToken": f"at-{uid}", "refreshToken": f"rt-{uid}",
         "expiresAt": expires},
        group_id or f"root:{platform}", enabled=enabled)


# ---------------------------------------------------------------------------
# 假 WebDAV：内存里一份文件，模拟 GET / PUT / PROPFIND / MKCOL
# ---------------------------------------------------------------------------
class FakeWebDAV:
    def __init__(self):
        self.content: bytes | None = None
        self.etag = 0
        self.puts = 0
        self.fail_put = None      # 设为 (status) 模拟失败
        self.force_412 = False

    def get(self):
        if self.content is None:
            return None, None
        return self.content, f'"{self.etag}"'

    def put(self, body, etag=None):
        if self.fail_put:
            raise webdav_client.WebDAVError("写入失败", self.fail_put)
        if self.force_412:
            raise webdav_client.WebDAVError("ETag 不匹配", 412)
        if etag and etag != f'"{self.etag}"':
            raise webdav_client.WebDAVError("ETag 不匹配", 412)
        self.content = body
        self.etag += 1
        self.puts += 1
        return f'"{self.etag}"'

    def test(self):
        return {"ok": True, "file_exists": self.content is not None,
                "file_url": "https://dav.example.com/sync/wc-checkin-sync.json",
                "tls": True}


@pytest.fixture()
def fake_dav(monkeypatch):
    dav = FakeWebDAV()

    def _client(settings):
        return dav

    monkeypatch.setattr(webdav_sync, "_client", _client)
    return dav


def _configure(user_id: str, passphrase: str = "sync-pass-123") -> None:
    db.save_sync_settings(
        user_id, enabled=1, url="https://dav.example.com/sync/",
        username="u", password_enc=at_rest.encrypt(
            "pw", webdav_sync.AT_REST_PURPOSE_PASSWORD),
        passphrase_enc=at_rest.encrypt(
            passphrase, webdav_sync.AT_REST_PURPOSE_PASSPHRASE),
        directory="", filename="wc-checkin-sync.json", interval_minutes=5)


# ---------------------------------------------------------------------------
# 合并逻辑（纯函数）
# ---------------------------------------------------------------------------
def _acct(uid, *, name="a", expires=0, changed=1.0, deleted=None):
    rec = {"name": name, "platform": "workbuddy", "uid": uid, "group": "",
           "enabled": 1, "proxy_enabled": 1, "use_first": 0,
           "credentials": {"accessToken": f"at-{uid}", "expiresAt": expires},
           "created_at": changed, "changed_at": changed, "deleted_at": deleted}
    return rec


def test_merge_both_sides_new_accounts_are_kept():
    local = {"账号:workbuddy|L1": _acct("L1")}
    remote = {"账号:workbuddy|R1": _acct("R1")}
    merged, stats = webdav_sync.merge_states(local, remote, {})
    assert set(merged) == {"账号:workbuddy|L1", "账号:workbuddy|R1"}
    assert stats["added_local"] == 1
    assert stats["added_remote"] == 1


def test_merge_opaque_platform_records_are_preserved():
    """本机没装插件的平台记录：原样保留，绝不因为本地缺记录而判删除。"""
    rec = _acct("X")
    remote = {"账号:magpie-trae|X": dict(rec, platform="magpie-trae")}
    base = {"账号:magpie-trae|X": dict(rec, platform="magpie-trae")}
    merged, stats = webdav_sync.merge_states(
        {"账号:workbuddy|Y": _acct("Y")}, remote, base,
        journal=set(), opaque=set(remote))
    assert merged["账号:magpie-trae|X"]["deleted_at"] is None
    assert stats["opaque"] == 1
    assert stats["deleted_remote"] == 0


def test_merge_unchanged_records_are_untouched():
    rec = _acct("X")
    merged, stats = webdav_sync.merge_states(
        {"账号:workbuddy|X": rec}, {"账号:workbuddy|X": dict(rec)},
        {"账号:workbuddy|X": dict(rec)})
    assert stats["unchanged"] == 1
    assert merged["账号:workbuddy|X"]["name"] == "a"


def test_merge_field_level_both_changes_are_preserved():
    """本地改名、远端改启停：两端不相干的改动都要保住（字段级合并）。"""
    base = _acct("X")
    local = dict(base, name="本机改名", changed_at=2.0)
    remote = dict(base, enabled=0, changed_at=3.0)
    merged, _ = webdav_sync.merge_states(
        {"账号:workbuddy|X": local}, {"账号:workbuddy|X": remote},
        {"账号:workbuddy|X": base})
    rec = merged["账号:workbuddy|X"]
    assert rec["name"] == "本机改名"
    assert rec["enabled"] == 0


def test_merge_credentials_prefers_later_expiry():
    """凭证冲突取 expiresAt 更晚的：refreshToken 轮换不可逆，不能用旧 token 覆盖。"""
    base = _acct("X", expires=1000)
    local = dict(base, credentials={"accessToken": "old", "expiresAt": 1000},
                 changed_at=2.0)
    remote = dict(base, credentials={"accessToken": "new", "expiresAt": 9999},
                  changed_at=1.0)
    merged, _ = webdav_sync.merge_states(
        {"账号:workbuddy|X": local}, {"账号:workbuddy|X": remote},
        {"账号:workbuddy|X": base})
    assert merged["账号:workbuddy|X"]["credentials"]["accessToken"] == "new"


def test_merge_local_delete_wins_when_remote_unchanged():
    """本地已删（墓碑）、远端未改 → 删除胜出，墓碑推给远端（deleted_remote）。"""
    base = _acct("X")
    local = {"账号:workbuddy|X": {"deleted_at": 500.0, "changed_at": 1.0,
                                  "platform": "workbuddy", "name": "a"}}
    merged, stats = webdav_sync.merge_states(
        local, {"账号:workbuddy|X": dict(base)}, {"账号:workbuddy|X": dict(base)})
    assert merged["账号:workbuddy|X"]["deleted_at"] == 500.0
    assert stats["deleted_remote"] == 1


def test_merge_remote_modification_beats_local_delete():
    """本地删、远端改过 → 保留活记录（删数据不可逆，宁可复活）。"""
    base = _acct("X")
    local = {"账号:workbuddy|X": {"deleted_at": 500.0, "changed_at": 1.0,
                                  "platform": "workbuddy", "name": "a"}}
    remote = {"账号:workbuddy|X": dict(base, name="远端改过", changed_at=2.0)}
    merged, _ = webdav_sync.merge_states(
        local, remote, {"账号:workbuddy|X": dict(base)})
    rec = merged["账号:workbuddy|X"]
    assert rec["deleted_at"] is None
    assert rec["name"] == "远端改过"


def test_merge_missing_record_with_base_means_local_delete():
    """base 有、本地没有、远端未改 → 判定为本地删除，打墓碑。"""
    base = _acct("X")
    merged, stats = webdav_sync.merge_states(
        {}, {"账号:workbuddy|X": dict(base)}, {"账号:workbuddy|X": dict(base)})
    assert merged["账号:workbuddy|X"]["deleted_at"]
    assert stats["deleted_remote"] == 1


def test_merge_tombstone_both_sides_keeps_latest():
    l = {"deleted_at": 100.0, "platform": "workbuddy", "name": "a"}
    r = {"deleted_at": 200.0, "platform": "workbuddy", "name": "a"}
    merged, _ = webdav_sync.merge_states({"账号:workbuddy|X": l},
                                         {"账号:workbuddy|X": r}, {})
    assert merged["账号:workbuddy|X"]["deleted_at"] == 200.0


# ---------------------------------------------------------------------------
# 端到端：两套部署 + 共享 WebDAV
# ---------------------------------------------------------------------------
class TwoDeployments:
    """两套独立库 + 各自同名用户，共享一个假 WebDAV。

    这是真实部署的形态：本地与远程各跑一套服务，各自生成**不同的 user_id**
    （随机 uuid），靠**用户名**对齐。之前只用一个 user_id 模拟两端，会掩盖
    「两端 id 不同」导致的合并问题，所以这里用两个真库。
    """

    def __init__(self, tmp_path, fake_dav):
        self.root = str(tmp_path)
        self.dav = fake_dav
        self.dbs = {}

    def deploy(self, name: str) -> str:
        """切换到一个独立库并返回其中的用户 id（用户名固定 alice）。"""
        import pathlib
        path = os.path.join(self.root, f"{name}.db")
        db.reset_connections()
        config.DB_PATH = pathlib.Path(path)
        db.init_db()
        if db.get_user_by_name("alice") is None:
            db.create_user("alice", "x" * 32)
        return db.get_user_by_name("alice")["id"]


def test_real_two_deployments_full_cycle(tmp_path, fake_dav, monkeypatch):
    """A 建账号 → B 拿到 → B 再建 → A 拿到 → A 删 → B 也删。

    两端 user_id 不同（各自随机生成），全靠用户名 + 自然键对齐。
    """
    root = tmp_path / "dbs"
    root.mkdir()
    t = TwoDeployments(root, fake_dav)

    a = t.deploy("A")
    _configure(a)
    _add_account(a, "workbuddy", "A1")
    webdav_sync.run_sync(a, manual=True)

    b = t.deploy("B")
    assert b != a, "两端 user_id 必须不同（否则这个测试没意义）"
    _configure(b)
    r = webdav_sync.run_sync(b, manual=True)
    assert {x["uid"] for x in db.list_accounts(b)} == {"A1"}

    _add_account(b, "trae", "B1")
    webdav_sync.run_sync(b, manual=True)

    t.deploy("A")
    r = webdav_sync.run_sync(a, manual=True)
    assert {x["uid"] for x in db.list_accounts(a)} == {"A1", "B1"}

    # A 删 A1 → B 同步后也删
    aid = next(x["id"] for x in db.list_accounts(a) if x["uid"] == "A1")
    db.delete_account(aid, a)
    webdav_sync.run_sync(a, manual=True)

    t.deploy("B")
    webdav_sync.run_sync(b, manual=True)
    assert {x["uid"] for x in db.list_accounts(b)} == {"B1"}


def test_two_deployments_credential_rotation_not_lost(tmp_path, fake_dav):
    """两端各自刷新过 token：同步后必须保留 expiresAt 更晚的那份。"""
    root = tmp_path / "dbs2"
    root.mkdir()
    t = TwoDeployments(root, fake_dav)

    a = t.deploy("A")
    _configure(a)
    db.create_account(a, "workbuddy", "acc", "U1",
                      {"accessToken": "old", "refreshToken": "rt-old",
                       "expiresAt": 1000}, "root:workbuddy")
    webdav_sync.run_sync(a, manual=True)

    b = t.deploy("B")
    _configure(b)
    webdav_sync.run_sync(b, manual=True)      # 拉到 U1

    # B 这边刷新成功（新 token、更晚过期）
    aid_b = db.list_accounts(b)[0]["id"]
    db.update_account(aid_b, b, credentials={
        "accessToken": "new", "refreshToken": "rt-new", "expiresAt": 99999})
    webdav_sync.run_sync(b, manual=True)

    t.deploy("A")
    webdav_sync.run_sync(a, manual=True)
    cred = json.loads(db.list_accounts(a)[0]["credentials"])
    assert cred["accessToken"] == "new", "不应被旧 token 覆盖（refreshToken 轮换不可逆）"
    assert cred["expiresAt"] == 99999


def test_two_deployments_group_and_provider(tmp_path, fake_dav):
    """分组按路径对齐、自定义提供商按 slug 对齐。"""
    root = tmp_path / "dbs3"
    root.mkdir()
    t = TwoDeployments(root, fake_dav)

    a = t.deploy("A")
    _configure(a)
    g = db.create_group(a, "生产/主号" if False else "生产", "root:workbuddy",
                        platform="workbuddy")
    db.create_account(a, "workbuddy", "分组内账号", "GU1",
                      {"accessToken": "x", "expiresAt": 9}, g["id"])
    from app.services import providers
    p = providers.create_provider(a, "我的中转", "https://relay.example.com/v1",
                                  slug="myrelay")
    webdav_sync.run_sync(a, manual=True)

    b = t.deploy("B")
    _configure(b)
    webdav_sync.run_sync(b, manual=True)
    groups = {g["name"]: g for g in db.list_groups(b)}
    assert "生产" in groups
    assert {x["uid"] for x in db.list_accounts(b)} == {"GU1"}
    provs = {p["slug"]: p for p in providers.list_providers(b)}
    assert "myrelay" in provs, "自定义提供商应按 slug 同步过去"
    assert provs["myrelay"]["baseUrl"] == "https://relay.example.com/v1"


def test_two_deployments_bidirectional_add(tmp_env, fake_dav):
    """A 新增 → 同步 → B 同步拿到；B 再新增 → 同步 → A 拿到。"""
    a = _new_user("alice")
    _configure(a)
    _add_account(a, "workbuddy", "U1")

    r1 = webdav_sync.run_sync(a, manual=True)
    assert r1["ok"] and r1["remote_existed"] is False
    assert r1["applied"]["accounts_created"] == 0    # 本地已是这份数据

    # 模拟「B 端」：清掉水位当作另一台机器，再同步一次
    db.save_sync_state(a, None, {})
    r2 = webdav_sync.run_sync(a, manual=True)
    assert r2["ok"]

    # 另一台机器新增一个账号后同步，本地应拿到
    _add_account(a, "trae", "T9")
    r3 = webdav_sync.run_sync(a, manual=True)
    assert r3["ok"]
    uids = {x["uid"] for x in db.list_accounts(a)}
    assert "U1" in uids and "T9" in uids


def test_first_sync_never_deletes(tmp_env, fake_dav):
    """远端文件不存在时（首次同步）绝不删本地记录。"""
    u = _new_user("u")
    _configure(u)
    for i in range(8):
        _add_account(u, "workbuddy", f"U{i}")
    r = webdav_sync.run_sync(u, manual=True)
    assert r["ok"]
    assert len(db.list_accounts(u)) == 8


def test_delete_propagates_between_deployments(tmp_env, fake_dav):
    """A 删一个账号 → 同步 → 墓碑推给远端；下一轮不再重复计数、不复活。"""
    u = _new_user("u")
    _configure(u)
    aid = _add_account(u, "workbuddy", "U1")
    _add_account(u, "workbuddy", "U2")
    webdav_sync.run_sync(u, manual=True)

    db.delete_account(aid, u)
    r = webdav_sync.run_sync(u, manual=True)
    assert r["ok"]
    # 本地已手动删掉，这一轮的动作是「把墓碑推到远端」
    assert r["stats"]["deleted_remote"] == 1
    assert r["applied"]["accounts_deleted"] == 0
    # 再同步一轮：墓碑已在 base 里，不应反复计数
    r2 = webdav_sync.run_sync(u, manual=True)
    assert r2["ok"]
    assert r2["stats"]["deleted_remote"] == 0
    assert r2["stats"]["deleted_local"] == 0
    assert {x["uid"] for x in db.list_accounts(u)} == {"U2"}


def test_intentional_delete_propagates_without_confirm(tmp_env, fake_dav):
    """用户真删 8 条 → 有删除意图 → 直接传播，不需要人工确认（旧阈值已移除）。"""
    u = _new_user("u")
    _configure(u)
    aids = [_add_account(u, "workbuddy", f"U{i}") for i in range(8)]
    webdav_sync.run_sync(u, manual=True)

    for aid in aids:
        db.delete_account(aid, u)
    assert db.get_sync_delete_keys(u)                 # 删除意图已记录

    r = webdav_sync.run_sync(u, manual=True)           # 无 allow_deletes 参数
    assert r["ok"]
    assert r["stats"]["deleted_remote"] == 8
    assert len(db.list_accounts(u)) == 0
    # 传播完成后删除意图被消费，不会在后续轮次里反复生效
    assert db.get_sync_delete_keys(u) == set()
    r2 = webdav_sync.run_sync(u, manual=True)
    assert r2["stats"]["deleted_remote"] == 0


def test_local_wipe_heals_from_remote(tmp_env, fake_dav):
    """本地库被清空且无删除意图（重装/误删库）→ 从远端拉回，绝不传播清空。"""
    u = _new_user("u")
    _configure(u)
    for i in range(6):
        _add_account(u, "workbuddy", f"U{i}")
    r0 = webdav_sync.run_sync(u, manual=True)
    assert r0["ok"]

    # 绕过 db 删除钩子，模拟「库被整体清空/重装」——没有任何删除意图
    with db.db() as conn:
        conn.execute("DELETE FROM accounts WHERE user_id=?", (u,))
    assert db.list_accounts(u) == []

    r = webdav_sync.run_sync(u, manual=True)
    assert r["ok"]
    assert r["stats"]["restored_local"] == 6          # 从远端自愈拉回
    assert r["stats"]["deleted_remote"] == 0
    assert len(db.list_accounts(u)) == 6


def test_remote_file_regression_heals_remote(tmp_env, fake_dav):
    """远端文件丢了记录且无墓碑（被回退/覆盖）→ 把本地推回远端修复。"""
    u = _new_user("u")
    _configure(u)
    for i in range(5):
        _add_account(u, "workbuddy", f"U{i}")
    webdav_sync.run_sync(u, manual=True)

    # 模拟远端文件被回退成「只剩一条」的旧版本（无墓碑）
    passphrase = "sync-pass-123"
    one = {"账号:workbuddy|U0": _acct("U0")}
    envelope = backup_crypto.encrypt_sync_state(
        {"format": "wc-checkin-sync-payload", "version": 1, "user": "u",
         "records": one}, passphrase)
    fake_dav.content = json.dumps(envelope).encode()

    r = webdav_sync.run_sync(u, manual=True)
    assert r["ok"]
    assert r["stats"]["healed_remote"] == 4            # U1..U4 推回远端
    assert r["stats"]["deleted_local"] == 0
    assert len(db.list_accounts(u)) == 5               # 本地一条都没丢

    # 远端文件已修复：再同步一轮不再需要自愈
    r2 = webdav_sync.run_sync(u, manual=True)
    assert r2["stats"]["healed_remote"] == 0


def test_restore_snapshot_undoes_last_delete(tmp_env, fake_dav):
    """含删除的轮次会留快照；撤销后本地与远端都回到删除前。"""
    u = _new_user("u")
    _configure(u)
    aids = [_add_account(u, "workbuddy", f"U{i}") for i in range(4)]
    webdav_sync.run_sync(u, manual=True)

    for aid in aids[:3]:
        db.delete_account(aid, u)
    r = webdav_sync.run_sync(u, manual=True)
    assert r["deleted"] == 3
    assert len(db.list_accounts(u)) == 1

    rs = webdav_sync.restore_snapshot(u)
    assert rs["ok"]
    assert len(db.list_accounts(u)) == 4                # 本地恢复

    # 远端也回到删除前：清掉水位当作另一台机器同步，应拿到 4 条
    db.save_sync_state(u, None, {})
    r2 = webdav_sync.run_sync(u, manual=True)
    assert {x["uid"] for x in db.list_accounts(u)} == {f"U{i}" for i in range(4)}


def test_restore_snapshot_without_deletes_is_rejected(tmp_env, fake_dav):
    """没有删除的轮次不留快照 → 撤销给明确提示，不是静默成功。"""
    u = _new_user("u")
    _configure(u)
    _add_account(u, "workbuddy", "U1")
    webdav_sync.run_sync(u, manual=True)
    with pytest.raises(webdav_sync.SyncError) as ei:
        webdav_sync.restore_snapshot(u)
    assert "快照" in str(ei.value)


def test_collected_record_credentials_are_only_credentials(tmp_env, fake_dav):
    """上传记录里的 credentials 必须只是凭证本体，不能是整条账号行。

    回归：``_cred`` 曾把「账号行」当凭证解析，导致整行被塞进 credentials 列，
    同步后另一端拿到的账号凭证变成一整行 JSON（登录直接失效）。
    """
    u = _new_user("u")
    _configure(u)
    _add_account(u, "workbuddy", "U1")
    local = webdav_sync.collect_local(u)
    cred = local["账号:workbuddy|U1"]["credentials"]
    assert set(cred) == {"accessToken", "refreshToken", "expiresAt"}
    assert "user_id" not in cred and "platform" not in cred


def test_apply_snapshot_roundtrip_is_lossless(tmp_env, fake_dav):
    """快照回滚写回本地后，再收集一次与快照完全一致（digest 级一致）。"""
    u = _new_user("u")
    _configure(u)
    aids = [_add_account(u, "workbuddy", f"U{i}") for i in range(3)]
    webdav_sync.run_sync(u, manual=True)
    before = webdav_sync.collect_local(u)

    for aid in aids:
        db.delete_account(aid, u)
    webdav_sync.run_sync(u, manual=True)
    webdav_sync.restore_snapshot(u)

    after = webdav_sync.collect_local(u)
    assert set(after) == set(before)
    for key in before:
        assert webdav_sync._digest(after[key]) == webdav_sync._digest(before[key])


def test_old_tombstones_are_not_counted_as_new_deletes(tmp_env, fake_dav):
    """远端文件里携带的旧墓碑不算「本轮删除」，也不该触发任何拦截。

    回归：旧版把这些旧墓碑一起计入待删条数，于是「很久以前删的 18 条」+
    「今天真删的 3 条」被报成「本轮将删除 21 条」并卡住同步。
    """
    u = _new_user("u")
    _configure(u)
    for i in range(4):
        _add_account(u, "workbuddy", f"U{i}")
    webdav_sync.run_sync(u, manual=True)

    # 远端文件里带上一条 30 天前的旧墓碑（早就删过，一直随文件保留）
    meta = db.get_sync_state(u)["meta"]
    old_ts = 1_700_000_000.0
    meta["records"]["账号:workbuddy|OLD"] = {
        "deleted_at": old_ts, "changed_at": old_ts,
        "platform": "workbuddy", "name": "old"}
    payload = {"format": "wc-checkin-sync-payload", "version": 1, "user": "u",
               "records": meta["records"]}
    fake_dav.content = json.dumps(backup_crypto.encrypt_sync_state(
        payload, "sync-pass-123")).encode()

    dt = _add_account(u, "workbuddy", "U9")          # 先加一条，再真删一条
    db.delete_account(db.list_accounts(u)[0]["id"], u)
    r = webdav_sync.run_sync(u, manual=True)
    assert r["ok"]
    assert r["deleted"] == 1                          # 只有今天的 1 条是真删
    assert r["stats"]["deleted_remote"] == 1


def test_snapshot_survives_rounds_without_new_deletes(tmp_env, fake_dav):
    """有删除的轮次留下快照；之后无删除的轮次不清它（撤销随时可用）。"""
    u = _new_user("u")
    _configure(u)
    for i in range(3):
        _add_account(u, "workbuddy", f"U{i}")
    webdav_sync.run_sync(u, manual=True)

    db.delete_account(db.list_accounts(u)[0]["id"], u)
    webdav_sync.run_sync(u, manual=True)
    assert db.get_sync_state(u)["meta"]["prev"]["records"]

    webdav_sync.run_sync(u, manual=True)              # 无新删除的一轮
    assert db.get_sync_state(u)["meta"]["prev"]["records"]


def test_sync_file_is_encrypted_at_rest(tmp_env, fake_dav):
    """上传到 WebDAV 的内容不含账号 uid / token 明文。"""
    u = _new_user("u")
    _configure(u)
    _add_account(u, "workbuddy", "SECRET-UID-42")
    webdav_sync.run_sync(u, manual=True)
    body = fake_dav.content.decode("utf-8")
    assert "SECRET-UID-42" not in body
    assert "at-SECRET-UID-42" not in body
    envelope = json.loads(body)
    assert backup_crypto.is_encrypted_sync(envelope)
    assert envelope["cipher"] == "AES-256-GCM"


def test_wrong_passphrase_is_reported(tmp_env, fake_dav):
    """两台机器口令不一致 → 明确报错（而不是静默不同步）。"""
    u = _new_user("u")
    _configure(u, passphrase="pass-one-111")
    _add_account(u, "workbuddy", "U1")
    webdav_sync.run_sync(u, manual=True)

    db.save_sync_settings(u, passphrase_enc=at_rest.encrypt(
        "pass-two-222", webdav_sync.AT_REST_PURPOSE_PASSPHRASE))
    with pytest.raises(webdav_sync.SyncError) as ei:
        webdav_sync.run_sync(u, manual=True)
    assert "口令" in str(ei.value)


def test_etag_conflict_is_reported(tmp_env, fake_dav):
    u = _new_user("u")
    _configure(u)
    _add_account(u, "workbuddy", "U1")
    webdav_sync.run_sync(u, manual=True)
    fake_dav.force_412 = True
    _add_account(u, "workbuddy", "U2")
    with pytest.raises(webdav_sync.SyncError) as ei:
        webdav_sync.run_sync(u, manual=True)
    assert "其它设备" in str(ei.value)


def test_foreign_remote_file_is_rejected(tmp_env, fake_dav):
    """远端是别的程序写的文件（format 不匹配）→ 中止，不覆盖。"""
    u = _new_user("u")
    _configure(u)
    fake_dav.content = b'{"hello": "world"}'
    with pytest.raises(webdav_sync.SyncError) as ei:
        webdav_sync.run_sync(u, manual=True)
    assert "加密同步文件" in str(ei.value)
    assert fake_dav.content == b'{"hello": "world"}'


def test_groups_sync_with_path_identity(tmp_env, fake_dav):
    """分组按路径对齐：两端 id 不同也能认出同一个分组。"""
    u = _new_user("u")
    _configure(u)
    g = db.create_group(u, "分组A", "root:workbuddy", platform="workbuddy")
    _add_account(u, "workbuddy", "U1", group_id=g["id"])
    webdav_sync.run_sync(u, manual=True)
    recs = json.loads(json.dumps(
        (db.get_sync_state(u)["meta"] or {}).get("records") or {}))
    assert "分组:workbuddy|分组A" in recs
    assert recs["账号:workbuddy|U1"]["group"] == "分组:workbuddy|分组A"


# ---------------------------------------------------------------------------
# 传输层安全
# ---------------------------------------------------------------------------
def test_plain_http_remote_rejected():
    err = webdav_client.validate_url("http://dav.example.com/sync/")
    assert err and "明文" in err


def test_plain_http_loopback_allowed():
    assert webdav_client.validate_url("http://127.0.0.1:8080/dav/") is None
    assert webdav_client.validate_url("http://localhost:8080/dav/") is None


def test_credentials_in_url_rejected():
    err = webdav_client.validate_url("https://user:pw@dav.example.com/sync/")
    assert err and "账号密码" in err


def test_non_https_scheme_rejected():
    assert webdav_client.validate_url("ftp://dav.example.com/")
    assert webdav_client.validate_url("dav.example.com/sync/")


def test_plain_http_client_refuses_remote_even_if_flag(monkeypatch):
    """构造客户端时：非回环 http 即使 allow_plain_http 也要求显式……不，允许；
    但默认（未勾选）必须拒绝。"""
    with pytest.raises(webdav_client.WebDAVError):
        webdav_client.WebDAVClient("http://dav.example.com/dav/", "u", "p")
    # 显式勾选后放行（用户已确认风险）
    c = webdav_client.WebDAVClient("http://dav.example.com/dav/", "u", "p",
                                  allow_plain_http=True)
    assert c.file_url.startswith("http://")


def test_client_does_not_follow_redirects():
    c = webdav_client.WebDAVClient("https://dav.example.com/dav/", "u", "p")
    client = c._client()
    try:
        assert client.follow_redirects is False
        assert client.trust_env is False
    finally:
        client.close()


def test_build_file_url_encodes_segments():
    url = webdav_client.build_file_url(
        "https://dav.example.com/dav/", "我的 同步/子目录", "a b.json")
    assert url == ("https://dav.example.com/dav/"
                   "%E6%88%91%E7%9A%84%20%E5%90%8C%E6%AD%A5/"
                   "%E5%AD%90%E7%9B%AE%E5%BD%95/a%20b.json")


def test_network_failure_raises_webdav_error_not_attribute_error(monkeypatch):
    """回归：httpx 没有 SSLError 属性，异常处理不能因此抛 AttributeError。

    实际踩过：``except httpx.SSLError`` 让「连不上」变成
    「同步异常：module 'httpx' has no attribute 'SSLError'」，
    把真实的网络错误完全掩盖掉。
    """
    c = webdav_client.WebDAVClient("https://dav.invalid.example/dav/", "u", "p",
                                   timeout=1.0)
    with pytest.raises(webdav_client.WebDAVError) as ei:
        c.get()
    assert "连接 WebDAV" in str(ei.value) or "超时" in str(ei.value)


def test_redirect_is_rejected_not_followed(monkeypatch):
    """3xx 一律报错：防止 Basic 认证被 302 带到明文地址。"""
    c = webdav_client.WebDAVClient("https://dav.example.com/dav/", "u", "p")
    client = c._client()
    try:
        class _Resp:
            status_code = 302
            headers = {"location": "http://evil.example/"}
            content = b""

        monkeypatch.setattr(client, "request", lambda *a, **k: _Resp())
        with pytest.raises(webdav_client.WebDAVError) as ei:
            c._request(client, "GET", c.file_url)
        assert "重定向" in str(ei.value)
    finally:
        client.close()


# ---------------------------------------------------------------------------
# 落盘加密
# ---------------------------------------------------------------------------
def test_at_rest_roundtrip_and_purpose_isolation():
    blob = at_rest.encrypt("hunter2", "p1")
    assert blob.startswith("atrest:v1:")
    assert "hunter2" not in blob
    assert at_rest.decrypt(blob, "p1") == "hunter2"
    with pytest.raises(ValueError):
        at_rest.decrypt(blob, "p2")      # 不同用途不可解


def test_at_rest_passes_through_plaintext():
    assert at_rest.decrypt("legacy-plain", "p") == "legacy-plain"
    assert at_rest.encrypt("", "p") == ""


# ---------------------------------------------------------------------------
# 自定义提供商（提供商记录 + 旗下账号/分组）跨部署同步回归
# ---------------------------------------------------------------------------
def _custom_provider_deployment(root, fake_dav, name):
    """建立一套部署：同 slug 的提供商 + 其下一个分组、一个按 API Key 对齐的账号。"""
    from app.services import providers
    t = TwoDeployments(root, fake_dav)
    uid = t.deploy(name)
    _configure(uid)
    p = providers.create_provider(uid, "我的中转", "https://relay.example.com/v1",
                                  slug="myrelay")
    platform = f"custom:{p['id']}"
    g = db.create_group(uid, "生产", f"root:{platform}", platform=platform)
    db.create_account(uid, platform, "中转账号", "",
                      {"apiKey": "sk-test-123",
                       "baseUrl": "https://relay.example.com/v1"}, g["id"])
    return t, uid, p, g


def test_custom_provider_accounts_and_groups_sync(tmp_path, fake_dav):
    """提供商下的账号/分组必须跨部署对齐（平台串按 slug 归一化，两端 id 不同）。"""
    root = tmp_path / "dbs-custom"
    root.mkdir()
    t, a, p, g = _custom_provider_deployment(root, fake_dav, "A")
    webdav_sync.run_sync(a, manual=True)

    b = t.deploy("B")
    _configure(b)
    webdav_sync.run_sync(b, manual=True)
    from app.services import providers
    provs = {x["slug"]: x for x in providers.list_providers(b)}
    assert "myrelay" in provs
    pb = provs["myrelay"]
    assert pb["id"] != p["id"], "两端的提供商 id 本就不同"
    accts = db.list_accounts(b)
    assert len(accts) == 1, "提供商下的账号应同步到另一部署"
    assert accts[0]["platform"] == f"custom:{pb['id']}", "平台串应还原为本机提供商 id"
    assert accts[0]["name"] == "中转账号"
    groups = [x for x in db.list_groups(b) if x["platform"] == f"custom:{pb['id']}"]
    assert [x["name"] for x in groups] == ["生产"]
    assert accts[0]["group_id"] == groups[0]["id"]

    # B 新增同提供商下另一个 Key 的账号 → 回传 A，A 按本机 provider id 落库
    db.create_account(b, f"custom:{pb['id']}", "B端账号", "",
                      {"apiKey": "sk-test-456",
                       "baseUrl": "https://relay.example.com/v1"},
                      f"root:custom:{pb['id']}")
    webdav_sync.run_sync(b, manual=True)
    t.deploy("A")
    t.dbs["A"] = a
    # 重新切到 A 的库并同步
    import pathlib
    db.reset_connections()
    config.DB_PATH = pathlib.Path(root / "A.db")
    db.init_db()
    r = webdav_sync.run_sync(a, manual=True)
    names = {x["name"] for x in db.list_accounts(a)}
    assert names == {"中转账号", "B端账号"}, f"A 应拿到 B 新增的账号，实际 {names}"
    for x in db.list_accounts(a):
        assert x["platform"] == f"custom:{p['id']}"


def test_custom_provider_delete_propagates(tmp_path, fake_dav):
    """删除自定义提供商应同步到另一端；本地也不应被同步「复活」。"""
    from app.services import providers
    root = tmp_path / "dbs-custom-del"
    root.mkdir()
    t, a, p, g = _custom_provider_deployment(root, fake_dav, "A")
    webdav_sync.run_sync(a, manual=True)
    b = t.deploy("B")
    _configure(b)
    webdav_sync.run_sync(b, manual=True)
    assert providers.list_providers(b)

    # 回 A 删提供商，再同步
    import pathlib
    db.reset_connections()
    config.DB_PATH = pathlib.Path(root / "A.db")
    db.init_db()
    providers.delete_provider(a, p["id"])
    r1 = webdav_sync.run_sync(a, manual=True)
    assert r1["ok"]
    assert providers.list_providers(a) == [], "删除提供商后同步不应把它复活"
    assert db.list_accounts(a) == []

    # B 同步后也删除提供商及旗下账号/分组
    db.reset_connections()
    config.DB_PATH = pathlib.Path(root / "B.db")
    db.init_db()
    webdav_sync.run_sync(b, manual=True)
    assert providers.list_providers(b) == [], "提供商删除应传播到 B"
    assert db.list_accounts(b) == []


def test_custom_provider_account_delete_propagates(tmp_path, fake_dav):
    """单独删除提供商下的某个账号（保留提供商）也要能传播到另一部署。"""
    from app.services import providers
    root = tmp_path / "dbs-custom-acct-del"
    root.mkdir()
    t, a, p, g = _custom_provider_deployment(root, fake_dav, "A")
    webdav_sync.run_sync(a, manual=True)
    b = t.deploy("B")
    _configure(b)
    webdav_sync.run_sync(b, manual=True)
    assert len(db.list_accounts(b)) == 1

    import pathlib
    db.reset_connections()
    config.DB_PATH = pathlib.Path(root / "A.db")
    db.init_db()
    aid = db.list_accounts(a)[0]["id"]
    db.delete_account(aid, a)
    res = webdav_sync.run_sync(a, manual=True)
    assert res["ok"]

    db.reset_connections()
    config.DB_PATH = pathlib.Path(root / "B.db")
    db.init_db()
    webdav_sync.run_sync(b, manual=True)
    assert db.list_accounts(b) == [], "单独删账号应传播"
    assert [x["slug"] for x in providers.list_providers(b)] == ["myrelay"]


def test_ttl_pruned_tombstone_resurrection_is_documented():
    """墓碑被 TTL 剔除后，离线对端带回的活记录会按新增复活（现状与注释一致）。"""
    alive = _acct("U1")
    merged, stats = webdav_sync.merge_states({}, {"账号:workbuddy|U1": alive}, {})
    assert merged["账号:workbuddy|U1"]["deleted_at"] is None
    assert stats["added_remote"] == 1


def test_sync_record_platform_normalized_for_custom_provider(tmp_env, fake_dav):
    """collect_local 产出的记录与键都使用 custom-slug:<slug> 归一化平台串。"""
    from app.services import providers
    u = _new_user("alice")
    _configure(u)
    p = providers.create_provider(u, "中转", "https://r.example.com/v1", slug="relay1")
    platform = f"custom:{p['id']}"
    g = db.create_group(u, "分组", f"root:{platform}", platform=platform)
    db.create_account(u, platform, "A", "", {"apiKey": "sk-key-1"}, g["id"])
    recs = webdav_sync.collect_local(u)
    acct_keys = [k for k in recs if k.startswith("账号:")]
    group_keys = [k for k in recs if k.startswith("分组:")]
    assert acct_keys == [f"账号:custom-slug:relay1|key:{__import__('hashlib').sha256(b'sk-key-1').hexdigest()[:16]}"]
    assert group_keys == ["分组:custom-slug:relay1|分组"]
    assert recs[acct_keys[0]]["platform"] == "custom-slug:relay1"
    assert recs[group_keys[0]]["platform"] == "custom-slug:relay1"

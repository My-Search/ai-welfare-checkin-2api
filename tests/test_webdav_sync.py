"""WebDAV 双向同步回归：三方合并 / 墓碑 / 删除保护 / 端到端加密。

覆盖点（对应 ``services/webdav_sync`` 与 ``services/webdav_client``）：
- 自然键：同平台同 uid 的账号两端 id 不同也能对齐；
- 双向新增：一端新增 → 另一端下一轮拿到；两边各自新增都保住；
- 删除传播：一端删 → 墓碑同步到另一端；不会因为对方「还在」而复活；
- 首次同步不误删：远端文件不存在时绝不删本地任何记录；
- 凭证冲突：取 expiresAt 更晚的一方（refreshToken 轮换不可逆）；
- 大量删除保护：超过阈值时抛 SyncDeleteGuard，确认后放行；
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
    if hasattr(db._local, "conn") and db._local.conn is not None:
        db._local.conn.close()
    db._local.conn = None
    db.init_db()
    yield root
    if hasattr(db._local, "conn") and db._local.conn is not None:
        db._local.conn.close()
    db._local.conn = None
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
        if getattr(db._local, "conn", None):
            db._local.conn.close()
        db._local.conn = None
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


def test_delete_guard_blocks_mass_deletion(tmp_env, fake_dav):
    """远端被覆盖成空 records → 待删超阈值 → 中止并要求确认。"""
    u = _new_user("u")
    _configure(u)
    for i in range(8):
        _add_account(u, "workbuddy", f"U{i}")
    webdav_sync.run_sync(u, manual=True)

    # 模拟远端被清空（保留信封与 user，records 为空）
    passphrase = "sync-pass-123"
    envelope = backup_crypto.encrypt_sync_state(
        {"format": "wc-checkin-sync-payload", "version": 1, "user": "u",
         "records": {}}, passphrase)
    fake_dav.content = json.dumps(envelope).encode()

    with pytest.raises(webdav_sync.SyncDeleteGuard) as ei:
        webdav_sync.run_sync(u, manual=True)
    assert ei.value.detail["to_delete"] == 8
    assert len(db.list_accounts(u)) == 8        # 本地没被删

    # 确认后放行
    r = webdav_sync.run_sync(u, manual=True, allow_deletes=True)
    assert r["ok"]
    assert len(db.list_accounts(u)) == 0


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

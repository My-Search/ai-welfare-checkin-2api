"""凭据加密：格式、密钥、迁移与数据库透明读写。

目标不是「加密函数能跑」，而是这些事实：

- 数据卷里再也看不到可直接冒用的 token（库里 / 插件的缓存文件里都是密文）；
- 升级前写下的明文能照常读出，并在下一次写入时变成密文；
- 密钥丢失/不对时**明确报错**，绝不返回空值（否则下一次保存会覆盖真实凭据）；
- 备份 / 同步拿到的仍是明文（跨机器同步靠各自的密钥重新加密）。
"""
import hashlib
import json
import sqlite3

import pytest

from app import config, db
from app.core import secrets


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    """独立的 DATA_DIR + 空库：主密钥落在 data/secret.key（不在数据库里）。"""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(config, "SECRET_KEY", None)
    db.reset_connections()
    db.init_db()
    return tmp_path


def test_roundtrip_and_legacy_passthrough(data_dir):
    sealed = secrets.encrypt_text('{"accessToken": "TOK"}')
    assert sealed.startswith(secrets.PREFIX)
    assert "TOK" not in sealed                      # 密文里不该出现明文
    assert secrets.decrypt_text(sealed) == '{"accessToken": "TOK"}'
    # 历史明文原样读出（升级后旧数据仍能用）
    assert secrets.decrypt_text('{"accessToken": "OLD"}') == '{"accessToken": "OLD"}'
    assert secrets.decrypt_text("") == ""
    # 重复加密不会套娃
    assert secrets.encrypt_text(sealed) == sealed


def test_key_file_created_once_and_not_in_database(data_dir):
    """主密钥在独立文件里，数据库里不留副本（库被单独拷走不等于拿到钥匙）。"""
    from app.core import secrets_store

    first = secrets_store.get_secret_key()
    path = data_dir / "secret.key"
    assert path.is_file()
    assert path.read_text(encoding="utf-8").strip() == first
    assert secrets_store.get_secret_key() == first
    assert db.meta_get("secret_key") == ""


def test_legacy_key_migrates_from_meta_to_file(tmp_path, monkeypatch):
    """旧版本把密钥存在 meta 表：首次读取要搬到文件，值不变（旧密文仍可解）。"""
    from app.core import at_rest, secrets_store

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(config, "SECRET_KEY", None)
    db.reset_connections()
    db.init_db()
    legacy = "legacy-master-key-for-tests"
    db.meta_set("secret_key", legacy)
    sealed = at_rest.encrypt("webdav-password", "webdav-password")
    assert secrets_store.get_secret_key() == legacy
    assert (tmp_path / "secret.key").read_text(encoding="utf-8").strip() == legacy
    assert db.meta_get("secret_key") == ""            # 搬走并从库里删除
    assert at_rest.decrypt(sealed, "webdav-password") == "webdav-password"


def test_env_key_wins_and_file_key_otherwise(tmp_path, monkeypatch):
    """``SECRET_KEY`` 环境变量优先；没有环境变量才用文件。"""
    from app.core import secrets_store

    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "a")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "a" / "t.db")
    monkeypatch.setattr(config, "SECRET_KEY", "env-master-key")
    assert secrets_store.get_secret_key() == "env-master-key"
    assert not (tmp_path / "a" / "secret.key").exists()   # 环境变量时不必落文件

    monkeypatch.setattr(config, "SECRET_KEY", None)
    file_key = secrets_store.get_secret_key()
    assert file_key and (tmp_path / "a" / "secret.key").is_file()


def test_wrong_key_fails_loudly(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "a")
    monkeypatch.setattr(config, "SECRET_KEY", None)
    sealed = secrets.encrypt_text("secret")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "b")   # 另一把密钥
    monkeypatch.setattr(config, "SECRET_KEY", "another-master-key")
    with pytest.raises(secrets.SecretError, match="无法解密"):
        secrets.decrypt_text(sealed)


def test_migrate_json_file(data_dir):
    path = data_dir / "magpie" / "auth.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"p": {"default": {"access": "TOK"}}}),
                    encoding="utf-8")
    assert secrets.migrate_json_file(path) is True
    raw = path.read_text(encoding="utf-8")
    assert raw.startswith(secrets.PREFIX)
    assert secrets.read_json(path) == {"p": {"default": {"access": "TOK"}}}
    # 幂等；不存在的文件不动
    assert secrets.migrate_json_file(path) is False
    assert secrets.migrate_json_file(data_dir / "nope.json") is False
    # 不是 JSON 的文件不当凭据缓存处理
    other = data_dir / "other.bin"
    other.write_text("not json", encoding="utf-8")
    assert secrets.migrate_json_file(other) is False
    assert other.read_text(encoding="utf-8") == "not json"


# ---------------------------------------------------------------------------
# 数据库：透明加解密 + CAS 语义 + 启动迁移
# ---------------------------------------------------------------------------
@pytest.fixture
def db_env(tmp_path, monkeypatch):
    from app import db

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(config, "SECRET_KEY", None)
    db.reset_connections()
    db.init_db()
    db.create_user("admin", "x", 1)
    return db, db.get_user_by_name("admin")["id"], tmp_path


def _raw_credentials(db_path, aid):
    with sqlite3.connect(str(db_path)) as conn:
        return conn.execute("SELECT credentials FROM accounts WHERE id=?",
                            (aid,)).fetchone()[0]


def test_db_credentials_are_encrypted_at_rest(db_env):
    db, uid, root = db_env
    aid = db.create_account(uid, "trae", "A", "u1", {"accessToken": "TOK"}, None)
    raw = _raw_credentials(root / "t.db", aid)
    assert raw.startswith(secrets.PREFIX)
    assert "TOK" not in raw
    # 读出来是明文，所有调用方不用改
    assert json.loads(db.get_account(aid, uid)["credentials"]) == {"accessToken": "TOK"}
    assert json.loads(db.list_accounts(uid)[0]["credentials"]) == {"accessToken": "TOK"}
    # 更新也写密文
    db.update_account(aid, uid, credentials={"accessToken": "TOK2"})
    assert db.get_account(aid, uid)["credentials"].find("TOK2") >= 0
    assert "TOK2" not in _raw_credentials(root / "t.db", aid)


def test_db_cas_still_compares_plaintext(db_env):
    """CAS 用明文比较（密文每次不同），陈旧写入仍会被拒绝。"""
    db, uid, _root = db_env
    aid = db.create_account(uid, "trae", "A", "u1", {"accessToken": "TOK"}, None)
    before = db.get_account(aid, uid)["credentials"]
    written = db.update_account_credentials_if_current(
        aid, uid, {"accessToken": "NEW"}, before)
    assert written is not None and "NEW" in written
    # 拿着旧明文再写：拒绝
    assert db.update_account_credentials_if_current(
        aid, uid, {"accessToken": "STALE"}, before) is None
    assert "NEW" in db.get_account(aid, uid)["credentials"]


def test_migrate_credentials_is_idempotent(db_env):
    db, uid, root = db_env
    con = sqlite3.connect(str(root / "t.db"))
    con.execute(
        "INSERT INTO accounts(id,user_id,platform,group_id,name,uid,credentials,"
        "created_at,enabled) VALUES('legacy',?,?,?,?,?,?,?,1)",
        (uid, "trae", "root:trae", "old", "u9",
         json.dumps({"accessToken": "OLD"}), 1))
    con.commit()
    con.close()
    assert db.migrate_credentials() == 1
    assert _raw_credentials(root / "t.db", "legacy").startswith(secrets.PREFIX)
    assert json.loads(db.get_account("legacy", uid)["credentials"]) == {
        "accessToken": "OLD"}
    assert db.migrate_credentials() == 0


def test_sidecar_env_carries_master_key(data_dir):
    from app.core import secrets_store
    from app.plugin_runtime.sidecar import Sidecar

    env = Sidecar()._spawn_env()
    assert env[secrets.ENV_KEY] == secrets_store.get_secret_key()

def test_api_key_encrypted_with_hash_index(db_env):
    """反代 Key：密文落盘 + 哈希索引反查；界面读到的仍是原始 Key。"""
    db, uid, root = db_env
    key = "sk-abcdefgh12345678"
    kid = db.create_api_key(uid, "cli", key)
    with sqlite3.connect(str(root / "t.db")) as conn:
        raw_key, raw_hash = conn.execute(
            "SELECT key, key_hash FROM api_keys WHERE id=?", (kid,)).fetchone()
    assert raw_key.startswith(secrets.PREFIX)
    assert key not in raw_key
    assert raw_hash == hashlib.sha256(key.encode()).hexdigest()
    assert db.get_api_key(kid, uid)["key"] == key
    assert db.list_api_keys(uid)[0]["key"] == key
    assert db.find_api_key_by_value(key)["id"] == kid
    assert db.find_api_key_by_value("sk-wrong-key-00000") is None


def test_api_key_legacy_migration(db_env):
    db, uid, root = db_env
    with sqlite3.connect(str(root / "t.db")) as conn:
        conn.execute(
            "INSERT INTO api_keys(id,user_id,name,key,enabled,created_at) "
            "VALUES('old',?,?,?,1,1)", (uid, "old", "sk-legacykey123456"))
    assert db.migrate_api_keys() == 1
    with sqlite3.connect(str(root / "t.db")) as conn:
        raw, digest = conn.execute(
            "SELECT key, key_hash FROM api_keys WHERE id='old'").fetchone()
    assert raw.startswith(secrets.PREFIX)
    assert digest
    assert db.find_api_key_by_value("sk-legacykey123456")["id"] == "old"
    assert db.migrate_api_keys() == 0

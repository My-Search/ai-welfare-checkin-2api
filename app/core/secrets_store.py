"""SECRET_KEY 管理：环境变量优先，否则首次启动生成并持久化到 data/。"""
from .. import config, db


def get_secret_key() -> str:
    if config.SECRET_KEY:
        return config.SECRET_KEY
    key = db.meta_get("secret_key")
    if not key:
        from .security import new_token
        key = new_token(32)
        db.meta_set("secret_key", key)
    return key

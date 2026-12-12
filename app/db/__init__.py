"""SQLite 数据层（包）：按领域拆文件，对外仍是 ``from app import db``。

- ``core``     连接缓存 / 版本账本迁移（app/update.sql）/ meta / 凭据编解码
- ``users``    用户、会话、用户级平台顺序
- ``groups``   账号分组
- ``custom``   自定义提供商
- ``accounts`` 平台账号（含账号/分组删除时的同步意图记录）
- ``api_keys`` 反代 API Key（密文存储 + 哈希反查）
- ``proxy_logs`` / ``usage`` / ``logs`` / ``flows`` / ``entries``
- ``sync``     WebDAV 同步设置与删除意图日志

调用方只见这一个命名空间：下面统一导出，避免上层记模块路径。拆分的目的是
让每张表/每组 SQL 有明确归属，同时保留「数据层只依赖 core」的单向关系。
"""
from .core import (  # noqa: F401
    db,
    now_ts,
    new_id,
    init_db,
    meta_get,
    meta_set,
    migrate_credentials,
    reset_connections,
)

from .users import (  # noqa: F401
    user_count,
    get_user_by_name,
    get_user,
    create_user,
    create_session,
    get_session,
    delete_session,
    purge_expired_sessions,
    list_users,
    get_user_schedule,
    set_user_schedule,
    set_user_done_slots,
    set_user_log_retention,
    reset_first_admin_password,
    update_user,
    delete_user,
    list_user_platform_order,
    reorder_user_platforms,
)

from .groups import (  # noqa: F401
    list_groups,
    get_group,
    create_group,
    rename_group,
    move_group,
    delete_group,
)

from .custom import (  # noqa: F401
    list_custom_providers,
    get_custom_provider,
    find_custom_provider_by_slug,
    create_custom_provider,
    update_custom_provider,
    delete_custom_provider,
)

from .accounts import (  # noqa: F401
    list_accounts,
    get_account,
    get_account_by_id,
    find_account_by_uid,
    create_account,
    wipe_accounts_and_groups,
    update_account,
    update_account_credentials_if_current,
    delete_account,
    list_orphan_accounts,
    delete_orphan_accounts,
    delete_platform_data,
    set_account_result,
    set_account_quota,
)

from .api_keys import (  # noqa: F401
    migrate_api_keys,
    list_api_keys,
    get_api_key,
    find_api_key_by_value,
    create_api_key,
    update_api_key,
    delete_api_key,
    touch_api_key,
)

from .proxy_logs import (  # noqa: F401
    add_proxy_log,
    list_proxy_logs,
    count_proxy_logs,
    list_proxy_logs_page,
    clear_proxy_logs,
    purge_expired_logs,
)

from .usage import (  # noqa: F401
    bump_usage_daily,
    list_usage_daily,
    purge_expired_usage,
)

from .entries import (  # noqa: F401
    list_entry_models,
    get_entry_model,
    find_entry_model_by_name,
    create_entry_model,
    update_entry_model,
    delete_entry_model,
    list_entry_members,
    add_entry_member,
    update_entry_member,
    delete_entry_member,
    reorder_entry_members,
    reorder_entry_models,
    list_entry_member_stats,
    upsert_entry_member_stats,
    delete_entry_member_stats,
)

from .logs import (  # noqa: F401
    add_log,
    list_logs,
    clear_logs,
)

from .flows import (  # noqa: F401
    create_oauth_flow,
    get_oauth_flow,
    get_oauth_flow_by_flow_id,
    count_active_flows,
    finish_oauth_flow,
    update_oauth_flow_context,
    claim_oauth_flow,
    purge_expired_flows,
)

from .sync import (  # noqa: F401
    get_sync_settings,
    list_sync_settings,
    save_sync_settings,
    get_sync_state,
    save_sync_state,
    delete_sync_data,
    deletion_origin,
    get_sync_delete_keys,
    clear_sync_deletes,
    prune_sync_deletes,
)

from .usage import USAGE_RETENTION_DAYS  # noqa: F401

/** 领域类型。后端接口大量使用动态 JSON 字段，因此已知字段给出精确类型，其余保留索引签名。 */

/* eslint-disable @typescript-eslint/no-explicit-any */

export interface User {
  id: string;
  username: string;
  is_admin: boolean;
  created_at?: number;
  [k: string]: any;
}

export interface PlatformAuth {
  type?: string;
  sms?: { [k: string]: any } | null;
  [k: string]: any;
}

export interface PlatformMeta {
  key: string;
  label: string;
  namePrefix?: string;
  addable?: boolean;
  order?: number;
  logo?: string;
  glyph?: string;
  extra?: { statLogo?: string; [k: string]: any };
  auth?: PlatformAuth;
  paste?: boolean | Record<string, any>;
  credentialDisplay?: string;
  [k: string]: any;
}

export interface QuotaSegment {
  remaining: number;
  expires_at?: number | null;
  source?: string;
  kind?: string;
  platform?: string;
  [k: string]: any;
}

export interface Quota {
  ok?: boolean;
  expired?: boolean;
  unlimited?: boolean;
  error?: string;
  remaining?: number;
  segments?: QuotaSegment[];
  membership_expire?: number | null;
  membership_next_billing?: number | null;
  reset_at?: number | null;
  [k: string]: any;
}

export interface ProxyRuntimeState {
  disabled?: boolean;
  reason?: string;
  cooling?: boolean;
  partial?: boolean;
  cooldown_until?: number | null;
  cooling_models?: string[];
  cooling_channels?: string[];
  usable_channels?: string[];
  in_flight?: number;
  max_concurrency?: number;
  [k: string]: any;
}

export interface Account {
  account_id?: string;
  id?: string;
  platform: string;
  uid?: string;
  name: string;
  enabled?: boolean | number;
  proxy_enabled?: boolean;
  status?: string;
  last_ok?: boolean | number | null;
  last_status?: string;
  checked_at?: number | null;
  quota?: Quota | null;
  quota_updated_at?: number | null;
  /** 新增账号后首次签到 + 额度刷新仍在进行（后端 account_prepare 状态） */
  preparing?: boolean;
  proxy?: ProxyRuntimeState | null;
  token_info?: Record<string, any> | null;
  credentials?: unknown;
  expires_at?: number | null;
  [k: string]: any;
}

/** 新增账号提交成功后回传父组件的准备任务描述（等待首次签到/额度刷新完成）。 */
export interface AccountSetupInfo {
  id: string;
  platform: string;
  hasCheckin: boolean;
}

/** 账号树节点：平台分组 / 账号 / 自定义分组（后端返回结构以 /api/tree 为准）。 */
export interface TreeNode {
  type?: string;
  kind?: string;
  key?: string;
  id?: string;
  name?: string;
  label?: string;
  platform?: string;
  icon?: string;
  children?: TreeNode[];
  accounts?: Account[];
  count?: number;
  [k: string]: any;
}

export interface ApiKeyRow {
  id: string;
  name: string;
  prefix?: string;
  key_prefix?: string;
  calls?: number;
  call_count?: number;
  last_used_at?: number | null;
  enabled?: boolean | number;
  created_at?: number;
  [k: string]: any;
}

/** 聚合路由入口模型（/api/entries） */
export interface EntryMember {
  id: string;
  entry_id?: string;
  platform: string;
  model: string;
  model_name?: string;
  weight?: number;
  mode?: string;
  effort?: string;
  enabled?: boolean;
  params?: Record<string, any>;
  [k: string]: any;
}

export interface Entry {
  id: string;
  name: string;
  description?: string;
  routing?: "ordered" | "sticky" | string;
  enabled?: boolean;
  members?: EntryMember[];
  created_at?: number;
  [k: string]: any;
}

/** /api/entries/flow/stream 推送的实时流事件 */
export interface FlowEvent {
  type?: string;
  entry_id?: string;
  member_id?: string;
  account_id?: string;
  platform?: string;
  state?: string;
  ok?: boolean;
  ts?: number;
  [k: string]: any;
}

export interface ToastMessage {
  id: number;
  text: string;
  type: "" | "ok" | "err" | "warn";
}
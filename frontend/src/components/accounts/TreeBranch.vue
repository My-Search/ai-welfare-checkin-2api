<script setup lang="ts">
/** 账号树节点：DOM 结构 / 类名 / data-* 属性与旧版 static/app-tree.js 逐项对齐，
 *  使 static/style.css 中的既有样式（含拖拽、窄屏与展开面板规则）原样生效。 */
import { computed, ref, watch } from "vue";

import { http } from "@/api/http";
import type { Account, TreeNode } from "@/api/types";
import AppIcon from "@/components/common/AppIcon.vue";
import CreditBar from "@/components/common/CreditBar.vue";
import PlatformIcon from "@/components/common/PlatformIcon.vue";
import QuotaDetail from "@/components/common/QuotaDetail.vue";
import { usePlatformStore } from "@/stores/platform";
import { useUiStore } from "@/stores/ui";
import { proxyStateOf, quotaState, statusClassFor, ZCODE_UNIT_HINT } from "@/utils/credits";
import { fmtDateTime } from "@/utils/format";
import { resetTreeDrag, rowKeyOf, treeDrag, type TreeActionPayload } from "./treeDrag";

const props = defineProps<{
  node: TreeNode;
  refreshingIds: Set<string>;
}>();

const emit = defineEmits<{ (e: "action", payload: TreeActionPayload): void }>();

const platforms = usePlatformStore();
const ui = useUiStore();

const isPlatform = computed(() => props.node.type === "platform");
const isAccount = computed(() => props.node.type === "account");
const children = computed<TreeNode[]>(() => (props.node.children as TreeNode[]) || []);
const hasChildren = computed(() => children.value.length > 0);
const collapsed = ref(false);
const detailOpen = ref(false);

const nodeId = computed(() => String(props.node.id || ""));
const platformKey = computed(() => String(props.node.platform || ""));
const isCustom = computed(() => platforms.isCustom(platformKey.value));
const ownRowKey = computed(() => rowKeyOf(props.node));

/* ---------- 拖动排序 / 移动 ---------- */
const dropClasses = computed(() => {
  if (treeDrag.overKey !== ownRowKey.value) return {};
  if (treeDrag.type === "platform") {
    return { "drop-before": treeDrag.dropPos === "drop-before", "drop-after": treeDrag.dropPos === "drop-after" };
  }
  return { "drop-target": true };
});
const rowClasses = computed(() => ({
  dragging: treeDrag.srcKey === ownRowKey.value,
  ...dropClasses.value,
}));

function onDragStart(ev: DragEvent): void {
  treeDrag.type = (props.node.type as typeof treeDrag.type) || "";
  treeDrag.active = true;
  if (treeDrag.type === "platform") {
    treeDrag.id = platformKey.value;
    treeDrag.platform = platformKey.value;
  } else {
    treeDrag.id = nodeId.value;
    treeDrag.platform = "";
  }
  treeDrag.srcKey = ownRowKey.value;
  ev.dataTransfer?.setData("text/plain", `${treeDrag.type}:${treeDrag.active ? treeDrag.id : ""}`);
  if (ev.dataTransfer) ev.dataTransfer.effectAllowed = "move";
}

function onDragEnd(): void {
  resetTreeDrag();
}

function onDragOver(ev: DragEvent): void {
  if (!treeDrag.active) return;
  if (treeDrag.type === "platform") {
    if (props.node.type !== "platform") return;
    ev.preventDefault();
    if (ev.dataTransfer) ev.dataTransfer.dropEffect = "move";
    const row = ev.currentTarget as HTMLElement;
    const rect = row.getBoundingClientRect();
    const after = ev.clientY > rect.top + rect.height / 2;
    treeDrag.overKey = ownRowKey.value;
    treeDrag.dropPos = after ? "drop-after" : "drop-before";
    return;
  }
  ev.preventDefault();
  treeDrag.overKey = ownRowKey.value;
  treeDrag.dropPos = "";
}

function onDragLeave(ev: DragEvent): void {
  const row = ev.currentTarget as HTMLElement;
  if (ev.relatedTarget && row.contains(ev.relatedTarget as Node)) return;
  if (treeDrag.overKey === ownRowKey.value) {
    treeDrag.overKey = "";
    treeDrag.dropPos = "";
  }
}

function onDrop(ev: DragEvent): void {
  ev.preventDefault();
  if (!treeDrag.active) return;
  const after = treeDrag.dropPos === "drop-after";
  if (treeDrag.type === "platform") {
    if (props.node.type !== "platform") { resetTreeDrag(); return; }
    const from = treeDrag.platform;
    const to = platformKey.value;
    resetTreeDrag();
    if (from && to && from !== to) emit("action", { op: "reorder-platform", from, to, after });
    return;
  }
  const dragType = treeDrag.type;
  const dragId = treeDrag.id;
  const targetId = nodeId.value;
  resetTreeDrag();
  if (!dragId || targetId === dragId) return;
  emit("action", { op: "drag-move", dragType, id: dragId, targetId });
}

/* ---------- 分组 / 平台行 ---------- */
const accountCount = computed(() => {
  const count = (node: TreeNode): number => {
    if (node.type === "account") return 1;
    return ((node.children as TreeNode[]) || []).reduce((sum, c) => sum + count(c), 0);
  };
  return count(props.node);
});

/* ---------- 账号行 ---------- */
const account = computed<Account>(() => props.node as unknown as Account);
const accountId = computed(() => nodeId.value);
const meta = computed(() => platforms.meta(platformKey.value));
const hasCheckin = computed(() => meta.value?.hasCheckin !== false);
const extra = computed<Record<string, any>>(() => meta.value?.extra || {});

const refreshing = computed(() => props.refreshingIds.has(accountId.value));
/** 新增账号首次签到/额度刷新进行中（后端 preparing）：不展示未查询/未签到 */
const preparing = computed(() => !!account.value.preparing);

/* 签到状态：行内文案可被单账号签到的轮询结果临时覆盖 */
const checking = ref(false);
const lastStatusOverride = ref("");
const lastOkOverride = ref<boolean | null>(null);
const lastCheckinOverride = ref<number | null>(null);

watch(() => account.value.last_status, (v) => { if (v) lastStatusOverride.value = ""; });

const statusInfo = computed<{ cls: string; text: string }>(() => {
  if (preparing.value) return { cls: "warn", text: "正在进行签到和刷新…" };
  if (checking.value) return { cls: "warn", text: "签到中…（限流会自动重试，约 1-2 分钟）" };
  if (meta.value?.hasCheckin === false) return { cls: "off", text: "无需签到" };
  const status = lastStatusOverride.value || account.value.last_status || "";
  if (!status) return { cls: "warn", text: "未签到" };
  const ok = lastOkOverride.value !== null ? lastOkOverride.value : account.value.last_ok;
  return { cls: statusClassFor(platformKey.value, status, ok), text: status };
});

const proxyInfo = computed(() => proxyStateOf(account.value));
const useFirst = computed(() => !!account.value.use_first);
const showFirst = computed(() => useFirst.value && account.value.proxy_enabled !== false && !!account.value.enabled);
const canRestoreProxy = computed(() => {
  const px = account.value.proxy || {};
  return !!account.value.enabled && account.value.proxy_enabled !== false && (px.cooling || px.disabled);
});
const quotaExpired = computed(() => !!account.value.quota?.expired);
const isTrae = computed(() => platformKey.value === "trae");
const isQoder = computed(() => platformKey.value === "qoder");
const isZcode = computed(() => platformKey.value === "zcode");
const quotaView = computed(() => quotaState(account.value.quota, platformKey.value, isCustom.value));
const lastCheckinAt = computed(() => lastCheckinOverride.value ?? account.value.last_checkin_at);
const toggleTitle = computed(() => (account.value.enabled ? "停用（仅退出反代，签到/续期照常）" : "启用"));

function quotaTip(): string {
  if (preparing.value) return "正在进行签到和刷新，完成后自动显示额度";
  if (isZcode.value && quotaView.value.cls === "ok") {
    const tokens = (account.value.quota as any)?.remaining;
    return tokens !== undefined && tokens !== null ? `${Number(tokens).toLocaleString()} token · ${ZCODE_UNIT_HINT}` : "额度";
  }
  return "额度";
}

async function doCheckin(): Promise<void> {
  if (checking.value || preparing.value) return;
  checking.value = true;
  lastStatusOverride.value = "";
  lastOkOverride.value = null;
  const deadline = Date.now() + 180000;
  try {
    await http.post(`/api/checkin/run/${accountId.value}`, {});
    while (Date.now() < deadline) {
      await new Promise((r) => window.setTimeout(r, 5000));
      try {
        const res = await http.get<{ checking?: boolean; last_status?: string; ok?: boolean; last_checkin_at?: number }>(
          `/api/accounts/${accountId.value}/status`,
        );
        if (res.checking) continue;
        if (res.last_status) {
          lastStatusOverride.value = res.last_status;
          lastOkOverride.value = res.ok ?? null;
          if (res.last_checkin_at) lastCheckinOverride.value = res.last_checkin_at;
          ui.toast(res.ok ? "签到成功" : "签到未成功", res.ok ? "ok" : "");
        }
        checking.value = false;
        emit("action", { op: "reload" });
        return;
      } catch { /* 轮询失败继续 */ }
    }
    checking.value = false;
  } catch (e) {
    checking.value = false;
    ui.toast((e as Error).message, "err");
    // 失败即放弃本地覆盖，恢复后端状态
    lastStatusOverride.value = "";
    lastOkOverride.value = null;
  }
}

function act(op: string, extraPayload: Partial<TreeActionPayload> = {}): void {
  emit("action", { op, ...extraPayload });
}
</script>

<template>
  <!-- 平台 / 分组 -->
  <div v-if="!isAccount" class="tree-node" :data-id="nodeId" :data-type="node.type" :data-platform="platformKey">
    <div
      class="tree-row"
      :class="[isPlatform ? 'platform-row' : '', rowClasses]"
      draggable="true"
      :title="isPlatform ? '拖动调整平台顺序（越靠上越靠前），点击展开 / 收起' : undefined"
      :data-drop="nodeId"
      @dragstart="onDragStart"
      @dragend="onDragEnd"
      @dragover="onDragOver"
      @dragleave="onDragLeave"
      @drop="onDrop"
      @click="isPlatform && (collapsed = !collapsed)"
    >
      <span v-if="isPlatform" class="tree-grip" title="拖动调整平台顺序">≡</span>
      <span
        class="tree-caret"
        :class="{ collapsed, 'leaf-hidden': !hasChildren && !isPlatform }"
        :data-toggle="nodeId"
        @click.stop="collapsed = !collapsed"
      >
        <AppIcon name="chevron-down" />
      </span>
      <PlatformIcon
        v-if="isPlatform"
        :platform="platformKey"
        cls=""
      />
      <span v-else class="platform-icon group"><AppIcon name="folder" /></span>
      <span class="tree-label">
        <template v-if="isPlatform">
          <span class="tree-name">{{ node.name }}</span>
        </template>
        <template v-else>
          <span
            class="tree-name name-editable"
            :data-rename="nodeId"
            :data-type="node.type"
            title="点击重命名"
            @click.stop="act('edit', { id: nodeId, type: 'group' })"
          >{{ node.name }}</span>
        </template>
        <span class="group-count">{{ accountCount }} 账号</span>
      </span>
      <span class="tree-actions">
        <button
          v-if="!isPlatform"
          class="icon-btn"
          type="button"
          title="编辑（改名 / 移动）"
          :data-edit="nodeId"
          data-type="group"
          @click.stop="act('edit', { id: nodeId, type: 'group' })"
        ><AppIcon name="pencil" /></button>
        <button
          class="icon-btn"
          type="button"
          title="添加子分组"
          :data-addgroup="nodeId"
          :data-platform="platformKey"
          @click.stop="act('add-group', { id: nodeId, platform: platformKey })"
        ><AppIcon name="folder-plus" /></button>
        <button
          v-if="!isPlatform"
          class="icon-btn danger"
          type="button"
          title="删除分组"
          :data-delgroup="nodeId"
          @click.stop="act('delete-group', { id: nodeId })"
        ><AppIcon name="trash" /></button>
        <template v-if="isPlatform && isCustom">
          <button
            class="icon-btn"
            type="button"
            title="编辑提供商（名称 / baseUrl / 模型表）"
            :data-edit-provider="platformKey"
            @click.stop="act('edit-provider', { platform: platformKey })"
          ><AppIcon name="pencil" /></button>
          <button
            class="icon-btn danger"
            type="button"
            title="删除提供商（连同其分组与账号）"
            :data-del-provider="platformKey"
            @click.stop="act('delete-provider', { platform: platformKey })"
          ><AppIcon name="trash" /></button>
        </template>
      </span>
    </div>
    <div class="tree-children" :class="{ 'collapsed-tree': collapsed }">
      <TreeBranch
        v-for="(c, i) in children"
        :key="`${c.type}:${c.id || c.platform || i}`"
        :node="c"
        :refreshing-ids="refreshingIds"
        @action="(p: TreeActionPayload) => emit('action', p)"
      />
      <div
        v-if="!hasChildren && !isPlatform"
        class="muted"
        style="padding: 4px 0 4px 30px; font-size: 12px"
      >（空分组）</div>
    </div>
  </div>

  <!-- 账号 -->
  <div
    v-else
    class="tree-node"
    :data-id="accountId"
    data-type="account"
    :data-platform="platformKey"
  >
    <div
      class="tree-row"
      :class="rowClasses"
      draggable="true"
      :data-drop="accountId"
      :data-row-account="accountId"
      title="点击查看额度详情"
      @dragstart="onDragStart"
      @dragend="onDragEnd"
      @dragover="onDragOver"
      @dragleave="onDragLeave"
      @drop="onDrop"
      @click="detailOpen = !detailOpen"
    >
      <span class="tree-caret" :class="{ collapsed: !detailOpen }"><AppIcon name="chevron-down" /></span>
      <PlatformIcon :platform="platformKey" cls="" />
      <span class="tree-label">
        <span class="tree-name" :title="account.name">{{ account.name }}</span>
      </span>
      <span
        class="account-status"
        :class="statusInfo.cls"
        :data-status="statusInfo.text"
        :title="statusInfo.text"
      >{{ statusInfo.text }}</span>
      <span
        v-if="showFirst"
        class="account-first"
        title="优先使用该账号：本平台优先只调度该账号；它冷却 / 停用 / 额度用尽后才使用其它账号"
      >优先</span>
      <span class="account-proxy" :class="proxyInfo.cls" :title="`反代状态：${proxyInfo.long}`">{{ proxyInfo.short }}</span>
      <span class="account-quota" :class="{ 'is-refreshing': refreshing || preparing }">
        <CreditBar
          v-if="!preparing && quotaView.hasBar"
          :segments="account.quota?.segments"
          :fallback="account.quota?.remaining"
          :platform="platformKey"
        />
        <span
          class="account-quota-text"
          :class="quotaView.cls"
          :title="quotaTip()"
        >{{ preparing ? "刷新中…" : refreshing ? "查询中…" : quotaView.text }}</span>
        <button
          class="icon-btn quota-refresh"
          type="button"
          :title="preparing ? '正在进行签到和刷新…' : refreshing ? '正在查询额度…' : '刷新额度'"
          :data-quota-refresh="accountId"
          :disabled="refreshing || preparing"
          :aria-busy="(refreshing || preparing) ? 'true' : undefined"
          @click.stop="act('refresh-quota', { id: accountId })"
        ><AppIcon name="refresh-fill" /></button>
      </span>
      <span class="tree-actions">
        <button
          v-if="hasCheckin"
          class="icon-btn"
          type="button"
          title="立即签到"
          :data-checkin="accountId"
          @click.stop="doCheckin"
        ><AppIcon name="play" /></button>
        <button
          v-if="extra.claims"
          class="icon-btn claim-btn"
          type="button"
          title="领取活动福利"
          :data-claim="accountId"
          @click.stop="act('claim', { id: accountId })"
        ><AppIcon name="gift" /></button>
        <button
          v-if="platformKey === 'officeace'"
          class="icon-btn"
          type="button"
          title="免费体验套餐：查询状态 / 开通（0 元，不自动续费）"
          :data-officeace-trial="accountId"
          @click.stop="act('officeace-trial', { id: accountId })"
        ><AppIcon name="gift" /></button>
        <button
          v-if="quotaExpired"
          class="icon-btn reauth-quick"
          type="button"
          title="登录已失效：重新登录（默认手机验证码，也可切换 Cookie / 凭证；名称与分组保持不变）"
          :data-reauth="accountId"
          @click.stop="act('reauth', { id: accountId })"
        ><AppIcon name="key" /></button>
        <button
          v-if="extra.claimGift"
          class="icon-btn claim-btn"
          type="button"
          title="领取活动套餐（需人机验证）"
          :data-zcode-claim="accountId"
          @click.stop="act('zcode-claim', { id: accountId })"
        ><AppIcon name="gift" /></button>
        <button
          class="icon-btn"
          type="button"
          title="编辑（改名 / 移动）"
          :data-edit="accountId"
          data-type="account"
          @click.stop="act('edit', { id: accountId, type: 'account' })"
        ><AppIcon name="pencil" /></button>
        <button
          class="icon-btn"
          type="button"
          :title="toggleTitle"
          :data-toggle-enable="accountId"
          :data-enabled="account.enabled"
          @click.stop="act('toggle-enable', { id: accountId, enabled: !account.enabled })"
        ><AppIcon :name="account.enabled ? 'pause' : 'power'" /></button>
        <button
          class="icon-btn danger"
          type="button"
          title="删除"
          :data-delaccount="accountId"
          @click.stop="act('delete-account', { id: accountId })"
        ><AppIcon name="trash" /></button>
      </span>
    </div>
    <div class="tree-account-detail" :class="{ 'collapsed-detail': !detailOpen }">
      <div class="account-meta">
        <div class="account-meta-row account-meta-status" title="签到状态">
          <span class="account-meta-label">签到状态</span>
          <span class="account-meta-value meta-status" :class="statusInfo.cls">{{ statusInfo.text }}</span>
        </div>
        <div class="account-meta-row account-meta-proxy" title="API 反代状态">
          <span class="account-meta-label">反代状态</span>
          <span class="account-meta-value meta-status" :class="proxyInfo.cls">{{ proxyInfo.long }}</span>
          <button
            v-if="canRestoreProxy"
            class="icon-btn meta-proxy-reset"
            type="button"
            :title="account.proxy?.disabled
              ? '手动恢复：清除登录失效标记（若凭证仍失效会被再次禁用；建议先重新授权）'
              : '手动恢复：清除冷却，立即重新参与反代调度'"
            :data-proxy-reset="accountId"
            @click.stop="act('reset-proxy', { id: accountId })"
          ><AppIcon name="refresh" /></button>
        </div>
        <div v-if="useFirst" class="account-meta-row" title="账号级「优先使用该账号」">
          <span class="account-meta-label">调度优先级</span>
          <span class="account-meta-value">优先使用该账号（{{ account.proxy_enabled === false ? "但未参与反代，暂不生效" : "本平台优先用它，不可用时才轮到其它账号" }}）</span>
        </div>
        <div
          v-if="account.max_concurrency !== null && account.max_concurrency !== undefined"
          class="account-meta-row"
          title="账号级并发上限：优先于平台插件默认值"
        >
          <span class="account-meta-label">并发上限</span>
          <span class="account-meta-value">{{ account.max_concurrency === 0
            ? "不限并发（账号级配置）"
            : `${account.max_concurrency} 路（账号级配置${account.max_concurrency_effective !== account.max_concurrency ? `，忙码收窄中现为 ${account.max_concurrency_effective || "不限"}` : ""}）` }}</span>
        </div>
        <div v-if="account.uid" class="account-meta-row account-meta-uid" title="账号 UID">
          <span class="account-meta-label">UID</span><code>{{ account.uid }}</code>
        </div>
        <div v-if="isTrae" class="account-meta-row" title="签到设备号">
          <span class="account-meta-label">设备号</span>
          <code v-if="account.device_id">{{ account.device_id }}</code>
          <span v-else class="account-meta-value muted">未生成</span>
          <button
            class="icon-btn meta-device-reset"
            type="button"
            title="重置设备号并重试签到"
            :data-reset-device="accountId"
            @click.stop="act('reset-device', { id: accountId })"
          ><AppIcon name="refresh" /></button>
        </div>
        <div v-else-if="isQoder && account.token_masked" class="account-meta-row" title="Qoder 凭证 Token（脱敏）">
          <span class="account-meta-label">Token</span><code>{{ account.token_masked }}</code>
        </div>
        <div
          v-else-if="isZcode"
          class="account-meta-row"
          title="ZCode 业务 JWT（Plan 通道凭证）。该凭证无免交互续期途径，失效时请重新授权"
        >
          <span class="account-meta-label">Plan JWT</span>
          <span class="account-meta-value">{{ account.zcode_jwt_expires_at ? fmtDateTime(account.zcode_jwt_expires_at) : "未声明（服务端判定）" }}</span>
        </div>
        <div
          v-else-if="account.token_masked"
          class="account-meta-row"
          :title="`${platforms.label(platformKey)} 凭证（脱敏）`"
        >
          <span class="account-meta-label">{{ isCustom ? "API Key" : "Token" }}</span>
          <code>{{ account.token_masked }}</code>
          <span class="account-meta-value muted">{{ account.token_expires_at ? fmtDateTime(account.token_expires_at) : "不过期" }}</span>
        </div>
        <div
          v-else-if="account.zcode_jwt_expires_at !== undefined"
          class="account-meta-row"
          title="ZCode 业务 JWT（Plan 通道凭证）。该凭证无免交互续期途径，失效时请重新授权"
        >
          <span class="account-meta-label">Plan JWT</span>
          <span class="account-meta-value">{{ account.zcode_jwt_expires_at ? fmtDateTime(account.zcode_jwt_expires_at) : "未声明（服务端判定）" }}</span>
        </div>
        <div class="account-meta-row" title="账号添加时间">
          <span class="account-meta-label">添加时间</span>
          <span class="account-meta-value">{{ account.created_at ? fmtDateTime(account.created_at) : "—" }}</span>
        </div>
        <div class="account-meta-row" title="最近签到时间">
          <span class="account-meta-label">最近签到</span>
          <span class="account-meta-value" data-last-checkin>{{ preparing ? "签到中…" : lastCheckinAt ? fmtDateTime(lastCheckinAt) : "从未签到" }}</span>
        </div>
      </div>
      <QuotaDetail :account="account" :preparing="preparing" />
    </div>
  </div>
</template>

<script lang="ts">
export default { name: "TreeBranch" };
</script>
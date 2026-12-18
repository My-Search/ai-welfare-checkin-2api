<script setup lang="ts">
import { onMounted, ref } from "vue";

import { http } from "@/api/http";
import AppIcon from "@/components/common/AppIcon.vue";
import AppModal from "@/components/common/AppModal.vue";
import { useProxyStore, type ApiKeyRow } from "@/stores/proxy";
import { useUiStore } from "@/stores/ui";
import { copyText, fmtTime } from "@/utils/format";

const proxy = useProxyStore();
const ui = useUiStore();

const modalOpen = ref(false);
const keyName = ref("");
const customKey = ref("");
const createdKey = ref("");
const modalTitle = ref("新建 API Key");
const saving = ref(false);

function openCreate(): void {
  createdKey.value = "";
  keyName.value = "";
  customKey.value = "";
  modalTitle.value = "新建 API Key";
  modalOpen.value = true;
}

async function save(): Promise<void> {
  const name = keyName.value.trim();
  if (!name) { ui.toast("请填写名称", "err"); return; }
  const custom = customKey.value.trim();
  if (custom && !/^sk-[A-Za-z0-9_-]{8,64}$/.test(custom)) {
    ui.toast("自定义 Key 需以 sk- 开头，后缀为 8~64 位字母、数字、_ 或 -", "err");
    return;
  }
  saving.value = true;
  try {
    const res = await http.post<{ key: { key: string } }>("/api/apikeys", custom ? { name, key: custom } : { name });
    createdKey.value = res.key.key;
    modalTitle.value = "创建成功";
    ui.toast("API Key 已创建", "ok");
    await proxy.loadApiKeys();
  } catch (e) {
    ui.toast((e as Error).message, "err");
  } finally {
    saving.value = false;
  }
}

async function toggle(k: ApiKeyRow): Promise<void> {
  try {
    await http.patch(`/api/apikeys/${k.id}`, { enabled: !k.enabled });
    await proxy.loadApiKeys();
  } catch (e) {
    ui.toast((e as Error).message, "err");
  }
}

async function remove(k: ApiKeyRow): Promise<void> {
  const ok = await ui.confirm({
    message: "确定删除该 API Key？使用该 Key 的调用将立即失效。",
    danger: true,
    confirmText: "删除",
  });
  if (!ok) return;
  try {
    await http.del(`/api/apikeys/${k.id}`);
    ui.toast("已删除", "ok");
    await proxy.loadApiKeys();
  } catch (e) {
    ui.toast((e as Error).message, "err");
  }
}

async function copy(value: string, label: string): Promise<void> {
  const ok = await copyText(value);
  ui.toast(ok ? label : "复制失败", ok ? "ok" : "err");
}

function shortKey(k: string): string {
  return k.length > 16 ? `${k.slice(0, 11)}…${k.slice(-4)}` : k;
}

onMounted(() => { proxy.loadApiKeys().catch(() => undefined); });
</script>

<template>
  <div class="card settings-card">
    <div class="users-head">
      <h3><AppIcon name="key" /> API Key</h3>
      <button class="btn btn-primary btn-sm" type="button" @click="openCreate"><AppIcon name="plus" /> 新建 Key</button>
    </div>
    <p class="muted">调用方使用 <code>Authorization: Bearer sk-...</code> 鉴权。Key 仅在创建后展示完整值，可随时停用或删除。</p>
    <div class="table-wrapper">
      <table class="table">
        <thead><tr><th>名称</th><th>Key</th><th>调用次数</th><th>最近使用</th><th>状态</th><th class="th-actions">操作</th></tr></thead>
        <tbody>
          <tr v-if="!proxy.apiKeysLoaded"><td colspan="6" class="empty">加载中…</td></tr>
          <tr v-else-if="!proxy.apiKeys.length"><td colspan="6" class="empty">还没有 API Key，点击右上角新建。</td></tr>
          <template v-else>
            <tr v-for="k in proxy.apiKeys" :key="k.id">
              <td><span class="users-name">{{ k.name }}</span></td>
              <td>
                <code class="apikey-code" :title="k.key">{{ shortKey(k.key) }}</code>
                <button class="icon-btn" title="复制" type="button" @click="copy(k.key, '已复制 Key')"><AppIcon name="copy" /></button>
              </td>
              <td class="muted">{{ k.request_count || 0 }}</td>
              <td class="muted">{{ k.last_used_at ? fmtTime(k.last_used_at) : "—" }}</td>
              <td>
                <span v-if="k.enabled" class="tag ok">启用</span>
                <span v-else class="tag">停用</span>
              </td>
              <td class="td-actions">
                <button class="icon-btn" :title="k.enabled ? '停用' : '启用'" type="button" @click="toggle(k)">
                  <AppIcon :name="k.enabled ? 'pause' : 'power'" />
                </button>
                <button class="icon-btn danger" title="删除" type="button" @click="remove(k)"><AppIcon name="trash" /></button>
              </td>
            </tr>
          </template>
        </tbody>
      </table>
    </div>
  </div>

  <AppModal v-model:open="modalOpen" :title="modalTitle" size="sm">
    <label class="field-label">名称</label>
    <input v-model="keyName" class="input" maxlength="64" autocomplete="off" spellcheck="false" placeholder="例如：Cline / 我的笔记本">
    <div class="user-modal-hint">名称仅用于区分用途。</div>
    <label class="field-label" style="margin-top:12px">自定义 Key（可选）</label>
    <input v-model="customKey" class="input" maxlength="67" autocomplete="off" spellcheck="false" placeholder="留空自动生成，如 sk-my-cline-key">
    <div class="user-modal-hint">需以 <code>sk-</code> 开头，后接 8~64 位字母、数字、<code>_</code> 或 <code>-</code>；全局不可重复。</div>
    <button class="btn btn-primary" style="margin-top:14px;width:100%" type="button" :disabled="saving" @click="save">创建</button>
    <div v-if="createdKey">
      <div class="notice notice-info" style="margin-top:14px">
        <AppIcon name="key" cls="notice-icon" /><span>已创建，请立即复制保存（之后仅显示前缀）：</span>
      </div>
      <div class="apikey-value">
        <code>{{ createdKey }}</code>
        <button class="btn btn-ghost btn-sm" type="button" @click="copy(createdKey, '已复制')"><AppIcon name="copy" /> 复制</button>
      </div>
    </div>
  </AppModal>
</template>
<script setup lang="ts">
import { onMounted, ref } from "vue";

import { http } from "@/api/http";
import AppIcon from "@/components/common/AppIcon.vue";
import AppModal from "@/components/common/AppModal.vue";
import { useUiStore } from "@/stores/ui";
import { fmtTime } from "@/utils/format";

interface UserRow {
  id: string;
  username: string;
  is_admin: boolean;
  created_at?: number;
}

const ui = useUiStore();
const users = ref<UserRow[]>([]);
const currentId = ref("");
const loaded = ref(false);

const modalOpen = ref(false);
const editing = ref<string | null>(null);
const username = ref("");
const password = ref("");
const modalError = ref("");

async function load(): Promise<void> {
  try {
    const res = await http.get<{ users: UserRow[]; current_id: string }>("/api/users");
    users.value = res.users || [];
    currentId.value = res.current_id;
    loaded.value = true;
  } catch (e) {
    ui.toast((e as Error).message, "err");
    loaded.value = true;
  }
}

function openCreate(): void {
  editing.value = null;
  username.value = "";
  password.value = "";
  modalError.value = "";
  modalOpen.value = true;
}

function openEdit(u: UserRow): void {
  editing.value = u.id;
  username.value = u.username;
  password.value = "";
  modalError.value = "";
  modalOpen.value = true;
}

async function save(): Promise<void> {
  modalError.value = "";
  const name = username.value.trim();
  try {
    if (editing.value) {
      const body: Record<string, string> = { username: name };
      if (password.value) body.password = password.value;
      await http.patch(`/api/users/${editing.value}`, body);
      ui.toast("已保存", "ok");
    } else {
      if (!password.value) { modalError.value = "请输入密码"; return; }
      await http.post("/api/users", { username: name, password: password.value });
      ui.toast("用户已创建", "ok");
    }
    modalOpen.value = false;
    await load();
  } catch (e) {
    modalError.value = (e as Error).message;
  }
}

async function remove(u: UserRow): Promise<void> {
  const ok = await ui.confirm({
    message: `确定删除用户「${u.username}」？该用户的登录会话将一并失效。`,
    danger: true,
    confirmText: "删除",
  });
  if (!ok) return;
  try {
    await http.del(`/api/users/${u.id}`);
    ui.toast("已删除", "ok");
    await load();
  } catch (e) {
    ui.toast((e as Error).message, "err");
  }
}

onMounted(load);
</script>

<template>
  <div class="card settings-card">
    <div class="users-head">
      <h3><AppIcon name="users" /> 用户列表</h3>
      <button class="btn btn-primary btn-sm" type="button" @click="openCreate"><AppIcon name="user-plus" /> 添加用户</button>
    </div>
    <p class="settings-desc">本系统不开放注册，账号由管理员在此创建。管理员账号不可删除，但可修改用户名和密码。</p>
    <div class="table-wrapper">
      <table class="table" id="users-table">
        <thead><tr><th>用户名</th><th>角色</th><th>创建时间</th><th class="th-actions">操作</th></tr></thead>
        <tbody>
          <tr v-if="!loaded"><td colspan="4" class="empty">加载中…</td></tr>
          <tr v-else-if="!users.length"><td colspan="4" class="empty">暂无用户</td></tr>
          <template v-else>
            <tr v-for="u in users" :key="u.id">
              <td>
                <span class="users-name">{{ u.username }}</span>
                <span v-if="u.id === currentId" class="you-tag">当前登录</span>
              </td>
              <td>
                <span v-if="u.is_admin" class="role-tag admin"><AppIcon name="shield" /> 管理员</span>
                <span v-else class="role-tag"><AppIcon name="user" /> 普通用户</span>
              </td>
              <td class="muted">{{ fmtTime(u.created_at) }}</td>
              <td class="td-actions">
                <button class="icon-btn" title="编辑用户" type="button" @click="openEdit(u)"><AppIcon name="pencil" /></button>
                <button
                  v-if="!u.is_admin && u.id !== currentId"
                  class="icon-btn danger"
                  title="删除用户"
                  type="button"
                  @click="remove(u)"
                ><AppIcon name="trash" /></button>
              </td>
            </tr>
          </template>
        </tbody>
      </table>
    </div>
  </div>

  <AppModal v-model:open="modalOpen" :title="editing ? '编辑用户' : '添加用户'" size="sm">
    <div v-if="modalError" class="notice notice-error">{{ modalError }}</div>
    <label class="field-label">用户名</label>
    <input v-model="username" class="input" maxlength="32" placeholder="请输入用户名">
    <label class="field-label">{{ editing ? "新密码" : "密码（至少 6 位）" }}</label>
    <input v-model="password" class="input" type="password" :placeholder="editing ? '' : '请输入密码'">
    <div v-if="editing" class="user-modal-hint">留空表示不修改密码</div>
    <button class="btn btn-primary" style="margin-top:14px;width:100%" type="button" @click="save">保存</button>
  </AppModal>
</template>
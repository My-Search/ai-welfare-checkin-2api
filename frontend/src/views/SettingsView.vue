<script setup lang="ts">
import { computed, onMounted, ref } from "vue";

import { http } from "@/api/http";
import AppIcon from "@/components/common/AppIcon.vue";
import AdminGlobals from "@/components/settings/AdminGlobals.vue";
import BackupPanel from "@/components/settings/BackupPanel.vue";
import PersonalSettings from "@/components/settings/PersonalSettings.vue";
import UpdatePanel from "@/components/settings/UpdatePanel.vue";
import UsersAdmin from "@/components/settings/UsersAdmin.vue";
import { useSessionStore } from "@/stores/session";

type TabKey = "personal" | "admin" | "users" | "backup" | "about";

// 旧版「版本更新」独立选项卡已并入「关于系统」，旧缓存里的 tab key 落到新位置
const LEGACY_TAB_ALIASES: Record<string, TabKey> = { update: "about" };

const session = useSessionStore();
const isAdmin = computed(() => !!session.user?.is_admin);

const tabs = computed<Array<{ key: TabKey; label: string; icon: string }>>(() => [
  { key: "personal", label: "个人偏好", icon: "clock" },
  ...(isAdmin.value ? [
    { key: "admin" as TabKey, label: "系统全局", icon: "server" },
    { key: "users" as TabKey, label: "用户管理", icon: "users" },
  ] : []),
  { key: "backup", label: "数据与备份", icon: "database" },
  { key: "about", label: "关于系统", icon: "shield" },
]);

const aboutVersion = ref("");

function readInitialTab(): TabKey {
  let saved = "";
  try { saved = localStorage.getItem("settings-tab") || ""; } catch { /* 隐私模式 */ }
  saved = LEGACY_TAB_ALIASES[saved] ?? saved;
  const valid = tabs.value.some((t) => t.key === saved);
  if (valid) return saved as TabKey;
  return "personal";
}

const active = ref<TabKey>("personal");

function switchTab(key: TabKey): void {
  active.value = key;
  try { localStorage.setItem("settings-tab", key); } catch { /* 隐私模式 */ }
}

onMounted(() => {
  // 管理员状态由 session.load() 在路由守卫里异步补齐，等一帧后再落初始 tab
  const key = readInitialTab();
  if (tabs.value.some((t) => t.key === key)) active.value = key;
  else active.value = "personal";
  http.get<{ version: string }>("/api/update/current")
    .then((res) => { aboutVersion.value = res.version || ""; })
    .catch(() => { /* 版本号仅展示用 */ });
});
</script>

<template>
  <div class="page-head"><h2>设置</h2></div>

  <div class="settings-tabs-bar" role="tablist">
    <button
      v-for="t in tabs"
      :key="t.key"
      class="settings-tab-btn"
      :class="{ active: active === t.key }"
      type="button"
      role="tab"
      :aria-selected="active === t.key"
      @click="switchTab(t.key)"
    ><AppIcon :name="t.icon" /> {{ t.label }}</button>
  </div>

  <div v-show="active === 'personal'" class="settings-tab-pane active">
    <PersonalSettings />
  </div>

  <template v-if="isAdmin">
    <div v-show="active === 'admin'" class="settings-tab-pane">
      <AdminGlobals />
    </div>
    <div v-show="active === 'users'" class="settings-tab-pane">
      <UsersAdmin />
    </div>
  </template>

  <div v-show="active === 'backup'" class="settings-tab-pane">
    <BackupPanel />
  </div>

  <div v-show="active === 'about'" class="settings-tab-pane">
    <!-- 管理员：版本与更新卡片（自带当前版本/部署模式/检查更新）；普通用户只看下方版本号 -->
    <UpdatePanel v-if="isAdmin" />

    <div class="card settings-card">
      <h3><AppIcon name="shield" /> 系统信息</h3>
      <dl class="settings-info">
        <div v-if="aboutVersion && !isAdmin" class="settings-info-row">
          <dt>当前版本</dt>
          <dd><strong>v{{ aboutVersion }}</strong></dd>
        </div>
        <div class="settings-info-row">
          <dt>数据存储</dt>
          <dd>SQLite（挂载 <code>/app/data</code>）</dd>
        </div>
        <div class="settings-info-row">
          <dt>平台支持</dt>
          <dd>WorkBuddy（CodeBuddy 国内版/国际版）、Trae（trae.cn 国内版）、Qoder（qoder.com.cn 国内版）、ZCode（zcode.z.ai / z.ai 国际站）、商汤小浣熊、AutoClaw（国内版/国际版），以及自定义提供商（OpenAI 兼容中转，每提供商一个树上平台根）。</dd>
        </div>
        <div class="settings-info-row">
          <dt>凭证刷新</dt>
          <dd>Token 过期前 24 小时自动刷新（ZCode 的业务 JWT 更短命，临期即用 OAuth 凭证自动重换）；refreshToken 失效时需重新授权添加。</dd>
        </div>
      </dl>
    </div>
  </div>
</template>
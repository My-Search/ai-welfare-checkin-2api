<script setup lang="ts">
import { computed, ref } from "vue";
import { useRoute } from "vue-router";

import { useSessionStore } from "@/stores/session";
import AppIcon from "@/components/common/AppIcon.vue";
import ThemeToggle from "./ThemeToggle.vue";

const route = useRoute();
const session = useSessionStore();

interface NavItem {
  to: string;
  label: string;
  icon: string;
  admin?: boolean;
}

interface NavGroup {
  label: string;
  items: NavItem[];
}

const SIDEBAR_KEY = "awc-sidebar-collapsed";
const collapsed = ref(false);
try {
  collapsed.value = localStorage.getItem(SIDEBAR_KEY) === "1";
} catch {
  collapsed.value = false;
}

const groups = computed<NavGroup[]>(() => [
  {
    label: "运行",
    items: [
      { to: "/dashboard", label: "账号管理", icon: "folder" },
      { to: "/logs-view", label: "签到日志", icon: "list" },
      { to: "/usage-view", label: "模型用量", icon: "gauge" },
    ],
  },
  {
    label: "接入",
    items: [
      { to: "/proxy-view", label: "API 反代", icon: "server" },
      { to: "/entries-view", label: "聚合路由", icon: "zap" },
    ],
  },
  {
    label: "系统",
    items: [
      ...(session.isAdmin ? [{ to: "/plugins-view", label: "插件中心", icon: "folder-plus", admin: true }] : []),
      { to: "/settings-view", label: "设置", icon: "cog" },
    ],
  },
]);

const pageTitle = computed(() => {
  const title = route.meta.title;
  return typeof title === "string" && title ? title : "工作台";
});

const pageGroup = computed(() => {
  for (const group of groups.value) {
    if (group.items.some((item) => item.to === route.path)) return group.label;
  }
  return "工作台";
});

const initial = computed(() => (session.username || "?").trim().slice(0, 1).toUpperCase());

function isActive(to: string): boolean {
  return route.path === to;
}

function toggleSidebar(): void {
  collapsed.value = !collapsed.value;
  try {
    localStorage.setItem(SIDEBAR_KEY, collapsed.value ? "1" : "0");
  } catch {
    // localStorage 不可用时仅保留当前会话内的折叠状态
  }
}
</script>

<template>
  <div class="layout" :class="{ collapsed }">
    <aside class="sidebar">
      <div class="brand">
        <span class="brand-icon"><AppIcon name="brand-logo" /></span>
        <div class="brand-copy">
          <span class="brand-text">AI福利自动签到</span>
          <span class="brand-sub">多平台福利工作台</span>
        </div>
      </div>

      <nav class="nav" aria-label="主导航">
        <div v-for="group in groups" :key="group.label" class="nav-group">
          <div class="nav-group-label">{{ group.label }}</div>
          <RouterLink
            v-for="it in group.items"
            :key="it.to"
            :to="it.to"
            class="nav-item"
            :class="{ active: isActive(it.to) }"
            :title="collapsed ? it.label : undefined"
          >
            <span class="nav-icon"><AppIcon :name="it.icon" /></span>
            <span class="nav-label">{{ it.label }}</span>
          </RouterLink>
        </div>
      </nav>

      <div class="sidebar-foot">
        <div class="me" :title="session.username">
          <span class="me-avatar">{{ initial }}</span>
          <span class="me-info">
            <span class="me-name-text">{{ session.username || "当前用户" }}</span>
            <span class="me-role">{{ session.isAdmin ? "管理员" : "成员" }}</span>
          </span>
          <button class="logout-btn" type="button" title="退出登录" aria-label="退出登录" @click="session.logout()">
            <AppIcon name="logout" />
          </button>
        </div>
      </div>
    </aside>

    <div class="main-shell">
      <header class="app-topbar">
        <div class="app-topbar-left">
          <button
            class="sidebar-toggle"
            type="button"
            :title="collapsed ? '展开侧栏' : '收起侧栏'"
            :aria-label="collapsed ? '展开侧栏' : '收起侧栏'"
            @click="toggleSidebar"
          >
            <AppIcon name="list" />
          </button>
          <div class="app-crumb">
            <span>{{ pageGroup }}</span>
            <i>/</i>
            <strong>{{ pageTitle }}</strong>
          </div>
        </div>
        <div class="app-topbar-right">
          <span class="service-pill"><span class="service-dot"></span>服务运行中</span>
          <ThemeToggle cls="topbar-theme" />
        </div>
      </header>

      <main class="main"><slot /></main>
    </div>
  </div>
</template>

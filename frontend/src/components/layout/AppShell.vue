<script setup lang="ts">
import { computed } from "vue";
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

const items: NavItem[] = [
  { to: "/dashboard", label: "账号管理", icon: "folder" },
  { to: "/proxy-view", label: "API 反代", icon: "server" },
  { to: "/entries-view", label: "聚合路由", icon: "zap" },
  { to: "/logs-view", label: "签到日志", icon: "list" },
  { to: "/usage-view", label: "模型用量", icon: "gauge" },
  { to: "/plugins-view", label: "插件中心", icon: "folder-plus", admin: true },
  { to: "/settings-view", label: "设置", icon: "cog" },
];

const navItems = computed(() => items.filter((it) => !it.admin || session.isAdmin));
const isActive = (to: string) => route.path === to;
</script>

<template>
  <div class="layout">
    <aside class="sidebar">
      <div class="brand">
        <span class="brand-icon"><AppIcon name="brand-logo" /></span>
        <span class="brand-text">AI福利自动签到系统</span>
      </div>
      <nav class="nav">
        <RouterLink
          v-for="it in navItems"
          :key="it.to"
          :to="it.to"
          class="nav-item"
          :class="{ active: isActive(it.to) }"
        >
          <AppIcon :name="it.icon" /> {{ it.label }}
        </RouterLink>
      </nav>
      <div class="sidebar-foot">
        <div class="me" :title="session.username">
          <span class="me-name">
            <AppIcon name="user" /> <span class="me-name-text">{{ session.username }}</span>
          </span>
          <span class="me-actions">
            <ThemeToggle />
            <button class="logout-btn" type="button" title="退出登录" aria-label="退出登录" @click="session.logout()">
              <AppIcon name="logout" />
            </button>
          </span>
        </div>
      </div>
    </aside>
    <main class="main"><slot /></main>
  </div>
</template>
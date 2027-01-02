import { createRouter, createWebHistory } from "vue-router";

import { useSessionStore } from "@/stores/session";
import { useUiStore } from "@/stores/ui";

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: "/login", name: "login", component: () => import("@/views/LoginView.vue"), meta: { public: true, title: "登录" } },
    { path: "/setup", name: "setup", component: () => import("@/views/LoginView.vue"), meta: { public: true, title: "初始化系统" } },
    { path: "/", redirect: "/dashboard" },
    { path: "/dashboard", name: "dashboard", component: () => import("@/views/AccountsView.vue"), meta: { title: "账号管理" } },
    { path: "/proxy-view", name: "proxy", component: () => import("@/views/ProxyView.vue"), meta: { title: "API 反代" } },
    { path: "/entries-view", name: "entries", component: () => import("@/views/EntriesView.vue"), meta: { title: "聚合路由" } },
    { path: "/logs-view", name: "logs", component: () => import("@/views/LogsView.vue"), meta: { title: "签到日志" } },
    { path: "/usage-view", name: "usage", component: () => import("@/views/UsageView.vue"), meta: { title: "模型用量" } },
    { path: "/plugins-view", name: "plugins", component: () => import("@/views/PluginsView.vue"), meta: { title: "插件中心", admin: true } },
    { path: "/settings-view", name: "settings", component: () => import("@/views/SettingsView.vue"), meta: { title: "设置" } },
    { path: "/:pathMatch(.*)*", redirect: "/dashboard" },
  ],
});

router.beforeEach(async (to) => {
  const session = useSessionStore();
  if (to.meta.public) return true;
  const user = await session.load();
  if (!user) return { name: "login", query: { next: to.fullPath } };
  if (to.meta.admin && !user.is_admin) {
    useUiStore().toast("仅管理员可访问", "warn");
    return { name: "dashboard" };
  }
  return true;
});

router.afterEach((to) => {
  const title = typeof to.meta.title === "string" ? to.meta.title : "";
  document.title = title ? `${title} - AI福利自动签到系统` : "AI福利自动签到系统";
});

export { router };
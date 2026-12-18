<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { useRoute, useRouter } from "vue-router";

import { http, ApiError } from "@/api/http";
import AppIcon from "@/components/common/AppIcon.vue";
import ThemeToggle from "@/components/layout/ThemeToggle.vue";

interface AuthMode {
  first: boolean;
  logged_in?: boolean;
}

const route = useRoute();
const router = useRouter();

const mode = ref<AuthMode | null>(null);
const username = ref("");
const password = ref("");
const password2 = ref("");
const error = ref("");
const submitting = ref(false);

const isSetup = computed(() => mode.value?.first === true);

onMounted(async () => {
  try {
    mode.value = await http.get<AuthMode>("/api/auth/mode");
    if (mode.value.logged_in) {
      router.replace(typeof route.query.next === "string" ? route.query.next : "/dashboard");
      return;
    }
  } catch (e) {
    error.value = e instanceof ApiError ? e.message : "无法连接服务";
    mode.value = { first: false };
  }
  if (typeof route.query.error === "string") error.value = route.query.error;
});

async function submit(): Promise<void> {
  if (submitting.value) return;
  error.value = "";
  submitting.value = true;
  try {
    if (isSetup.value) {
      await http.post("/api/auth/setup", {
        username: username.value.trim(),
        password: password.value,
        password2: password2.value,
      });
    } else {
      await http.post("/api/auth/login", { username: username.value.trim(), password: password.value });
    }
    const next = typeof route.query.next === "string" && route.query.next.startsWith("/") ? route.query.next : "/dashboard";
    location.href = next;
  } catch (e) {
    error.value = e instanceof ApiError ? e.message : "请求失败，请稍后重试";
  } finally {
    submitting.value = false;
  }
}
</script>

<template>
  <div class="auth-page">
    <div class="auth-decor auth-decor-1"></div>
    <div class="auth-decor auth-decor-2"></div>
    <div class="auth-decor auth-decor-3"></div>

    <ThemeToggle cls="theme-toggle-auth" />

    <div class="auth-card">
      <div class="auth-brand">
        <span class="auth-logo"><AppIcon name="brand-logo" /></span>
        <div class="auth-brand-text">
          <h1>AI福利自动签到系统</h1>
          <p class="auth-subtitle">{{ isSetup ? "首次使用 · 创建管理员账号" : "统一管理与定时签到" }}</p>
        </div>
      </div>

      <div v-if="error" class="notice notice-error">{{ error }}</div>

      <template v-if="mode === null">
        <div class="muted" style="padding: 20px 0"><span class="spinner spinner-sm"></span> 加载中…</div>
      </template>

      <template v-else-if="isSetup">
        <div class="notice notice-info">
          <AppIcon name="sparkle" cls="notice-icon" />
          <span>系统中还没有任何账号，请创建管理员账号完成初始化。此后可在「设置 → 用户管理」中添加其他用户。</span>
        </div>
        <form class="auth-form" @submit.prevent="submit">
          <label class="auth-field">
            <span class="auth-field-name"><AppIcon name="user" />管理员用户名</span>
            <input v-model="username" name="username" required autofocus maxlength="32" autocomplete="username" placeholder="请输入用户名">
          </label>
          <label class="auth-field">
            <span class="auth-field-name"><AppIcon name="key" />密码（至少 6 位）</span>
            <input v-model="password" name="password" type="password" required minlength="6" autocomplete="new-password" placeholder="请输入密码">
          </label>
          <label class="auth-field">
            <span class="auth-field-name"><AppIcon name="lock" />确认密码</span>
            <input v-model="password2" name="password2" type="password" required minlength="6" autocomplete="new-password" placeholder="请再次输入密码">
          </label>
          <button class="btn btn-primary btn-auth" type="submit" :disabled="submitting">
            <AppIcon name="shield" />{{ submitting ? "正在创建…" : "创建管理员并进入系统" }}
          </button>
        </form>
      </template>

      <template v-else>
        <form class="auth-form" @submit.prevent="submit">
          <label class="auth-field">
            <span class="auth-field-name"><AppIcon name="user" />用户名</span>
            <input v-model="username" name="username" required autofocus autocomplete="username" placeholder="请输入用户名">
          </label>
          <label class="auth-field">
            <span class="auth-field-name"><AppIcon name="lock" />密码</span>
            <input v-model="password" name="password" type="password" required autocomplete="current-password" placeholder="请输入密码">
          </label>
          <button class="btn btn-primary btn-auth" type="submit" :disabled="submitting">
            <AppIcon name="logout" />{{ submitting ? "正在登录…" : "登 录" }}
          </button>
        </form>
        <p class="auth-alt">
          <AppIcon name="shield" cls="alt-icon" />
          <span>本系统不开放注册，账号由管理员在系统内统一创建</span>
        </p>
      </template>
    </div>

    <p class="auth-foot">AI福利自动签到系统</p>
  </div>
</template>
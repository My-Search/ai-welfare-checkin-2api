/** 登录态：当前用户信息。 */
import { defineStore } from "pinia";
import { computed, ref } from "vue";

import { http } from "@/api/http";
import type { User } from "@/api/types";

export const useSessionStore = defineStore("session", () => {
  const user = ref<User | null>(window.__BOOT__?.user ?? null);
  const loading = ref(false);

  const isAdmin = computed(() => !!user.value?.is_admin);
  const username = computed(() => user.value?.username || "");

  async function load(force = false): Promise<User | null> {
    if (user.value && !force) return user.value;
    loading.value = true;
    try {
      user.value = await http.get<User>("/api/me");
      return user.value;
    } catch {
      user.value = null;
      return null;
    } finally {
      loading.value = false;
    }
  }

  function setUser(u: User | null): void {
    user.value = u;
  }

  async function logout(): Promise<void> {
    try {
      await fetch("/logout", { method: "POST", credentials: "same-origin" });
    } finally {
      location.href = "/login";
    }
  }

  return { user, loading, isAdmin, username, load, setUser, logout };
});
/** 全局 UI 状态：消息提示、确认对话框、主题模式。 */
import { defineStore } from "pinia";
import { ref } from "vue";

import type { ToastMessage } from "@/api/types";

export interface ConfirmOptions {
  title?: string;
  message: string;
  confirmText?: string;
  cancelText?: string;
  danger?: boolean;
}

interface PendingConfirm extends ConfirmOptions {
  visible: boolean;
}

export type ThemeMode = "dark" | "light";

function readTheme(): ThemeMode {
  const t = document.documentElement.getAttribute("data-theme");
  return t === "light" ? "light" : "dark";
}

export const useUiStore = defineStore("ui", () => {
  /* ---------- toast ---------- */
  const toasts = ref<ToastMessage[]>([]);
  let toastSeq = 0;

  function toast(text: string, type: ToastMessage["type"] = ""): void {
    const id = ++toastSeq;
    toasts.value.push({ id, text, type });
    window.setTimeout(() => dismissToast(id), 2600);
  }

  function dismissToast(id: number): void {
    toasts.value = toasts.value.filter((t) => t.id !== id);
  }

  /* ---------- confirm ---------- */
  const confirmState = ref<PendingConfirm>({ visible: false, message: "" });
  let confirmResolver: ((ok: boolean) => void) | null = null;

  function confirm(opts: ConfirmOptions): Promise<boolean> {
    confirmResolver?.(false);
    confirmState.value = { ...opts, visible: true };
    return new Promise<boolean>((resolve) => { confirmResolver = resolve; });
  }

  function resolveConfirm(ok: boolean): void {
    confirmState.value.visible = false;
    confirmResolver?.(ok);
    confirmResolver = null;
  }

  /* ---------- theme ---------- */
  const theme = ref<ThemeMode>(readTheme());

  function toggleTheme(): void {
    theme.value = theme.value === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", theme.value);
    try { localStorage.setItem("theme-mode", theme.value); } catch { /* 隐私模式忽略 */ }
  }

  return { toasts, toast, dismissToast, confirmState, confirm, resolveConfirm, theme, toggleTheme };
});
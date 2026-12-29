<script setup lang="ts">
/** 本机回调助手说明块：适用于授权页回调落到用户本机 loopback 地址的平台。 */
import { computed } from "vue";

import AppIcon from "@/components/common/AppIcon.vue";
import { useUiStore } from "@/stores/ui";
import { buildLocalCallbackCommand } from "@/utils/localCallbackHelper";

const props = defineProps<{ callbackPaste: Record<string, any>; flowId?: string }>();
const ui = useUiStore();

const command = computed(() => {
  const cb = props.callbackPaste || {};
  if (!cb.endpoint || !cb.localPort || !cb.localPath) return "";
  try {
    return buildLocalCallbackCommand({
      endpoint: String(cb.localEndpoint || cb.endpoint),
      port: Number(cb.localPort),
      path: String(cb.localPath),
      flowId: props.flowId || "",
      doneParam: cb.doneParam ? String(cb.doneParam) : "",
    });
  } catch {
    return "";
  }
});

async function copyCommand(): Promise<void> {
  if (!command.value) return;
  try {
    await navigator.clipboard.writeText(command.value);
    ui.toast("已复制本地回调助手命令", "ok");
  } catch {
    ui.toast("复制失败，请手动选中命令复制", "err");
  }
}
</script>

<template>
  <div class="oauth-manual-tip">
    <b>本地回调助手（Windows）</b>
  </div>
  <div class="oauth-manual-tip" v-html="callbackPaste.tip || '登录回调会提交到本机端口，请先运行本地回调助手再打开授权页面。'"></div>
  <textarea class="input oauth-manual-input" rows="4" readonly :value="command"></textarea>
  <div class="oauth-manual-actions">
    <button class="btn btn-primary btn-sm" type="button" :disabled="!command" @click="copyCommand">
      <AppIcon name="copy" /> 复制本地回调助手命令
    </button>
  </div>
  <div class="oauth-manual-tip">
    打开 <b>PowerShell</b>，粘贴并回车运行（保持窗口打开）；再点上方 <b>打开授权页面</b>
    完成登录。收到回调后助手会自动退出，账号会回到原页面保存。
  </div>
</template>

<script setup lang="ts">
import { useUiStore } from "@/stores/ui";
import AppModal from "./AppModal.vue";

const ui = useUiStore();
</script>

<template>
  <AppModal
    :open="ui.confirmState.visible"
    :title="ui.confirmState.title || '请确认'"
    size="sm"
    above
    @close="ui.resolveConfirm(false)"
  >
    <p style="white-space: pre-wrap; line-height: 1.65; margin: 0 0 16px">{{ ui.confirmState.message }}</p>
    <div class="add-actions">
      <button
        class="btn"
        :class="ui.confirmState.danger ? 'btn-danger' : 'btn-primary'"
        type="button"
        @click="ui.resolveConfirm(true)"
      >{{ ui.confirmState.confirmText || "确定" }}</button>
      <button class="btn btn-ghost" type="button" @click="ui.resolveConfirm(false)">
        {{ ui.confirmState.cancelText || "取消" }}
      </button>
    </div>
  </AppModal>
</template>
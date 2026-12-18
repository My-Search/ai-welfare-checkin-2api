<script setup lang="ts">
import { onBeforeUnmount, watch } from "vue";

import AppIcon from "./AppIcon.vue";

const props = withDefaults(
  defineProps<{ open: boolean; title?: string; size?: "sm" | "md"; width?: string; closeOnMask?: boolean; above?: boolean }>(),
  { title: "", size: "md", width: "", closeOnMask: false, above: false },
);
const emit = defineEmits<{ (e: "update:open", v: boolean): void; (e: "close"): void }>();

function close(): void {
  emit("update:open", false);
  emit("close");
}

function onMask(): void {
  if (props.closeOnMask) close();
}

function onKeydown(ev: KeyboardEvent): void {
  if (ev.key === "Escape" && props.open) close();
}

watch(
  () => props.open,
  (open) => {
    if (open) document.addEventListener("keydown", onKeydown);
    else document.removeEventListener("keydown", onKeydown);
  },
  { immediate: true },
);

onBeforeUnmount(() => document.removeEventListener("keydown", onKeydown));
</script>

<template>
  <Teleport to="body">
    <Transition name="fade">
      <div v-if="open" class="modal-mask" :class="{ 'modal-above': above }" @mousedown.self="onMask">
        <div
          class="modal"
          :class="size === 'sm' ? 'modal-sm' : ''"
          :style="width ? { maxWidth: width } : undefined"
          role="dialog"
          aria-modal="true"
        >
          <div class="modal-head">
            <slot name="title"><h3>{{ title }}</h3></slot>
            <button class="modal-close" type="button" aria-label="关闭" @click="close">
              <AppIcon name="close" />
            </button>
          </div>
          <div class="modal-body"><slot /></div>
        </div>
      </div>
    </Transition>
  </Teleport>
</template>
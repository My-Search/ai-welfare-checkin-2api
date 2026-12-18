<script setup lang="ts">
import { useUiStore } from "@/stores/ui";
import AppIcon from "./AppIcon.vue";

const ui = useUiStore();

function iconOf(type: string): string {
  return type === "err" ? "x-circle" : type === "warn" ? "clock" : "check-circle";
}
</script>

<template>
  <Teleport to="body">
    <div id="toast-box">
      <TransitionGroup name="fade">
        <div v-for="t in ui.toasts" :key="t.id" class="toast" :class="t.type">
          <AppIcon :name="iconOf(t.type)" /> <span>{{ t.text }}</span>
        </div>
      </TransitionGroup>
    </div>
  </Teleport>
</template>
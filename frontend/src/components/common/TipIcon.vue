<script setup lang="ts">
import AppIcon from "./AppIcon.vue";

withDefaults(defineProps<{ text: string; cls?: string }>(), { cls: "" });
</script>

<template>
  <span
    class="help-tip"
    :class="cls"
    role="button"
    tabindex="0"
    :data-tip="text"
    :title="text"
    :aria-label="text"
  >
    <AppIcon name="help" />
  </span>
</template>
<script setup lang="ts">
import { useUiStore } from "@/stores/ui";
import AppIcon from "@/components/common/AppIcon.vue";

withDefaults(defineProps<{ cls?: string }>(), { cls: "" });
const ui = useUiStore();
</script>

<template>
  <button class="theme-toggle" :class="cls" type="button" aria-label="切换主题" title="切换主题" @click="ui.toggleTheme()">
    <AppIcon name="sun" cls="icon-sun" /><AppIcon name="moon" cls="icon-moon" />
  </button>
</template>
<script setup lang="ts">
import { computed } from "vue";

import { BRAND_LOGO_PATH, FILL_ICONS, STROKE_ICONS } from "./icons";

const props = withDefaults(defineProps<{ name: string; cls?: string }>(), { cls: "" });

const fill = computed(() => FILL_ICONS[props.name]);
const isBrand = computed(() => props.name === "brand-logo");
const strokeBody = computed(() => STROKE_ICONS[props.name] || "");
</script>

<template>
  <svg v-if="isBrand" class="icon" :class="cls" viewBox="0 0 1024 1024" fill="currentColor" aria-hidden="true">
    <path :d="BRAND_LOGO_PATH" />
  </svg>
  <svg
    v-else-if="fill"
    class="icon"
    :class="cls"
    :viewBox="fill.viewBox"
    fill="currentColor"
    aria-hidden="true"
    v-html="fill.body"
  ></svg>
  <svg
    v-else
    class="icon"
    :class="cls"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    stroke-width="1.8"
    stroke-linecap="round"
    stroke-linejoin="round"
    aria-hidden="true"
    v-html="strokeBody"
  ></svg>
</template>
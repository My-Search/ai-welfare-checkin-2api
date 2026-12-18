<script setup lang="ts">
import { computed, ref, watch } from "vue";

import { usePlatformStore } from "@/stores/platform";
import AppIcon from "./AppIcon.vue";

const props = withDefaults(defineProps<{ platform: string; cls?: string }>(), { cls: "" });

const store = usePlatformStore();
const failed = ref(false);

watch(() => props.platform, () => { failed.value = false; });

const isCustom = computed(() => store.isCustom(props.platform));
const pid = computed(() => String(props.platform).split(":")[1] || "");
const label = computed(() => store.label(props.platform) || "平台");
const logo = computed(() => store.logo(props.platform));
const glyph = computed(() => store.glyph(props.platform));
const customSrc = computed(() => `/api/providers/${encodeURIComponent(pid.value)}/icon`);
</script>

<template>
  <template v-if="isCustom">
    <img
      v-if="!failed"
      class="platform-icon"
      :class="cls"
      :src="customSrc"
      :alt="label"
      :title="label"
      draggable="false"
      @error="failed = true"
    />
    <span v-else class="platform-icon group" :class="cls" role="img" :aria-label="label" :title="label">
      <AppIcon name="api-provider" />
    </span>
  </template>
  <img
    v-else-if="logo"
    class="platform-icon"
    :class="[platform, cls]"
    :src="logo"
    :alt="label"
    :title="label"
    draggable="false"
  />
  <span
    v-else-if="glyph"
    class="platform-icon"
    :class="[platform, cls]"
    role="img"
    :aria-label="label"
    :title="label"
  >
    <AppIcon :name="glyph" />
  </span>
  <span v-else class="platform-icon group" :class="cls"><AppIcon name="folder" /></span>
</template>
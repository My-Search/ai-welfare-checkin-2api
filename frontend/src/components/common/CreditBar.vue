<script setup lang="ts">
import { computed } from "vue";

import type { QuotaSegment } from "@/api/types";
import { creditBarCells } from "@/utils/credits";

const props = withDefaults(
  defineProps<{ segments?: QuotaSegment[]; fallback?: number | null; platform?: string }>(),
  { segments: () => [], fallback: null, platform: "" },
);

const cells = computed(() => creditBarCells(props.segments, props.fallback, props.platform));
</script>

<template>
  <span v-if="cells.length" class="credit-bar" role="img" aria-label="额度到期分布">
    <span
      v-for="c in cells"
      :key="c.key"
      class="credit-segment"
      :class="c.cls"
      :data-tip="c.tip"
      :style="{ flex: `${c.weight.toFixed(4)} 1 0` }"
    ></span>
  </span>
</template>
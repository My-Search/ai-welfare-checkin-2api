<script setup lang="ts">
withDefaults(
  defineProps<{
    modelValue: string;
    options: Array<{ value: string; label: string; title?: string }>;
    ariaLabel?: string;
  }>(),
  { ariaLabel: "" },
);
const emit = defineEmits<{ (e: "update:modelValue", v: string): void }>();
</script>

<template>
  <div class="seg-toggle" role="group" :aria-label="ariaLabel">
    <button
      v-for="opt in options"
      :key="opt.value"
      type="button"
      class="seg-btn"
      :class="{ active: modelValue === opt.value }"
      :title="opt.title || opt.label"
      :aria-pressed="modelValue === opt.value"
      @click="emit('update:modelValue', opt.value)"
    >{{ opt.label }}</button>
  </div>
</template>
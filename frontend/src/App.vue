<script setup lang="ts">
import { useRoute } from "vue-router";

import AppShell from "@/components/layout/AppShell.vue";
import ConfirmHost from "@/components/common/ConfirmHost.vue";
import ToastHost from "@/components/common/ToastHost.vue";
import PlaygroundModal from "@/components/proxy/PlaygroundModal.vue";
import { useTooltip } from "@/composables/useTooltip";

const route = useRoute();
const { el: tipEl } = useTooltip();
</script>

<template>
  <RouterView v-if="route.meta.public" />
  <AppShell v-else>
    <RouterView />
  </AppShell>
  <PlaygroundModal />
  <ToastHost />
  <ConfirmHost />
  <div ref="tipEl" class="credit-tooltip" hidden></div>
</template>
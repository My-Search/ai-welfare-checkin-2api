<script setup lang="ts">
/** 直连请求的临时聚合卡片（同一「平台/模型」的并发请求合并为一张）。 */
import { computed } from "vue";

import AppIcon from "@/components/common/AppIcon.vue";
import { aggregate, rateOf, stateLabel, type Flow } from "@/utils/entryFlow";

const props = defineProps<{ cardKey: string; flows: Flow[]; leaving: boolean }>();

const agg = computed(() => aggregate(props.flows, []));
const latest = computed<Flow>(() => props.flows[props.flows.length - 1] || { id: "", state: "idle" });

const srcText = computed(() => (agg.value.clients.length ? agg.value.clients.slice(0, 2).join(" / ") : "客户端"));
const srcSub = computed(() => (agg.value.clients.length > 2 ? `${agg.value.clients.length} 个客户端` : "直连请求"));
const entrySub = computed(() => (agg.value.running > 1 ? `直连模型 · ${agg.value.running} 并发` : "直连模型"));
const acctName = computed(() =>
  agg.value.accounts[0]
  || ((latest.value.members || [])[0] || {}).account
  || (agg.value.state === "failed" ? "无可用账号" : "—"));
const acctSub = computed(() => {
  if (agg.value.running) return agg.value.accounts.length > 1 ? `${agg.value.accounts.length} 个账号在跑` : "账号";
  return agg.value.state === "failed" ? "请求失败" : "已处理";
});
const pills = computed<string[]>(() => {
  const out: string[] = [];
  if (agg.value.running && agg.value.oldest >= 1) out.push(`${agg.value.oldest.toFixed(agg.value.oldest < 10 ? 1 : 0)}s`);
  const rate = rateOf(props.flows.filter((f) => f.state === "done").map((f) => f.ended || 0));
  if (rate) out.push(`${rate}/分`);
  return out;
});
const stateText = computed(() => stateLabel(agg.value, false));
</script>

<template>
  <div class="rt-flow" :class="{ leaving }" :data-state="agg.state" :title="latest.error || undefined">
    <div class="rt-node rt-node-src">
      <b class="rt-src-name"><span class="rt-node-icon"><AppIcon name="desktop" /></span><span class="rt-src-text">{{ srcText }}</span></b>
      <small class="rt-src-sub">{{ srcSub }}</small>
    </div>
    <div class="rt-link rt-link-1" :data-key="`0|${agg.state}`" :data-state="agg.state"><i class="rt-arrow"></i></div>
    <div class="rt-node rt-node-entry">
      <b class="rt-entry-name"><span class="rt-node-icon"><AppIcon name="server" /></span><span class="rt-entry-text">{{ cardKey }}</span></b>
      <small class="rt-entry-sub">{{ entrySub }}</small>
    </div>
    <div class="rt-link rt-link-2" :data-key="`0|${agg.state}`" :data-state="agg.state"><i class="rt-arrow"></i></div>
    <div class="rt-node rt-node-account">
      <b class="rt-acct-name">{{ acctName }}</b>
      <small class="rt-acct-sub">{{ acctSub }}</small>
    </div>
    <div class="rt-flow-side">
      <span class="rt-lane-pills">
        <span v-for="p in pills" :key="p" class="rt-pill">{{ p }}</span>
      </span>
      <span class="rt-flow-state">{{ stateText }}</span>
    </div>
  </div>
</template>
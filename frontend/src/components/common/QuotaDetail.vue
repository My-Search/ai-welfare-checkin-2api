<script setup lang="ts">
import { computed } from "vue";

import type { Account } from "@/api/types";
import { usePlatformStore } from "@/stores/platform";
import CreditBar from "@/components/common/CreditBar.vue";
import { fmtCredits, fmtDateTime, fmtExpireShort, fmtTime } from "@/utils/format";
import {
  creditTone,
  membershipLine,
  quotaState,
  toneClass,
  zcodeConvertedText,
  zcodeTokensToCredits,
} from "@/utils/credits";

const props = defineProps<{ account: Account; preparing?: boolean }>();

const platforms = usePlatformStore();
const q = computed(() => props.account.quota || null);
const platform = computed(() => props.account.platform);
const isZcode = computed(() => platform.value === "zcode");
const updated = computed(() => (props.account.quota_updated_at ? `更新于 ${fmtTime(props.account.quota_updated_at)}` : ""));
const state = computed(() => quotaState(q.value, platform.value, platforms.isCustom(platform.value)));

function amount(remaining: unknown): string {
  return isZcode.value ? fmtCredits(zcodeTokensToCredits(remaining)) : fmtCredits(remaining);
}
</script>

<template>
  <template v-if="preparing">
    <div class="quota-card-hint muted">正在进行签到和刷新，完成后自动显示额度。</div>
  </template>
  <template v-else-if="!q">
    <div class="quota-card-hint muted">{{ updated }}尚未查询额度，点击该账号行的「刷新」图标查询。</div>
  </template>
  <template v-else-if="state.cls === 'expired'">
    <div class="quota-card-hint expired">{{ updated }}{{ q.error || "登录已失效，请重新授权添加" }}</div>
  </template>
  <template v-else-if="state.cls === 'unlimited'">
    <div class="quota-card-hint unlimited">
      {{ updated }}企业配额不限量{{ q.reset_at ? `，${fmtDateTime(q.reset_at)} 重置` : "" }}
    </div>
  </template>
  <template v-else-if="!q.ok">
    <div class="quota-card-hint fail">{{ updated }}{{ q.error || "查询失败" }}</div>
  </template>
  <template v-else>
    <div class="quota-card-bar">
      <div class="quota-card-total">
        剩余 <b>{{ amount(q.remaining) }}</b>
        <span v-if="isZcode" class="unit-conv">{{ zcodeConvertedText(q.remaining) }}</span>
      </div>
      <CreditBar v-if="(q.segments || []).length" :segments="q.segments" :fallback="q.remaining" :platform="platform" />
      <span v-else class="muted">暂无可用额度</span>
    </div>
    <div v-if="q.membership_expire" class="quota-card-meta">{{ membershipLine(q) }}</div>
    <ul v-if="(q.segments || []).length" class="quota-seg-list">
      <li v-for="(s, i) in q.segments" :key="i" class="quota-seg">
        <span class="quota-seg-dot" :class="toneClass(creditTone(s.expires_at), platform)"></span>
        <span class="quota-seg-src">
          {{ s.source || "积分" }}<span v-if="s.kind" class="quota-kind">{{ s.kind }}</span>
        </span>
        <span class="quota-seg-amt">
          {{ amount(s.remaining) }}<span v-if="isZcode" class="unit-conv">{{ zcodeConvertedText(s.remaining) }}</span>
        </span>
        <span class="quota-seg-exp">{{ fmtExpireShort(s.expires_at) }}</span>
      </li>
    </ul>
  </template>
</template>
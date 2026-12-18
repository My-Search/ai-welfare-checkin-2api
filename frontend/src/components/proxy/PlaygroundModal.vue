<script setup lang="ts">
import { computed, ref, watch } from "vue";

import AppIcon from "@/components/common/AppIcon.vue";
import AppModal from "@/components/common/AppModal.vue";
import { useProxyStore } from "@/stores/proxy";
import { useUiStore } from "@/stores/ui";

const proxy = useProxyStore();
const ui = useUiStore();

const selectedKey = ref("");
const selectedModel = ref("");
const prompt = ref("你好，请用一句话介绍你自己。");
const stream = ref(true);
const sending = ref(false);

const resultVisible = ref(false);
const badge = ref<{ cls: string; text: string }>({ cls: "tag", text: "等待响应…" });
const meta = ref("");
const output = ref("");

const keyOptions = computed(() =>
  proxy.enabledKeys.map((k) => ({ value: k.key, label: `${k.name} (${k.key.slice(0, 10)}…)` })),
);

const modelOptions = computed<Array<{ value: string; label: string }>>(() => {
  const options: Array<{ value: string; label: string }> = [];
  for (const g of proxy.catalog) {
    for (const m of g.models || []) {
      const full = String(m.id || "");
      const bare = full.includes("/") ? full.slice(full.indexOf("/") + 1) : full;
      const suffix = m.name && m.name !== bare ? ` (${m.name})` : "";
      options.push({ value: full, label: `${g.label} / ${bare}${suffix}` });
    }
  }
  if (!options.length) {
    return [
      { value: "workbuddy/glm-5.2", label: "workbuddy/glm-5.2" },
      { value: "trae/DeepSeek-V4-Pro", label: "trae/DeepSeek-V4-Pro" },
    ];
  }
  return options;
});

function pickModel(modelFull: string): void {
  const opts = modelOptions.value;
  if (!modelFull) {
    if (!opts.some((o) => o.value === selectedModel.value)) selectedModel.value = opts[0]?.value || "";
    return;
  }
  if (opts.some((o) => o.value === modelFull)) { selectedModel.value = modelFull; return; }
  const suffix = "/" + modelFull.split("/").pop();
  const hit = opts.find((o) => o.value.endsWith(suffix));
  selectedModel.value = hit ? hit.value : (opts[0]?.value || modelFull);
}

watch(
  () => proxy.playgroundOpen,
  async (open) => {
    if (!open) return;
    resultVisible.value = false;
    badge.value = { cls: "tag", text: "等待响应…" };
    meta.value = "";
    output.value = "";
    if (!proxy.apiKeysLoaded) {
      try { await proxy.loadApiKeys(); } catch { /* 拉取失败时下拉框给出提示 */ }
    }
    if (!proxy.apiKeysLoaded || !keyOptions.value.length) selectedKey.value = "";
    else if (!keyOptions.value.some((o) => o.value === selectedKey.value)) selectedKey.value = keyOptions.value[0].value;
    if (!proxy.catalogLoaded) {
      try { await proxy.loadStatus(false); } catch { /* 使用兜底模型列表 */ }
    }
    pickModel(proxy.playgroundModel);
  },
  { immediate: true },
);

async function send(): Promise<void> {
  if (!selectedKey.value) { ui.toast("请先选择或创建有效的 API Key", "err"); return; }
  if (!selectedModel.value) { ui.toast("请选择调用模型", "err"); return; }
  const text = prompt.value.trim();
  if (!text) { ui.toast("请输入测试提示词", "err"); return; }

  resultVisible.value = true;
  badge.value = { cls: "tag", text: "请求中…" };
  meta.value = "";
  output.value = "";
  sending.value = true;
  const t0 = performance.now();

  try {
    const resp = await fetch("/v1/chat/completions", {
      method: "POST",
      headers: { Authorization: `Bearer ${selectedKey.value}`, "Content-Type": "application/json" },
      body: JSON.stringify({
        model: selectedModel.value,
        messages: [{ role: "user", content: text }],
        stream: stream.value,
      }),
    });
    const elapsed = Math.round(performance.now() - t0);
    if (!resp.ok) {
      const errText = await resp.text();
      badge.value = { cls: "tag fail", text: `${resp.status} ${resp.statusText}` };
      meta.value = `耗时 ${elapsed}ms`;
      output.value = errText || "请求失败";
      return;
    }
    badge.value = { cls: "tag ok", text: `${resp.status} OK` };
    meta.value = `耗时 ${elapsed}ms`;

    if (stream.value && resp.body) {
      const reader = resp.body.getReader();
      const decoder = new TextDecoder("utf-8");
      let buffer = "";
      let fullContent = "";
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split("\n");
        buffer = lines.pop() || "";
        for (const line of lines) {
          const tr = line.trim();
          if (!tr || tr.startsWith(":")) continue;
          if (tr === "data: [DONE]") continue;
          if (tr.startsWith("data: ")) {
            try {
              const parsed = JSON.parse(tr.slice(6));
              fullContent += parsed.choices?.[0]?.delta?.content || "";
              output.value = fullContent;
            } catch { /* 忽略非 JSON 心跳行 */ }
          }
        }
      }
      if (!fullContent) output.value = "(流式传输完成，未产生文本内容)";
    } else {
      const data = await resp.json();
      output.value = data.choices?.[0]?.message?.content || JSON.stringify(data, null, 2);
      if (data.usage) {
        meta.value += ` · 输入: ${data.usage.prompt_tokens || 0} / 输出: ${data.usage.completion_tokens || 0} tokens`;
      }
    }
  } catch (e) {
    badge.value = { cls: "tag fail", text: "网络错误" };
    output.value = (e as Error).message;
  } finally {
    sending.value = false;
  }
}
</script>

<template>
  <AppModal :open="proxy.playgroundOpen" title="API 在线测试台" width="640px" @close="proxy.closePlayground()">
    <template #title>
      <h3><AppIcon name="sparkle" /> API 在线测试台</h3>
    </template>
    <p class="muted" style="margin-top:0;font-size:12.5px">
      直接向 <code>/v1/chat/completions</code> 发送单次请求，实时验证 Key 与上游模型的连通性及响应速度。
    </p>
    <div class="settings-row" style="gap:10px">
      <div style="flex:1">
        <label class="field-label">鉴权 Key</label>
        <select v-model="selectedKey" class="input input-select" style="width:100%">
          <option v-if="!keyOptions.length" value="">(暂无可用 Key，请先创建并启用 Key)</option>
          <option v-for="o in keyOptions" :key="o.value" :value="o.value">{{ o.label }}</option>
        </select>
      </div>
      <div style="flex:1">
        <label class="field-label">调用模型</label>
        <select v-model="selectedModel" class="input input-select" style="width:100%">
          <option v-for="o in modelOptions" :key="o.value" :value="o.value">{{ o.label }}</option>
        </select>
      </div>
    </div>
    <label class="field-label" style="margin-top:10px">测试提示词</label>
    <textarea v-model="prompt" class="input" rows="2" style="font-size:13px" placeholder="输入测试问题..."></textarea>
    <div class="settings-row" style="margin-top:10px;justify-content:space-between;align-items:center">
      <label class="checkbox-inline" style="font-size:12.5px">
        <input v-model="stream" type="checkbox"> 流式传输 (SSE)
      </label>
      <button class="btn btn-primary btn-sm" type="button" :disabled="sending" @click="send">
        <AppIcon name="play" /> 发送请求
      </button>
    </div>

    <div v-if="resultVisible" class="playground-result" style="margin-top:14px">
      <div class="playground-result-head">
        <span :class="badge.cls">{{ badge.text }}</span>
        <span class="muted" style="font-size:12px">{{ meta }}</span>
      </div>
      <pre class="playground-output">{{ output }}</pre>
    </div>
  </AppModal>
</template>
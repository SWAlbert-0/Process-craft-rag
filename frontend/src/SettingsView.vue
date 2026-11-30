<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import {
  getEmbeddingModels,
  getRerankModels,
  getSettings,
  resetSettings as resetSettingsRequest,
  saveSettings,
  testConnection,
} from './api'
import type { EditableSettings, RuntimeSettings, SettingsUpdate } from './types'

type ServiceName = 'llm' | 'embedding' | 'rerank'
type TestState = { kind: 'idle' | 'testing' | 'success' | 'error'; text: string }

const loading = ref(true)
const saving = ref(false)
const errorMessage = ref('')
const successMessage = ref('')
const form = ref<EditableSettings>({
  llm_provider: 'deepseek',
  llm_base_url: 'https://api.deepseek.com',
  llm_model: 'deepseek-flash',
  llm_timeout_seconds: 90,
  model_max_retries: 2,
  llm_max_output_tokens: 8000,
  embedding_provider: 'dashscope',
  embedding_model: 'text-embedding-v4',
  embedding_dimensions: 1024,
  embedding_batch_size: 10,
  rerank_provider: 'dashscope',
  rerank_model: 'qwen3-rerank',
  dashscope_region: 'cn-beijing',
  chunk_target_chars: 900,
  chunk_overlap_chars: 120,
  chunk_min_chars: 120,
  dense_top_k: 20,
  sparse_top_k: 20,
  rrf_k: 60,
  fusion_top_n: 30,
  rerank_top_n: 8,
  context_token_budget: 5000,
  rerank_min_score: 0,
})
const flags = ref({
  llm_api_key_configured: false,
  dashscope_api_key_configured: false,
  zhipu_api_key_configured: false,
  dashscope_workspace_configured: false,
  runtime_override_active: false,
})
const secrets = reactive({
  llm_api_key: '',
  dashscope_api_key: '',
  zhipu_api_key: '',
  dashscope_workspace_id: '',
  clear_llm_api_key: false,
  clear_dashscope_api_key: false,
  clear_zhipu_api_key: false,
  clear_dashscope_workspace_id: false,
})
const tests = reactive<Record<ServiceName, TestState>>({
  llm: { kind: 'idle', text: '' },
  embedding: { kind: 'idle', text: '' },
  rerank: { kind: 'idle', text: '' },
})
const embeddingModels = ref<string[]>([])
const fetchingEmbeddingModels = ref(false)
const embeddingModelsState = ref<TestState>({ kind: 'idle', text: '' })
const embeddingModelOptions = computed(() => [
  ...new Set([form.value.embedding_model, ...embeddingModels.value].filter(Boolean)),
])
const rerankModels = ref<string[]>([])
const fetchingRerankModels = ref(false)
const rerankModelsState = ref<TestState>({ kind: 'idle', text: '' })
const rerankModelOptions = computed(() => [
  ...new Set([form.value.rerank_model, ...rerankModels.value].filter(Boolean)),
])
const usesDashscope = computed(
  () => form.value.embedding_provider === 'dashscope' || form.value.rerank_provider === 'dashscope',
)

function applySettings(settings: RuntimeSettings) {
  const {
    llm_api_key_configured,
    dashscope_api_key_configured,
    zhipu_api_key_configured,
    dashscope_workspace_configured,
    runtime_override_active,
    ...values
  } = settings
  form.value = values
  flags.value = {
    llm_api_key_configured,
    dashscope_api_key_configured,
    zhipu_api_key_configured,
    dashscope_workspace_configured,
    runtime_override_active,
  }
  secrets.llm_api_key = ''
  secrets.dashscope_api_key = ''
  secrets.zhipu_api_key = ''
  secrets.dashscope_workspace_id = ''
  secrets.clear_llm_api_key = false
  secrets.clear_dashscope_api_key = false
  secrets.clear_zhipu_api_key = false
  secrets.clear_dashscope_workspace_id = false
  embeddingModels.value = []
  embeddingModelsState.value = { kind: 'idle', text: '' }
  rerankModels.value = []
  rerankModelsState.value = { kind: 'idle', text: '' }
}

function applyProviderPreset() {
  const presets: Record<string, { url: string; model: string }> = {
    deepseek: { url: 'https://api.deepseek.com', model: 'deepseek-flash' },
    kimi: { url: 'https://api.moonshot.cn/v1', model: 'kimi-k3' },
    glm: { url: 'https://api.z.ai/api/paas/v4', model: 'glm-5.3' },
    openai: { url: 'https://api.openai.com/v1', model: 'gpt-4.1-mini' },
  }
  const preset = presets[form.value.llm_provider]
  if (preset) {
    form.value.llm_base_url = preset.url
    form.value.llm_model = preset.model
  }
}

function applyEmbeddingProviderPreset() {
  if (form.value.embedding_provider === 'zhipu') {
    form.value.embedding_model = 'embedding-3'
    form.value.embedding_dimensions = 1024
  } else {
    form.value.embedding_model = 'text-embedding-v4'
    form.value.embedding_dimensions = 1024
  }
  embeddingModels.value = []
  embeddingModelsState.value = { kind: 'idle', text: '' }
  tests.embedding = { kind: 'idle', text: '' }
}

async function fetchEmbeddingModels() {
  embeddingModels.value = []
  const keyConfigured = form.value.embedding_provider === 'zhipu'
    ? flags.value.zhipu_api_key_configured
    : flags.value.dashscope_api_key_configured
  if (!keyConfigured) {
    embeddingModelsState.value = {
      kind: 'error',
      text: '请先填写对应服务商的 API Key 并保存，再获取模型。',
    }
    return
  }

  fetchingEmbeddingModels.value = true
  embeddingModelsState.value = { kind: 'testing', text: '正在从服务商获取最新模型列表' }
  try {
    const result = await getEmbeddingModels(form.value.embedding_provider, form.value.dashscope_region)
    embeddingModels.value = result.models
    embeddingModelsState.value = {
      kind: 'success',
      text: result.source === 'documentation'
        ? `智谱目录未列出嵌入模型，已加载 ${result.models.length} 个官方文档支持模型`
        : `已从服务商获取 ${result.models.length} 个嵌入模型`,
    }
  } catch (error) {
    embeddingModelsState.value = {
      kind: 'error',
      text: error instanceof Error ? error.message : '模型列表获取失败',
    }
  } finally {
    fetchingEmbeddingModels.value = false
  }
}

function applyRerankProviderPreset() {
  form.value.rerank_model = form.value.rerank_provider === 'zhipu' ? 'rerank' : 'qwen3-rerank'
  rerankModels.value = []
  rerankModelsState.value = { kind: 'idle', text: '' }
  tests.rerank = { kind: 'idle', text: '' }
}

async function fetchRerankModels() {
  rerankModels.value = []
  const keyConfigured = form.value.rerank_provider === 'zhipu'
    ? flags.value.zhipu_api_key_configured
    : flags.value.dashscope_api_key_configured
  if (!keyConfigured) {
    rerankModelsState.value = {
      kind: 'error',
      text: '请先填写对应服务商的 API Key 并保存，再获取模型。',
    }
    return
  }

  fetchingRerankModels.value = true
  rerankModelsState.value = { kind: 'testing', text: '正在从服务商获取最新模型列表' }
  try {
    const result = await getRerankModels(form.value.rerank_provider, form.value.dashscope_region)
    rerankModels.value = result.models
    rerankModelsState.value = {
      kind: 'success',
      text: result.source === 'documentation'
        ? `智谱目录未列出重排模型，已加载 ${result.models.length} 个官方文档支持模型`
        : `已从服务商获取 ${result.models.length} 个重排模型`,
    }
  } catch (error) {
    rerankModelsState.value = {
      kind: 'error',
      text: error instanceof Error ? error.message : '模型列表获取失败',
    }
  } finally {
    fetchingRerankModels.value = false
  }
}

async function load() {
  loading.value = true
  errorMessage.value = ''
  try {
    applySettings(await getSettings())
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '无法读取设置'
  } finally {
    loading.value = false
  }
}

async function save() {
  saving.value = true
  errorMessage.value = ''
  successMessage.value = ''
  try {
    const payload: SettingsUpdate = {
      ...form.value,
      clear_llm_api_key: secrets.clear_llm_api_key,
      clear_dashscope_api_key: secrets.clear_dashscope_api_key,
      clear_zhipu_api_key: secrets.clear_zhipu_api_key,
      clear_dashscope_workspace_id: secrets.clear_dashscope_workspace_id,
    }
    if (secrets.llm_api_key.trim()) payload.llm_api_key = secrets.llm_api_key.trim()
    if (secrets.dashscope_api_key.trim()) payload.dashscope_api_key = secrets.dashscope_api_key.trim()
    if (secrets.zhipu_api_key.trim()) payload.zhipu_api_key = secrets.zhipu_api_key.trim()
    if (secrets.dashscope_workspace_id.trim()) {
      payload.dashscope_workspace_id = secrets.dashscope_workspace_id.trim()
    }
    applySettings(await saveSettings(payload))
    successMessage.value = '设置已保存。新任务和新提问将使用更新后的配置。'
    for (const service of Object.keys(tests) as ServiceName[]) {
      tests[service] = { kind: 'idle', text: '' }
    }
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '设置保存失败'
  } finally {
    saving.value = false
  }
}

async function restoreDefaults() {
  if (!window.confirm('恢复环境变量中的默认配置？页面保存的运行时覆盖将被移除。')) return
  saving.value = true
  errorMessage.value = ''
  successMessage.value = ''
  try {
    applySettings(await resetSettingsRequest())
    successMessage.value = '已恢复环境变量配置。'
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '恢复默认配置失败'
  } finally {
    saving.value = false
  }
}

async function runTest(service: ServiceName) {
  tests[service] = { kind: 'testing', text: '正在连接' }
  try {
    const result = await testConnection(service)
    tests[service] = { kind: 'success', text: `连接成功 · ${result.latency_ms} ms` }
  } catch (error) {
    tests[service] = {
      kind: 'error',
      text: error instanceof Error ? error.message : '连接失败',
    }
  }
}

onMounted(load)
</script>

<template>
  <main class="settings-page">
    <header class="settings-heading">
      <div>
        <p class="eyebrow">LOCAL PREFERENCES</p>
        <h1>设置</h1>
        <p>配置模型服务与检索参数。页面只保存到本机服务端，不会在浏览器本地存储密钥。</p>
      </div>
      <div class="settings-actions">
        <button class="button-secondary" :disabled="saving" @click="restoreDefaults">恢复环境默认</button>
        <el-button type="primary" size="large" :loading="saving" @click="save">保存更改</el-button>
      </div>
    </header>

    <div v-if="loading" class="settings-loading">正在读取服务端设置…</div>
    <template v-else>
      <div class="configuration-state" :class="{ overridden: flags.runtime_override_active }">
        <span class="configuration-dot" />
        <div>
          <strong>{{ flags.runtime_override_active ? '正在使用页面保存的配置' : '正在使用环境变量配置' }}</strong>
          <p>{{ flags.runtime_override_active ? '运行时配置优先于 .env；恢复环境默认即可移除覆盖。' : '首次保存会创建服务端运行时覆盖，不会改写 .env 文件。' }}</p>
        </div>
      </div>

      <el-alert v-if="errorMessage" :title="errorMessage" type="error" @close="errorMessage = ''" />
      <el-alert v-if="successMessage" :title="successMessage" type="success" @close="successMessage = ''" />

      <div class="settings-layout">
        <div class="settings-sections">
          <section class="settings-card">
            <div class="settings-card-heading">
              <div class="settings-icon">AI</div>
              <div><h2>生成模型</h2><p>OpenAI Chat Completions 兼容服务，用于问答与加工草案。</p></div>
              <button class="test-button" :disabled="tests.llm.kind === 'testing'" @click="runTest('llm')">测试生成模型</button>
            </div>
            <p v-if="tests.llm.text" class="test-result" :class="`is-${tests.llm.kind}`">{{ tests.llm.text }}</p>
            <div class="settings-grid two-columns">
              <label class="setting-field">
                <span>服务商预设</span>
                <select v-model="form.llm_provider" class="setting-input" @change="applyProviderPreset">
                  <option value="deepseek">DeepSeek</option>
                  <option value="kimi">Kimi</option>
                  <option value="glm">GLM / Z.AI</option>
                  <option value="openai">OpenAI</option>
                  <option value="compatible">自定义兼容服务</option>
                </select>
              </label>
              <label class="setting-field"><span>模型名称</span><input v-model.trim="form.llm_model" class="setting-input" /></label>
              <label class="setting-field full-width"><span>Base URL</span><input v-model.trim="form.llm_base_url" class="setting-input mono-input" placeholder="https://api.deepseek.com" /></label>
              <label class="setting-field full-width secret-field">
                <span>API Key <em v-if="flags.llm_api_key_configured">已配置</em></span>
                <input v-model="secrets.llm_api_key" type="password" class="setting-input mono-input" autocomplete="off" :placeholder="flags.llm_api_key_configured ? '留空保持现有密钥不变' : '输入服务端 API Key'" />
                <label v-if="flags.llm_api_key_configured" class="clear-secret"><input v-model="secrets.clear_llm_api_key" type="checkbox" />清除已保存密钥</label>
              </label>
              <label class="setting-field"><span>请求超时（秒）</span><input v-model.number="form.llm_timeout_seconds" type="number" min="1" max="300" class="setting-input" /></label>
              <label class="setting-field"><span>失败重试次数</span><input v-model.number="form.model_max_retries" type="number" min="0" max="4" class="setting-input" /></label>
              <label class="setting-field"><span>最大输出 token</span><input v-model.number="form.llm_max_output_tokens" type="number" min="1024" max="32000" step="1024" class="setting-input" /><small>DeepSeek 推理 token 也计入该预算。</small></label>
            </div>
          </section>

          <section class="settings-card">
            <div class="settings-card-heading">
              <div class="settings-icon">R</div>
              <div><h2>嵌入与重排序</h2><p>两项能力均可独立选择阿里云百炼或智谱，同服务商共用已保存密钥。</p></div>
            </div>
            <div class="model-subsection">
              <div class="model-subsection-heading">
                <div><h3>文本嵌入</h3><p>模型或维度变化需要重建向量索引。</p></div>
                <div class="model-actions">
                  <button class="test-button" :disabled="fetchingEmbeddingModels" @click="fetchEmbeddingModels">{{ fetchingEmbeddingModels ? '获取中…' : '获取模型' }}</button>
                  <button class="test-button" :disabled="tests.embedding.kind === 'testing'" @click="runTest('embedding')">测试嵌入</button>
                </div>
              </div>
              <p v-if="embeddingModelsState.text" class="test-result" :class="`is-${embeddingModelsState.kind}`">{{ embeddingModelsState.text }}</p>
              <p v-if="tests.embedding.text" class="test-result" :class="`is-${tests.embedding.kind}`">{{ tests.embedding.text }}</p>
              <div class="settings-grid two-columns">
                <label class="setting-field">
                  <span>嵌入服务商</span>
                  <select v-model="form.embedding_provider" class="setting-input" @change="applyEmbeddingProviderPreset">
                    <option value="dashscope">阿里云百炼</option>
                    <option value="zhipu">智谱 AI</option>
                  </select>
                  <small>{{ form.embedding_provider === 'zhipu' ? '使用智谱开放平台 Embedding API。' : '使用百炼 OpenAI 兼容 Embedding API。' }}</small>
                </label>
                <label class="setting-field">
                  <span>嵌入模型</span>
                  <select v-model="form.embedding_model" class="setting-input mono-input">
                    <option v-for="model in embeddingModelOptions" :key="model" :value="model">
                      {{ model }}{{ embeddingModels.length && !embeddingModels.includes(model) ? '（当前配置）' : '' }}
                    </option>
                  </select>
                  <small>点击“获取模型”读取可用列表；智谱目录缺少该能力时使用官方文档支持列表。</small>
                </label>
                <label v-if="form.embedding_provider === 'zhipu'" class="setting-field secret-field">
                  <span>智谱 API Key <em v-if="flags.zhipu_api_key_configured">已配置</em></span>
                  <input v-model="secrets.zhipu_api_key" type="password" class="setting-input mono-input" autocomplete="off" :placeholder="flags.zhipu_api_key_configured ? '留空保持现有密钥不变' : '输入智谱开放平台 API Key'" />
                  <small>在<a href="https://bigmodel.cn/usercenter/proj-mgmt/apikeys" target="_blank" rel="noopener noreferrer">智谱开放平台</a>创建；保存后可获取模型。</small>
                  <label v-if="flags.zhipu_api_key_configured" class="clear-secret"><input v-model="secrets.clear_zhipu_api_key" type="checkbox" />清除已保存密钥</label>
                </label>
                <label v-else class="setting-field secret-field">
                  <span>百炼 API Key <em v-if="flags.dashscope_api_key_configured">已配置</em></span>
                  <input v-model="secrets.dashscope_api_key" type="password" class="setting-input mono-input" autocomplete="off" :placeholder="flags.dashscope_api_key_configured ? '留空保持现有密钥不变' : '输入百炼 API Key'" />
                  <small>保存后可获取模型；与百炼重排共用该密钥。</small>
                  <label v-if="flags.dashscope_api_key_configured" class="clear-secret"><input v-model="secrets.clear_dashscope_api_key" type="checkbox" />清除已保存密钥</label>
                </label>
                <label class="setting-field">
                  <span>向量维度</span>
                  <select v-if="form.embedding_provider === 'zhipu'" v-model.number="form.embedding_dimensions" class="setting-input">
                    <option :value="256">256</option>
                    <option :value="512">512</option>
                    <option :value="1024">1024</option>
                    <option :value="2048">2048</option>
                  </select>
                  <input v-else v-model.number="form.embedding_dimensions" type="number" min="128" max="4096" class="setting-input" />
                  <small v-if="form.embedding_provider === 'zhipu'">embedding-3 支持的输出维度。</small>
                </label>
                <label class="setting-field"><span>批大小</span><input v-model.number="form.embedding_batch_size" type="number" min="1" max="10" class="setting-input" /></label>
              </div>
            </div>
            <div class="model-subsection">
              <div class="model-subsection-heading">
                <div><h3>重排序</h3><p>对融合后的候选重新估计相关性。</p></div>
                <div class="model-actions">
                  <button class="test-button" :disabled="fetchingRerankModels" @click="fetchRerankModels">{{ fetchingRerankModels ? '获取中…' : '获取模型' }}</button>
                  <button class="test-button" :disabled="tests.rerank.kind === 'testing'" @click="runTest('rerank')">测试重排序</button>
                </div>
              </div>
              <p v-if="rerankModelsState.text" class="test-result" :class="`is-${rerankModelsState.kind}`">{{ rerankModelsState.text }}</p>
              <p v-if="tests.rerank.text" class="test-result" :class="`is-${tests.rerank.kind}`">{{ tests.rerank.text }}</p>
              <div class="settings-grid two-columns">
                <label class="setting-field">
                  <span>重排服务商</span>
                  <select v-model="form.rerank_provider" class="setting-input" @change="applyRerankProviderPreset">
                    <option value="dashscope">阿里云百炼</option>
                    <option value="zhipu">智谱 AI</option>
                  </select>
                  <small>{{ form.rerank_provider === 'zhipu' ? '使用智谱开放平台 Rerank API。' : '使用百炼文本重排序 API。' }}</small>
                </label>
                <label class="setting-field">
                  <span>重排模型</span>
                  <select v-model="form.rerank_model" class="setting-input mono-input">
                    <option v-for="model in rerankModelOptions" :key="model" :value="model">
                      {{ model }}{{ rerankModels.length && !rerankModels.includes(model) ? '（当前配置）' : '' }}
                    </option>
                  </select>
                  <small>点击“获取模型”读取可用列表；智谱目录缺少该能力时使用官方文档支持列表。</small>
                </label>
                <label v-if="form.rerank_provider === 'zhipu'" class="setting-field secret-field">
                  <span>智谱 API Key <em v-if="flags.zhipu_api_key_configured">已配置</em></span>
                  <input v-model="secrets.zhipu_api_key" type="password" class="setting-input mono-input" autocomplete="off" :placeholder="flags.zhipu_api_key_configured ? '留空保持现有密钥不变' : '输入智谱开放平台 API Key'" />
                  <small>与智谱嵌入共用该密钥；保存后可获取模型。</small>
                  <label v-if="flags.zhipu_api_key_configured" class="clear-secret"><input v-model="secrets.clear_zhipu_api_key" type="checkbox" />清除已保存密钥</label>
                </label>
                <label v-else class="setting-field secret-field">
                  <span>百炼 API Key <em v-if="flags.dashscope_api_key_configured">已配置</em></span>
                  <input v-model="secrets.dashscope_api_key" type="password" class="setting-input mono-input" autocomplete="off" :placeholder="flags.dashscope_api_key_configured ? '留空保持现有密钥不变' : '输入百炼 API Key'" />
                  <small>与百炼嵌入共用该密钥；保存后可获取模型。</small>
                  <label v-if="flags.dashscope_api_key_configured" class="clear-secret"><input v-model="secrets.clear_dashscope_api_key" type="checkbox" />清除已保存密钥</label>
                </label>
              </div>
            </div>
            <div v-if="usesDashscope" class="model-subsection settings-grid two-columns">
              <label class="setting-field"><span>百炼服务地域</span><select v-model="form.dashscope_region" class="setting-input"><option value="cn-beijing">北京（cn-beijing）</option><option value="international">国际地域</option></select></label>
              <label class="setting-field secret-field">
                <span>Workspace ID <em v-if="flags.dashscope_workspace_configured">已配置</em></span>
                <input v-model="secrets.dashscope_workspace_id" type="password" class="setting-input mono-input" autocomplete="off" :placeholder="flags.dashscope_workspace_configured ? '留空保持不变' : '可选'" />
                <label v-if="flags.dashscope_workspace_configured" class="clear-secret"><input v-model="secrets.clear_dashscope_workspace_id" type="checkbox" />清除 Workspace ID</label>
              </label>
            </div>
          </section>

          <section class="settings-card">
            <div class="settings-card-heading">
              <div class="settings-icon">K</div>
              <div><h2>检索与分块</h2><p>调整候选规模、融合和上下文预算。修改分块只影响之后创建的快照。</p></div>
            </div>
            <div class="settings-grid three-columns">
              <label class="setting-field"><span>目标分块字符</span><input v-model.number="form.chunk_target_chars" type="number" min="128" max="4000" class="setting-input" /></label>
              <label class="setting-field"><span>重叠字符</span><input v-model.number="form.chunk_overlap_chars" type="number" min="0" max="1000" class="setting-input" /></label>
              <label class="setting-field"><span>最小分块字符</span><input v-model.number="form.chunk_min_chars" type="number" min="16" max="1000" class="setting-input" /></label>
              <label class="setting-field"><span>稠密召回 top-k</span><input v-model.number="form.dense_top_k" type="number" min="1" max="100" class="setting-input" /></label>
              <label class="setting-field"><span>BM25 top-k</span><input v-model.number="form.sparse_top_k" type="number" min="1" max="100" class="setting-input" /></label>
              <label class="setting-field"><span>RRF 常数 k</span><input v-model.number="form.rrf_k" type="number" min="1" max="200" class="setting-input" /></label>
              <label class="setting-field"><span>融合候选数</span><input v-model.number="form.fusion_top_n" type="number" min="1" max="100" class="setting-input" /></label>
              <label class="setting-field"><span>重排候选数</span><input v-model.number="form.rerank_top_n" type="number" min="1" max="30" class="setting-input" /></label>
              <label class="setting-field"><span>上下文 token 预算</span><input v-model.number="form.context_token_budget" type="number" min="500" max="20000" step="100" class="setting-input" /></label>
              <label class="setting-field"><span>重排最低分数</span><input v-model.number="form.rerank_min_score" type="number" min="0" max="1" step="0.05" class="setting-input" /><small>更换模型后需重新校准，不建议直接沿用旧阈值。</small></label>
            </div>
          </section>
        </div>

        <aside class="settings-aside">
          <section>
            <p class="eyebrow">SECURITY</p>
            <h3>密钥如何保存</h3>
            <p>密钥通过 HTTPS/本机接口写入服务端 <code>data/config/runtime-settings.json</code>，不进入浏览器 localStorage、日志或 Git。GET 响应只包含“已配置”状态。本地文件不等同于加密密钥库，公网部署应使用鉴权和专用密钥管理工具。</p>
          </section>
          <section>
            <p class="eyebrow">APPLYING CHANGES</p>
            <h3>变更何时生效</h3>
            <p>模型与检索参数用于新提问和下一次入库。Worker 每次领取任务前重新读取配置；正在执行的任务不会被中途修改。</p>
          </section>
          <section class="settings-warning">
            <h3>索引兼容性</h3>
            <p>嵌入模型、向量维度或分块配置变化后，需要创建新快照。当前版本不会在保存设置时自动重建现有索引。</p>
          </section>
          <p class="settings-footnote">连接测试使用最近一次保存的配置，可能产生少量模型调用费用。</p>
        </aside>
      </div>
    </template>
  </main>
</template>

<style scoped>
.settings-page {
  width: min(1280px, 100%);
  margin: 0 auto;
  padding: 42px 36px 64px;
}

.settings-heading {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: 24px;
  margin-bottom: 26px;
}

.settings-heading h1 {
  margin: 0;
  font-size: 36px;
  letter-spacing: -0.035em;
}

.settings-heading > div > p:last-child {
  margin: 9px 0 0;
  color: var(--muted);
  font-size: 14px;
  line-height: 1.7;
}

.settings-actions {
  display: flex;
  align-items: center;
  gap: 10px;
}

.button-secondary,
.test-button {
  padding: 9px 14px;
  color: var(--ink);
  background: var(--paper);
  border: 1px solid var(--line);
  border-radius: 9px;
  font-size: 12px;
  cursor: pointer;
  transition: background 150ms ease, border-color 150ms ease;
}

.button-secondary:hover,
.test-button:hover {
  background: var(--surface-hover);
  border-color: var(--line-strong);
}

.button-secondary:disabled,
.test-button:disabled {
  opacity: 0.55;
}

.settings-loading {
  padding: 80px 0;
  color: var(--muted);
  text-align: center;
}

.configuration-state {
  margin-bottom: 18px;
  padding: 15px 18px;
  display: flex;
  align-items: flex-start;
  gap: 12px;
  background: var(--paper);
  border: 1px solid var(--line);
  border-radius: 12px;
}

.configuration-dot {
  width: 8px;
  height: 8px;
  margin-top: 7px;
  flex: 0 0 auto;
  border-radius: 50%;
  background: #8d918c;
}

.configuration-state.overridden .configuration-dot {
  background: var(--accent);
}

.configuration-state strong {
  font-size: 13px;
}

.configuration-state p {
  margin: 4px 0 0;
  color: var(--muted);
  font-size: 12px;
  line-height: 1.6;
}

.settings-page > .el-alert {
  margin-bottom: 14px;
  border-radius: 10px;
}

.settings-layout {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 260px;
  gap: 22px;
  align-items: start;
}

.settings-sections {
  display: grid;
  gap: 18px;
}

.settings-card {
  padding: 25px;
  background: var(--paper);
  border: 1px solid var(--line);
  border-radius: 16px;
  box-shadow: var(--shadow-soft);
}

.settings-card-heading {
  display: flex;
  align-items: flex-start;
  gap: 13px;
  margin-bottom: 23px;
}

.settings-card-heading > div:nth-child(2) {
  flex: 1;
}

.settings-card h2 {
  margin: 0;
  font-size: 18px;
  letter-spacing: -0.015em;
}

.settings-card-heading p,
.model-subsection-heading p {
  margin: 5px 0 0;
  color: var(--muted);
  font-size: 12px;
  line-height: 1.6;
}

.settings-icon {
  width: 36px;
  height: 36px;
  display: grid;
  place-items: center;
  flex: 0 0 auto;
  color: var(--accent);
  background: var(--accent-soft);
  border-radius: 10px;
  font-size: 12px;
  font-weight: 700;
}

.test-button {
  flex: 0 0 auto;
  color: var(--accent);
}

.model-actions {
  display: flex;
  flex: 0 0 auto;
  gap: 8px;
}

.test-result {
  margin: -12px 0 18px 49px;
  font-size: 11px;
}

.test-result.is-success {
  color: #32735a;
}

.test-result.is-error {
  color: #a5483d;
}

.test-result.is-testing {
  color: var(--muted);
}

.settings-grid {
  display: grid;
  align-items: start;
  gap: 17px;
}

.two-columns {
  grid-template-columns: repeat(2, minmax(0, 1fr));
}

.three-columns {
  grid-template-columns: repeat(3, minmax(0, 1fr));
}

.setting-field {
  min-width: 0;
  display: grid;
  align-content: start;
  gap: 7px;
  color: var(--ink);
  font-size: 12px;
}

.setting-field > span {
  min-height: 22px;
  display: flex;
  align-items: center;
  font-weight: 550;
}

.setting-field .setting-input {
  height: 41px;
  min-height: 41px;
}

.setting-field em {
  margin-left: 6px;
  padding: 2px 6px;
  color: #32735a;
  background: #eaf4ed;
  border-radius: 5px;
  font-size: 9px;
  font-style: normal;
  font-weight: 500;
}

.setting-field small {
  color: var(--muted);
  font-size: 10px;
  line-height: 1.5;
}

.full-width {
  grid-column: 1 / -1;
}

.secret-field {
  position: relative;
}

.setting-field small a {
  color: var(--accent);
  text-decoration: none;
}

.setting-field small a:hover {
  text-decoration: underline;
}

.clear-secret {
  display: flex;
  align-items: center;
  gap: 6px;
  color: var(--muted);
  font-size: 10px;
  font-weight: 400;
  cursor: pointer;
}

.clear-secret input {
  accent-color: var(--accent);
}

.model-subsection {
  margin-top: 22px;
  padding-top: 20px;
  border-top: 1px solid var(--line);
}

.model-subsection-heading {
  margin-bottom: 16px;
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 15px;
}

.model-subsection h3,
.settings-aside h3 {
  margin: 0;
  font-size: 14px;
}

.settings-aside {
  display: grid;
  gap: 12px;
}

.settings-aside section {
  padding: 19px;
  background: var(--paper);
  border: 1px solid var(--line);
  border-radius: 13px;
}

.settings-aside section > p:last-child {
  margin: 9px 0 0;
  color: var(--muted);
  font-size: 11px;
  line-height: 1.8;
}

.settings-aside .settings-warning {
  background: var(--warning-soft);
  border-color: var(--warning-line);
}

.settings-footnote {
  margin: 4px 6px;
  color: var(--muted);
  font-size: 10px;
  line-height: 1.7;
}

.mono-input {
  font-family: var(--mono);
  font-size: 11px;
}

@media (max-width: 1000px) {
  .settings-layout {
    grid-template-columns: 1fr;
  }

  .settings-aside {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (max-width: 700px) {
  .settings-page {
    padding: 28px 16px 45px;
  }

  .settings-heading {
    display: grid;
  }

  .settings-actions {
    justify-content: flex-start;
  }

  .settings-card {
    padding: 20px 16px;
  }

  .settings-card-heading {
    flex-wrap: wrap;
  }

  .settings-card-heading .test-button {
    margin-left: 49px;
  }

  .model-subsection-heading {
    flex-wrap: wrap;
  }

  .model-actions {
    width: 100%;
  }

  .two-columns,
  .three-columns,
  .settings-aside {
    grid-template-columns: 1fr;
  }

  .test-result {
    margin-left: 0;
  }
}
</style>

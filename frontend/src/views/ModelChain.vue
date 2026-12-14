<template>
  <div class="model-chain">
    <header class="page-heading">
      <div>
        <h1>光伏模型链</h1>
        <p>配置气象和设备，自动生成从太阳位置到交流输出的单点计算方案。</p>
      </div>
      <el-tag type="info" effect="plain">固定倾角 · 单面单阵列</el-tag>
    </header>

    <el-alert v-if="deviceError" :title="deviceError" type="error" :closable="false" show-icon />
    <el-form label-position="top" novalidate @submit.prevent="generatePlan">
      <section class="chain-card">
        <h2>位置与气象</h2>
        <div class="form-grid">
          <el-form-item label="本地时间">
            <el-date-picker v-model="form.localTime" type="datetime"
              value-format="YYYY-MM-DDTHH:mm:ss" :clearable="false" />
          </el-form-item>
          <el-form-item label="UTC 偏移（如 +08:00）">
            <el-input v-model.trim="form.offset" maxlength="6" />
          </el-form-item>
          <el-form-item label="纬度（°）">
            <el-input-number v-model="form.latitude" :min="-90" :max="90" :controls="false" />
          </el-form-item>
          <el-form-item label="经度（°）">
            <el-input-number v-model="form.longitude" :min="-180" :max="180" :controls="false" />
          </el-form-item>
          <el-form-item label="水平总辐照 GHI（W/m²）">
            <el-input-number v-model="form.ghi" :min="0" :max="2000" :controls="false" />
          </el-form-item>
          <el-form-item label="环境温度（°C）">
            <el-input-number v-model="form.air_temperature" :min="-90" :max="85" :controls="false" />
          </el-form-item>
          <el-form-item label="风速（m/s，可选）">
            <el-input-number v-model="form.wind_speed" :min="0" :max="100" :controls="false" />
          </el-form-item>
          <el-form-item label="地面反照率">
            <el-input-number v-model="form.albedo" :min="0" :max="1" :controls="false" />
          </el-form-item>
        </div>
        <el-checkbox v-model="useMeasured">使用实测 DNI 和 DHI</el-checkbox>
        <div v-if="useMeasured" class="form-grid measured">
          <el-form-item label="直接法向辐照 DNI（W/m²）">
            <el-input-number v-model="form.dni" :min="0" :max="2000" :controls="false" />
          </el-form-item>
          <el-form-item label="水平散射辐照 DHI（W/m²）">
            <el-input-number v-model="form.dhi" :min="0" :max="2000" :controls="false" />
          </el-form-item>
        </div>
      </section>

      <section class="chain-card">
        <h2>组件、阵列与逆变器</h2>
        <div class="form-grid">
          <el-form-item label="单面组件" class="wide">
            <el-select v-model="form.panel_id" filterable :loading="loadingDevices" placeholder="从组件库选择">
              <el-option v-for="panel in panels" :key="panel.id" :value="panel.id" :label="deviceLabel(panel)" />
            </el-select>
          </el-form-item>
          <el-form-item label="逆变器（单台）" class="wide">
            <el-select v-model="form.inverter_id" filterable :loading="loadingDevices" placeholder="从逆变器库选择">
              <el-option v-for="inverter in inverters" :key="inverter.id"
                :value="inverter.id" :label="deviceLabel(inverter)" />
            </el-select>
          </el-form-item>
          <el-form-item label="组件倾角（°）">
            <el-input-number v-model="form.tilt" :min="0" :max="90" :controls="false" />
          </el-form-item>
          <el-form-item label="组件方位角（°，正南为 180°）">
            <el-input-number v-model="form.azimuth" :min="0" :max="360" :controls="false" />
          </el-form-item>
          <el-form-item label="每串组件数">
            <el-input-number v-model="form.modules_per_string" :min="1" :max="1000" :precision="0" />
          </el-form-item>
          <el-form-item label="并联组串数">
            <el-input-number v-model="form.parallel_strings" :min="1" :max="1000" :precision="0" />
          </el-form-item>
        </div>
      </section>

      <section class="chain-card">
        <h2>损失与模型选型</h2>
        <div class="form-grid">
          <el-form-item label="构链规则">
            <el-select v-model="form.use_database_relations">
              <el-option label="应用已配置的模型关系" :value="true" />
              <el-option label="按内置物理流程构链" :value="false" />
            </el-select>
          </el-form-item>
          <el-form-item label="直流电缆等效电阻（Ω，可选）">
            <el-input-number v-model="form.dc_resistance_ohm" :min="0" :max="1000" :controls="false" />
          </el-form-item>
          <el-form-item label="倾斜面辐照模型">
            <el-select v-model="form.transposition_model">
              <el-option label="自动选择" :value="''" />
              <el-option label="各向同性" value="isotropic_model" />
              <el-option label="Hay" value="hay_model" />
            </el-select>
          </el-form-item>
          <el-form-item label="电池温度模型">
            <el-select v-model="form.temperature_model">
              <el-option label="自动选择" :value="''" />
              <el-option label="线性 NOCT" value="linear_temp_model" />
              <el-option label="Faiman" value="faiman_temp_model" :disabled="form.wind_speed == null" />
            </el-select>
          </el-form-item>
        </div>
        <el-checkbox v-model="includeAc">纳入交流电缆损失</el-checkbox>
        <div v-if="includeAc" class="form-grid measured">
          <el-form-item label="单根电缆长度（m）">
            <el-input-number v-model="ac.length_m" :min="0" :controls="false" />
          </el-form-item>
          <el-form-item label="电缆截面积（mm²）">
            <el-input-number v-model="ac.cross_section_mm2" :min="0.01" :controls="false" />
          </el-form-item>
          <el-form-item :label="ac.phases === 3 ? '线电压（V）' : '电压（V）'">
            <el-input-number v-model="ac.voltage_v" :min="1" :controls="false" />
          </el-form-item>
          <el-form-item label="功率因数">
            <el-input-number v-model="ac.power_factor" :min="0.01" :max="1" :controls="false" />
          </el-form-item>
          <el-form-item label="相数">
            <el-select v-model="ac.phases">
              <el-option label="三相" :value="3" />
              <el-option label="单相" :value="1" />
            </el-select>
          </el-form-item>
        </div>
      </section>

      <div class="actions">
        <el-button native-type="submit" type="primary" :loading="planning" :disabled="running">
          自动生成模型链
        </el-button>
        <el-button v-if="plan" :loading="running" :disabled="planning || dirty" @click="simulate">
          试算输出功率
        </el-button>
        <span v-if="dirty" class="muted">配置已修改，请重新生成方案。</span>
      </div>
    </el-form>

    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon />

    <div v-if="plan" ref="flowSection" class="flow-section">
      <ModelChainFlow :plan="plan" :results="nodeResults" :running="running" :dirty="Boolean(dirty)"
        :failed="Boolean(error)" />
    </div>

    <section v-if="result && !dirty" class="chain-card results" aria-live="polite">
      <div class="result-primary">
        <span>{{ outputLabel(result.output_point) }}</span>
        <strong>{{ power(result.power_w) }}</strong>
        <el-tag v-if="!result.is_daytime" effect="plain" type="info">夜间</el-tag>
      </div>
      <dl>
        <div><dt>直流净功率</dt><dd>{{ power(result.dc_power_w) }}</dd></div>
        <div><dt>逆变器交流功率</dt><dd>{{ power(result.inverter_power_w) }}</dd></div>
        <div><dt>直流电缆损失</dt><dd>{{ power(result.dc_loss_w) }}</dd></div>
        <div v-if="result.ac_loss_w != null"><dt>交流电缆损失</dt><dd>{{ power(result.ac_loss_w) }}</dd></div>
      </dl>
    </section>

    <section v-if="plan" class="chain-card">
      <div class="plan-heading">
        <h2>模型链方案</h2>
        <span class="muted">{{ outputLabel(plan.output_point) }}</span>
      </div>
      <ul v-if="plan.notes.length" class="plan-notes">
        <li v-for="note in plan.notes" :key="note">{{ note }}</li>
      </ul>
      <ol class="node-list">
        <li v-for="node in plan.nodes" :key="node.id">
          <details :open="failedNode === node.id || undefined">
            <summary>
              <span><strong>{{ node.title }}</strong><small>{{ node.model_title || '系统计算' }}</small></span>
              <span v-if="!dirty && nodeResult(node.id)" class="muted">
                {{ nodeResult(node.id).elapsed_ms.toLocaleString('zh-CN') }} ms
              </span>
            </summary>
            <p>{{ node.reason }}</p>
            <p v-if="node.depends_on.length" class="muted">
              上游环节：{{ node.depends_on.map(id => plan.nodes.find(step => step.id === id)?.title).join('、') }}
            </p>
            <p v-if="node.model" class="muted">
              {{ node.model }} · {{ node.version || '未标注版本' }}
              <router-link :to="{ name: 'ModelDebug', params: { name: node.model } }">调试模型</router-link>
            </p>
            <div class="trace-grid">
              <div>
                <h3>输入绑定</h3>
                <dl class="trace">
                  <div v-for="(binding, name) in node.bindings" :key="name">
                    <dt>{{ name }}</dt>
                    <dd>
                      {{ sourceLabel(binding) }}
                      <b v-if="!dirty && nodeResult(node.id)"> · {{ display(nodeResult(node.id).inputs[name]) }}</b>
                    </dd>
                  </div>
                  <div v-for="(value, name) in node.defaults" :key="name">
                    <dt>{{ name }}</dt><dd>模型默认值 · {{ display(value) }}</dd>
                  </div>
                </dl>
              </div>
              <div>
                <h3>输出</h3>
                <dl class="trace">
                  <div v-for="(unit, name) in node.outputs" :key="name">
                    <dt>{{ name }}</dt>
                    <dd>{{ !dirty && nodeResult(node.id) ? display(nodeResult(node.id).outputs[name]) : '待试算' }} {{ unit }}</dd>
                  </div>
                </dl>
              </div>
            </div>
          </details>
        </li>
      </ol>
    </section>
  </div>
</template>

<script setup>
import { computed, nextTick, onMounted, reactive, ref } from 'vue'
import { inverterApi } from '@/api/inverter'
import { panelApi } from '@/api/panel'
import { planChain, runChain } from '@/api/modelChain'
import ModelChainFlow from '@/components/ModelChainFlow.vue'

const now = new Date()
const localTime = new Date(now.getTime() - now.getTimezoneOffset() * 60000).toISOString().slice(0, 19)
const offsetMinutes = -now.getTimezoneOffset()
const offsetMagnitude = Math.abs(offsetMinutes)
const utcOffset = (offsetMinutes >= 0 ? '+' : '-') +
  String(Math.floor(offsetMagnitude / 60)).padStart(2, '0') + ':' +
  String(offsetMagnitude % 60).padStart(2, '0')

const form = reactive({
  localTime,
  offset: utcOffset,
  latitude: undefined,
  longitude: undefined,
  ghi: undefined,
  dni: undefined,
  dhi: undefined,
  air_temperature: undefined,
  wind_speed: undefined,
  tilt: 25,
  azimuth: 180,
  albedo: 0.2,
  panel_id: undefined,
  inverter_id: undefined,
  modules_per_string: 12,
  parallel_strings: 1,
  dc_resistance_ohm: undefined,
  use_database_relations: true,
  transposition_model: '',
  temperature_model: '',
})
const ac = reactive({
  length_m: undefined, cross_section_mm2: undefined, voltage_v: undefined, power_factor: 1, phases: 3,
})
const useMeasured = ref(false)
const includeAc = ref(false)
const panels = ref([])
const inverters = ref([])
const loadingDevices = ref(true)
const deviceError = ref('')
const planning = ref(false)
const running = ref(false)
const error = ref('')
const failedNode = ref(null)
const plan = ref(null)
const plannedConfig = ref(null)
const result = ref(null)
const completed = ref([])
const flowSection = ref(null)

const config = computed(() => {
  const { localTime, offset, ...fields } = form
  return {
    ...fields,
    timestamp: localTime + offset,
    dni: useMeasured.value ? fields.dni : null,
    dhi: useMeasured.value ? fields.dhi : null,
    transposition_model: fields.transposition_model || null,
    temperature_model: fields.temperature_model || null,
    ac_cable: includeAc.value ? { ...ac } : null,
  }
})
const dirty = computed(() => plan.value && JSON.stringify(config.value) !== JSON.stringify(plannedConfig.value))
const nodeResults = computed(() => Object.fromEntries(completed.value.map(node => [node.id, node])))

async function listDevices(list) {
  const pageSize = 100
  const devices = []
  for (let page = 1; ; page++) {
    const response = await list({ page, page_size: pageSize })
    devices.push(...response.data)
    if (response.data.length < pageSize || devices.length >= response.total) return devices
  }
}

onMounted(async () => {
  try {
    const [panelList, inverterList] = await Promise.all([
      listDevices(panelApi.list), listDevices(inverterApi.list),
    ])
    panels.value = panelList.filter(panel => !panel.is_bifacial)
    inverters.value = inverterList
    if (!panels.value.length || !inverters.value.length) {
      deviceError.value = '请先在设备库导入单面组件和逆变器。'
    }
  } catch {
    deviceError.value = '设备库加载失败，请刷新页面重试。'
  } finally {
    loadingDevices.value = false
  }
})

function deviceLabel(device) {
  return [device.manufacturer, device.model_name].filter(Boolean).join(' ') || device.filename
}

function outputLabel(point) {
  return point === 'ac_cable_outlet' ? '交流电缆后净功率' : '逆变器出口交流功率'
}

function power(value) {
  return value >= 1000 ? `${display(value / 1000)} kW` : `${display(value)} W`
}

function display(value) {
  if (Array.isArray(value)) return value.map(display).join('、')
  if (typeof value === 'number') return value.toLocaleString('zh-CN', { maximumFractionDigits: 6 })
  if (typeof value === 'boolean') return value ? '是' : '否'
  return value ?? '—'
}

function sourceLabel(binding) {
  const [source, field] = binding.split('.')
  const names = { config: '电站配置', panel: '组件库', inverter: '逆变器库', ac: '交流电缆配置', context: '系统换算' }
  const label = names[source] || plan.value.nodes.find(node => node.id === source)?.title || source
  return `${label} · ${field}`
}

function nodeResult(id) {
  return nodeResults.value[id]
}

function applyError(cause) {
  const detail = cause.response?.data?.detail
  failedNode.value = detail?.node ?? null
  completed.value = detail?.completed || []
  if (Array.isArray(detail)) {
    error.value = detail.map(item => `${item.loc.slice(1).join('.') || '配置'}：${item.msg}`).join('；')
    return
  }
  const title = plan.value?.nodes.find(node => node.id === failedNode.value)?.title
  const message = detail?.message || (typeof detail === 'string' && detail) || '请求失败，请检查配置后重试。'
  error.value = title ? `${title} · ${message}` : message
}

async function generatePlan() {
  if (planning.value || running.value) return
  error.value = ''
  failedNode.value = null
  plan.value = result.value = null
  completed.value = []
  if (!form.localTime || !/^[+-](?:0\d|1[0-4]):[0-5]\d$/.test(form.offset)) {
    error.value = '请填写本地时间和 UTC 偏移，例如 +08:00。'
    return
  }
  if ([form.latitude, form.longitude, form.ghi, form.air_temperature, form.panel_id, form.inverter_id,
       form.tilt, form.azimuth, form.albedo, form.modules_per_string, form.parallel_strings]
      .some(value => value == null)) {
    error.value = '请填写气象和阵列参数，并选择组件与逆变器。'
    return
  }
  if (useMeasured.value && (form.dni == null || form.dhi == null)) {
    error.value = '请同时填写实测 DNI 和 DHI。'
    return
  }
  if (includeAc.value && Object.values(ac).some(value => value == null)) {
    error.value = '请填写交流电缆参数。'
    return
  }
  const requestedConfig = { ...config.value }
  planning.value = true
  try {
    const response = await planChain(requestedConfig)
    plannedConfig.value = requestedConfig
    plan.value = response.data
  } catch (cause) {
    applyError(cause)
  } finally {
    planning.value = false
  }
  if (plan.value) {
    const simulation = simulate()
    await nextTick()
    flowSection.value?.scrollIntoView({ block: 'start' })
    await simulation
  }
}

async function simulate() {
  if (!plan.value || dirty.value || running.value || planning.value) return
  error.value = ''
  failedNode.value = null
  result.value = null
  completed.value = []
  running.value = true
  try {
    const response = await runChain(plannedConfig.value, plan.value.plan_id)
    result.value = response.data
    completed.value = result.value.nodes
  } catch (cause) {
    applyError(cause)
  } finally {
    running.value = false
  }
}
</script>

<style scoped>
.model-chain {
  --chain-border: #dce5eb;
  --chain-accent: #13685a;
  max-width: 1120px;
  margin: 0 auto;
  padding: 24px;
  color: #1e2d36;
}

.page-heading, .plan-heading, .actions, summary {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
}

h1, h2, h3, dl { margin: 0; }
h1 { font-size: 28px; }
h2 { font-size: 17px; margin-bottom: 14px; }
h3 { font-size: 14px; margin-bottom: 6px; }
.page-heading p, .muted { color: #586b75; }
.page-heading { margin-bottom: 20px; }
.chain-card, .actions, .el-alert { margin-bottom: 14px; }
.flow-section { scroll-margin-top: 16px; }

.chain-card {
  background: #fff;
  border: 1px solid var(--chain-border);
  border-radius: 10px;
  padding: 18px 20px;
}

.form-grid, .trace-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 0 16px;
}
.form-grid .wide, .trace-grid > div { grid-column: span 2; }
.form-grid :is(.el-select, .el-input-number, .el-date-editor) { width: 100%; }
.measured { margin-top: 8px; }
.actions { justify-content: flex-start; flex-wrap: wrap; }

.results {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 16px 28px;
  background: #eff8f5;
  border-color: #cce4de;
}
.result-primary { display: grid; gap: 4px; justify-items: start; }
.result-primary strong { color: var(--chain-accent); font-size: 28px; }
.results dl { display: flex; flex-wrap: wrap; gap: 10px 24px; }
dt { color: #586b75; }
dd { margin: 2px 0; }
.plan-notes { padding-left: 18px; color: #586b75; }

.node-list { list-style: none; margin: 0; padding: 0; }
.node-list li { border-top: 1px solid var(--chain-border); }
summary { padding: 12px 0; cursor: pointer; list-style: none; }
summary::-webkit-details-marker { display: none; }
summary::after { content: '+'; color: var(--chain-accent); font-size: 18px; }
details[open] summary::after { content: '−'; }
summary > span:first-child { flex: 1; }
summary small { display: inline-block; margin-left: 10px; color: #586b75; }
details p { margin: 0 0 10px; }
.trace { margin-bottom: 12px; font-size: 13px; overflow-wrap: anywhere; }
.trace div { display: grid; grid-template-columns: minmax(90px, 1fr) 2fr; gap: 6px; }

@media (max-width: 850px) {
  .form-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}

@media (max-width: 540px) {
  .model-chain { padding: 12px; }
  .page-heading, .plan-heading { align-items: flex-start; flex-direction: column; }
  .form-grid, .trace-grid { grid-template-columns: 1fr; }
  .form-grid .wide, .trace-grid > div { grid-column: auto; }
}
</style>

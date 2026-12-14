<template>
  <figure class="chain-flow">
    <figcaption>
      <div>
        <h2>模型链参考图</h2>
        <p role="status">{{ status }}</p>
      </div>
      <div class="legend" aria-label="图例">
        <span class="legend-energy">↓ 辐照与功率</span>
        <span class="legend-input">⇠ 计算输入</span>
        <span class="legend-loss">→ 损失</span>
      </div>
    </figcaption>

    <ol class="stages" aria-label="从气象输入到交流输出">
      <li v-for="stage in stages" :key="stage.id" class="stage">
        <div class="stage-main" :class="{ terminal: stage.id === 'output' }">
          <span>{{ stage.title }}</span>
          <small v-if="stage.subtitle">{{ stage.subtitle }}</small>
          <strong v-if="stage.total" class="terminal-value">{{ amount(stage.total) }}</strong>
        </div>

        <ul v-if="stage.branches?.length" class="branches">
          <li v-for="branch in stage.branches" :key="branch.title" class="branch" :class="branch.kind">
            <span class="branch-arrow" aria-hidden="true">{{ branch.kind === 'loss' ? '→' : '⇠' }}</span>
            <div class="branch-content">
              <span class="sr-only">{{ branch.kind === 'loss' ? '损失 ' : '计算输入 ' }}</span>
              <strong>{{ branch.title }}</strong>
              <span v-for="quantity in branch.quantities" :key="quantity.label">
                {{ quantity.label }} <b>{{ amount(quantity) }}</b>
              </span>
            </div>
          </li>
        </ul>

        <div v-if="stage.flow" class="connection" :aria-label="'流向' + stage.flow.target">
          <span class="energy-arrow" aria-hidden="true"></span>
          <ul class="quantities">
            <li v-for="quantity in stage.flow.quantities" :key="quantity.label">
              <span>{{ quantity.label }}</span>
              <strong>{{ amount(quantity) }}</strong>
            </li>
          </ul>
        </div>
      </li>
    </ol>
  </figure>
</template>

<script setup>
import { computed } from 'vue'

const props = defineProps({
  plan: { type: Object, required: true },
  results: { type: Object, required: true },
  running: Boolean,
  dirty: Boolean,
  failed: Boolean,
})

const number = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 2 })
const kilowatts = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 3 })

const status = computed(() => {
  if (props.dirty) return '配置已修改，图中保留上次方案。重新生成后更新流量。'
  if (props.running) return '模型链已生成，正在试算各环节的辐照度和功率。'
  if (props.failed) return '试算未完成，图中显示已取得的数值。'
  return '箭头表示传递方向。辐照用 W/m²，瞬时功率用 W 或 kW。'
})

function amount({ value, unit }) {
  if (!Number.isFinite(value)) return '待试算'
  if (unit === '°') return `${number.format(value)}°`
  if (unit === 'W' && value >= 1000) return `${kilowatts.format(value / 1000)} kW`
  return `${number.format(value)} ${unit}`
}

const stages = computed(() => {
  const nodes = Object.fromEntries(props.plan.nodes.map(node => [node.id, node]))
  const config = props.plan.source_values.config
  const out = (id, key) => props.dirty ? undefined : props.results[id]?.outputs[key]
  const stage = (id, overrides = {}) => ({
    id,
    title: nodes[id].title,
    subtitle: nodes[id].model_title,
    ...overrides,
  })
  const quantity = (label, value, unit) => ({ label, value, unit })
  const radiation = (label, value) => quantity(label, value, 'W/m²')
  const power = (label, value) => quantity(label, value, 'W')
  const loss = (title, value, unit = 'W') => ({
    title, kind: 'loss', quantities: [quantity('', value, unit)],
  })
  const irradiancePair = (id) => [
    radiation('直接法向 DNI', out(id, 'bni')),
    radiation('水平散射 DHI', out(id, 'dhi')),
  ]
  const horizontal = radiation('发电用 GHI', out('radiation', 'ghi'))
  const poa = out('poa', 'gti')
  const effective = out('optical', 'geff')
  const opticalLoss = Number.isFinite(poa) && Number.isFinite(effective) ? poa - effective : undefined
  const outlet = nodes.net ? '交流电缆后净功率' : '逆变器出口功率'

  const data = [
    { id: 'weather', title: '气象输入', quantities: [radiation('输入 GHI', config.ghi)] },
    stage('radiation', {
      title: '辐照预处理',
      quantities: nodes.decomposition ? [horizontal] : [horizontal, ...irradiancePair('radiation')],
      branches: [{
        title: nodes.solar.title, kind: 'input', quantities: [
          quantity('高度角', out('solar', 'altitude'), '°'),
          quantity('方位角', out('solar', 'azimuth'), '°'),
        ],
      }],
    }),
    ...(nodes.decomposition ? [stage('decomposition', { quantities: irradiancePair('decomposition') })] : []),
    stage('poa', {
      quantities: [
        radiation('倾斜面总辐照度', poa),
        radiation('直射', out('poa', 'bc')),
        radiation('散射', out('poa', 'dc')),
        radiation('地面反射', out('poa', 'dg')),
      ],
    }),
    stage('optical', {
      quantities: [radiation('组件有效辐照度', effective)],
      branches: [
        { title: nodes.aoi.title, kind: 'input', quantities: [quantity('AOI', out('aoi', 'AOI'), '°')] },
        loss('光学修正减少的辐照度', opticalLoss, 'W/m²'),
      ],
    }),
    stage('module', {
      quantities: [power('单块组件直流功率', out('module', 'pmpp'))],
      branches: [{
        title: nodes.temperature.title, kind: 'input',
        quantities: [quantity('电池温度', out('temperature', 't_cell'), '°C')],
      }],
    }),
    stage('dc', {
      subtitle: `${config.modules_per_string} 块/串 × ${config.parallel_strings} 串`,
      quantities: [power('阵列直流净功率', out('dc', 'p_dc_out'))],
      branches: nodes.dc.model ? [loss('直流电缆损失', out('dc', 'p_dc_loss'))] : [],
    }),
    stage('inverter', {
      quantities: [power('逆变器交流功率', out('inverter', 'p_ac'))],
      branches: [loss('逆变器损失', out('inverter', 'p_loss'))],
    }),
    ...(nodes.net ? [stage('net', {
      title: '交流电缆',
      subtitle: nodes.ac_loss.model_title,
      quantities: [power('电缆后交流净功率', out('net', 'power'))],
      branches: [
        { title: nodes.ac_current.title, kind: 'input',
          quantities: [quantity('线电流', out('ac_current', 'i_ac'), 'A')] },
        loss('交流电缆损失', out('ac_loss', 'p_ac_loss')),
      ],
    })] : []),
    { id: 'output', title: outlet, total: power(outlet, nodes.net ? out('net', 'power') : out('inverter', 'p_ac')) },
  ]

  return data.map((item, index) => ({
    ...item,
    flow: item.quantities && { target: data[index + 1].title, quantities: item.quantities },
  }))
})
</script>

<style scoped>
.chain-flow {
  --flow-color: #15695a;
  --input-color: #315a7b;
  --loss-color: #91451d;
  margin: 0 0 14px;
  border: 1px solid #dbe5e8;
  border-radius: 10px;
  overflow: hidden;
  background: #f6f9f8;
}

figcaption {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 18px 20px;
  background: #fff;
  border-bottom: 1px solid #dbe5e8;
}

h2 { margin: 0 0 5px; font-size: 18px; }
p { margin: 0; color: #566871; font-size: 13px; }
.legend { display: flex; flex-wrap: wrap; gap: 8px 14px; font-size: 12px; }
.legend-energy { color: var(--flow-color); }
.legend-input { color: var(--input-color); }
.legend-loss { color: var(--loss-color); }

.stages {
  margin: 0;
  padding: 18px 20px;
  list-style: none;
  background-image: radial-gradient(#d6e1df 0.8px, transparent 0.8px);
  background-size: 14px 14px;
}

.stage {
  display: grid;
  grid-template-columns: minmax(0, 1.25fr) minmax(0, 1fr);
  grid-template-rows: auto auto;
  grid-template-areas: 'main branches' 'flow branches';
  gap: 0 14px;
}

.stage-main {
  grid-area: main;
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 4px 10px;
  border: 1px solid #d0e2dc;
  border-left: 4px solid var(--flow-color);
  border-radius: 8px;
  padding: 9px 12px;
  background: #fff;
  color: #1e3832;
  font-weight: 700;
  overflow-wrap: anywhere;
}

.stage-main small { color: #566871; font-weight: 400; }
.stage-main.terminal { background: #e5f3ee; align-items: center; }
.terminal-value { margin-left: auto; color: var(--flow-color); font-size: 21px; }

.connection {
  grid-area: flow;
  display: flex;
  align-items: stretch;
  gap: 12px;
  min-height: 37px;
  padding: 3px 0 5px 17px;
}

.energy-arrow {
  align-self: stretch;
  position: relative;
  width: 2px;
  flex: 0 0 2px;
  margin: 0 4px 4px;
  border-radius: 2px;
  background: var(--flow-color);
}

.energy-arrow::after {
  content: '';
  position: absolute;
  bottom: -4px;
  left: -3px;
  width: 6px;
  height: 6px;
  border-bottom: 2px solid var(--flow-color);
  border-right: 2px solid var(--flow-color);
  transform: rotate(45deg);
}

.quantities, .branches { margin: 0; padding: 0; list-style: none; }
.quantities { display: flex; align-content: center; flex-wrap: wrap; gap: 4px 12px; padding: 4px 0; }
.quantities li { font-size: 13px; color: #36524a; }
.quantities strong { padding-left: 4px; color: var(--flow-color); white-space: nowrap; }
.branches { grid-area: branches; display: grid; align-content: start; gap: 5px; }
.branch { display: flex; align-items: flex-start; gap: 7px; font-size: 12px; color: var(--input-color); }
.branch.loss { color: var(--loss-color); }
.branch-arrow { flex: none; font-size: 18px; line-height: 1.45; }
.branch-content {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 2px 8px;
  padding: 5px 8px;
  border: 1px dashed #aac0ce;
  border-radius: 6px;
  background: #f3f8fc;
}
.branch.loss .branch-content { border-color: #dcbaa7; background: #fff7ef; }
.branch-content b { white-space: nowrap; }

.sr-only {
  position: absolute;
  width: 1px;
  height: 1px;
  overflow: hidden;
  clip-path: inset(50%);
  white-space: nowrap;
}

@media (max-width: 620px) {
  .stage {
    grid-template-columns: minmax(0, 1fr);
    grid-template-areas: 'main' 'branches' 'flow';
  }
  .branches { padding: 5px 0 1px 33px; }
  .stages, figcaption { padding: 12px; }
}
</style>

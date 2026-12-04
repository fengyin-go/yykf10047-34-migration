<template>
  <section class="page" :data-module="meta.key">
    <header class="page-head">
      <div>
        <h2>{{ meta.name }}</h2>
        <p class="page-desc">{{ meta.desc }}</p>
      </div>
      <div class="page-actions">
        <button class="btn primary" data-testid="open-create" type="button" @click="openCreate">
          登记{{ meta.entity }}
        </button>
        <button class="btn" data-testid="export" type="button" @click="exportRows">
          导出{{ meta.name }}清单
        </button>
      </div>
    </header>

    <p v-if="noticeMessage" class="notice-text" data-testid="notice">{{ noticeMessage }}</p>
    <p v-if="errorMessage" class="error-text" data-testid="page-error">{{ errorMessage }}</p>

    <div class="stat-row">
      <article v-for="item in stats" :key="item.label" class="stat-card">
        <span class="stat-label">{{ item.label }}</span>
        <strong class="stat-value">{{ item.value }}</strong>
      </article>
    </div>

    <p class="status-legend">
      <span v-for="item in statusSummary" :key="item.status" class="legend-item">
        {{ item.status }}：{{ item.count }}
      </span>
    </p>

    <!-- 标本制作的标本来源清单：直接来自样本登记（迁移后为逐记录台账），
         同名展示编号的每条记录都带独立数字 ID，点击即可作为本次来源。 -->
    <section v-if="sourceRef" class="source-panel" data-testid="source-panel">
      <div class="source-panel-head">
        <h3>标本来源清单 · 样本登记</h3>
        <span class="source-panel-hint">
          共 {{ sourceOptions.length }} 个来源；同一展示编号可能对应多条不同来源，
          请按数字 ID 选择，点击条目可直接登记标本
        </span>
      </div>
      <div class="source-chips">
        <button
          v-for="opt in sourceOptions"
          :key="String(opt.id)"
          type="button"
          class="source-chip"
          :class="{ duplicate: Boolean(opt.duplicate_code) }"
          :data-testid="`source-option-${opt.id}`"
          @click="pickSource(opt)"
        >
          <strong>#{{ opt.id }} · {{ opt[sourceRef.codeField] ?? '—' }}</strong>
          <span>{{ opt['样本类型'] ?? '—' }} · {{ opt.status }} · {{ opt['负责人'] ?? '—' }}</span>
          <em v-if="opt.duplicate_code" class="dup-tag" data-testid="dup-tag">同名编号·按ID区分</em>
        </button>
        <p v-if="!sourceLoading && !sourceOptions.length" class="empty-state">暂无样本来源登记</p>
        <p v-if="sourceLoading" class="empty-state">来源清单加载中…</p>
      </div>
    </section>

    <form class="filter-bar" @submit.prevent="reload">
      <label v-for="field in filterFields" :key="field" class="filter-item">
        <span>{{ field }}</span>
        <input v-model="filters[field]" :data-testid="`filter-${field}`" :placeholder="`按${field}检索`" />
      </label>
      <button class="btn" data-testid="query" type="submit">查询</button>
      <button class="btn ghost" data-testid="reset" type="button" @click="resetFilters">重置条件</button>
    </form>

    <div class="table-scroll"><table class="data-table">
      <thead>
        <tr>
          <th v-for="column in meta.fields" :key="column">{{ column }}</th>
          <th>当前状态</th>
          <th>可执行动作</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="row in rows" :key="String(row.id)" :data-testid="`row-${row.id}`" :data-status="String(row.status)">
          <td v-for="column in meta.fields" :key="column">
            <template v-if="meta.key === 'sample' && column === meta.fields[0]">
              {{ row[column] ?? '—' }}
              <button
                class="link refs-link"
                type="button"
                :data-testid="`refs-${row.id}`"
                @click="openRefs(row)"
              >
                标本引用
              </button>
            </template>
            <template v-else-if="sourceRef && column === sourceRef.codeField">
              {{ row[column] ?? '—' }}
              <span
                v-if="row[sourceRef.idField] !== undefined && row[sourceRef.idField] !== '' && row[sourceRef.idField] !== null"
                class="id-badge"
                :data-testid="`source-id-${row.id}`"
              >
                数字ID #{{ row[sourceRef.idField] }}
              </span>
              <button
                v-if="row[sourceRef.idField] !== undefined && row[sourceRef.idField] !== '' && row[sourceRef.idField] !== null"
                class="link verify-link"
                type="button"
                :data-testid="`verify-source-${row.id}`"
                @click="verifySource(row)"
              >
                核验来源
              </button>
            </template>
            <template v-else>{{ row[column] ?? '—' }}</template>
          </td>
          <td>{{ row.status }}</td>
          <td class="row-actions">
            <button
              v-for="action in meta.actions"
              :key="action"
              class="link"
              type="button"
              :data-testid="`action-${row.id}-${action}`"
              @click="runAction(action, row)"
            >
              {{ action }}
            </button>
          </td>
        </tr>
        <tr v-if="!rows.length">
          <td :colspan="meta.fields.length + 2" class="empty-state">
            暂无{{ meta.name }}数据，可先登记{{ meta.entity }}
          </td>
        </tr>
      </tbody>
    </table></div>

    <div v-if="showCreate" class="modal-backdrop" data-testid="create-modal">
      <form class="modal" @submit.prevent="submitCreate">
        <h3>登记{{ meta.entity }}</h3>
        <label v-for="field in meta.fields" :key="field" class="create-field">
          <span>{{ field }}</span>
          <input
            v-if="!(sourceRef && field === sourceRef.codeField)"
            v-model="createValues[field]"
            :data-testid="`create-${field}`"
            :required="meta.fields.slice(0, 3).includes(field)"
          />
          <template v-else>
            <input
              v-model="createValues[field]"
              :data-testid="`create-${field}`"
              required
              placeholder="可直接填展示编号；同名编号请用下方选择器按数字 ID 选定"
            />
            <select
              class="source-select"
              :data-testid="`create-${sourceRef.idField}`"
              :value="createValues[sourceRef.idField] ?? ''"
              @change="onSourceSelect"
            >
              <option value="">选择已有来源登记（按数字 ID）…</option>
              <option v-for="opt in sourceOptions" :key="String(opt.id)" :value="String(opt.id)">
                {{ opt.display_label ?? `${opt[sourceRef.codeField]}（ID ${opt.id}）` }}
              </option>
            </select>
            <small class="field-hint">
              选择后会同时写入来源数字身份；标本与样本两边都可按 ID 回查实际采用的样本。
            </small>
          </template>
        </label>

        <div v-if="ambiguousCandidates.length" class="candidate-box" data-testid="candidate-box">
          <p class="candidate-title">该展示编号对应多条不同来源样本，请按数字身份选择：</p>
          <button
            v-for="candidate in ambiguousCandidates"
            :key="String(candidate.id)"
            type="button"
            class="btn candidate-btn"
            :data-testid="`candidate-${candidate.id}`"
            @click="chooseCandidate(candidate)"
          >
            {{ candidate.display_label ?? `${candidate['样本编号']}（ID ${candidate.id}）` }}
          </button>
        </div>

        <p v-if="createError" class="error-text modal-error" data-testid="create-error">{{ createError }}</p>

        <div class="page-actions">
          <button class="btn" type="button" @click="showCreate = false">取消</button>
          <button class="btn primary" data-testid="submit-create" type="submit" :disabled="creating">
            {{ creating ? '提交中…' : '确认登记' }}
          </button>
        </div>
      </form>
    </div>

    <div v-if="refsModal" class="modal-backdrop" data-testid="refs-modal" @click.self="closeRefs">
      <div class="modal">
        <h3>
          样本 {{ refsModal.code }}
          <span class="id-badge">数字ID #{{ refsModal.sampleId }}</span>
          的标本引用
        </h3>
        <p v-if="refsError" class="error-text" data-testid="refs-error">{{ refsError }}</p>
        <div class="table-scroll">
          <table class="data-table">
            <thead>
              <tr><th>标本编号</th><th>来源样本</th><th>状态</th><th>制作方法</th></tr>
            </thead>
            <tbody>
              <tr v-for="item in refsModal.items" :key="String(item.id)" :data-testid="`refs-specimen-${item.id}`">
                <td>{{ item['标本编号'] ?? '—' }}</td>
                <td>{{ item['来源样本'] ?? '—' }}<span v-if="item['来源样本ID'] !== undefined" class="id-badge">#{{ item['来源样本ID'] }}</span></td>
                <td>{{ item.status }}</td>
                <td>{{ item['制作方法'] ?? '—' }}</td>
              </tr>
              <tr v-if="!refsModal.items.length">
                <td colspan="4" class="empty-state">暂无数值身份引用该样本的标本记录</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div class="page-actions">
          <button class="btn primary" type="button" @click="closeRefs">关闭</button>
        </div>
      </div>
    </div>

    <footer class="page-foot">
      <span>共 {{ total }} 条{{ meta.name }}记录</span>
      <span v-if="errorMessage" class="error-text">{{ errorMessage }}</span>
    </footer>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import {
  createEntry,
  downloadEntries,
  getSampleSpecimens,
  getSpecimenSource,
  listEntries,
  listSources,
  moduleMeta,
  runAction as applyAction,
} from '@/api/backend-service'
import type { ActionCandidate, EntryRow } from '@/data/types'

const props = defineProps<{ moduleKey: string }>()
const meta = moduleMeta(props.moduleKey)
const sourceRef = meta.sourceRef ?? null
const rows = ref<EntryRow[]>([])
const total = ref(0)
const errorMessage = ref('')
const noticeMessage = ref('')
const filters = ref<Record<string, string>>({})
const filterFields = meta.fields.slice(0, 3)
const showCreate = ref(false)
const creating = ref(false)
const createValues = ref<Record<string, string>>({})
const createError = ref('')
const ambiguousCandidates = ref<ActionCandidate[]>([])
const sourceOptions = ref<EntryRow[]>([])
const sourceLoading = ref(false)
const refsModal = ref<{ sampleId: number; code: string; items: EntryRow[] } | null>(null)
const refsError = ref('')

const stats = computed(() => [
  { label: meta.metrics[0], value: total.value },
  { label: meta.metrics[1], value: rows.value.filter((row) => row.status === meta.statuses[1]).length },
  {
    label: meta.metrics[2],
    value: rows.value.filter((row) => row.status === (meta.statuses.includes('已确认') ? '已确认' : meta.statuses[meta.statuses.length - 1])).length,
  },
])
const statusSummary = computed(() =>
  meta.statuses.map((status) => ({
    status,
    count: rows.value.filter((row) => String(row.status) === status).length,
  })),
)

function resetFilters() {
  filters.value = {}
  void reload()
}

async function exportRows() {
  errorMessage.value = ''
  try {
    await downloadEntries(meta.key, filters.value)
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '导出失败'
  }
}

async function loadSources() {
  if (!sourceRef) return
  sourceLoading.value = true
  try {
    const result = await listSources(sourceRef.endpoint)
    sourceOptions.value = result.items
  } catch (error) {
    noticeMessage.value = error instanceof Error ? error.message : '标本来源清单读取失败'
  } finally {
    sourceLoading.value = false
  }
}

function openCreate() {
  createValues.value = Object.fromEntries(meta.fields.map((field) => [field, '']))
  if (sourceRef) createValues.value[sourceRef.idField] = ''
  createError.value = ''
  ambiguousCandidates.value = []
  errorMessage.value = ''
  showCreate.value = true
  void loadSources()
}

/** 从来源清单点选某条样本（含同名编号中的具体数字身份）。 */
function pickSource(row: EntryRow) {
  if (!sourceRef) return
  openCreate()
  createValues.value[sourceRef.idField] = String(row.id)
  createValues.value[sourceRef.codeField] = String(row[sourceRef.codeField] ?? '')
}

function onSourceSelect(event: Event) {
  if (!sourceRef) return
  const id = (event.target as HTMLSelectElement).value
  createValues.value[sourceRef.idField] = id
  if (!id) return
  const matched = sourceOptions.value.find((option) => String(option.id) === id)
  if (matched) {
    createValues.value[sourceRef.codeField] = String(matched[sourceRef.codeField] ?? '')
  }
}

function chooseCandidate(candidate: ActionCandidate) {
  if (!sourceRef) return
  createValues.value[sourceRef.idField] = String(candidate.id)
  createValues.value[sourceRef.codeField] = String(
    candidate['样本编号'] ?? createValues.value[sourceRef.codeField] ?? '',
  )
  ambiguousCandidates.value = []
  createError.value = ''
}

async function submitCreate() {
  creating.value = true
  createError.value = ''
  errorMessage.value = ''
  ambiguousCandidates.value = []
  try {
    const result = await createEntry(meta.key, createValues.value)
    if (!result.ok) {
      createError.value = result.message
      errorMessage.value = result.message
      if (result.candidates && result.candidates.length) {
        ambiguousCandidates.value = result.candidates
      }
      return
    }
    showCreate.value = false
    await reload()
    if (sourceRef) void loadSources()
  } catch (error) {
    const message = error instanceof Error ? error.message : '登记失败'
    createError.value = message
    errorMessage.value = message
  } finally {
    creating.value = false
  }
}

async function runAction(action: string, row: EntryRow) {
  errorMessage.value = ''
  try {
    const result = await applyAction(meta.key, Number(row.id), action)
    if (!result.ok) throw new Error(result.message)
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '操作失败'
  }
}

async function verifySource(row: EntryRow) {
  noticeMessage.value = `正在核验标本 #${row.id} 的来源数字身份…`
  try {
    const view = await getSpecimenSource(Number(row.id))
    if (view.identity_verified && view.source) {
      const code = view.source['样本编号'] ?? '—'
      noticeMessage.value =
        `标本 #${row.id} 实际采用来源：${code}（样本数字 ID ${view.source_sample_id}），` +
        (view.code_matches ? '编号与数字身份核验一致。' : '数字身份存在，但展示编号与样本当前值不一致，请核对。')
    } else {
      noticeMessage.value = `标本 #${row.id} 没有可核验的来源样本数字身份（历史自由文本来源仍可继续办理）。`
    }
  } catch (error) {
    noticeMessage.value = error instanceof Error ? error.message : '来源核验失败'
  }
}

async function openRefs(row: EntryRow) {
  refsError.value = ''
  refsModal.value = { sampleId: Number(row.id), code: String(row['样本编号'] ?? ''), items: [] }
  try {
    const data = await getSampleSpecimens(Number(row.id))
    refsModal.value = {
      sampleId: data.sample_id,
      code: String(data.sample['样本编号'] ?? ''),
      items: data.items,
    }
  } catch (error) {
    refsError.value = error instanceof Error ? error.message : '标本引用读取失败'
  }
}

function closeRefs() {
  refsModal.value = null
  refsError.value = ''
}

let requestNumber = 0
async function reload() {
  const current = ++requestNumber
  errorMessage.value = ''
  try {
    const payload = await listEntries(meta.key, filters.value)
    if (current !== requestNumber) return
    rows.value = payload.items
    total.value = payload.total
  } catch (error) {
    if (current === requestNumber) errorMessage.value = error instanceof Error ? error.message : '业务列表读取失败'
  }
}

onMounted(() => {
  void reload()
  void loadSources()
})
</script>

<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import AppIcon from '../components/AppIcon.vue'
import EmptyState from '../components/EmptyState.vue'
import ModalShell from '../components/ModalShell.vue'
import StatusPill from '../components/StatusPill.vue'
import {
  api,
  type Account,
  type PlanItem,
  type ReportCycleResult,
  type ReportCycleStatus,
  type ReportDraft,
  type ReportFormFieldOption,
  type ReportFormSchema,
  type ReportSubmitResult,
  type WritingPlan,
} from '../api'
import { toast } from '../lib/toast'
import { REPORT_LABEL, formatTime, todayISO } from '../lib/format'

const accounts = ref<Account[]>([])
const accountId = ref(0)
const activeType = ref<'day' | 'week' | 'month'>('day')
const drafts = ref<ReportDraft[]>([])
const rollover = ref<ReportCycleStatus | null>(null)
const bannerDismissed = ref(false)
const remote = ref<Array<Record<string, unknown>>>([])
const plans = ref<WritingPlan[]>([])
const loading = ref(false)
const planLoading = ref(false)
const submitBusy = ref(0)
const quickBusy = ref('')

const generateOpen = ref(false)
const genForm = reactive({ day: todayISO(), notes: '', use_ai: true })
const generating = ref(false)

const editorOpen = ref(false)
const editing = ref<ReportDraft | null>(null)
const editForm = reactive({ title: '', content: '' })
const saving = ref(false)

const outlineOpen = ref(false)
const outlineForm = reactive({ kind: 'week' as 'week' | 'month', start_date: todayISO(), notes: '', use_ai: true })
const outlineBusy = ref(false)

const itemOpen = ref(false)
const itemEditing = reactive({ planId: 0, index: 0, date: '', theme: '', tasksText: '', key_points: '' })
const itemSaving = ref(false)

const selectedPlanId = ref(0)
const selectedPlan = computed(
  () => plans.value.find((plan) => plan.id === selectedPlanId.value) || plans.value[0] || null,
)
const activePlans = computed(() => plans.value.filter((plan) => plan.status === 'active'))
const current = computed(() => accounts.value.find((item) => item.id === accountId.value) || null)

const types = computed(() => [
  { value: 'day', label: '日报' },
  { value: 'week', label: '周报' },
  { value: 'month', label: '月报' },
] as const)

/* ------------------------------------------------------------- cycle view */
const cycleMonth = ref(todayISO().slice(0, 7))

function shiftMonth(delta: number) {
  const [year, month] = cycleMonth.value.split('-').map(Number)
  const base = new Date(year, month - 1 + delta, 1)
  cycleMonth.value = `${base.getFullYear()}-${String(base.getMonth() + 1).padStart(2, '0')}`
}

const monthDays = computed(() => {
  const [year, month] = cycleMonth.value.split('-').map(Number)
  const total = new Date(year, month, 0).getDate()
  const days: string[] = []
  for (let day = 1; day <= total; day += 1) {
    days.push(`${year}-${String(month).padStart(2, '0')}-${String(day).padStart(2, '0')}`)
  }
  return days
})

function isoWeekKey(dateStr: string): string {
  const date = new Date(`${dateStr}T00:00:00`)
  const weekday = (date.getDay() + 6) % 7 // Mon = 0
  date.setDate(date.getDate() - weekday + 3) // Thursday of the same ISO week
  const isoYear = date.getFullYear()
  const firstThursday = new Date(isoYear, 0, 4)
  firstThursday.setDate(firstThursday.getDate() - ((firstThursday.getDay() + 6) % 7) + 3)
  const week = 1 + Math.round((date.getTime() - firstThursday.getTime()) / (7 * 86400000))
  return `${isoYear}-W${String(week).padStart(2, '0')}`
}

function mondayOf(dateStr: string): string {
  const date = new Date(`${dateStr}T00:00:00`)
  date.setDate(date.getDate() - ((date.getDay() + 6) % 7))
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`
}

const WEEKDAY_LABEL = ['周日', '周一', '周二', '周三', '周四', '周五', '周六']

function fallbackKey(draft: ReportDraft): string {
  if (draft.report_type === 'day') return draft.period_start || ''
  if (draft.report_type === 'week') return draft.period_start ? isoWeekKey(draft.period_start) : ''
  return (draft.yearmonth || draft.period_start || '').slice(0, 7)
}

const draftByKey = computed(() => {
  const map = new Map<string, ReportDraft>()
  for (const draft of drafts.value) {
    map.set(`${draft.report_type}:${draft.period_key || fallbackKey(draft)}`, draft)
  }
  return map
})

const themeByDate = computed(() => {
  const map = new Map<string, string>()
  for (const plan of activePlans.value) {
    for (const item of plan.items || []) map.set(item.date, item.theme)
  }
  return map
})

interface QueueRow {
  kind: 'month' | 'week' | 'day'
  key: string
  date: string
  title: string
  sub: string
  theme: string
  draft: ReportDraft | null
  isToday: boolean
  isPast: boolean
  status: { label: string; tone: string }
  greyed: boolean
}

function statusOf(draft: ReportDraft | null, isToday: boolean): { label: string; tone: string } {
  if (!draft) return { label: '未生成', tone: 'muted' }
  if (draft.status === 'submitted') {
    return isToday ? { label: '今日已上传 ✓', tone: 'success' } : { label: '已上传 ✓', tone: 'success' }
  }
  if (draft.status === 'failed') return { label: '失败', tone: 'danger' }
  const due = draft.due_at ? new Date(draft.due_at).getTime() : NaN
  if (!Number.isNaN(due) && Date.now() >= due) return { label: '已到点 · 待上传', tone: 'warning' }
  return { label: '待上传', tone: 'info' }
}

const queueRows = computed<QueueRow[]>(() => {
  const rows: QueueRow[] = []
  const today = todayISO()
  const todayMonth = today.slice(0, 7)

  const monthDraft = draftByKey.value.get(`month:${cycleMonth.value}`) || null
  const monthPast = cycleMonth.value < todayMonth
  rows.push({
    kind: 'month',
    key: `month:${cycleMonth.value}`,
    date: `${cycleMonth.value}-01`,
    title: `${cycleMonth.value} 月报`,
    sub: '整月主题汇总，月末最后工作日上传',
    theme: '',
    draft: monthDraft,
    isToday: false,
    isPast: monthPast,
    status: statusOf(monthDraft, false),
    greyed: !!monthDraft && monthDraft.status === 'submitted' && cycleMonth.value !== todayMonth,
  })

  let lastWeek = ''
  for (const date of monthDays.value) {
    const week = isoWeekKey(date)
    if (week !== lastWeek) {
      lastWeek = week
      const monday = mondayOf(date)
      const weekDraft = draftByKey.value.get(`week:${week}`) || null
      const weekPast = date < today && isoWeekKey(today) !== week
      rows.push({
        kind: 'week',
        key: `week:${week}`,
        date: monday,
        title: `${week} 周报`,
        sub: '本周任务汇总，周内最后工作日上传',
        theme: '',
        draft: weekDraft,
        isToday: false,
        isPast: weekPast,
        status: statusOf(weekDraft, false),
        greyed: !!weekDraft && weekDraft.status === 'submitted' && isoWeekKey(today) !== week,
      })
    }
    const dayDraft = draftByKey.value.get(`day:${date}`) || null
    rows.push({
      kind: 'day',
      key: `day:${date}`,
      date,
      title: date,
      sub: WEEKDAY_LABEL[new Date(`${date}T00:00:00`).getDay()],
      theme: themeByDate.value.get(date) || '',
      draft: dayDraft,
      isToday: date === today,
      isPast: date < today,
      status: statusOf(dayDraft, date === today),
      greyed: !!dayDraft && dayDraft.status === 'submitted' && date !== today,
    })
  }
  return rows
})

const queueStats = computed(() => {
  const rows = queueRows.value
  const submitted = rows.filter((row) => row.draft?.status === 'submitted').length
  const pending = rows.filter((row) => row.draft?.status === 'draft').length
  const failed = rows.filter((row) => row.draft?.status === 'failed').length
  const missing = rows.filter((row) => !row.draft).length
  return { total: rows.length, submitted, pending, failed, missing }
})

const nextDue = computed(() => {
  const times = drafts.value
    .filter((draft) => draft.status === 'draft' && draft.due_at)
    .map((draft) => new Date(draft.due_at as string).getTime())
    .filter((value) => !Number.isNaN(value) && value >= Date.now())
    .sort((a, b) => a - b)
  return times.length ? formatTime(new Date(times[0]).toISOString()) : '—'
})

/* --------------------------------------------------------------- wizard */
const wizardOpen = ref(false)
const wizardStep = ref<1 | 2 | 3 | 4>(1)
const wizardBusy = ref(false)
const wizardForce = ref(false)
const wizardBackfill = ref('')
const wizardResult = ref<ReportCycleResult | null>(null)

const WIZARD_STEPS = [
  { no: 1, label: '表单预填', desc: '探测学校问卷式表单，预先填好答案' },
  { no: 2, label: '月度规划', desc: '整月主题与每日任务 + 月报草稿' },
  { no: 3, label: '周报', desc: '按当月每个周生成周报草稿' },
  { no: 4, label: '日报', desc: '按每天任务生成日报草稿' },
] as const

/* 表单预填（向导第 1 步）：按报告类型探测问卷模板，用户预设答案。 */
const formProbing = ref(false)
const formSaving = ref(false)
const formSchemas = ref<Record<string, ReportFormSchema>>({})
const formPresetDrafts = reactive<Record<string, Record<string, string>>>({})
const FORM_TYPES: Array<{ value: 'day' | 'week' | 'month'; label: string }> = [
  { value: 'day', label: '日报' },
  { value: 'week', label: '周报' },
  { value: 'month', label: '月报' },
]

function formFieldKey(field: Record<string, unknown>, index: number): string {
  return fieldKeyOf(field, index)
}

function formFieldOptions(_type: string, field: Record<string, unknown>, _index: number): ReportFormFieldOption[] {
  return fieldOptionsOf(field)
}

async function probeFormSchemas() {
  if (!accountId.value || formProbing.value) return
  formProbing.value = true
  try {
    const presets = await api
      .formPresets(accountId.value)
      .catch((): { presets: Record<string, Record<string, string>> } => ({ presets: {} }))
    const entries = await Promise.all(
      FORM_TYPES.map(async (item) => {
        try {
          return [item.value, await api.reportFormSchema(accountId.value, item.value)] as const
        } catch {
          return [item.value, null] as const
        }
      }),
    )
    const schemas: Record<string, ReportFormSchema> = {}
    for (const [type, schema] of entries) {
      if (schema) schemas[type] = schema
    }
    formSchemas.value = schemas
    for (const item of FORM_TYPES) {
      const schema = schemas[item.value]
      const draft: Record<string, string> = {}
      if (schema) {
        schema.fields.forEach((field, index) => {
          const key = formFieldKey(field, index)
          draft[key] = String(field.value ?? schema.preset?.[key] ?? '')
        })
      }
      for (const [key, value] of Object.entries(presets.presets[item.value] || {})) {
        if (!(key in draft)) draft[key] = String(value)
      }
      formPresetDrafts[item.value] = draft
    }
  } catch (err) {
    toast.error('表单探测失败', err instanceof Error ? err.message : '')
  } finally {
    formProbing.value = false
  }
}

function formTypesWithFields(): Array<{ value: 'day' | 'week' | 'month'; label: string; schema: ReportFormSchema }> {
  return FORM_TYPES.map((item) => ({ ...item, schema: formSchemas.value[item.value] })).filter(
    (item) => item.schema?.has_form && item.schema.fields.length,
  )
}

async function saveFormPresets(): Promise<boolean> {
  if (!accountId.value) return true
  formSaving.value = true
  try {
    for (const item of formTypesWithFields()) {
      const values: Record<string, string> = {}
      const draft = formPresetDrafts[item.value] || {}
      for (const [key, value] of Object.entries(draft)) {
        if (String(value).trim()) values[key] = String(value)
      }
      await api.saveFormPreset(accountId.value, item.value, values)
    }
    return true
  } catch (err) {
    toast.error('表单预设保存失败', err instanceof Error ? err.message : '')
    return false
  } finally {
    formSaving.value = false
  }
}

function openWizard() {
  wizardOpen.value = true
  wizardStep.value = 1
  wizardResult.value = null
  wizardForce.value = false
  probeFormSchemas()
}

async function runWizardStep() {
  if (!accountId.value || wizardBusy.value) return
  if (wizardStep.value === 1) {
    probeFormSchemas()
    return
  }
  const step = wizardStep.value === 2 ? 'plan' : wizardStep.value === 3 ? 'weeks' : 'days'
  wizardBusy.value = true
  try {
    wizardResult.value = await api.generateCycle(accountId.value, {
      month: cycleMonth.value,
      step,
      force: wizardForce.value,
      use_ai: true,
      backfill_from: wizardBackfill.value || undefined,
    })
    await Promise.all([loadData(), loadPlans()])
  } catch (err) {
    toast.error('生成失败', err instanceof Error ? err.message : '')
  } finally {
    wizardBusy.value = false
  }
}

async function wizardNext() {
  if (wizardStep.value === 1) {
    const ok = await saveFormPresets()
    if (!ok) return
    wizardStep.value = 2
    runWizardStep()
    return
  }
  if (wizardStep.value < 4) {
    wizardStep.value += 1
    runWizardStep()
  } else {
    wizardOpen.value = false
    toast.success('本期报告已全部生成', '到点自动上传，或用一键上传按钮')
  }
}

async function generateAll() {
  if (!accountId.value || quickBusy.value) return
  quickBusy.value = 'all'
  try {
    const result = await api.generateCycle(accountId.value, { month: cycleMonth.value, step: 'all', use_ai: true })
    await Promise.all([loadData(), loadPlans()])
    toast.success('本月报告已生成', `新生成 ${result.generated.length} · 已存在 ${result.reused.length} · 已上传 ${result.locked.length}`)
  } catch (err) {
    toast.error('生成失败', err instanceof Error ? err.message : '')
  } finally {
    quickBusy.value = ''
  }
}

async function generateNext() {
  const month = rollover.value?.next_month
  if (!accountId.value || !month || quickBusy.value) return
  quickBusy.value = 'next'
  try {
    const result = await api.generateCycle(accountId.value, { month, step: 'all', force: true, use_ai: true })
    cycleMonth.value = month
    bannerDismissed.value = false
    await Promise.all([loadData(), loadPlans()])
    toast.success(`${month} 日志已生成`, `新生成 ${result.generated.length} · 保留已上传 ${result.locked.length}`)
  } catch (err) {
    toast.error('生成失败', err instanceof Error ? err.message : '')
  } finally {
    quickBusy.value = ''
  }
}

/* ----------------------------------------------------------- quick actions */
const RESULT_LABEL: Record<string, string> = {
  success: '已确认',
  submitted_unconfirmed: '待核对',
  duplicate: '已跳过',
  rejected: '被拒绝',
  failed: '失败',
  reminder: '已提醒',
}

function summarizeResults(results: ReportSubmitResult[]): string {
  if (!results.length) return '没有需要上传的报告'
  const counts: Record<string, number> = {}
  for (const item of results) counts[item.status] = (counts[item.status] || 0) + 1
  return Object.entries(counts)
    .map(([status, count]) => `${RESULT_LABEL[status] || status} ${count}`)
    .join(' · ')
}

async function quickUpload(type: 'day' | 'week' | 'month') {
  if (!accountId.value || quickBusy.value) return
  quickBusy.value = type
  try {
    const result = await api.uploadNow(accountId.value, { type })
    const ok = result.results.some((item) => item.status === 'success')
    if (ok) toast.success('上传完成', summarizeResults(result.results))
    else toast.warning('上传结果', summarizeResults(result.results))
    await loadData()
  } catch (err) {
    toast.error('上传失败', err instanceof Error ? err.message : '')
  } finally {
    quickBusy.value = ''
  }
}

async function retryFailed() {
  if (!accountId.value || quickBusy.value) return
  quickBusy.value = 'retry'
  try {
    const result = await api.uploadNow(accountId.value, { type: 'all' })
    toast.info('补传/重试完成', summarizeResults(result.results))
    await loadData()
  } catch (err) {
    toast.error('操作失败', err instanceof Error ? err.message : '')
  } finally {
    quickBusy.value = ''
  }
}

async function backfillSurveys() {
  if (!accountId.value || quickBusy.value) return
  quickBusy.value = 'survey'
  try {
    const result = await api.backfillSurveys(accountId.value)
    if (!result.checked) {
      toast.info(
        '远端没有可补填的报告',
        '补填只处理「已提交到服务端」的报告；本地提交失败的草稿请用「补传 / 重试失败」重新上传（提交时会自动带上问卷）。',
      )
      return
    }
    const skipped = Object.entries(result.skipped)
      .map(([key, count]) => `${key}:${count}`)
      .join('，')
    toast.info(
      `问卷补填：检查 ${result.checked} 篇，补填 ${result.updated.length} 篇`,
      result.updated.length ? result.updated.join('；') : `已跳过（${skipped || '无需补填'}）`,
    )
  } catch (err) {
    toast.error('问卷补填失败', err instanceof Error ? err.message : '')
  } finally {
    quickBusy.value = ''
  }
}

async function setMode(mode: 'auto' | 'manual') {
  if (!accountId.value || current.value?.report_mode === mode) return
  try {
    const updated = await api.updateAccount(accountId.value, { report_mode: mode })
    const index = accounts.value.findIndex((item) => item.id === updated.id)
    if (index >= 0) accounts.value[index] = updated
    toast.success(mode === 'auto' ? '已切换为自动上传' : '已切换为手动上传', mode === 'auto' ? '到点自动提交并确认' : '到点只提醒，由你一键上传')
  } catch (err) {
    toast.error('切换失败', err instanceof Error ? err.message : '')
  }
}

/* ------------------------------------------------------------ row actions */
async function generateRow(row: QueueRow) {
  if (!accountId.value) return
  try {
    const draft = await api.createDraft(accountId.value, {
      report_type: row.kind === 'month' ? 'month' : row.kind,
      day: row.date,
      use_ai: true,
    })
    await loadData()
    openEditor(draft)
    toast.success('草稿已生成', '检查内容后可上传')
  } catch (err) {
    toast.error('生成失败', err instanceof Error ? err.message : '')
  }
}

async function regenerateRow(row: QueueRow) {
  if (!row.draft) return
  try {
    const draft = await api.regenerateDraft(row.draft.id)
    await loadData()
    openEditor(draft)
    toast.success('已重新生成')
  } catch (err) {
    toast.error('重新生成失败', err instanceof Error ? err.message : '')
  }
}

async function loadAccounts() {
  accounts.value = await api.accounts()
  if (!accountId.value && accounts.value.length) accountId.value = accounts.value[0].id
}

async function loadPlans() {
  if (!accountId.value) return
  planLoading.value = true
  try {
    plans.value = await api.plans(accountId.value)
    if (!plans.value.some((plan) => plan.id === selectedPlanId.value)) {
      selectedPlanId.value = plans.value[0]?.id || 0
    }
  } catch (err) {
    toast.error('写作计划加载失败', err instanceof Error ? err.message : '')
  } finally {
    planLoading.value = false
  }
}

async function loadData() {
  if (!accountId.value) return
  loading.value = true
  try {
    const [draftsResult, remoteResult, statusResult] = await Promise.all([
      api.drafts(accountId.value),
      api.reports(accountId.value, activeType.value).catch(() => ({ type: activeType.value, items: [] })),
      api.cycleStatus(accountId.value).catch(() => null),
    ])
    drafts.value = draftsResult
    remote.value = remoteResult.items
    rollover.value = statusResult
  } catch (err) {
    toast.error('加载失败', err instanceof Error ? err.message : '')
  } finally {
    loading.value = false
  }
}

function openEditor(draft: ReportDraft) {
  editing.value = draft
  editForm.title = draft.title
  editForm.content = draft.content
  editorOpen.value = true
}

async function saveDraft() {
  if (!editing.value) return
  saving.value = true
  try {
    const updated = await api.updateDraft(editing.value.id, {
      title: editForm.title,
      content: editForm.content,
      form_fields: editing.value.form_fields,
    })
    const index = drafts.value.findIndex((item) => item.id === updated.id)
    if (index >= 0) drafts.value[index] = updated
    editing.value = updated
    toast.success('草稿已保存')
  } catch (err) {
    toast.error('保存失败', err instanceof Error ? err.message : '')
  } finally {
    saving.value = false
  }
}

async function submitDraft(draft: ReportDraft) {
  if (!draft.content.trim()) {
    toast.error('正文为空', '请先编辑内容')
    return
  }
  if (submitBusy.value) return
  submitBusy.value = draft.id
  try {
    const result = await api.submitDraft(draft.id)
    if (result.status === 'success') toast.success('报告已提交', '已在远端列表确认，标记为已上传')
    else if (result.status === 'submitted_unconfirmed') toast.warning('请求已接受，列表未确认', '请手动核对')
    else if (result.status === 'duplicate') toast.info('已提交过')
    else toast.error('提交未成功', result.message)
    await Promise.all([loadData(), loadPlans()])
  } catch (err) {
    toast.error('提交失败', err instanceof Error ? err.message : '')
  } finally {
    submitBusy.value = 0
  }
}

async function removeDraft(draft: ReportDraft) {
  try {
    await api.deleteDraft(draft.id)
    drafts.value = drafts.value.filter((item) => item.id !== draft.id)
    toast.success('草稿已删除')
    await loadPlans()
  } catch (err) {
    toast.error('删除失败', err instanceof Error ? err.message : '')
  }
}

/* --------------------------------------------------------------- outline */
function openOutline(kind: 'week' | 'month') {
  outlineForm.kind = kind
  outlineForm.start_date = todayISO()
  outlineForm.notes = ''
  outlineForm.use_ai = true
  outlineOpen.value = true
}

async function generateOutline() {
  if (!accountId.value || outlineBusy.value) return
  outlineBusy.value = true
  try {
    const plan = await api.createPlan(accountId.value, {
      kind: outlineForm.kind,
      start_date: outlineForm.start_date,
      notes: outlineForm.notes,
      use_ai: outlineForm.use_ai,
    })
    outlineOpen.value = false
    selectedPlanId.value = plan.id
    await loadPlans()
    if (plan.source === 'ai') {
      toast.success('AI 大纲已生成', `${plan.items.length} 个工作日已排好`)
    } else if (outlineForm.use_ai) {
      toast.warning('已生成模板大纲', 'AI 未生效，请到设置页检查 AI 配置')
    } else {
      toast.success('模板大纲已生成')
    }
  } catch (err) {
    toast.error('生成失败', err instanceof Error ? err.message : '')
  } finally {
    outlineBusy.value = false
  }
}

function openItem(item: PlanItem) {
  if (!selectedPlan.value) return
  itemEditing.planId = selectedPlan.value.id
  itemEditing.index = item.index
  itemEditing.date = item.date
  itemEditing.theme = item.theme
  itemEditing.tasksText = (item.tasks || []).join('\n')
  itemEditing.key_points = item.key_points || ''
  itemOpen.value = true
}

async function saveItem() {
  if (!itemEditing.planId) return
  itemSaving.value = true
  try {
    const tasks = itemEditing.tasksText
      .split('\n')
      .map((line) => line.trim())
      .filter(Boolean)
    const plan = await api.updatePlanItem(itemEditing.planId, itemEditing.index, {
      theme: itemEditing.theme,
      tasks,
      key_points: itemEditing.key_points,
    })
    const index = plans.value.findIndex((item) => item.id === plan.id)
    if (index >= 0) plans.value[index] = plan
    itemOpen.value = false
    toast.success('计划已更新')
  } catch (err) {
    toast.error('保存失败', err instanceof Error ? err.message : '')
  } finally {
    itemSaving.value = false
  }
}

async function deletePlan() {
  const plan = selectedPlan.value
  if (!plan) return
  try {
    await api.deletePlan(plan.id)
    toast.success('计划已删除')
    selectedPlanId.value = 0
    await loadPlans()
  } catch (err) {
    toast.error('删除失败', err instanceof Error ? err.message : '')
  }
}

async function generateForItem(item: PlanItem) {
  if (!accountId.value) return
  try {
    const draft = await api.createDraft(accountId.value, {
      report_type: 'day',
      day: item.date,
      use_ai: true,
    })
    await Promise.all([loadData(), loadPlans()])
    openEditor(draft)
    toast.success('已按计划生成草稿', '检查后可提交')
  } catch (err) {
    toast.error('生成失败', err instanceof Error ? err.message : '')
  }
}

async function generatePeriod() {
  const plan = selectedPlan.value
  if (!plan || !accountId.value) return
  const today = todayISO()
  const day = today >= plan.start_date && today <= plan.end_date ? today : plan.start_date
  try {
    const draft = await api.createDraft(accountId.value, {
      report_type: plan.kind,
      day,
      use_ai: true,
    })
    await Promise.all([loadData(), loadPlans()])
    openEditor(draft)
    toast.success('已生成本期报告草稿')
  } catch (err) {
    toast.error('生成失败', err instanceof Error ? err.message : '')
  }
}

/* ---------------------------------------------------------------- draft */
async function generate() {
  if (!accountId.value) return
  generating.value = true
  try {
    const draft = await api.createDraft(accountId.value, {
      report_type: activeType.value,
      day: genForm.day,
      notes: genForm.notes,
      use_ai: genForm.use_ai,
    })
    generateOpen.value = false
    toast.success('草稿已生成', '请检查正文与学校表单后再提交')
    await Promise.all([loadData(), loadPlans()])
    openEditor(draft)
  } catch (err) {
    toast.error('生成失败', err instanceof Error ? err.message : '')
  } finally {
    generating.value = false
  }
}

function fieldLabel(field: Record<string, unknown>): string {
  return String(field.fieldName || field.fieldLabel || field.title || field.name || field.label || field.id || '字段')
}

function fieldKeyOf(field: Record<string, unknown>, index: number): string {
  for (const key of ['fieldId', 'id', 'fieldName', 'title', 'name', 'label']) {
    const value = field[key]
    if (value !== undefined && value !== null && String(value).trim()) return String(value)
  }
  return `#${index}`
}

function fieldOptionsOf(field: Record<string, unknown>): ReportFormFieldOption[] {
  let raw: unknown = field.optionEntity
  if (!Array.isArray(raw) || !raw.length) {
    const text = field.optionJson
    if (typeof text === 'string') {
      try {
        raw = JSON.parse(text)
      } catch {
        raw = null
      }
    } else if (Array.isArray(text)) {
      raw = text
    }
  }
  const options: ReportFormFieldOption[] = []
  for (const item of Array.isArray(raw) ? raw : []) {
    if (!item || typeof item !== 'object') continue
    const record = item as Record<string, unknown>
    const value = String(record.opt ?? record.value ?? record.label ?? '').trim()
    if (!value) continue
    options.push({ value, label: String(record.optValue ?? record.label ?? record.value ?? value).trim() })
  }
  return options
}

function itemStatus(item: PlanItem): { label: string; tone: string } {
  if (!item.draft) return { label: '未生成', tone: 'muted' }
  if (item.draft.status === 'submitted') return { label: '已提交', tone: 'success' }
  if (item.draft.status === 'failed') return { label: '失败', tone: 'danger' }
  return { label: '草稿', tone: 'warning' }
}

watch(accountId, async () => {
  selectedPlanId.value = 0
  await Promise.all([loadData(), loadPlans()])
})
watch(activeType, loadData)
watch(cycleMonth, loadData)

onMounted(async () => {
  try {
    await loadAccounts()
    await Promise.all([loadData(), loadPlans()])
  } catch (err) {
    toast.error('加载失败', err instanceof Error ? err.message : '')
  }
  window.addEventListener('gxy:refresh', loadData)
})
</script>

<template>
  <div class="stack" style="gap: 20px">
    <div class="card card-pad">
      <div class="row wrap" style="gap: 12px">
        <div class="field" style="min-width: 210px">
          <label>账号</label>
          <select v-model.number="accountId" class="select">
            <option v-for="account in accounts" :key="account.id" :value="account.id">{{ account.label }}</option>
          </select>
        </div>
        <div class="field">
          <label>周期</label>
          <div class="row" style="gap: 6px">
            <button class="btn btn-sm btn-ghost" @click="shiftMonth(-1)">‹</button>
            <span class="strong mono" style="min-width: 78px; text-align: center">{{ cycleMonth }}</span>
            <button class="btn btn-sm btn-ghost" @click="shiftMonth(1)">›</button>
          </div>
        </div>
        <div class="field">
          <label>上传模式</label>
          <div class="tabs">
            <button :class="{ active: current?.report_mode !== 'manual' }" @click="setMode('auto')">自动</button>
            <button :class="{ active: current?.report_mode === 'manual' }" @click="setMode('manual')">手动</button>
          </div>
        </div>
        <div class="spacer" />
        <div class="row" style="gap: 8px; align-self: flex-end; flex-wrap: wrap">
          <button class="btn" :disabled="loading" @click="loadData"><AppIcon name="refresh" :size="15" />刷新</button>
          <button class="btn btn-ghost" :disabled="!accountId" @click="openWizard">
            <AppIcon name="sparkles" :size="15" />生成向导
          </button>
          <button class="btn btn-ghost" :disabled="!accountId || quickBusy === 'all'" @click="generateAll">
            <AppIcon name="file" :size="15" />一键生成本月
          </button>
          <button class="btn btn-ghost" :disabled="!accountId || quickBusy === 'next'" @click="generateNext">
            <AppIcon name="sparkles" :size="15" />生成 {{ rollover?.next_month || '下批' }} 日志
          </button>
          <button class="btn btn-primary" :disabled="!accountId || !!quickBusy" @click="quickUpload('day')">
            <AppIcon name="play" :size="15" />一键上传日报
          </button>
          <button class="btn btn-primary" :disabled="!accountId || !!quickBusy" @click="quickUpload('week')">
            <AppIcon name="play" :size="15" />一键上传周报
          </button>
          <button class="btn btn-primary" :disabled="!accountId || !!quickBusy" @click="quickUpload('month')">
            <AppIcon name="play" :size="15" />一键上传月报
          </button>
          <button class="btn btn-soft" :disabled="!accountId || !!quickBusy" @click="retryFailed">
            <AppIcon name="refresh" :size="15" />补传 / 重试失败
          </button>
          <button class="btn btn-soft" :disabled="!accountId || !!quickBusy" @click="backfillSurveys">
            <AppIcon name="check" :size="15" />补填问卷
          </button>
        </div>
      </div>
    </div>

    <div v-if="!accounts.length" class="card card-pad">
      <EmptyState title="还没有账号" text="先添加账号并填写岗位与职责，AI 才能写报告。" icon="users">
        <router-link to="/accounts" class="btn btn-primary">去添加</router-link>
      </EmptyState>
    </div>

    <template v-else>
      <div v-if="rollover?.complete && !bannerDismissed" class="card card-pad">
        <div class="row wrap" style="gap: 12px; align-items: center">
          <div style="flex: 1; min-width: 260px">
            <div class="strong">{{ rollover.month }} 的日志已全部上传完毕</div>
            <div class="muted" style="margin-top: 4px">
              是否生成下一批（{{ rollover.next_month }}）的日志？内容会参考前两个月的日志延续风格。
            </div>
          </div>
          <div class="row" style="gap: 8px">
            <button class="btn btn-primary" :disabled="quickBusy === 'next'" @click="generateNext">
              <AppIcon name="sparkles" :size="15" />生成 {{ rollover.next_month }} 日志
            </button>
            <button class="btn btn-ghost" @click="bannerDismissed = true">关闭</button>
          </div>
        </div>
      </div>

      <section class="card queue-card">
        <div class="card-hd">
          <div>
            <h3>报告中心 · {{ cycleMonth }}</h3>
            <div class="sub">
              月规划 → 周报 → 日报已按级联生成；到点自动上传（或一键上传）。已上传的日期变灰，今天始终高亮。
            </div>
          </div>
          <div class="actions">
            <span class="badge success">已上传 {{ queueStats.submitted }}/{{ queueStats.total }}</span>
            <span class="badge info">待上传 {{ queueStats.pending }}</span>
            <span v-if="queueStats.failed" class="badge danger">失败 {{ queueStats.failed }}</span>
            <span v-if="queueStats.missing" class="badge muted">未生成 {{ queueStats.missing }}</span>
            <span class="badge muted">下次自动上传 {{ nextDue }}</span>
          </div>
        </div>
        <div class="card-bd flush">
          <div v-if="loading" class="skeleton" style="height: 120px" />
          <EmptyState
            v-else-if="queueStats.missing === queueStats.total"
            title="本期还没有生成报告"
            text="点右上角“生成向导”，按 月度规划 → 周报 → 日报 三层依次生成。"
            icon="sparkles"
          >
            <button class="btn btn-primary" @click="openWizard"><AppIcon name="sparkles" :size="16" />打开生成向导</button>
          </EmptyState>
          <div v-else class="queue-list">
            <div
              v-for="row in queueRows"
              :key="row.key"
              class="queue-row"
              :class="{
                'is-done': row.greyed,
                'is-today': row.isToday,
                [`row-${row.kind}`]: true,
              }"
            >
              <div class="queue-date">
                <strong v-if="row.kind === 'day'">{{ row.date.slice(5) }}</strong>
                <strong v-else-if="row.kind === 'week'">{{ row.title.replace(' 周报', '') }}</strong>
                <strong v-else>月报</strong>
                <span class="tiny muted">{{ row.kind === 'day' ? row.sub : row.kind === 'week' ? '周汇总' : row.title.slice(0, 7) }}</span>
              </div>
              <div class="queue-body">
                <div class="row" style="gap: 8px; flex-wrap: wrap">
                  <strong class="queue-title">{{ row.title }}</strong>
                  <span class="badge" :class="row.status.tone">{{ row.status.label }}</span>
                  <span v-if="row.draft?.source === 'ai'" class="badge muted">AI</span>
                  <span v-else-if="row.draft?.source === 'template'" class="badge muted">模板</span>
                  <span v-if="row.theme" class="tiny muted">主题：{{ row.theme }}</span>
                </div>
                <p v-if="row.draft" class="queue-preview">{{ row.draft.content }}</p>
                <p v-else class="tiny muted">尚未生成。可用向导批量生成，也可在此单独生成。</p>
                <p v-if="row.draft?.error" class="tiny" style="color: #b91c1c">{{ row.draft.error }}</p>
                <span v-if="row.draft?.due_at && row.draft.status === 'draft'" class="tiny muted">
                  计划上传：{{ formatTime(row.draft.due_at) }}
                </span>
              </div>
              <div class="queue-actions">
                <template v-if="row.draft">
                  <button v-if="row.draft.status !== 'submitted'" class="btn btn-sm" @click="openEditor(row.draft)">
                    <AppIcon name="edit" :size="14" />编辑
                  </button>
                  <button
                    v-if="row.draft.status !== 'submitted'"
                    class="btn btn-sm btn-primary"
                    :disabled="submitBusy === row.draft.id"
                    @click="submitDraft(row.draft)"
                  >
                    <span v-if="submitBusy === row.draft.id" class="spin"><AppIcon name="refresh" :size="14" /></span>
                    <AppIcon v-else name="play" :size="14" />{{ row.draft.status === 'failed' ? '重试上传' : '立即上传' }}
                  </button>
                  <button
                    v-if="row.draft.status !== 'submitted'"
                    class="btn btn-sm btn-ghost"
                    @click="regenerateRow(row)"
                  >
                    <AppIcon name="sparkles" :size="14" />重新生成
                  </button>
                  <button v-else class="btn btn-sm btn-ghost" @click="openEditor(row.draft)">
                    <AppIcon name="info" :size="14" />查看
                  </button>
                </template>
                <button v-else class="btn btn-sm btn-soft" @click="generateRow(row)">
                  <AppIcon name="sparkles" :size="14" />生成
                </button>
              </div>
            </div>
          </div>
        </div>
      </section>

      <section class="card plan-card">
        <div class="card-hd">
          <div>
            <h3>写作计划（高级）</h3>
            <div class="sub">月度规划决定每天写什么；可逐条修改主题与任务，再重新生成对应草稿</div>
          </div>
          <div class="actions">
            <span v-if="current?.profile?.position" class="badge info">{{ current.profile.position }}</span>
            <span v-if="selectedPlan" class="badge" :class="selectedPlan.source === 'ai' ? 'success' : 'muted'">
              {{ selectedPlan.source === 'ai' ? 'AI 大纲' : '模板大纲' }}
            </span>
            <button class="btn btn-sm btn-ghost" :disabled="!accountId" @click="openOutline('month')">生成月大纲</button>
            <button class="btn btn-sm btn-ghost" :disabled="!accountId" @click="openOutline('week')">生成周大纲</button>
            <button class="btn btn-sm btn-ghost" :disabled="!accountId" @click="generateOpen = true">单独生成</button>
          </div>
        </div>

        <div class="card-bd stack">
          <div v-if="planLoading" class="skeleton" style="height: 80px" />
          <EmptyState
            v-else-if="!activePlans.length"
            title="还没有写作计划"
            text="打开生成向导会自动生成本月规划；也可以手动“生成月大纲 / 周大纲”。"
            icon="sparkles"
          >
            <button class="btn btn-primary" @click="openWizard"><AppIcon name="sparkles" :size="16" />生成向导</button>
          </EmptyState>

          <template v-else>
            <div class="plan-tabs">
              <button
                v-for="plan in activePlans"
                :key="plan.id"
                class="plan-tab"
                :class="{ active: selectedPlan?.id === plan.id }"
                @click="selectedPlanId = plan.id"
              >
                <strong>{{ plan.kind === 'week' ? '周计划' : '月计划' }}</strong>
                <span>{{ plan.start_date }} ~ {{ plan.end_date }}</span>
                <span class="tiny muted">{{ plan.progress.drafted }}/{{ plan.progress.total }} 已生成</span>
              </button>
            </div>

            <div v-if="selectedPlan" class="plan-detail">
              <div class="row wrap" style="gap: 10px">
                <strong>{{ selectedPlan.title }}</strong>
                <span class="badge muted">{{ selectedPlan.start_date }} ~ {{ selectedPlan.end_date }}</span>
                <span class="badge success">{{ selectedPlan.progress.submitted }} 已提交</span>
                <div class="spacer" />
                <button class="btn btn-sm btn-primary" @click="generatePeriod">
                  <AppIcon name="sparkles" :size="14" />生成本期{{ selectedPlan.kind === 'week' ? '周报' : '月报' }}
                </button>
                <button class="btn btn-sm btn-ghost" @click="deletePlan">
                  <AppIcon name="trash" :size="14" />删除
                </button>
              </div>

              <div class="plan-items">
                <div v-for="item in selectedPlan.items" :key="item.date" class="plan-item">
                  <div class="plan-date">
                    <strong>{{ item.date.slice(5) }}</strong>
                    <span class="tiny muted">{{ WEEKDAY_LABEL[new Date(item.date + 'T00:00:00').getDay()] }}</span>
                  </div>
                  <div class="plan-body">
                    <div class="row" style="gap: 8px; flex-wrap: wrap">
                      <strong class="plan-theme">{{ item.theme }}</strong>
                      <span class="badge" :class="itemStatus(item).tone">{{ itemStatus(item).label }}</span>
                    </div>
                    <div class="plan-tasks">
                      <span v-for="(task, index) in item.tasks" :key="index" class="task-chip">{{ task }}</span>
                    </div>
                    <p v-if="item.key_points" class="tiny muted">{{ item.key_points }}</p>
                  </div>
                  <div class="plan-actions">
                    <button class="btn btn-sm" @click="openItem(item)"><AppIcon name="edit" :size="14" />编辑</button>
                    <button class="btn btn-sm btn-soft" @click="generateForItem(item)">
                      <AppIcon name="sparkles" :size="14" />写这篇
                    </button>
                  </div>
                </div>
              </div>
            </div>
          </template>
        </div>
      </section>

      <section class="card">
        <div class="card-hd">
          <div>
            <h3>远端{{ REPORT_LABEL[activeType] }}列表</h3>
            <div class="sub">来自 practice/paper/v2/listByStu · 类型</div>
          </div>
          <div class="actions">
            <div class="tabs">
              <button
                v-for="type in types"
                :key="type.value"
                :class="{ active: activeType === type.value }"
                @click="activeType = type.value"
              >
                {{ type.label }}
              </button>
            </div>
            <span class="badge muted">{{ remote.length }}</span>
          </div>
        </div>
        <div class="card-bd flush">
          <EmptyState v-if="!remote.length" title="远端暂无记录" text="首次提交后会在这里出现。" icon="file" />
          <div v-else class="table-wrap">
            <table class="table">
              <thead>
                <tr><th>标题</th><th>状态</th><th>时间</th></tr>
              </thead>
              <tbody>
                <tr v-for="(item, index) in remote" :key="index">
                  <td style="max-width: 260px">
                    <div class="strong ellipsis">{{ item.title || '—' }}</div>
                    <div class="tiny muted ellipsis">{{ item.content || '' }}</div>
                  </td>
                  <td><span class="badge muted">{{ item.state ?? '—' }}</span></td>
                  <td class="mono tiny">{{ String(item.createTime || item.reportTime || '').slice(0, 16) || '—' }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
      </section>
    </template>

    <!-- 生成向导 -->
    <ModalShell
      :open="wizardOpen"
      title="报告生成向导"
      subtitle="一层一层执行：表单预填 → 月度规划 → 周报 → 日报，每步确认后再进下一步"
      wide
      @close="wizardOpen = false"
    >
      <div class="wizard-steps">
        <div
          v-for="step in WIZARD_STEPS"
          :key="step.no"
          class="wizard-step"
          :class="{ active: wizardStep === step.no, done: wizardStep > step.no }"
        >
          <span class="wizard-no">{{ wizardStep > step.no ? '✓' : step.no }}</span>
          <div>
            <strong>{{ step.label }}</strong>
            <span class="tiny muted">{{ step.desc }}</span>
          </div>
        </div>
      </div>

      <div class="wizard-body">
        <!-- 第 1 步：表单预填 -->
        <template v-if="wizardStep === 1">
          <p class="tiny muted">
            生成前先探测学校表单：问卷式报告若不带答案，提交会被500 拒绝（“学校设置了问卷式报告…”）。
            这里预设的答案会自动套用到本账号生成的每篇报告；选择题没预设时默认勾第一项。
          </p>
          <div v-if="formProbing" class="row" style="gap: 8px; align-items: center">
            <span class="spin"><AppIcon name="refresh" :size="16" /></span>
            <span>正在探测各类型表单…</span>
          </div>
          <template v-else>
            <div v-if="!formTypesWithFields().length" class="wizard-plan">
              <strong>未检测到问卷式表单</strong>
              <span class="tiny muted">本账号的日报 / 周报 / 月报都是纯文本报告，无需预填，直接下一步。</span>
            </div>
            <div v-for="item in formTypesWithFields()" :key="item.value" class="form-fields">
              <div class="row" style="gap: 8px">
                <AppIcon name="info" :size="15" />
                <strong style="font-size: 13px">{{ item.label }} · 学校附加表单</strong>
                <span class="badge warning">{{ item.schema.fields.length }} 项</span>
              </div>
              <div class="stack" style="gap: 8px">
                <div
                  v-for="(field, index) in item.schema.fields"
                  :key="formFieldKey(field, index)"
                  class="form-field-row"
                >
                  <label>{{ fieldLabel(field) }}</label>
                  <select
                    v-if="formFieldOptions(item.value, field, index).length"
                    v-model="formPresetDrafts[item.value][formFieldKey(field, index)]"
                    class="input"
                  >
                    <option value="">（默认第一项）</option>
                    <option
                      v-for="opt in formFieldOptions(item.value, field, index)"
                      :key="opt.value"
                      :value="opt.value"
                    >
                      {{ opt.label }}
                    </option>
                  </select>
                  <input
                    v-else
                    v-model="formPresetDrafts[item.value][formFieldKey(field, index)]"
                    class="input"
                    placeholder="预设答案（可留空，提交前在草稿里填）"
                  />
                </div>
              </div>
            </div>
          </template>
        </template>

        <!-- 第 2-4 步：生成 -->
        <template v-else>
          <div v-if="wizardBusy" class="row" style="gap: 8px; align-items: center">
            <span class="spin"><AppIcon name="refresh" :size="16" /></span>
            <span>正在生成，请稍候…</span>
          </div>
          <template v-else-if="wizardResult">
            <p class="tiny muted">
              周期 {{ wizardResult.month }} · 新生成 {{ wizardResult.generated.length }} · 已存在
              {{ wizardResult.reused.length }} · 已上传锁定 {{ wizardResult.locked.length }}
            </p>
            <div v-if="wizardResult.plan" class="wizard-plan">
              <strong>{{ wizardResult.plan.plan.title }}</strong>
              <span class="badge" :class="wizardResult.plan.plan.source === 'ai' ? 'success' : 'muted'">
                {{ wizardResult.plan.plan.source === 'ai' ? 'AI 大纲' : '模板大纲' }}
              </span>
              <span class="tiny muted">{{ wizardResult.plan.plan.items.length }} 个工作日</span>
            </div>
            <div class="wizard-items">
              <div v-for="draft in wizardResult.generated" :key="draft.id" class="wizard-item">
                <span class="badge" :class="draft.report_type === 'day' ? 'info' : draft.report_type === 'week' ? 'warning' : 'success'">
                  {{ REPORT_LABEL[draft.report_type] }}
                </span>
                <strong class="ellipsis" style="flex: 1">{{ draft.title }}</strong>
                <span class="tiny muted ellipsis" style="max-width: 46%">{{ draft.content.slice(0, 60) }}</span>
              </div>
              <p v-if="!wizardResult.generated.length" class="tiny muted">本步没有需要新生成的报告（都已存在或已上传）。</p>
            </div>
          </template>
        </template>
      </div>

      <label v-if="wizardStep > 1" class="check-row">
        <input v-model="wizardForce" type="checkbox" />
        <div>
          <strong>重新生成已有草稿</strong>
          <span>勾选后会覆盖未上传的旧草稿内容；已上传的不会被改动。</span>
        </div>
      </label>

      <label v-if="wizardStep > 1" class="field" style="margin-top: 8px">
        <span>补交起始日期（可选，留空不补历史）</span>
        <input v-model="wizardBackfill" class="input" type="date" />
        <span class="tiny muted">设置后，从该日期起漏交的周/月/日报会一并生成并进入上传队列。</span>
      </label>

      <template #footer>
        <button class="btn btn-ghost" :disabled="wizardStep === 1 || wizardBusy" @click="wizardStep -= 1">上一步</button>
        <button class="btn" :disabled="wizardBusy || formProbing" @click="runWizardStep">
          <AppIcon name="refresh" :size="15" />{{ wizardStep === 1 ? '重新探测表单' : '重新执行本步' }}
        </button>
        <button class="btn btn-primary" :disabled="wizardBusy || formProbing || formSaving" @click="wizardNext">
          <span v-if="formSaving" class="spin"><AppIcon name="refresh" :size="15" /></span>
          {{ wizardStep < 4 ? (wizardStep === 1 ? '保存预设，下一步' : '确认，下一步') : '完成生成' }}
        </button>
      </template>
    </ModalShell>

    <ModalShell :open="generateOpen" title="单独生成报告" subtitle="不依赖大纲，直接用岗位信息生成（兜底入口）" @close="generateOpen = false">
      <div class="form-grid">
        <div class="field">
          <label>日期</label>
          <input v-model="genForm.day" class="input" type="date" />
        </div>
        <div class="field">
          <label>类型</label>
          <input class="input" :value="REPORT_LABEL[activeType]" disabled />
        </div>
        <div class="field span-2">
          <label>补充要点（可选）</label>
          <textarea v-model="genForm.notes" class="textarea" placeholder="例如：今天参与了版本发布，处理了两个线上问题…" />
        </div>
      </div>
      <label class="check-row">
        <input v-model="genForm.use_ai" type="checkbox" />
        <div>
          <strong>使用 AI 生成</strong>
          <span>需要先在设置页配置 AI；失败时自动回退到模板。</span>
        </div>
      </label>
      <template #footer>
        <button class="btn btn-ghost" @click="generateOpen = false">取消</button>
        <button class="btn btn-primary" :disabled="generating" @click="generate">
          <span v-if="generating" class="spin"><AppIcon name="refresh" :size="16" /></span>
          {{ generating ? '生成中…' : '生成草稿' }}
        </button>
      </template>
    </ModalShell>

    <ModalShell
      :open="outlineOpen"
      :title="outlineForm.kind === 'week' ? '生成周写作大纲' : '生成月写作大纲'"
      subtitle="AI 会按岗位职责编排每天的主题与事项，生成后可逐条修改"
      @close="outlineOpen = false"
    >
      <div class="form-grid">
        <div class="field">
          <label>开始日期</label>
          <input v-model="outlineForm.start_date" class="input" type="date" />
          <span class="hint">周计划覆盖该日期所在自然周；月计划覆盖整个月。</span>
        </div>
        <div class="field">
          <label>范围</label>
          <input class="input" :value="outlineForm.kind === 'week' ? '本周（周一至周日）' : '本月'" disabled />
        </div>
        <div class="field span-2">
          <label>这一期的重点（可选）</label>
          <textarea
            v-model="outlineForm.notes"
            class="textarea"
            placeholder="例如：这周开始独立负责订单模块，周三有版本发布，周五做复盘。"
          />
        </div>
      </div>
      <label class="check-row">
        <input v-model="outlineForm.use_ai" type="checkbox" />
        <div>
          <strong>使用 AI 编排</strong>
          <span>未配置 AI 或调用失败时，会用岗位职责生成模板大纲。</span>
        </div>
      </label>
      <p class="tiny muted">
        当前岗位：{{ current?.profile?.position || '未填写' }} ·
        职责：{{ current?.profile?.responsibilities || '未填写' }}
      </p>
      <template #footer>
        <button class="btn btn-ghost" @click="outlineOpen = false">取消</button>
        <button class="btn btn-primary" :disabled="outlineBusy" @click="generateOutline">
          <span v-if="outlineBusy" class="spin"><AppIcon name="refresh" :size="16" /></span>
          {{ outlineBusy ? 'AI 正在编排…' : '生成大纲' }}
        </button>
      </template>
    </ModalShell>

    <ModalShell :open="itemOpen" :title="`编辑计划 · ${itemEditing.date}`" @close="itemOpen = false">
      <div class="field">
        <label>当天主题</label>
        <input v-model="itemEditing.theme" class="input" />
      </div>
      <div class="field">
        <label>工作事项（每行一条）</label>
        <textarea v-model="itemEditing.tasksText" class="textarea" style="min-height: 140px" />
      </div>
      <div class="field">
        <label>要点</label>
        <input v-model="itemEditing.key_points" class="input" />
      </div>
      <template #footer>
        <button class="btn btn-ghost" @click="itemOpen = false">取消</button>
        <button class="btn btn-primary" :disabled="itemSaving" @click="saveItem">
          {{ itemSaving ? '保存中…' : '保存' }}
        </button>
      </template>
    </ModalShell>

    <ModalShell :open="editorOpen" title="编辑草稿" :subtitle="editing ? REPORT_LABEL[editing.report_type] : ''" wide @close="editorOpen = false">
      <div class="field">
        <label>标题</label>
        <input v-model="editForm.title" class="input" maxlength="200" />
      </div>
      <div class="field">
        <label>正文</label>
        <textarea v-model="editForm.content" class="textarea" style="min-height: 280px" />
      </div>

      <div v-if="editing?.form_fields?.length" class="form-fields">
        <div class="row" style="gap: 8px">
          <AppIcon name="info" :size="15" />
          <strong style="font-size: 13px">学校附加表单</strong>
          <span class="badge warning">需填写</span>
        </div>
        <p class="tiny muted">这些字段来自 practice/paper/v2/info，提交时会原样带上。选择题没选时默认勾第一项，文本题留空可能被学校端拒绝。</p>
        <div class="stack" style="gap: 8px">
          <div v-for="(field, index) in editing.form_fields" :key="fieldKeyOf(field, index)" class="form-field-row">
            <label>{{ fieldLabel(field) }}</label>
            <select v-if="fieldOptionsOf(field).length" v-model="field.value" class="input">
              <option value="">（默认第一项）</option>
              <option v-for="opt in fieldOptionsOf(field)" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
            </select>
            <input v-else v-model="field.value" class="input" placeholder="填写该项" />
          </div>
        </div>
      </div>

      <template #footer>
        <button class="btn btn-ghost" @click="editorOpen = false">关闭</button>
        <button class="btn" :disabled="saving" @click="saveDraft">保存草稿</button>
        <button class="btn btn-primary" :disabled="!editing || submitBusy === editing.id" @click="editing && submitDraft(editing)">
          保存并提交
        </button>
      </template>
    </ModalShell>
  </div>
</template>

<style scoped>
.queue-card {
  border-color: rgba(79, 70, 229, 0.16);
  background: linear-gradient(180deg, #fff, #fbfaff);
}
.queue-list {
  display: flex;
  flex-direction: column;
}
.queue-row {
  display: grid;
  grid-template-columns: 84px minmax(0, 1fr) auto;
  gap: 12px;
  padding: 11px 14px;
  border-bottom: 1px solid var(--line);
  background: #fff;
  transition: opacity 0.15s ease, background 0.15s ease;
}
.queue-row:last-child {
  border-bottom: none;
}
.queue-row.row-week {
  background: var(--surface-2);
  border-top: 1px dashed var(--line);
}
.queue-row.row-month {
  background: var(--primary-100);
}
/* 签到式变灰：已上传的历史日期；今天永远保持醒目 */
.queue-row.is-done {
  opacity: 0.42;
  filter: grayscale(0.9);
}
.queue-row.is-today {
  background: #fff7ed;
  border-left: 3px solid #f59e0b;
  opacity: 1;
  filter: none;
}
.queue-date {
  display: flex;
  flex-direction: column;
  gap: 1px;
  padding-top: 2px;
}
.queue-date strong {
  font-size: 14px;
  letter-spacing: -0.02em;
}
.queue-body {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.queue-title {
  font-size: 13px;
}
.queue-preview {
  font-size: 12px;
  color: var(--muted);
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  white-space: pre-wrap;
}
.queue-actions {
  display: flex;
  gap: 6px;
  align-items: flex-start;
  flex-wrap: wrap;
  max-width: 220px;
  justify-content: flex-end;
}

.wizard-steps {
  display: flex;
  gap: 10px;
  margin-bottom: 14px;
}
.wizard-step {
  flex: 1;
  display: flex;
  gap: 9px;
  align-items: center;
  padding: 10px 12px;
  border-radius: 12px;
  border: 1px solid var(--line);
  background: var(--surface-2);
}
.wizard-step.active {
  border-color: rgba(79, 70, 229, 0.4);
  background: var(--primary-100);
}
.wizard-step.done {
  border-color: rgba(16, 185, 129, 0.35);
  background: rgba(16, 185, 129, 0.08);
}
.wizard-step strong {
  display: block;
  font-size: 12.5px;
}
.wizard-step span {
  display: block;
}
.wizard-no {
  width: 24px;
  height: 24px;
  border-radius: 50%;
  display: grid;
  place-items: center;
  background: #fff;
  border: 1px solid var(--line);
  font-size: 12px;
  font-weight: 700;
  flex: none;
}
.wizard-body {
  min-height: 180px;
  max-height: 380px;
  overflow: auto;
  padding: 4px 2px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.wizard-plan {
  display: flex;
  gap: 8px;
  align-items: center;
  padding: 10px 12px;
  border-radius: 12px;
  background: var(--surface-2);
  border: 1px solid var(--line);
}
.wizard-items {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.wizard-item {
  display: flex;
  gap: 8px;
  align-items: center;
  padding: 8px 10px;
  border-radius: 10px;
  border: 1px solid var(--line);
  background: #fff;
}

.plan-card {
  border-color: rgba(79, 70, 229, 0.16);
  background: linear-gradient(180deg, #fff, #fbfaff);
}
.plan-tabs {
  display: flex;
  gap: 8px;
  overflow-x: auto;
  padding-bottom: 2px;
}
.plan-tab {
  display: flex;
  flex-direction: column;
  gap: 1px;
  padding: 9px 13px;
  border-radius: 11px;
  border: 1px solid var(--line);
  background: #fff;
  cursor: pointer;
  text-align: left;
  min-width: 150px;
}
.plan-tab strong {
  font-size: 12.5px;
}
.plan-tab span {
  font-size: 11px;
  color: var(--muted);
}
.plan-tab.active {
  border-color: rgba(79, 70, 229, 0.35);
  background: var(--primary-100);
}
.plan-detail {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.plan-items {
  display: flex;
  flex-direction: column;
  border: 1px solid var(--line);
  border-radius: 14px;
  overflow: hidden;
}
.plan-item {
  display: grid;
  grid-template-columns: 62px minmax(0, 1fr) auto;
  gap: 12px;
  padding: 12px 14px;
  border-bottom: 1px solid var(--line);
  background: #fff;
}
.plan-item:last-child {
  border-bottom: none;
}
.plan-date {
  display: flex;
  flex-direction: column;
  gap: 1px;
  padding-top: 2px;
}
.plan-date strong {
  font-size: 15px;
  letter-spacing: -0.02em;
}
.plan-body {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 5px;
}
.plan-theme {
  font-size: 13px;
}
.plan-tasks {
  display: flex;
  gap: 5px;
  flex-wrap: wrap;
}
.task-chip {
  font-size: 11.5px;
  padding: 2px 8px;
  border-radius: 7px;
  background: var(--surface-2);
  border: 1px solid var(--line);
  color: var(--ink-2);
}
.plan-actions {
  display: flex;
  gap: 6px;
  align-items: flex-start;
}

.ellipsis {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.check-row {
  display: flex;
  gap: 10px;
  align-items: flex-start;
  padding: 12px 14px;
  border-radius: 12px;
  background: var(--surface-2);
  border: 1px solid var(--line);
  cursor: pointer;
}
.check-row strong {
  display: block;
  font-size: 13px;
}
.check-row span {
  display: block;
  font-size: 11.5px;
  color: var(--muted);
}
.form-fields {
  padding: 14px;
  border-radius: 14px;
  background: var(--warning-100);
  border: 1px solid rgba(245, 158, 11, 0.25);
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.form-field-row {
  display: grid;
  grid-template-columns: 160px 1fr;
  gap: 10px;
  align-items: center;
}
.form-field-row label {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--ink-2);
}

@media (max-width: 760px) {
  .plan-item {
    grid-template-columns: 54px minmax(0, 1fr);
  }
  .plan-actions {
    grid-column: 2;
  }
  .queue-row {
    grid-template-columns: 62px minmax(0, 1fr);
  }
  .queue-actions {
    grid-column: 2;
    max-width: none;
    justify-content: flex-start;
  }
  .wizard-steps {
    flex-direction: column;
  }
}
</style>

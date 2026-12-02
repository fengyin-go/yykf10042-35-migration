<template>
  <section class="nf-panel" data-testid="notice-flow-panel">
    <div class="nf-banner">
      <div>
        <h3>航行通告交接 · 辖段/签发依据迁移 · 航次签收补核</h3>
        <p>
          旧列固定 CSV（H41，仅 08:00–10:00，无辖段/签发依据）与新格式更正（H41 限制 X2）
          经「新旧通告交接档案回执」衔接；V71 凭轨迹与已受理回执确认范围后签收。
          旧档缺失的航段与依据一律标记「范围未知」，不补造。
        </p>
      </div>
      <div class="nf-banner-actions">
        <button class="btn primary" data-testid="notice-demo-scenario" type="button" :disabled="busy" @click="runDemo">
          一键演练 H41/X2/V71 全流程
        </button>
        <button class="btn" data-testid="notice-refresh" type="button" :disabled="busy" @click="refreshAll">刷新状态</button>
        <button class="btn ghost" data-testid="notice-reset" type="button" :disabled="busy" @click="resetFlow">重置流程数据</button>
      </div>
    </div>

    <div v-if="message" class="nf-toast" :class="message.kind" data-testid="notice-message">{{ message.text }}</div>

    <div class="nf-grid">
      <!-- 步骤 1：旧列 CSV 导入 -->
      <article class="nf-card" data-testid="notice-import-card">
        <header class="nf-card-head"><span class="nf-step">1</span><h4>固定列 CSV 批量导入（旧列 / 新格式）</h4></header>
        <label class="nf-field">
          <span>CSV 报文（首行表头，支持旧列与含辖段/签发依据的新列）</span>
          <textarea v-model="csvText" rows="5" data-testid="notice-csv-input" class="nf-textarea"></textarea>
        </label>
        <div class="nf-row">
          <label class="nf-field nf-field--sm">
            <span>格式判定</span>
            <select v-model="csvFormat" data-testid="notice-csv-format">
              <option value="auto">自动识别</option>
              <option value="old-fixed-csv">强制旧列</option>
              <option value="new-scope-basis">强制新格式</option>
            </select>
          </label>
          <label class="nf-field nf-field--sm">
            <span>交付工作站</span>
            <input v-model="csvWorkstation" data-testid="notice-csv-workstation" />
          </label>
        </div>
        <button class="btn primary" data-testid="notice-import-csv" type="button" :disabled="busy" @click="importCsv">
          导入 CSV（旧 H41：08:00–10:00）
        </button>
        <div v-if="lastImport" class="nf-result" data-testid="notice-import-result">
          <p>{{ lastImport.message }}</p>
          <ul>
            <li v-for="(it, i) in lastImport.items || []" :key="i" :data-testid="`notice-import-item-${i}`">
              {{ it.original_no }}：{{ it.message }}
              <em v-if="it.duplicate">（幂等重复，保留原签收）</em>
            </li>
          </ul>
        </div>
      </article>

      <!-- 步骤 2：原档 / 旧入口查询 -->
      <article class="nf-card" data-testid="notice-query-card">
        <header class="nf-card-head"><span class="nf-step">2</span><h4>通告原编号追溯与旧入口查询</h4></header>
        <div class="nf-row">
          <label class="nf-field nf-field--grow">
            <span>通告原编号</span>
            <input v-model="queryNo" data-testid="notice-query-no" placeholder="H41" />
          </label>
          <button class="btn" data-testid="notice-query-archive" type="button" :disabled="busy" @click="queryArchive">查原档/范围</button>
          <button class="btn" data-testid="notice-old-entry" type="button" :disabled="busy" @click="queryOldEntry">切回旧入口</button>
        </div>

        <div v-if="archiveDetail" class="nf-detail" data-testid="notice-archive-detail">
          <dl class="nf-dl">
            <dt>原编号</dt><dd data-testid="notice-archive-no">{{ archiveDetail.archive.original_no }}</dd>
            <dt>原始时段</dt><dd>{{ archiveDetail.archive.original_window || '—' }}</dd>
            <dt>来源工作站</dt><dd>{{ archiveDetail.archive.original_workstation || '—' }}</dd>
            <dt>当前范围状态</dt>
            <dd><span class="nf-badge" :class="scopeBadgeClass(archiveDetail.archive.scope_status)" data-testid="notice-scope-status">
              {{ archiveDetail.archive.scope_status }}
            </span></dd>
          </dl>
          <h5>版本链（原编号不变，历史只追加）</h5>
          <table class="data-table nf-table">
            <thead><tr><th>版本</th><th>格式</th><th>辖段</th><th>签发依据</th><th>状态</th><th>回执</th></tr></thead>
            <tbody>
              <tr v-for="v in archiveDetail.versions || []" :key="v.version_id" :data-testid="`notice-version-${v.version_id}`">
                <td>{{ v.version_id }} / v{{ v.version_seq }}（{{ v.kind_label }}）</td>
                <td>{{ v.schema === 'old-fixed-csv' ? '旧列' : '新格式' }}</td>
                <td>{{ (v.segments || []).join('、') || '—（旧档缺失）' }}</td>
                <td class="nf-wrap">{{ v.basis || '—（旧档缺失）' }}</td>
                <td>{{ v.status }}</td>
                <td>{{ v.receipt_no || '—' }}</td>
              </tr>
            </tbody>
          </table>
          <h5>原始发布历史</h5>
          <ol class="nf-history">
            <li v-for="h in archiveDetail.archive.history || []" :key="h.seq">
              <span class="nf-h-time">{{ h.at }}</span> {{ h.event }}
              <span v-if="h.segments && h.segments.length">｜辖段：{{ h.segments.join('、') }}</span>
            </li>
          </ol>
        </div>

        <div v-if="oldEntry" class="nf-detail nf-old-entry" data-testid="notice-old-entry-detail">
          <h5>旧入口视图：{{ oldEntry.entry_label }}</h5>
          <dl class="nf-dl">
            <dt>原档时段</dt><dd>{{ oldEntry.original_archive.time_window }}</dd>
            <dt>当时采用版本</dt>
            <dd data-testid="notice-adopted-version">
              {{ oldEntry.adopted_version?.version_id }}（{{ oldEntry.adopted_version?.schema === 'old-fixed-csv' ? '旧列格式' : '新格式' }}；
              辖段 {{ (oldEntry.adopted_version?.segments || []).join('、') || '无' }}）
              <em v-if="oldEntry.adoption_source === 'signoff'">——V71 签收时快照</em>
            </dd>
            <dt>已受理回执</dt>
            <dd data-testid="notice-accepted-receipt">
              {{ oldEntry.accepted_receipt?.receipt_no || '暂无' }}
              <span v-if="oldEntry.accepted_receipt">（{{ oldEntry.accepted_receipt.status }}，{{ oldEntry.accepted_receipt.accepted_by }}）</span>
            </dd>
          </dl>
        </div>
      </article>

      <!-- 步骤 3：新格式补录 X2 + 回执受理 -->
      <article class="nf-card" data-testid="notice-correction-card">
        <header class="nf-card-head"><span class="nf-step">3</span><h4>新格式补录 H41 对 X2 的更正</h4></header>
        <div class="nf-row">
          <label class="nf-field nf-field--sm"><span>原编号</span><input v-model="corr.original_no" data-testid="notice-corr-no" /></label>
          <label class="nf-field nf-field--sm"><span>限制辖段</span><input v-model="corr.segments" data-testid="notice-corr-segments" /></label>
          <label class="nf-field nf-field--sm"><span>更正对象</span><input v-model="corr.correction_target" data-testid="notice-corr-target" /></label>
        </div>
        <label class="nf-field"><span>签发依据（新格式必填列，旧档没有则不得虚构）</span>
          <input v-model="corr.basis" data-testid="notice-corr-basis" />
        </label>
        <div class="nf-row">
          <label class="nf-field nf-field--sm"><span>工作站</span><input v-model="corr.workstation" data-testid="notice-corr-workstation" /></label>
          <label class="nf-field nf-field--sm"><span>时段</span><input v-model="corr.window" data-testid="notice-corr-window" /></label>
        </div>
        <button class="btn primary" data-testid="notice-submit-correction" type="button" :disabled="busy" @click="submitCorrection">
          补录 X2 并生成交接档案回执
        </button>

        <h5>交接档案回执（受理后才构成签收闸门）</h5>
        <table class="data-table nf-table" data-testid="notice-receipts">
          <thead><tr><th>回执号</th><th>通告</th><th>类型</th><th>范围</th><th>状态</th><th>受理</th><th>操作</th></tr></thead>
          <tbody>
            <tr v-for="r in receipts" :key="r.receipt_no" :data-testid="`notice-receipt-row-${r.receipt_no}`">
              <td>{{ r.receipt_no }}</td>
              <td>{{ r.original_no }} / {{ r.version_id }}</td>
              <td>{{ r.kind_label }}</td>
              <td>{{ (r.segments || []).join('、') || '未载明' }}</td>
              <td><span class="nf-badge" :class="receiptBadgeClass(r.status)">{{ r.status }}</span></td>
              <td>{{ r.accepted_by || '—' }}</td>
              <td>
                <button v-if="r.status === '待受理'" class="link" type="button"
                        :data-testid="`notice-accept-${r.receipt_no}`" @click="acceptReceipt(r)">受理</button>
                <span v-else>—</span>
              </td>
            </tr>
            <tr v-if="!receipts.length"><td colspan="7" class="empty-state">尚无回执，先导入或补录</td></tr>
          </tbody>
        </table>
      </article>

      <!-- 步骤 4：V71 轨迹与签收资格 -->
      <article class="nf-card" data-testid="notice-voyage-card">
        <header class="nf-card-head"><span class="nf-step">4</span><h4>船次 V71 轨迹与签收资格查询</h4></header>
        <div class="nf-row">
          <label class="nf-field nf-field--sm"><span>船次</span><input v-model="voyageForm.voyage_no" data-testid="notice-voyage-no" /></label>
          <label class="nf-field nf-field--grow"><span>途经航段（船舶轨迹）</span><input v-model="voyageForm.segments" data-testid="notice-voyage-segments" /></label>
          <button class="btn" data-testid="notice-register-voyage" type="button" :disabled="busy" @click="registerVoyage">登记轨迹</button>
        </div>
        <div class="nf-row">
          <label class="nf-field nf-field--sm"><span>通告原编号</span><input v-model="signNo" data-testid="notice-sign-original" /></label>
          <label class="nf-field nf-field--sm"><span>船次</span><input v-model="voyageNo" data-testid="notice-sign-voyage" /></label>
          <button class="btn" data-testid="notice-check-sign" type="button" :disabled="busy" @click="checkSign">查询可否签收</button>
        </div>
        <div v-if="signCheck" class="nf-detail" data-testid="notice-sign-check">
          <p class="nf-verdict">
            结论：
            <span class="nf-badge" :class="signCheck.can_sign ? 'ok' : 'blocked'" data-testid="notice-sign-verdict">
              {{ signCheck.can_sign ? '允许签收' : '暂不允许签收' }}
            </span>
          </p>
          <ul class="nf-gates">
            <li v-for="(ok, key) in signCheck.gates || {}" :key="key" :class="ok ? 'gate-ok' : 'gate-no'">
              {{ gateLabel(String(key)) }}：{{ ok ? '满足' : '未满足' }}
            </li>
          </ul>
          <p class="nf-muted">范围证据：{{ signCheck.scope?.evidence_source || '无回执证据' }}；
            回执确认辖段 {{ (signCheck.scope?.receipt_confirmed_segments || []).join('、') || '—' }}；
            轨迹航段 {{ (signCheck.scope?.track_segments || []).join('、') || '—' }}；
            匹配 {{ (signCheck.scope?.matched_segments || []).join('、') || '无' }}
          </p>
          <p v-if="!signCheck.can_sign" class="nf-warn">{{ signCheck.message }}</p>
        </div>
      </article>

      <!-- 步骤 5：同时提交 / 待核预约 / 先排班 -->
      <article class="nf-card nf-card--wide" data-testid="notice-appointment-card">
        <header class="nf-card-head"><span class="nf-step">5</span><h4>补录 X2 与船员提签同时提交 → 一张待核预约 → 能否先排班</h4></header>
        <div class="nf-actions-row">
          <button class="btn primary" data-testid="notice-concurrent-submit" type="button" :disabled="busy" @click="concurrentSubmit">
            同时提交：补录 X2 ＋ V71 提签
          </button>
          <button class="btn" data-testid="notice-submit-sign" type="button" :disabled="busy" @click="submitSign">仅提交 V71 提签</button>
          <button class="btn" data-testid="notice-confirm-sign" type="button" :disabled="busy" @click="confirmLatestSign">受理后确认 V71 签收</button>
          <button class="btn ghost" data-testid="notice-scheduling-check" type="button" :disabled="busy" @click="checkScheduling">查询排班结论</button>
        </div>
        <div v-if="scheduling" class="nf-schedule" data-testid="notice-scheduling">
          <p>
            排班结论：<strong data-testid="notice-schedule-decision">{{ scheduling.decision_label }}</strong>
          </p>
          <dl class="nf-dl nf-dl--inline">
            <dt>待核预约</dt><dd>{{ scheduling.appointment_no || '提交提签后生成' }}</dd>
            <dt>补核时段</dt><dd data-testid="notice-slot-label">{{ scheduling.slot?.label }}</dd>
            <dt>能否先排班</dt><dd><span class="nf-badge" :class="scheduling.can_schedule_first ? 'ok' : 'blocked'">
              {{ scheduling.can_schedule_first ? '能，先占时段' : '不能' }}
            </span></dd>
            <dt>是否等新版签发</dt><dd>{{ scheduling.wait_for_new_issue ? '是，等待' : '否，预约先占时段；签收另受受理闸门控制' }}</dd>
          </dl>
        </div>

        <h5>待核预约 / 补核时段占用</h5>
        <table class="data-table nf-table" data-testid="notice-appointments">
          <thead><tr><th>预约号</th><th>通告/船次</th><th>状态</th><th>补核时段</th><th>先占</th><th>说明</th></tr></thead>
          <tbody>
            <tr v-for="a in appointments" :key="a.appointment_no" :data-testid="`notice-appt-row-${a.appointment_no}`">
              <td>{{ a.appointment_no }}</td>
              <td>{{ a.original_no }} / {{ a.voyage_no }}<br /><small>{{ a.signoff_no }}</small></td>
              <td><span class="nf-badge" :class="a.status === '已完成' ? 'ok' : 'pending'">{{ a.status }}</span></td>
              <td data-testid="notice-appt-slot">{{ a.slot?.label || '待排班' }}</td>
              <td>{{ a.occupied_first ? '是（先占时段）' : '否' }}</td>
              <td class="nf-wrap">{{ a.result || a.reason }}</td>
            </tr>
            <tr v-if="!appointments.length"><td colspan="6" class="empty-state">尚无待核预约</td></tr>
          </tbody>
        </table>

        <h5>签收记录（重复提交已确认船次只保留原签收）</h5>
        <table class="data-table nf-table" data-testid="notice-signoffs">
          <thead><tr><th>签收号</th><th>通告</th><th>船次</th><th>状态</th><th>来源</th><th>采用版本/回执</th><th>签收时间</th></tr></thead>
          <tbody>
            <tr v-for="s in signoffs" :key="s.signoff_no" :data-testid="`notice-sign-row-${s.signoff_no}`">
              <td>{{ s.signoff_no }}</td>
              <td>{{ s.original_no }}</td>
              <td>{{ s.voyage_no }}</td>
              <td><span class="nf-badge" :class="signBadgeClass(s.status)">{{ s.status }}</span></td>
              <td>{{ s.source === 'migration' ? '历史迁移' : '船员提签' }}</td>
              <td class="nf-wrap">{{ s.adopted_version?.version_id || '—' }} / {{ s.evidence_receipt_no || '—' }}</td>
              <td>{{ s.signed_at || '—' }}</td>
            </tr>
            <tr v-if="!signoffs.length"><td colspan="7" class="empty-state">尚无签收记录</td></tr>
          </tbody>
        </table>
      </article>

      <!-- 步骤 6：船次待办 + 历史迁移 -->
      <article class="nf-card" data-testid="notice-todo-card">
        <header class="nf-card-head"><span class="nf-step">6</span><h4>船次待办（迁移结果同步）与历史记录迁移</h4></header>
        <div class="nf-actions-row">
          <button class="btn primary" data-testid="notice-migrate-signs" type="button" :disabled="busy" @click="migrateHistory">
            迁移历史签收（重复已确认船次去重）
          </button>
          <button class="btn" data-testid="notice-migrate-notices" type="button" :disabled="busy" @click="migrateNotices">
            迁移旧通告档案到新格式容器
          </button>
        </div>
        <p class="nf-muted">
          迁移报文内置剧本：H41/V71 已确认（与线上原签收重复 → 保留原签收），
          H42/V70 同批提交两次（批次内去重，仅保留首条）。
        </p>
        <table class="data-table nf-table" data-testid="notice-todos">
          <thead><tr><th>待办号</th><th>船次</th><th>类型</th><th>标题</th><th>状态</th><th>关联</th></tr></thead>
          <tbody>
            <tr v-for="t in todos" :key="t.todo_id" :data-testid="`notice-todo-row-${t.todo_id}`">
              <td>{{ t.todo_id }}</td>
              <td>{{ t.voyage_no }}</td>
              <td>{{ t.type }}</td>
              <td class="nf-wrap">{{ t.title }}</td>
              <td><span class="nf-badge" :class="t.status === '已完成' ? 'ok' : 'pending'">{{ t.status }}</span></td>
              <td>{{ t.ref_id || '—' }}</td>
            </tr>
            <tr v-if="!todos.length"><td colspan="6" class="empty-state">暂无船次待办</td></tr>
          </tbody>
        </table>
      </article>
    </div>

    <!-- 审计轨迹 -->
    <article class="nf-card nf-card--wide" data-testid="notice-events-card">
      <header class="nf-card-head"><h4>全局审计事件（原编号与原始发布历史可追溯）</h4>
        <button class="link" type="button" @click="refreshAll">刷新事件</button>
      </header>
      <ol class="nf-event-log" data-testid="notice-events">
        <li v-for="e in [...events].reverse().slice(0, 30)" :key="e.seq">
          <span class="nf-h-time">#{{ e.seq }} {{ e.at }}</span>
          <span class="nf-event-type">{{ e.type }}</span> {{ e.message }}
        </li>
        <li v-if="!events.length" class="empty-state">暂无事件</li>
      </ol>
    </article>
  </section>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { noticeFlowApi, type FlowDict } from '@/api/notice-flow'

const OLD_H41_CSV = `通告编号,发布单位,发布时间,值班工作站,备注
H41,海事值班中心,08:00-10:00,WS-OLD-01,旧列固定交接格式（无辖段/签发依据）
`

const MIGRATE_NOTICE_CSV = `通告编号,发布单位,发布时间,有效时段,值班工作站
H42,海事值班中心,2026-11-29,09:00-11:00,WS-OLD-02
`

const CANONICAL_MIGRATE_RECORDS: FlowDict[] = [
  { original_no: 'H41', voyage_no: 'V71', sign_status: '已确认', legacy_receipt: 'LEGACY-H41-V71', signed_at: '2026-11-30T09:00:00' },
  { original_no: 'H42', voyage_no: 'V70', sign_status: '已签收', segments: ['Y1'], legacy_receipt: 'LEGACY-H42-V70', signed_at: '2026-11-29T10:00:00' },
  { original_no: 'H42', voyage_no: 'V70', sign_status: '已签收', segments: ['Y1'], legacy_receipt: 'LEGACY-H42-V70', signed_at: '2026-11-29T10:00:00' },
]

const busy = ref(false)
const message = ref<{ kind: 'ok' | 'err' | 'info'; text: string } | null>(null)

const csvText = ref(OLD_H41_CSV)
const csvFormat = ref('auto')
const csvWorkstation = ref('WS-OLD-01')
const lastImport = ref<FlowDict | null>(null)

const queryNo = ref('H41')
const archiveDetail = ref<FlowDict | null>(null)
const oldEntry = ref<FlowDict | null>(null)

const corr = ref({
  original_no: 'H41',
  segments: 'X2',
  basis: '《中华人民共和国海上交通安全法》及海事局2026年第12号航行通告更正签发单',
  correction_target: 'X2',
  workstation: 'WS-NEW-B',
  window: '08:00-10:00',
  published_at: '2026-12-02',
  issuer: '海事值班中心',
})

const voyageForm = ref({ voyage_no: 'V71', crew: 'V71 当班船员', segments: 'X2' })
const signNo = ref('H41')
const voyageNo = ref('V71')
const signCheck = ref<FlowDict | null>(null)
const scheduling = ref<FlowDict | null>(null)

const receipts = ref<FlowDict[]>([])
const signoffs = ref<FlowDict[]>([])
const appointments = ref<FlowDict[]>([])
const todos = ref<FlowDict[]>([])
const archives = ref<FlowDict[]>([])
const events = ref<FlowDict[]>([])

let toastTimer: ReturnType<typeof setTimeout> | undefined
function notify(kind: 'ok' | 'err' | 'info', text: string) {
  message.value = { kind, text }
  if (toastTimer) clearTimeout(toastTimer)
  toastTimer = setTimeout(() => { message.value = null }, 8000)
}

function asList(data: FlowDict | null | undefined, key = 'items'): FlowDict[] {
  const value = data?.[key]
  return Array.isArray(value) ? value : []
}

function gateLabel(key: string): string {
  const map: Record<string, string> = {
    archive_exists: '原档存在',
    original_number_traceable: '原编号可追溯',
    old_archive_present: '旧档在库',
    old_scope_missing: '旧档确缺辖段',
    new_version_present: '新版已补录',
    new_version_restricts_segments: '新版限制辖段(X2)',
    new_receipt_accepted: '新版回执已受理',
    voyage_registered: '船次已登记',
    track_available: '轨迹航段齐备',
    track_matches_receipt_scope: '轨迹与回执范围匹配',
  }
  return map[key] || key
}

function scopeBadgeClass(text: string): string {
  if (text.includes('已确认')) return 'ok'
  if (text.includes('待受理')) return 'pending'
  return 'blocked'
}
function receiptBadgeClass(status: string): string {
  return status === '已受理' ? 'ok' : status === '已驳回' ? 'blocked' : 'pending'
}
function signBadgeClass(status: string): string {
  return status === '已签收' ? 'ok' : status === '提签待核' ? 'pending' : 'blocked'
}

async function guard<T>(fn: () => Promise<T>, okText?: string): Promise<T | null> {
  busy.value = true
  try {
    const result = await fn()
    if (okText) notify('ok', okText)
    return result
  } catch (error) {
    const text = error instanceof Error ? error.message : '操作失败'
    notify('err', text)
    return null
  } finally {
    busy.value = false
  }
}

async function refreshAll() {
  const [cat, arcList, rcpt, signs, appts, todoList, evts] = await Promise.allSettled([
    noticeFlowApi.catalog(),
    noticeFlowApi.archives(),
    noticeFlowApi.receipts(),
    noticeFlowApi.signoffs(),
    noticeFlowApi.appointments(),
    noticeFlowApi.todos(),
    noticeFlowApi.events(),
  ])
  if (arcList.status === 'fulfilled') archives.value = asList(arcList.value)
  if (rcpt.status === 'fulfilled') receipts.value = asList(rcpt.value)
  if (signs.status === 'fulfilled') signoffs.value = asList(signs.value)
  if (appts.status === 'fulfilled') appointments.value = asList(appts.value)
  if (todoList.status === 'fulfilled') todos.value = asList(todoList.value)
  if (evts.status === 'fulfilled') events.value = asList(evts.value)
}

async function importCsv() {
  const result = await guard(() => noticeFlowApi.importCsv({
    csv: csvText.value, format: csvFormat.value, workstation: csvWorkstation.value,
  }), 'CSV 导入完成')
  if (result) {
    lastImport.value = result
    notify(result.ok ? 'ok' : 'err', result.message || '导入结束')
    await refreshAll()
    await queryArchive()
  }
}

async function queryArchive() {
  const no = queryNo.value.trim() || 'H41'
  const result = await guard(() => noticeFlowApi.archive(no))
  if (result) archiveDetail.value = result
}

async function queryOldEntry() {
  const no = queryNo.value.trim() || 'H41'
  const result = await guard(() => noticeFlowApi.oldEntry(no))
  if (result) oldEntry.value = result
}

async function submitCorrection() {
  const result = await guard(() => noticeFlowApi.createCorrection({
    ...corr.value,
    segments: corr.value.segments.split(/[，,;；、/\s]+/).filter(Boolean),
    kind: 'correction',
    auto_accept: false,
  }), '新格式 X2 更正已补录，回执待受理')
  if (result) {
    await refreshAll()
    queryNo.value = corr.value.original_no
  }
}

async function acceptReceipt(r: FlowDict) {
  const result = await guard(() => noticeFlowApi.acceptReceipt(r.receipt_no, { accepted_by: '值班员' }),
    `回执 ${r.receipt_no} 已受理`)
  if (result) {
    await refreshAll()
    await checkSign()
  }
}

async function registerVoyage() {
  await guard(() => noticeFlowApi.upsertVoyage({
    voyage_no: voyageForm.value.voyage_no,
    crew: voyageForm.value.crew,
    segments: voyageForm.value.segments.split(/[，,;；、/\s]+/).filter(Boolean),
  }), `船次 ${voyageForm.value.voyage_no} 轨迹已登记`)
  await refreshAll()
}

async function checkSign() {
  const result = await guard(() => noticeFlowApi.signability(signNo.value, voyageNo.value))
  if (result) signCheck.value = result
}

async function checkScheduling() {
  const result = await guard(() => noticeFlowApi.schedulingCheck(signNo.value, voyageNo.value))
  if (result) scheduling.value = result
}

async function submitSign() {
  const result = await guard(() => noticeFlowApi.submitSignoff({
    original_no: signNo.value, voyage_no: voyageNo.value, crew: voyageForm.value.crew,
  }), '提签已提交')
  if (result) {
    await refreshAll()
    signCheck.value = result.evaluation || signCheck.value
    scheduling.value = result.schedule ? { ...result.schedule, ...result.appointment } : scheduling.value
  }
}

async function concurrentSubmit() {
  const result = await guard(() => noticeFlowApi.concurrentSubmit({
    correction: {
      ...corr.value,
      segments: corr.value.segments.split(/[，,;；、/\s]+/).filter(Boolean),
      kind: 'correction',
    },
    signoff: { original_no: signNo.value, voyage_no: voyageNo.value, crew: voyageForm.value.crew },
  }), '补录 X2 与提签已同时提交，待核预约已生成')
  if (result) {
    scheduling.value = {
      ...(result.schedule || {}),
      appointment_no: result.appointment?.appointment_no,
      slot: result.appointment?.slot || result.schedule?.slot,
      can_schedule_first: result.schedule?.can_schedule_first,
      occupied_first: result.schedule?.occupied_first,
      decision_label: result.schedule?.decision_label || '待核预约已先占补核时段',
      wait_for_new_issue: false,
    }
    signCheck.value = result.evaluation || null
    await refreshAll()
    queryNo.value = corr.value.original_no
    await queryArchive()
  }
}

async function confirmLatestSign() {
  await refreshAll()
  const target = signoffs.value
    .filter((s) => s.original_no === signNo.value && s.voyage_no === voyageNo.value && s.status !== '已签收')
    .sort((a, b) => String(b.created_at || '').localeCompare(String(a.created_at || '')))[0]
  const done = signoffs.value
    .filter((s) => s.original_no === signNo.value && s.voyage_no === voyageNo.value && s.status === '已签收')
    .pop()
  const signoffNo = target?.signoff_no || done?.signoff_no
  if (!signoffNo) {
    notify('err', '没有可确认的签收记录，请先提交 V71 提签')
    return
  }
  const result = await guard(() => noticeFlowApi.confirmSignoff(signoffNo, { confirmed_by: '值班员核验' }),
    'V71 签收已完成')
  if (result) {
    await refreshAll()
    await checkSign()
  }
}

async function migrateHistory() {
  const result = await guard(() => noticeFlowApi.migrate({ records: CANONICAL_MIGRATE_RECORDS }),
    '历史签收迁移完成，重复船次保留原签收')
  if (result) {
    notify('ok', result.message || '迁移完成')
    await refreshAll()
  }
}

async function migrateNotices() {
  const result = await guard(() => noticeFlowApi.migrateNotices({ csv: MIGRATE_NOTICE_CSV, workstation: 'WS-OLD-02' }),
    '旧通告档案已迁入新格式容器（缺失辖段/依据保持为空）')
  if (result) {
    await refreshAll()
    queryNo.value = 'H42'
    await queryArchive()
  }
}

async function runDemo() {
  busy.value = true
  try {
    const result = await noticeFlowApi.demoScenario()
    const failed = (result.trace || []).filter((t: FlowDict) => !t.ok)
    notify(failed.length ? 'err' : 'ok',
      failed.length ? `演练有 ${failed.length} 步未通过` : 'H41/X2/V71 全流程演练通过（14 步）')
    await refreshAll()
    queryNo.value = 'H41'
    await queryArchive()
    await queryOldEntry()
    await checkSign()
    await checkScheduling()
  } catch (error) {
    notify('err', error instanceof Error ? error.message : '演练失败')
  } finally {
    busy.value = false
  }
}

async function resetFlow() {
  await guard(() => noticeFlowApi.reset(), '流程数据已重置')
  archiveDetail.value = null
  oldEntry.value = null
  signCheck.value = null
  scheduling.value = null
  lastImport.value = null
  await refreshAll()
}

onMounted(() => {
  void refreshAll().then(() => {
    void checkSign()
    void checkScheduling()
  })
})
</script>

<style scoped>
.nf-panel { display: flex; flex-direction: column; gap: 14px; margin: 12px 0 24px; }
.nf-banner { background: linear-gradient(120deg, #0f2a5c, #1f6feb); color: #fff; border-radius: 12px; padding: 16px 18px; display: flex; justify-content: space-between; gap: 16px; align-items: flex-start; }
.nf-banner h3 { margin: 0 0 6px; font-size: 16px; }
.nf-banner p { margin: 0; font-size: 12.5px; line-height: 1.7; color: #dbe7ff; max-width: 820px; }
.nf-banner-actions { display: flex; flex-wrap: wrap; gap: 8px; justify-content: flex-end; flex-shrink: 0; }
.nf-banner .btn { background: rgba(255,255,255,.12); border-color: rgba(255,255,255,.4); color: #fff; }
.nf-banner .btn.primary { background: #fff; color: #1f6feb; border-color: #fff; font-weight: 600; }
.nf-toast { border-radius: 8px; padding: 10px 14px; font-size: 13px; border: 1px solid var(--border); background: #fff; }
.nf-toast.ok { border-color: #86efac; background: #f0fdf4; color: #166534; }
.nf-toast.err { border-color: #fca5a5; background: #fef2f2; color: #b42318; }
.nf-toast.info { background: #eff6ff; border-color: #bfdbfe; color: #1d4ed8; }
.nf-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; }
.nf-card { background: #fff; border: 1px solid var(--border); border-radius: 12px; padding: 14px 16px; display: flex; flex-direction: column; gap: 10px; min-width: 0; }
.nf-card--wide { grid-column: 1 / -1; }
.nf-card-head { display: flex; align-items: center; gap: 8px; }
.nf-card-head h4 { margin: 0; font-size: 14.5px; }
.nf-step { display: inline-grid; place-items: center; width: 22px; height: 22px; border-radius: 50%; background: #1f6feb; color: #fff; font-size: 12px; flex-shrink: 0; }
.nf-field { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: var(--muted); }
.nf-field input, .nf-field select, .nf-textarea { border: 1px solid var(--border); border-radius: 6px; padding: 7px 9px; font-size: 13px; color: #1f2937; font-family: inherit; width: 100%; box-sizing: border-box; background: #fff; }
.nf-textarea { resize: vertical; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; line-height: 1.6; }
.nf-row { display: flex; gap: 10px; align-items: flex-end; flex-wrap: wrap; }
.nf-field--sm { width: 150px; }
.nf-field--grow { flex: 1; min-width: 160px; }
.nf-actions-row { display: flex; gap: 8px; flex-wrap: wrap; }
.nf-result, .nf-detail, .nf-schedule { border: 1px dashed var(--border); border-radius: 8px; padding: 10px 12px; background: #fafbfd; font-size: 12.5px; }
.nf-result ul { margin: 6px 0 0; padding-left: 18px; display: flex; flex-direction: column; gap: 4px; }
.nf-detail h5, .nf-card h5 { margin: 6px 0 4px; font-size: 13px; color: #334155; }
.nf-dl { display: grid; grid-template-columns: 110px 1fr; gap: 6px 10px; margin: 0; font-size: 12.5px; }
.nf-dl dt { color: var(--muted); }
.nf-dl dd { margin: 0; word-break: break-word; }
.nf-dl--inline { grid-template-columns: auto 1fr auto 1fr; }
.nf-table { font-size: 12px; }
.nf-table th, .nf-table td { padding: 6px 8px; }
.nf-wrap { white-space: normal; word-break: break-word; min-width: 120px; }
.nf-badge { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 11.5px; border: 1px solid var(--border); background: #f1f5f9; color: #475569; white-space: nowrap; }
.nf-badge.ok { background: #dcfce7; border-color: #86efac; color: #166534; }
.nf-badge.pending { background: #fef9c3; border-color: #fde047; color: #854d0e; }
.nf-badge.blocked { background: #fee2e2; border-color: #fca5a5; color: #991b1b; }
.nf-history, .nf-event-log { margin: 0; padding-left: 20px; display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: #334155; }
.nf-h-time { color: var(--muted); font-variant-numeric: tabular-nums; margin-right: 6px; }
.nf-event-type { display: inline-block; background: #eef2ff; color: #4338ca; border-radius: 4px; padding: 0 6px; margin-right: 6px; font-size: 11px; }
.nf-gates { list-style: none; margin: 8px 0; padding: 0; display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 4px 12px; font-size: 12px; }
.nf-gates li { padding: 3px 8px; border-radius: 6px; }
.nf-gates .gate-ok { background: #f0fdf4; color: #166534; }
.nf-gates .gate-no { background: #fef2f2; color: #991b1b; }
.nf-verdict { font-size: 14px; margin: 0 0 6px; }
.nf-muted { color: var(--muted); font-size: 12px; margin: 4px 0; line-height: 1.7; }
.nf-warn { color: #b42318; font-size: 12.5px; margin: 6px 0 0; }
.nf-old-entry { border-color: #bfdbfe; background: #f8fbff; }
@media (max-width: 1100px) { .nf-grid { grid-template-columns: 1fr; } .nf-banner { flex-direction: column; } }
</style>

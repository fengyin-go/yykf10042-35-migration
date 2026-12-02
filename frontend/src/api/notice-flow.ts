/** 航行通告新旧交接迁移 / 回执 / 航次签收 / 补核排班专项接口封装。 */
import { request } from './client'

export type FlowDict = Record<string, any>

async function postJson(path: string, body: FlowDict = {}): Promise<FlowDict> {
  const response = await request(path, {
    method: 'POST',
    body: JSON.stringify(body),
  })
  const data = await response.json().catch(() => ({}))
  if (!response.ok && data?.ok !== false) {
    throw new Error(data?.message || `接口返回 ${response.status}`)
  }
  return data as FlowDict
}

async function getJson(path: string): Promise<FlowDict> {
  const response = await request(path)
  const data = await response.json().catch(() => ({}))
  if (!response.ok) {
    throw new Error(data?.message || `接口返回 ${response.status}`)
  }
  return data as FlowDict
}

export const noticeFlowApi = {
  catalog: () => getJson('/api/notice-flow'),
  reset: () => postJson('/api/notice-flow/reset', {}),
  demoScenario: () => postJson('/api/notice-flow/demo/scenario', {}),

  importCsv: (payload: { csv?: string; format?: string; workstation?: string; migrate?: boolean }) =>
    postJson('/api/notice/import-csv', payload),

  archive: (originalNo: string) => getJson(`/api/notice-flow/archives/${encodeURIComponent(originalNo)}`),
  archives: () => getJson('/api/notice-flow/archives'),
  oldEntry: (originalNo: string) =>
    getJson(`/api/notice-flow/old-entry/${encodeURIComponent(originalNo)}`),

  createCorrection: (payload: FlowDict) => postJson('/api/notice-flow/corrections', payload),
  acceptReceipt: (receiptNo: string, payload: FlowDict = {}) =>
    postJson(`/api/notice-flow/receipts/${encodeURIComponent(receiptNo)}/accept`, payload),
  receipts: () => getJson('/api/notice-flow/receipts'),

  upsertVoyage: (payload: FlowDict) => postJson('/api/notice-flow/voyages', payload),
  voyages: () => getJson('/api/notice-flow/voyages'),
  todos: (voyageNo?: string) =>
    getJson(`/api/notice-flow/todos${voyageNo ? `?voyage_no=${encodeURIComponent(voyageNo)}` : ''}`),

  signability: (originalNo: string, voyageNo: string) =>
    getJson(`/api/notice-flow/signability?original_no=${encodeURIComponent(originalNo)}&voyage_no=${encodeURIComponent(voyageNo)}`),
  submitSignoff: (payload: FlowDict) => postJson('/api/notice-flow/signoffs', payload),
  confirmSignoff: (signoffNo: string, payload: FlowDict = {}) =>
    postJson(`/api/notice-flow/signoffs/${encodeURIComponent(signoffNo)}/confirm`, payload),
  signoffs: () => getJson('/api/notice-flow/signoffs'),

  schedulingCheck: (originalNo: string, voyageNo: string) =>
    getJson(`/api/notice-flow/scheduling-check?original_no=${encodeURIComponent(originalNo)}&voyage_no=${encodeURIComponent(voyageNo)}`),
  appointments: () => getJson('/api/notice-flow/appointments'),
  arrangeAppointment: (payload: FlowDict) => postJson('/api/notice-flow/appointments', payload),

  concurrentSubmit: (payload: FlowDict) => postJson('/api/notice-flow/concurrent-submit', payload),
  migrate: (payload: FlowDict) => postJson('/api/notice-flow/migrate', payload),
  migrateNotices: (payload: FlowDict) => postJson('/api/notice-flow/migrate-notices', payload),
  events: () => getJson('/api/notice-flow/events'),
}

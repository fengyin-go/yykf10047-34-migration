import { request } from './client'
import { moduleMeta } from '@/data/modules'
import type { ActionResult, EntryRow, OverviewResult, PageResult } from '@/data/types'

export { moduleMeta }

export async function listEntries(
  key: string,
  filters: Record<string, string> = {},
): Promise<PageResult> {
  const query = new URLSearchParams(filters)
  query.set('size', '200')
  const items: EntryRow[] = []
  for (let page = 1; ; page++) {
    query.set('page', String(page))
    const response = await request(`/api/${key}?${query}`)
    if (!response.ok) throw new Error('业务数据读取失败')
    const result: PageResult = await response.json()
    items.push(...result.items)
    if (!result.items.length || items.length >= result.total) {
      return { ...result, items, total: items.length }
    }
  }
}

export async function createEntry(
  key: string,
  values: Record<string, string>,
): Promise<ActionResult> {
  const response = await request(`/api/${key}`, {
    method: 'POST',
    body: JSON.stringify({ values }),
  })
  return await response.json()
}

export async function runAction(
  key: string,
  id: number,
  action: string,
): Promise<ActionResult> {
  const response = await request(`/api/${key}/${id}/actions`, {
    method: 'POST',
    body: JSON.stringify({ action }),
  })
  return await response.json()
}

export async function downloadEntries(
  key: string,
  filters: Record<string, string> = {},
): Promise<void> {
  const query = new URLSearchParams(filters).toString()
  const response = await request(`/api/${key}/export?${query}`)
  if (!response.ok) throw new Error('业务数据导出失败')
  const url = URL.createObjectURL(await response.blob())
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = `${key}.csv`
  document.body.appendChild(anchor)
  anchor.click()
  document.body.removeChild(anchor)
  URL.revokeObjectURL(url)
}

export async function loadOverview(): Promise<OverviewResult> {
  const response = await request('/api/overview')
  if (!response.ok) throw new Error('运营概览读取失败')
  return await response.json()
}

export type SourceListResult = {
  module: string
  total: number
  items: EntryRow[]
}

/** 标本来源清单：样本登记迁移结果（含数字 ID 与同名编号消歧标签）。 */
export async function listSources(endpoint: string): Promise<SourceListResult> {
  const response = await request(endpoint)
  if (!response.ok) throw new Error('标本来源清单读取失败')
  return await response.json()
}

/** 样本侧回查：引用该样本的全部标本。 */
export async function getSampleSpecimens(sampleId: number): Promise<{
  sample: EntryRow
  sample_id: number
  total: number
  items: EntryRow[]
}> {
  const response = await request(`/api/sample/${sampleId}/specimens`)
  if (!response.ok) throw new Error('样本引用记录读取失败')
  return await response.json()
}

/** 标本侧回查：实际采用的来源样本与数字身份核验结果。 */
export async function getSpecimenSource(specimenId: number): Promise<{
  specimen: EntryRow
  source_sample_id: number | null
  source: EntryRow | null
  identity_verified: boolean
  code_matches: boolean
}> {
  const response = await request(`/api/specimen/${specimenId}/source`)
  if (!response.ok) throw new Error('标本来源核验失败')
  return await response.json()
}

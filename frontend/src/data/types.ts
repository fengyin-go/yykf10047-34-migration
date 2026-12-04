/** 工作台的记录、分页结果与操作回执。 */

export type EntryRow = {
  id: number
  status: string
  pending: boolean
  abnormal: boolean
  [field: string]: string | number | boolean
}

export type SourceRefMeta = {
  /** 本表中承载展示编号的字段（如 来源样本） */
  codeField: string
  /** 承载来源数字身份的字段（如 来源样本ID） */
  idField: string
  /** 来源模块 key */
  sourceKey: string
  /** 来源清单接口 */
  endpoint: string
}

export type ModuleMeta = {
  key: string
  name: string
  entity: string
  desc: string
  fields: string[]
  statuses: string[]
  actions: string[]
  actionTargets: Record<string, string>
  hold?: { action: string; source: string; match_field: string; source_status: string; message: string } | null
  metrics: string[]
  /** 该模块登记时需要按数字身份选择其他模块来源（标本制作→样本登记） */
  sourceRef?: SourceRefMeta | null
}

export type PageResult = {
  items: EntryRow[]
  total: number
  page: number
  size: number
}

export type ActionCandidate = {
  id: number
  样本编号?: string
  样本类型?: string
  采集日期?: string
  负责人?: string
  状态?: string
  display_label?: string
  [key: string]: string | number | undefined
}

export type ActionResult = {
  ok: boolean
  message: string
  entry?: EntryRow | null
  candidates?: ActionCandidate[] | null
}

export type OverviewResult = {
  cards: { label: string; value: number }[]
  modules: { name: string; created: number; pending: number; abnormal: number }[]
}

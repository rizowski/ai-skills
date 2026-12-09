import type { AgentInfo } from 'claude-code'

export const WORKERS_PANE = 'orchestrator-workers'
export const WORKERS_COMMAND = 'orchestrator-workers'
export const WORKERS_TITLE = 'Workers'
export const REDRAW_MS = 5000
/** How long a finished subagent stays in the list. */
export const KEEP_MS = 60 * 60 * 1000
export const DEFAULT_THRESHOLD = 60

const ACTIVE = new Set(['pending', 'running', 'waiting', 'idle'])

/** Tool calls seen per agent since this module loaded. The mod API gives no count of its own. */
const counts = new Map<string, number>()
/** When this module first saw an agent finished. */
const endedAt = new Map<string, number>()

/** Ids that an earlier agent list held, so a count for an id not listed yet is kept. */
const seen = new Set<string>()

export const isActive = (a: Pick<AgentInfo, 'status'>) => ACTIVE.has(a.status)

/** `1h05m`, `4m12s` or `38s`. */
export const duration = (ms: number) => {
  const total = Math.max(0, Math.floor(ms / 1000))
  const h = Math.floor(total / 3600)
  const m = Math.floor((total % 3600) / 60)
  const s = total % 60
  if (h > 0) return `${h}h${String(m).padStart(2, '0')}m`
  if (m > 0) return `${m}m${String(s).padStart(2, '0')}s`

  return `${s}s`
}

/** A model id without its vendor prefix and date suffix, for example `sonnet-5-5`. */
export const shortModel = (model: string | undefined) =>
  model === undefined ? '?' : model.replace(/^claude-/, '').replace(/-\d{8}$/, '')

export type WorkerRow = {
  id: string
  type: string
  model: string
  state: string
  tools: number
  runMs: number
  isWarning: boolean
}

/**
 * Records when each agent was first seen finished (its start time for one that was
 * already finished before it made a counted call), and forgets the counts and end
 * times of agents that finished over an hour ago or that an earlier list had and the list
 * no longer has (an id not listed yet keeps its count).
 * buildRows runs it, and the tool-call hook runs it when a new agent is counted, so the
 * maps stay small while the pane is not drawn.
 */
export const trackAgents = (agents: readonly AgentInfo[], now: number) => {
  const present = new Set<string>()
  for (const a of agents) {
    present.add(a.id)
    seen.add(a.id)
    if (isActive(a)) endedAt.delete(a.id)
    else if (!endedAt.has(a.id)) endedAt.set(a.id, counts.has(a.id) ? now : a.startTime)
  }
  // An id the list has not shown yet may be a new agent: only one seen before and now gone is pruned.
  const isGone = (id: string) => seen.has(id) && !present.has(id)
  for (const [id, ended] of endedAt) {
    if (now - ended > KEEP_MS || isGone(id)) {
      endedAt.delete(id)
      counts.delete(id)
    }
  }
  for (const id of counts.keys()) if (isGone(id)) counts.delete(id)
  for (const id of seen) if (!present.has(id)) seen.delete(id)
}

/**
 * Picks the agents to show and builds a row for each: running ones first, then
 * the ones that finished in the last hour, newest first. Records when a finished
 * agent was first seen so its hour starts then (its start time for one that was
 * already finished when the module loaded).
 */
export const buildRows = (agents: readonly AgentInfo[], now: number, threshold: number): WorkerRow[] => {
  trackAgents(agents, now)
  const rows: Array<WorkerRow & { ended: number | null }> = []
  for (const a of agents) {
    let ended: number | null = null
    if (!isActive(a)) {
      const at = endedAt.get(a.id)
      if (at === undefined) continue // finished over an hour ago
      ended = at
    }
    const tools = counts.get(a.id) ?? 0
    rows.push({
      id: a.id,
      type: a.type,
      model: shortModel(a.model),
      state: a.status,
      tools,
      runMs: (ended ?? now) - a.startTime,
      isWarning: tools > threshold,
      ended,
    })
  }

  return rows
    .sort((x, y) => (x.ended === null ? 0 : 1) - (y.ended === null ? 0 : 1) || (y.ended ?? 0) - (x.ended ?? 0))
    .map(({ ended: _ended, ...row }) => row)
}

/** The row's text, so the same line is drawn on every surface and tested as text. */
export const rowText = (r: WorkerRow, threshold: number) =>
  `${r.isWarning ? '! ' : '  '}${r.type} · ${r.model} · ${r.state} · ${r.tools} tools${r.isWarning ? ` (over ${threshold})` : ''} · ${duration(r.runMs)}`

export const readThreshold = (value: unknown) => {
  const n = Number(value)

  return Number.isFinite(n) && n > 0 ? Math.floor(n) : DEFAULT_THRESHOLD
}

/** How many agents the two maps hold; for tests. */
export const trackedAgents = () => ({ counts: counts.size, ended: endedAt.size })

/** Counts one tool call by a subagent. True for the first call of an agent not counted before. */
export const countToolCall = (agentId: string) => {
  const before = counts.get(agentId)
  counts.set(agentId, (before ?? 0) + 1)

  return before === undefined
}

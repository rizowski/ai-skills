import type { EngineInterface } from 'claude-code'

import { allowsCommand, REFRESH_MS, runner, runSerial } from './refresh'
import type { CommandGate, Run, Serial } from './refresh'

export const REVIEW_PANE = 'orchestrator-review'
export const REVIEW_COMMAND = 'orchestrator-review'
export const REVIEW_TITLE = 'Ready for review'
export const DEFAULT_LABEL = 'ready for review'
export const EMPTY_TEXT = 'Nothing waits for your review.'
export const ERROR_TEXT = 'Could not read pull requests.'

export type ReviewPr = { number: number; title: string; url: string }

export const readLabel = (value: unknown) => (typeof value === 'string' && value.trim() ? value.trim() : DEFAULT_LABEL)

/** The line's text, cut to the pane width with an ellipsis. */
export const lineText = (pr: ReviewPr, width: number) => {
  const text = `#${pr.number} ${pr.title.replace(/\s+/g, ' ')}`

  return text.length > width ? `${text.slice(0, Math.max(1, width - 1))}…` : text
}

/** The open, non-draft PRs that carry the label, newest first. Undefined when gh fails or answers badly. */
export const readReviewPrs = async (run: Run, label: string, cwd?: string): Promise<ReviewPr[] | undefined> => {
  const res = await run(['gh', 'pr', 'list', '--label', label, '--state', 'open', '--json', 'number,title,url,isDraft'], cwd)
  if (res.exitCode !== 0) return undefined
  try {
    const rows: unknown = JSON.parse(res.stdout)
    if (!Array.isArray(rows)) return undefined

    return rows
      .filter(
        (r): r is ReviewPr & { isDraft?: boolean } =>
          typeof r === 'object' && r !== null && typeof r.number === 'number' && typeof r.title === 'string' && typeof r.url === 'string' && r.isDraft !== true,
      )
      .map(({ number, title, url }) => ({ number, title, url }))
      .sort((a, b) => b.number - a.number)
  } catch {
    return undefined
  }
}

/** What the pane draws: the last good list (undefined before the first read) and whether the latest read failed. */
export const view: { prs: ReviewPr[] | undefined; failed: boolean } = { prs: undefined, failed: false }

let label = DEFAULT_LABEL
let tick: { cancel: () => void } | undefined
const gate: CommandGate = { last: undefined }
const reads: Serial = { running: undefined, isStale: false }

async function readOnce($: EngineInterface) {
  try {
    const cwd = await $.session.cwd().catch(() => undefined)
    const prs = await readReviewPrs(runner($), label, cwd)
    if (prs) view.prs = prs
    view.failed = prs === undefined
  } catch {
    view.failed = true
  }
  void $.ui.invalidate('ui.render')
}

/** One read at a time. Never throws. */
export function refresh($: EngineInterface): Promise<void> {
  return runSerial(reads, () => readOnce($))
}

/** Starts the 60 second refresh and reads once now. */
export function startReview($: EngineInterface, newLabel: string) {
  label = newLabel
  view.prs = undefined
  view.failed = false
  gate.last = undefined
  tick?.cancel()
  try {
    tick = $.clock.every(REFRESH_MS, () => void refresh($))
  } catch {
    tick = undefined
  }
  void refresh($)
}

/** Same rule as the PR status line: main-session git or gh, at most once per 60 seconds. */
export async function refreshReviewAfterCommand($: EngineInterface, command: unknown, agentId?: unknown) {
  if (await allowsCommand($, gate, command, agentId)) void refresh($)
}

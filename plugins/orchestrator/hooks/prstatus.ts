import type { EngineInterface } from 'claude-code'

import { allowsCommand, later, PR_REFRESH_MS, runner, runSerial } from './refresh'
import type { CommandGate, Run, Serial } from './refresh'

export { GIT_OR_GH } from './refresh'

const CHECKS: Record<string, string> = {
  SUCCESS: 'checks pass',
  FAILURE: 'checks fail',
  ERROR: 'checks fail',
  PENDING: 'checks running',
  EXPECTED: 'checks running',
  NONE: 'no checks',
}
const REVIEWS: Record<string, string> = {
  APPROVED: 'approved',
  CHANGES_REQUESTED: 'changes requested',
  REVIEW_REQUIRED: 'review needed',
  NONE: 'no review',
}

/**
 * Turns one `pr_watch.py --snapshot` line into the status text, for example
 * `PR #12 draft · checks running · no review`. Undefined when the line is not a PR line.
 * The rules that decide each field live in pr_watch.py; this only words them.
 */
export const formatSnapshot = (line: string): string | undefined => {
  const m = /^#(\d+) (OPEN|MERGED|CLOSED)( draft)? .*?checks=(\S+) review=(\S+)/.exec(line.trim())
  if (!m) return undefined
  const [, num, state, draft, checks, review] = m
  const word = state === 'OPEN' ? (draft ? 'draft' : 'open') : (state ?? '').toLowerCase()
  const parts = [`PR #${num} ${word}`]
  if (state !== 'MERGED') parts.push(CHECKS[checks ?? ''] ?? `checks ${(checks ?? '').toLowerCase()}`, REVIEWS[review ?? ''] ?? (review ?? '').toLowerCase())

  return parts.join(' · ')
}

/** The status text for the PR of the branch checked out in `cwd`, or undefined when it has none or gh fails. */
export const readStatus = async (run: Run, root: string, cwd?: string): Promise<string | undefined> => {
  const head = await run(['git', ...(cwd ? ['-C', cwd] : []), 'branch', '--show-current'])
  const branch = head.exitCode === 0 ? head.stdout.trim() : ''
  if (!branch) return undefined
  const view = await run(['gh', 'pr', 'view', branch, '--json', 'number', '--jq', '.number'], cwd)
  const number = view.exitCode === 0 ? view.stdout.trim() : ''
  if (!/^\d+$/.test(number)) return undefined
  const snap = await run(['python3', '-I', `${root}/scripts/pr_watch.py`, '--snapshot', number])
  if (snap.exitCode !== 0) return undefined

  return formatSnapshot(snap.stdout.split('\n')[0] ?? '')
}

let tick: { cancel: () => void } | undefined
const gate: CommandGate = { last: undefined }
const reads: Serial = { running: undefined, isStale: false }

async function refreshOnce($: EngineInterface) {
  try {
    const cwd = await $.session.cwd().catch(() => undefined)
    $.ui.status(await readStatus(runner($), $.plugin.root, cwd))
  } catch {
    $.ui.status(undefined)
  }
}

/** One read at a time: a call during a read asks for one more after it. Never throws. */
export function refresh($: EngineInterface): Promise<void> {
  return runSerial(reads, () => refreshOnce($))
}

/** Starts the 60 second refresh, and reads once as soon as the hook has ended. */
export function startPrStatus($: EngineInterface) {
  gate.last = undefined
  tick?.cancel()
  try {
    tick = $.clock.every(PR_REFRESH_MS, () => void refresh($))
  } catch {
    tick = undefined
  }
  later($, () => refresh($))
}

/**
 * Refreshes after a Bash command of the main session that ran git or gh: never for a
 * subagent's command (agentId set), and at most once per 60 seconds.
 */
export async function refreshAfterCommand($: EngineInterface, command: unknown, agentId?: unknown) {
  if (await allowsCommand($, gate, command, agentId)) later($, () => refresh($))
}

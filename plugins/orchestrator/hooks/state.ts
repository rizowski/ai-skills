import type { EngineInterface } from 'claude-code'

import type { Ask, ReadyPr } from '../types'
import { isAbortError } from './cache'
import { isRecord, tryJson } from './json'
import { GH_TIMEOUT_MS } from './util'

/** The oldest saved PR rows the pane takes, in seconds: the watchdog saves them every minute. */
const PR_MAX_AGE = 120

/** What the scripts know. A part is absent when its read failed. */
export type State = { ready?: ReadyPr[]; needsYou?: Ask[] }

/** Runs one script of the plugin and resolves the list it prints. Rejects with the reason when it cannot. */
async function runScript($: EngineInterface, script: string, args: string[]): Promise<unknown[]> {
  const argv = ['python3', '-I', `${$.plugin.root}/scripts/${script}`, ...args]
  const { exitCode, stdout, stderr } = await $.process.run(argv, { timeoutMs: GH_TIMEOUT_MS })
  if (exitCode !== 0) throw new Error(stderr.trim().split('\n')[0] || `${script} failed`)
  const parsed = tryJson(stdout)
  if (!parsed.ok || !Array.isArray(parsed.value)) throw new Error(`${script} did not print a list`)

  return parsed.value
}

/** The PRs the user can merge: out of draft, with nothing in the way. A folder with no origin remote has none. */
async function readReady($: EngineInterface, isLive: boolean): Promise<ReadyPr[]> {
  const repo = await $.session.repo()
  if (!repo?.remote) return []
  const rows = await runScript($, 'pr_ready.py', ['status', '--json', ...(isLive ? [] : ['--max-age', String(PR_MAX_AGE)])])

  return rows.flatMap(r =>
    isRecord(r) && r.blocker === 'ready' && r.draft === false && typeof r.number === 'number' && typeof r.title === 'string' && typeof r.url === 'string'
      ? [{ number: r.number, title: r.title, url: r.url }]
      : [],
  )
}

/** The open questions of the ledger, the oldest first. Requests and landings are the agent's own work. */
async function readNeedsYou($: EngineInterface): Promise<Ask[]> {
  const items = await runScript($, 'ledger.py', ['list', '--open', '--json'])

  return items
    .flatMap(i =>
      isRecord(i) && i.kind === 'question' && typeof i.id === 'string' && typeof i.text === 'string' && typeof i.created === 'number'
        ? [{ id: i.id, text: i.text, created: i.created * 1000 }]
        : [],
    )
    .sort((a, b) => a.created - b.created)
}

/** Logs a failed read for debugging. Rethrows the engine's own abort, which says nothing about the script. */
function logFailure($: EngineInterface, what: string, err: unknown): undefined {
  const message = err instanceof Error ? err.message : 'the call failed'
  if (isAbortError(message)) throw err
  try {
    $.ui.log(`orchestrator-tasks could not read ${what}: ${message}`, { to: 'debug' })
  } catch {
    // The debug log is best effort.
  }
}

/**
 * Reads the ready PRs and the ledger's questions with the plugin's scripts.
 * `isLive` skips the saved PR rows, for the read after a write. Resolves
 * undefined when both reads failed; rejects only when the engine cut a read short.
 */
export async function readState($: EngineInterface, isLive = false): Promise<State | undefined> {
  const [ready, needsYou] = await Promise.all([
    readReady($, isLive).catch(err => logFailure($, 'the pull requests', err)),
    readNeedsYou($).catch(err => logFailure($, 'the ledger', err)),
  ])

  return ready === undefined && needsYou === undefined ? undefined : { ready, needsYou }
}

/** The pane's one line about what could not be read, or null. */
export const stateError = (state: State | undefined) => {
  if (state?.ready && state.needsYou) return null
  if (state?.ready) return 'Could not read the ledger.'

  return state?.needsYou ? 'Could not read pull requests.' : 'Could not read pull requests and questions.'
}

/** `7m`, `3h` or `2d`, as `pr_ready.py status` writes an age. */
export const age = (ms: number) => {
  const minutes = Math.floor(Math.max(0, ms) / 60_000)
  if (minutes < 60) return `${minutes}m`

  return minutes < 48 * 60 ? `${Math.floor(minutes / 60)}h` : `${Math.floor(minutes / (24 * 60))}d`
}

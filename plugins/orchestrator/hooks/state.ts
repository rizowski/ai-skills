import type { EngineInterface } from 'claude-code'

import type { Ask, ReadyPr } from '../types'
import { isAbortError } from './cache'
import { isRecord, tryJson } from './json'
import { GH_TIMEOUT_MS } from './util'

/** The oldest saved PR rows the pane takes, in seconds: the watchdog saves them every minute. */
const PR_MAX_AGE = 120
/** The limit of a PR read, so a hung one ends as a failure the pane shows. */
const PR_TIMEOUT_MS = 15000

/** Runs one script of the plugin and resolves the list it prints. Rejects with the reason when it cannot. */
async function runScript($: EngineInterface, script: string, args: string[], timeoutMs: number): Promise<unknown[]> {
  const argv = ['python3', '-I', `${$.plugin.root}/scripts/${script}`, ...args]
  const { exitCode, stdout, stderr } = await $.process.run(argv, { timeoutMs })
  if (exitCode !== 0) throw new Error(stderr.trim().split('\n')[0] || `${script} failed`)
  const parsed = tryJson(stdout)
  if (!parsed.ok || !Array.isArray(parsed.value)) throw new Error(`${script} did not print a list`)

  return parsed.value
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
 * The PRs the user can merge: out of draft, with nothing in the way. A folder whose origin remote
 * is missing or not on github.com has none. `isLive` skips the saved rows, for the read after a write.
 * Resolves undefined when the read failed; rejects only when the engine cut it short.
 */
export async function readReady($: EngineInterface, isLive: boolean): Promise<ReadyPr[] | undefined> {
  try {
    const repo = await $.session.repo()
    if (!repo?.remote?.includes('github.com')) return []
    const args = ['status', '--json', ...(isLive ? [] : ['--max-age', String(PR_MAX_AGE)])]
    const rows = await runScript($, 'pr_ready.py', args, PR_TIMEOUT_MS)

    return rows.flatMap(r =>
      isRecord(r) && r.blocker === 'ready' && r.draft === false && typeof r.number === 'number' && typeof r.title === 'string' && typeof r.url === 'string'
        ? [{ number: r.number, title: r.title, url: r.url }]
        : [],
    )
  } catch (err) {
    return logFailure($, 'the pull requests', err)
  }
}

/**
 * The open questions of the ledger and the requests that were asked again, the oldest first. A request that
 * was only recorded, and a landing, are the agent's own work.
 * Resolves and rejects as readReady does.
 */
export async function readNeedsYou($: EngineInterface): Promise<Ask[] | undefined> {
  try {
    const items = await runScript($, 'ledger.py', ['list', '--open', '--json'], GH_TIMEOUT_MS)

    return items
      .flatMap(i =>
        isRecord(i) && (i.kind === 'question' || (i.kind === 'request' && Number(i.asked) > 1)) && typeof i.id === 'string' && typeof i.text === 'string' && typeof i.created === 'number'
          ? [{ id: i.id, text: i.text, created: i.created * 1000 }]
          : [],
      )
      .sort((a, b) => a.created - b.created)
  } catch (err) {
    return logFailure($, 'the ledger', err)
  }
}

/** The pane's one line about what could not be read, or null. */
export const errorLine = (isPrsFailed: boolean, isLedgerFailed: boolean) => {
  if (isPrsFailed) return isLedgerFailed ? 'Could not read pull requests and questions.' : 'Could not read pull requests.'

  return isLedgerFailed ? 'Could not read the ledger.' : null
}

/** `7m`, `3h` or `2d`, as `pr_ready.py status` writes an age. */
export const age = (ms: number) => {
  const minutes = Math.floor(Math.max(0, ms) / 60_000)
  if (minutes < 60) return `${minutes}m`

  return minutes < 48 * 60 ? `${Math.floor(minutes / 60)}h` : `${Math.floor(minutes / (24 * 60))}d`
}

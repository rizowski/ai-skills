import type { EngineInterface } from 'claude-code'

const REFRESH_MS = 60 * 1000
/** A git or gh command: its end may have changed the branch, the PR or its checks. */
export const GIT_OR_GH = /(?:^|[\s;&|(])(?:git|gh)\s/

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

type Run = EngineInterface['process']['run']

/** The status text for the current branch's PR, or undefined when it has none or gh fails. */
export const readStatus = async (run: Run, root: string): Promise<string | undefined> => {
  const view = await run(['gh', 'pr', 'view', '--json', 'number', '--jq', '.number'])
  const number = view.exitCode === 0 ? view.stdout.trim() : ''
  if (!/^\d+$/.test(number)) return undefined
  const snap = await run(['python3', '-I', `${root}/scripts/pr_watch.py`, '--snapshot', number])
  if (snap.exitCode !== 0) return undefined

  return formatSnapshot(snap.stdout.split('\n')[0] ?? '')
}

let running: Promise<void> | undefined
let isStale = false
let tick: { cancel: () => void } | undefined

async function refreshOnce($: EngineInterface) {
  try {
    $.ui.status(await readStatus(argv => $.process.run(argv, { timeoutMs: 20000 }), $.plugin.root))
  } catch {
    $.ui.status(undefined)
  }
}

/** One read at a time: a call during a read asks for one more after it. Never throws. */
export function refresh($: EngineInterface): Promise<void> {
  if (running) {
    isStale = true

    return running
  }
  running = (async () => {
    do {
      isStale = false
      await refreshOnce($)
    } while (isStale)
  })().finally(() => {
    running = undefined
  })

  return running
}

/** Starts the 60 second refresh and reads once now. */
export function startPrStatus($: EngineInterface) {
  tick?.cancel()
  try {
    tick = $.clock.every(REFRESH_MS, () => void refresh($))
  } catch {
    tick = undefined
  }
  void refresh($)
}

/** Refreshes after a Bash command that ran git or gh. */
export function refreshAfterCommand($: EngineInterface, command: unknown) {
  if (typeof command === 'string' && GIT_OR_GH.test(command)) void refresh($)
}

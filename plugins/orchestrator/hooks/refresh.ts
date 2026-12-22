import type { EngineInterface } from 'claude-code'

import { GH_TIMEOUT_MS } from './util'

export const PR_REFRESH_MS = 60 * 1000
/** A git or gh command: its end may have changed the branch, the PR or its checks. */
export const GIT_OR_GH = /(?:^|[\s;&|(])(?:git|gh)\s/

export type Run = (argv: string[], cwd?: string) => ReturnType<EngineInterface['process']['run']>

/** Runs a command with the shared time limit every gh and git read of the mod uses. */
export function runner($: EngineInterface): Run {
  return (argv, dir) => $.process.run(argv, { timeoutMs: GH_TIMEOUT_MS, ...(dir ? { cwd: dir } : {}) })
}

/** The state of one serial reader. */
export type Serial = { running: Promise<void> | undefined; isStale: boolean }

/** One read at a time: a call during a read asks for one more after it. */
export function runSerial(state: Serial, read: () => Promise<void>): Promise<void> {
  if (state.running) {
    state.isStale = true

    return state.running
  }
  state.running = (async () => {
    do {
      state.isStale = false
      await read()
    } while (state.isStale)
  })().finally(() => {
    state.running = undefined
  })

  return state.running
}

/**
 * Runs `work` from a timer, so none of its calls is in flight when the hook that asks for it ends:
 * those would be cut short with the hook's dispatch. `work` must not reject.
 */
export function later($: EngineInterface, work: () => Promise<void>) {
  try {
    $.clock.after(0, () => void work())
  } catch {
    // Without a timer the next period reads.
  }
}

/** When the last command-driven refresh began; one per module that refreshes after a command. */
export type CommandGate = { last: number | undefined }

/**
 * The rule for a refresh after a command: only a Bash command of the main session (no
 * agentId) that runs git or gh, and at most once per 60 seconds. True when this command
 * should refresh; it then records the time in `gate`.
 */
export async function allowsCommand($: EngineInterface, gate: CommandGate, command: unknown, agentId?: unknown): Promise<boolean> {
  if (typeof agentId === 'string' || typeof command !== 'string' || !GIT_OR_GH.test(command)) return false
  const now = await $.clock.now()
  if (gate.last !== undefined && now - gate.last < PR_REFRESH_MS) return false
  gate.last = now

  return true
}

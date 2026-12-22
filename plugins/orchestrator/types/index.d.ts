export type Priority = 'Urgent' | 'High' | 'Medium' | 'Low' | null

export type Tone = 'error' | 'warning' | 'subtle'

/** One pane row. `tag` is the short lead (a priority, an issue number), drawn in `tone`. */
export type TaskRow = { id: string; title: string; tag: string; tone: Tone; isBlocked: boolean }

/** The open tasks of one status; `id` is the status. */
export type TaskGroup = { id: string; tasks: TaskRow[] }

/** What one source read. */
export type Loaded = { groups: TaskGroup[] }

/** A PR the user can merge. */
export type ReadyPr = { number: number; title: string; url: string }

/** An open question of the ledger; `created` is in ms since the epoch. */
export type Ask = { id: string; text: string; created: number }

/**
 * What the pane draws. `loaded`, `ready` and `needsYou` are the last good reads.
 * `error` and the two `is...Failed` flags say that the latest read of that part
 * failed; its next good read clears them.
 */
export type OrchView = {
  loaded: Loaded | null
  error: string | null
  ready: ReadyPr[]
  needsYou: Ask[]
  isPrsFailed: boolean
  isLedgerFailed: boolean
  /** A PR read has ended, well or badly: until then an empty pane is still loading. */
  isPrsRead: boolean
}

/** A question the person asked and the answer to it, kept until they dismiss it. */
export type TrackedQuestion = {
  id: string
  /** The prompt as typed. */
  question: string
  /** The final text of the turn that answered it. */
  answer: string
  /** When the answer arrived, in ms since the epoch. */
  answeredAt: number
  /** Whether the pane shows the answer under the question. */
  isOpen: boolean
}

declare module 'claude-code' {
  interface PluginState {
    orchestrator: { view: Shaped<OrchView>; questions: Shaped<TrackedQuestion[]> }
  }
}

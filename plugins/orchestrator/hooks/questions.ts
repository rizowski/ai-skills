import type { EngineInterface, PromptSubmitInput } from 'claude-code'

import type { TrackedQuestion } from '../types'

/** The most questions kept; the oldest goes first. */
export const MAX_QUESTIONS = 10
/** The longest answer kept, in characters; the rest is cut with a note. */
const MAX_ANSWER = 6000

export const QUESTION = 'question'
export const TASK = 'task'

/** How much of the previous reply the classifier sees, from its end. */
const MAX_CONTEXT = 1000

/** Whether a text can be a question at all: "yes" or "ok merge" answers one, so it needs no model. */
export const isQuestionText = (text: string) => text.includes('?') || text.trim().split(/\s+/).length > 3

/**
 * The text the small model classifies. The polite-request case is spelled out, since it reads as a
 * question, and so is a reply to what was just said.
 */
export const classifyText = (prompt: string, previousReply: string) =>
  [
    'Label this message "question" or "task".',
    '"question": it asks for information, an explanation, a reason, a status or an opinion, and asks for no change.',
    '"task": it asks for work to be done (code, a fix, a change, a command to run, a file to write).',
    'A polite request phrased as a question is a task: "can we add X?", "could you fix Y?", "should we move Z?" are tasks.',
    'A reply that answers or approves something in the previous message is a "task".',
    '',
    ...(previousReply === '' ? [] : ['Previous message:', previousReply.slice(-MAX_CONTEXT), '']),
    'Message:',
    prompt,
  ].join('\n')

/**
 * Whether a submission is one the person typed that starts its own turn: their
 * Enter here or through Remote Control. A peer, a plugin, a schedule or a task
 * notification is not tracked.
 */
export const isTrackable = (e: PromptSubmitInput) => {
  const { kind } = e.origin

  return (
    e.command === undefined &&
    e.isMeta !== true &&
    e.turnId === undefined &&
    (kind === 'composer' || kind === 'bridge') &&
    e.text.trim() !== '' &&
    !/^[/!]/.test(e.text.trim())
  )
}

export type Pending = { question: string; label: Promise<string | undefined> }

/** The prompt that started the running turn, with its label on the way; set at submit, taken at the turn's end. */
let pending: Pending | undefined

/** The answer of the last completed main turn: what a short or approving prompt replies to. */
let lastReply = ''

export const noteReply = (answer: string) => {
  lastReply = answer.trim()
}

/** Starts the classification of a prompt and keeps it for the end of its turn. Never throws, never waits. */
export function notePrompt($: EngineInterface, e: PromptSubmitInput) {
  if (!isTrackable(e)) {
    if (e.turnId === undefined) pending = undefined

    return
  }
  if (!isQuestionText(e.text)) {
    pending = undefined

    return
  }
  const label = $.model.classify(classifyText(e.text, lastReply), [QUESTION, TASK]).catch(() => undefined)
  pending = { question: e.text.trim(), label }
}

const cut = (text: string) =>
  text.length <= MAX_ANSWER ? text : `${text.slice(0, MAX_ANSWER)}\n\n… (cut at ${MAX_ANSWER} characters; the full answer is in the transcript)`

/**
 * Takes the prompt of the turn that ended, so the next prompt cannot replace
 * it. Call it at once when the turn ends, before any await.
 */
export const takePending = () => {
  const taken = pending
  pending = undefined

  return taken
}

/**
 * Resolves the entry to keep when the small model labelled the prompt a
 * question and the turn answered it; else undefined. Never throws.
 */
export const toEntry = async (
  taken: Pending | undefined,
  answer: string,
  isAnswered: boolean,
  id: string,
  now: number,
): Promise<TrackedQuestion | undefined> => {
  if (!taken || !isAnswered || answer.trim() === '') return undefined
  if ((await taken.label) !== QUESTION) return undefined

  return { id, question: taken.question, answer: cut(answer.trim()), answeredAt: now, isOpen: false }
}

/** The first line of a question, for its row. */
export const firstLine = (text: string) => text.split('\n').find(line => line.trim() !== '')?.trim() ?? text

import type { McpToolResult } from 'claude-code'

import type { Loaded, Priority, TaskGroup, TaskRow, Tone } from '../types'
import type { McpSource } from './config'
import { isRecord, tryJson } from './json'

const PRIORITY_RANK: Record<string, number> = { Urgent: 0, High: 1, Medium: 2, Low: 3 }

/** One task as a tracker returned it, before it becomes a pane row. */
export type RawTask = {
  id: string
  title: string
  priority: Priority
  done: boolean
  isBlocked: boolean
  /** The column or state the tracker gives, for example `doing`; empty when it gives none. */
  status: string
}

/** Reads a file's text; rejects when it cannot. */
export type ReadFile = (path: string) => Promise<string>

/**
 * A result no task list could be read from. `message` is one short line for
 * the pane (no task content beyond a few characters); `shape` is the fuller
 * description for the diagnostics file.
 */
export class TaskParseError extends Error {
  shape: Record<string, unknown>

  constructor(summary: string, shape: Record<string, unknown>) {
    super(summary)
    this.shape = shape
  }
}

/** Reads `urgent`, `HIGH` or `Medium` as a priority; anything else is none. */
export const asPriority = (value: unknown): Priority => {
  if (typeof value !== 'string') return null
  const word = value.trim().toLowerCase()

  return word === 'urgent' ? 'Urgent' : word === 'high' ? 'High' : word === 'medium' ? 'Medium' : word === 'low' ? 'Low' : null
}

const DONE_STATUS = /^(?:done|closed|completed|complete|resolved|cancell?ed)$/i

/** Whether a status names finished work: `done`, `closed`, `completed` and the like. */
export const isDoneStatus = (status: string) => DONE_STATUS.test(status.trim())

const isId = (value: unknown) => typeof value === 'string' || typeof value === 'number'

const isTaskLike = (value: unknown) => isRecord(value) && isId(value.id) && typeof value.title === 'string'

const firstString = (value: Record<string, unknown>, keys: string[]) =>
  keys.map(key => value[key]).find((v): v is string => typeof v === 'string') ?? ''

const toRawTask = (value: unknown): RawTask | null => {
  if (!isRecord(value) || !isId(value.id) || typeof value.title !== 'string') return null
  const status = firstString(value, ['status', 'state', 'column'])

  return {
    id: String(value.id),
    title: value.title,
    priority: asPriority(value.priority),
    done: value.done === true || value.completed === true || isDoneStatus(status),
    isBlocked: value.isBlocked === true || value.blocked === true,
    status,
  }
}

/** A line holding no task: an empty line, a note in brackets, or a "no tasks" answer. */
const NOT_A_TASK = /^(?:$|\(|no (?:open )?tasks?\b)/i
/** `id [status] title`, with an id, a status or both; the id has a `#number` part, as in `home#12`. */
const TASK_LINE = /^(?:[-*]\s+)?(?:(\S*#\d+)\s+)?(?:\[([^\]]+)\]\s+)?(.+)$/
/** What a text line carries after its title: `{labels}` and `(3 comments)`. */
const LINE_TAIL = /\s*(?:\{[^}]*\}|\([^)]*\))\s*$/

const stripTail = (title: string): string => {
  const stripped = title.replace(LINE_TAIL, '')

  return stripped === title || stripped === '' ? title : stripTail(stripped)
}

/**
 * Reads tasks out of plain text, one per line, in the form `id [status] title`
 * (Kanzo's form: `home#12 [doing] Fix the probe {k3s} (2 comments)`). A line needs
 * an id or a status, so a message such as "Project not found" is not a task.
 */
export const parseTaskLines = (text: string): RawTask[] =>
  text
    .split('\n')
    .map(line => line.trim())
    .filter(line => !NOT_A_TASK.test(line))
    .flatMap((line, i) => {
      const found = TASK_LINE.exec(line)
      if (found?.[3] === undefined || (found[1] === undefined && found[2] === undefined)) return []
      const title = stripTail(found[3]).trim()
      const status = found[2]?.trim() ?? ''

      return title === ''
        ? []
        : [{ id: found[1] ?? `line-${i + 1}`, title, priority: null, done: isDoneStatus(status), isBlocked: false, status }]
    })

const SAVED_TO = /saved to:?\s+(\/[^\s"']+?)(?=[.,;)]?(?:\s|$))/

/**
 * Finds the task array in a parsed value: the array itself (tasks, or MCP
 * content blocks whose text holds them), the array under `tasks`, `result`,
 * `data`, `structuredContent` or `content`, or a string holding JSON.
 */
const findInValue = (value: unknown, depth: number): unknown[] | undefined => {
  if (depth > 6) return undefined
  if (Array.isArray(value)) {
    if (value.length === 0 || value.some(isTaskLike)) return value
    const texts = value.flatMap(b => (isRecord(b) && b.type === 'text' && typeof b.text === 'string' ? [b.text] : []))

    return texts.length > 0 ? findInText(texts.join(''), depth + 1) : undefined
  }
  if (typeof value === 'string') return findInText(value, depth + 1)
  if (!isRecord(value)) return undefined

  return ['tasks', 'result', 'data', 'structuredContent', 'content']
    .map(key => (key in value ? findInValue(value[key], depth + 1) : undefined))
    .find(found => found !== undefined)
}

const findInText = (text: string, depth: number): unknown[] | undefined => {
  if (depth > 6) return undefined
  const whole = tryJson(text.trim())
  if (whole.ok) return findInValue(whole.value, depth)
  const slices: [number, number][] = [
    [text.indexOf('{'), text.lastIndexOf('}')],
    [text.indexOf('['), text.lastIndexOf(']')],
  ]

  return slices
    .filter(([from, to]) => from >= 0 && to > from)
    .map(([from, to]) => tryJson(text.slice(from, to + 1)))
    .map(parsed => (parsed.ok ? findInValue(parsed.value, depth) : undefined))
    .find(found => found !== undefined)
}

const oneLine = (text: string, length: number) => text.replace(/\s+/g, ' ').slice(0, length).replace(/"/g, "'")

const structuredSummary = (structured: unknown) => {
  if (structured === undefined) return { short: 'no', full: null }
  if (Array.isArray(structured)) return { short: `array(${structured.length})`, full: { array: structured.length } }
  if (isRecord(structured)) {
    const keys = Object.keys(structured)

    return { short: `{${keys.slice(0, 4).join(',')}}`, full: { keys } }
  }

  return { short: typeof structured, full: { type: typeof structured } }
}

/** Describes a result's shape: `summary` short enough for the pane, `shape` fuller for the diagnostics file. */
export const describeShape = (result: McpToolResult) => {
  const blocks = (result.content ?? []).map(block => {
    const text = typeof block.text === 'string' ? block.text : undefined

    return {
      type: block.type,
      length: text?.length,
      head: text?.slice(0, 200),
      tail: text !== undefined && text.length > 200 ? text.slice(-100) : undefined,
    }
  })
  const structured = structuredSummary(result.structuredContent)
  const firstText = blocks.find(b => b.head !== undefined)?.head ?? ''
  const blockList =
    blocks.length === 0 ? 'none' : blocks.map(b => (b.length === undefined ? b.type : `${b.type}(${b.length})`)).join(',')

  return {
    summary: `blocks: ${blockList} | structured: ${structured.short} | starts: "${oneLine(firstText, 20)}"`,
    shape: { isError: result.isError, blocks, structuredContent: structured.full },
  }
}

const toRawTasks = (found: unknown[]) => found.map(toRawTask).filter((t): t is RawTask => t !== null)

/**
 * Reads the task list out of a list tool's result. Tries, in order:
 * `structuredContent`; all text blocks joined; each text block alone (each
 * also as double-encoded JSON or JSON inside other text); a "saved to <path>"
 * notice, reading that file with `readFile`; and last the text as task lines
 * (see parseTaskLines). Throws a TaskParseError naming the result's shape when
 * the tool answered with an error, or when a saved file cannot be read.
 */
export const parseTasks = async (result: McpToolResult, readFile?: ReadFile): Promise<RawTask[]> => {
  const { summary, shape } = describeShape(result)
  if (result.isError) throw new TaskParseError(`the tool returned an error; ${summary}`, shape)

  const texts = (result.content ?? []).flatMap(b => (b.type === 'text' && typeof b.text === 'string' ? [b.text] : []))
  const found =
    (result.structuredContent === undefined ? undefined : findInValue(result.structuredContent, 0)) ??
    (texts.length > 0 ? findInText(texts.join(''), 0) : undefined) ??
    texts.map(text => findInText(text, 0)).find(f => f !== undefined)
  if (found) return toRawTasks(found)

  const savedPath = texts.map(t => SAVED_TO.exec(t)?.[1]).find(p => p !== undefined)
  if (savedPath === undefined) return fromLines(texts.join(''), summary, shape)
  if (readFile === undefined) throw new TaskParseError(`result saved to a file; ${summary}`, { ...shape, savedPath })

  let fileText: string
  try {
    fileText = await readFile(savedPath)
  } catch (err) {
    const why = err instanceof Error ? oneLine(err.message, 60) : 'unknown error'
    throw new TaskParseError(`result saved to a file the mod cannot read (${why}); ${summary}`, {
      ...shape,
      savedPath,
      readError: why,
    })
  }

  const fromFile = findInText(fileText, 0)

  return fromFile ? toRawTasks(fromFile) : fromLines(fileText, summary, { ...shape, savedPath })
}

/**
 * Reads task lines, and throws a TaskParseError when text that is not a
 * "no tasks" answer yields none: an error message is not an empty list.
 */
const fromLines = (text: string, summary: string, shape: Record<string, unknown>) => {
  const tasks = parseTaskLines(text)
  const hasText = text.split('\n').some(line => !NOT_A_TASK.test(line.trim()))
  if (tasks.length === 0 && hasText) throw new TaskParseError(`no task list; ${summary}`, shape)

  return tasks
}

const byPriority = (a: RawTask, b: RawTask) =>
  (PRIORITY_RANK[a.priority ?? ''] ?? 4) - (PRIORITY_RANK[b.priority ?? ''] ?? 4)

export const PRIORITY_TAG: Record<string, string> = { Urgent: 'URG', High: 'HIGH', Medium: 'MED', Low: 'LOW' }

export const tagOf = (priority: Priority) => (PRIORITY_TAG[priority ?? ''] ?? '--').padEnd(4)

const toneOf = (priority: Priority): Tone => (priority === 'Urgent' ? 'error' : priority === 'High' ? 'warning' : 'subtle')

/** The row's lead: the priority when the task has one, else the `#number` of its id, else `--`. */
const leadOf = (task: RawTask) =>
  task.priority !== null ? tagOf(task.priority) : (/#\d+$/.exec(task.id)?.[0] ?? tagOf(null))

export const toRow = (task: RawTask): TaskRow => ({
  id: task.id,
  title: task.title,
  tag: leadOf(task),
  tone: toneOf(task.priority),
  isBlocked: task.isBlocked,
})

/**
 * Groups the open tasks by status. With `statuses`, only those, in that order
 * (matched without regard to case); without, every status but a done one, in
 * the order the tracker first gives them. Within a group, by priority, then
 * in the tracker's order.
 */
export const groupByStatus = (tasks: RawTask[], statuses: string[] | undefined): TaskGroup[] => {
  const open = tasks.filter(t => !t.done)
  const names = (statuses ?? open.map(t => t.status)).filter(
    (s, i, all) => all.findIndex(other => other.toLowerCase() === s.toLowerCase()) === i,
  )

  return names
    .map(name => ({
      id: name,
      title: name === '' ? 'Open' : name,
      tasks: open
        .filter(t => t.status.toLowerCase() === name.toLowerCase())
        .sort(byPriority)
        .map(toRow),
    }))
    .filter(group => group.tasks.length > 0)
}

/** Calls one tool of an MCP server and resolves its result. */
export type CallTool = (server: string, tool: string, args: Record<string, unknown>) => Promise<McpToolResult>

/**
 * Reads the open tasks of an `mcp` source with its list tool. Throws when the
 * server does not answer, and a TaskParseError when the tool returns an error.
 */
export const loadMcp = async (source: McpSource, callTool: CallTool, readFile: ReadFile): Promise<Loaded> => {
  const shown = source.statuses?.join(' or ')

  return {
    label: source.server,
    groups: groupByStatus(await parseTasks(await callTool(source.server, source.tool, source.args), readFile), source.statuses),
    noun: shown === undefined ? 'open' : `in ${shown}`,
    emptyText: shown === undefined ? `No open task in ${source.server}.` : `No task in ${shown} in ${source.server}.`,
    isAlwaysGrouped: false,
  }
}

export const truncate = (text: string, width: number) =>
  text.length <= width ? text : `${text.slice(0, Math.max(1, width - 1))}…`

export const clockTime = (ms: number) => {
  const d = new Date(ms)

  return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
}

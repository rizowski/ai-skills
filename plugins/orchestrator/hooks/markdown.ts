import type { Loaded } from '../types'
import type { MarkdownSource } from './config'
import type { RawTask } from './tasks'
import { asPriority, groupByStatus, isDoneStatus } from './tasks'

/** A heading: its text is the status of the tasks under it. */
const HEADING = /^#{1,6}\s+(.+?)\s*#*\s*$/
/** A task: a checkbox item that starts the line, with no indent. */
const TASK = /^[-*+]\s+\[([ xX])\]\s+(.*)$/
/** A tag in brackets at the start of a task's text: `[High]`, `[blocked]`. */
const LEAD_TAG = /^\[([^\]]+)\]\s*/

const readTags = (text: string, tags: string[] = []): { tags: string[]; title: string } => {
  const found = LEAD_TAG.exec(text)

  return found?.[1] === undefined
    ? { tags, title: text.trim() }
    : readTags(text.slice(found[0].length), [...tags, found[1].trim().toLowerCase()])
}

/**
 * Reads the tasks of a checklist file. The format is in
 * `skills/orchestrator/references/tracker.md`:
 *
 * - a heading names the status of the tasks under it (`## Doing`);
 * - a task is a `- [ ]` item with no indent, and `- [x]` is done;
 * - `[Urgent]`, `[High]`, `[Medium]`, `[Low]` and `[blocked]` at the start of
 *   its text are tags, in any order;
 * - indented lines are the task's notes, and every other line is ignored.
 *
 * A task above the first heading has no status.
 */
export const parseChecklist = (text: string): RawTask[] => {
  let status = ''

  return text.split('\n').flatMap((line, i) => {
    const heading = HEADING.exec(line)
    if (heading?.[1] !== undefined) {
      status = heading[1]

      return []
    }
    const task = TASK.exec(line.trimEnd())
    if (task?.[2] === undefined) return []
    const { tags, title } = readTags(task[2])
    if (title === '') return []

    return [
      {
        id: `line-${i + 1}`,
        title,
        priority: tags.map(asPriority).find(p => p !== null) ?? null,
        done: task[1] !== ' ' || isDoneStatus(status),
        isBlocked: tags.includes('blocked'),
        status,
      },
    ]
  })
}

/** Reads a file's text, or resolves undefined when the file does not exist. */
export type ReadIfExists = (path: string) => Promise<string | undefined>

/**
 * Reads the open tasks of a `markdown` source. `root` is the repository root.
 * A missing file is an empty list, not an error: the orchestrator makes the
 * file when it adds the first task.
 */
export const loadMarkdown = async (source: MarkdownSource, root: string, read: ReadIfExists): Promise<Loaded> => {
  const text = await read(`${root.replace(/\/+$/, '')}/${source.path.replace(/^\.\//, '')}`)
  const shown = source.statuses?.join(' or ')

  return {
    label: source.path,
    groups: groupByStatus(parseChecklist(text ?? ''), source.statuses),
    noun: shown === undefined ? 'open' : `in ${shown}`,
    emptyText: text === undefined ? `No ${source.path} yet.` : `No open task in ${source.path}.`,
    isAlwaysGrouped: false,
  }
}

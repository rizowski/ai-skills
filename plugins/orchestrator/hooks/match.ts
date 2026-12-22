import type { TaskRow } from '../types'

/** `owner/repo#7`, the id the GitHub source gives. */
const GITHUB_ID = /^[^\s/#]+\/([^\s/#]+)#(\d+)$/
/** The id of a task that has none of its own: its line in a `TASKS.md` or in a list tool's text. */
const LINE_ID = /^line-\d+$/
/** The fewest words a title or a description needs to name a task by containing the other. */
const MIN_WORDS = 3

const escape = (text: string) => text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')

/** Whether `text` holds `word` with none of `before` in front of it and no letter or digit after it. */
const holds = (text: string, word: string, before: string) => new RegExp(`(?<![${before}])${escape(word)}(?!\\w)`, 'i').test(text)

const plain = (text: string) => text.toLowerCase().replace(/\s+/g, ' ').trim()

const namesByTitle = (description: string, title: string) => {
  const [short = '', long = ''] = [plain(description), plain(title)].sort((a, b) => a.length - b.length)

  return short.split(' ').length >= MIN_WORDS && long.includes(short)
}

/**
 * Whether an agent's description names the task. `shown` is every task drawn
 * with it: a plain `#7` names a GitHub task only when no other one is number 7.
 */
export const namesTask = (description: string, task: TaskRow, shown: TaskRow[]) => {
  const github = GITHUB_ID.exec(task.id)
  if (github) {
    const [, repo = '', number = ''] = github
    const isOnly = !shown.some(other => other.id !== task.id && other.id.endsWith(`#${number}`))

    // `/` in front: the number or the name of another repository.
    return (
      holds(description, task.id, '\\w./-') ||
      holds(description, `${repo}#${number}`, '\\w./-') ||
      (isOnly && holds(description, `#${number}`, '\\w./-'))
    )
  }
  if (LINE_ID.test(task.id)) return namesByTitle(description, task.title)

  // `shop#1` is not part of `shop#12`.
  return holds(description, task.id, '\\w-')
}

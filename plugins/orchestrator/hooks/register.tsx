import { atom, read, update } from 'claude-code'
import type { AgentStatus, EngineInterface, Register, Timer } from 'claude-code'

import type { Loaded, OrchView, TaskRow } from '../types'
import { CONFIG_FILE, DEFAULT_SOURCES, parseConfig } from './config'
import type { Source } from './config'
import { isAbortError } from './cache'
import { GITHUB_LABEL, loadGithub } from './github'
import type { GithubCache } from './github'
import { isRecord } from './json'
import { loadMarkdown } from './markdown'
import { namesTask } from './match'
import type { TrackedQuestion } from '../types'
import { firstLine, MAX_QUESTIONS, notePrompt, noteReply, takePending, toEntry } from './questions'
import { refreshAfterCommand, startPrStatus } from './prstatus'
import { age, errorLine, readNeedsYou, readReady } from './state'
import { loadMcp } from './tasks'
import { GH_TIMEOUT_MS, truncate } from './util'
import {
  buildRows,
  countToolCall,
  duration,
  isActive,
  readThreshold,
  REDRAW_MS,
  rowText,
  trackAgents,
  WORKERS_COMMAND,
  WORKERS_PANE,
  WORKERS_TITLE,
} from './workers'

const PANE = 'orchestrator-tasks'
const COMMAND = 'orchestrator-tasks'
const TITLE = 'Orchestrator tasks'
const REFRESH_MS = 2 * 60 * 1000
/** How often the pane is redrawn, so an agent's run time stays current. Reads stay one per REFRESH_MS. */
const TICK_MS = 30 * 1000
/** The statuses of a task that is being worked on now. */
const WORKING = /^(doing|in progress)$/i
/** The agent states that are work now: an `idle` teammate rests between turns until a message wakes it. */
const BUSY = new Set<AgentStatus>(['pending', 'running', 'waiting'])
/** The words before a ledger question. */
const NEEDS_YOU = 'Needs you: '
/** The most a draw waits for a refresh. The engine skips a `ui.render` hook held past 30 s, and a refresh runs several `gh` steps in turn. */
const DRAW_BUDGET_MS = 20000
/** What the pane says when its own drawing failed. */
const DRAW_ERROR = 'The task list could not be drawn. It will try again at the next refresh.'
/** Every MCP tool: a hook below keeps the calls to a configured tracker's server. */
const MCP_TOOL = /^mcp__/
/** The tools that write a file: a write to the checklist file refreshes the pane. */
const FILE_WRITE_TOOLS = ['Write', 'Edit', 'NotebookEdit'] as const
/** A `gh` command that changes an issue or its place on a Project. */
const GH_WRITE = /\bgh\s+(?:project\s+item-(?:add|edit|delete|archive)|issue\s+(?:create|edit|close|reopen))\b/

/** A `gh` command that changes a pull request. */
const PR_WRITE = /\bgh\s+pr\s+(?:create|edit|ready|merge|close|reopen)\b/
/** A command that writes with one of the plugin's scripts. */
const SCRIPT_WRITE = /\b(?:pr_ready\.py["']?\s+(?:reviewed|hold|rework)|ledger\.py["']?\s+(?:add|resolve))\b/

const EMPTY: OrchView = { loaded: null, error: null, ready: [], needsYou: [], isPrsFailed: false, isLedgerFailed: false }
const view = atom({ plugin: 'orchestrator', key: 'view' } as const, EMPTY, { shape: 'view-4' })
const NO_QUESTIONS: TrackedQuestion[] = []
/** The questions the person asked and their answers, newest last, until dismissed. */
const questions = atom({ plugin: 'orchestrator', key: 'questions' } as const, NO_QUESTIONS, { shape: 'questions-1' })

const toggle = ($: EngineInterface, id: string) =>
  update($, questions, list => list.map(q => (q.id === id ? { ...q, isOpen: !q.isOpen } : q)))

const dismiss = ($: EngineInterface, id: string) => update($, questions, list => list.filter(q => q.id !== id))

type Failure = { source: string; error: string; shape: Record<string, unknown> | null }

/**
 * Where the failures of a refresh are written: a fixed folder under the
 * user's `~/.claude`, the same for every session and every install.
 */
export const diagnosticsPath = (home: string) =>
  `${home.replace(/\/+$/, '')}/.claude/dev-mods/orchestrator-tasks-diagnostics/last-parse-failure.json`

/**
 * Writes the failures of one refresh to the diagnostics file and the debug
 * log. Side effects: one file write (skipped when HOME is unset) and one
 * debug-log line; never throws.
 */
const recordFailures = async ($: EngineInterface, at: number, failures: Failure[]) => {
  const report = { at: new Date(at).toISOString(), failures }
  try {
    $.ui.log(`orchestrator-tasks failure: ${JSON.stringify(report)}`, { to: 'debug' })
  } catch {
    // The debug log is best effort.
  }
  try {
    const home = await $.env.get('HOME')
    if (home) await $.fs.write(diagnosticsPath(home), `${JSON.stringify(report, null, 2)}\n`)
  } catch {
    // The file is best effort; the pane line still carries the summary.
  }
}

const labelOf = (source: Source) =>
  source.type === 'github' ? GITHUB_LABEL : source.type === 'markdown' ? source.path : source.server

/** A server's name as it appears in its tools' names: `claude.ai Gmail` is `claude_ai_Gmail`. */
const toolPrefixOf = (server: string) => `mcp__${server.replace(/[^A-Za-z0-9_-]/g, '_')}__`

/** The sources of the last read, so a write hook can tell a tracker write from any other. */
let lastSources: { sources: Source[]; root: string } | undefined

/** Whether an MCP tool call goes to a configured tracker, other than its list tool. */
const isTrackerWrite = (tool: string) =>
  (lastSources?.sources ?? []).some(
    s => s.type === 'mcp' && tool.startsWith(toolPrefixOf(s.server)) && tool !== `${toolPrefixOf(s.server)}${s.tool}`,
  )

const normalize = (path: string) => path.replace(/\/+/g, '/').replace(/\/\.\//g, '/')

/** Whether a file path is a configured checklist file. */
const isChecklist = (path: string) =>
  lastSources !== undefined &&
  lastSources.sources.some(
    s => s.type === 'markdown' && normalize(path) === normalize(`${lastSources?.root ?? ''}/${s.path}`),
  )

/**
 * Reads the project's sources and its origin remote. The sources come from
 * the config file at the repository root (the session's folder outside a
 * repository), or the defaults when the project has no such file. Throws when
 * the file exists and cannot be read as a config.
 */
const readProject = async ($: EngineInterface) => {
  const repo = await $.session.repo()
  const root = repo?.root ?? (await $.session.cwd())
  const path = `${root.replace(/\/+$/, '')}/${CONFIG_FILE}`
  const remote = repo?.remote ?? null
  if (!(await $.fs.exists(path))) return { sources: DEFAULT_SOURCES, remote, root }
  try {
    return { sources: parseConfig(await $.fs.read(path)), remote, root }
  } catch (err) {
    throw new Error(`Could not read ${CONFIG_FILE} (${err instanceof Error ? err.message : 'unknown error'}).`)
  }
}

/**
 * Where the shared GitHub read is cached: a fixed folder under the user's
 * `~/.claude`, the same for every session. Without HOME there is no cache.
 */
export const cacheDir = (home: string) => `${home.replace(/\/+$/, '')}/.claude/dev-mods/orchestrator-tasks-cache`

const githubCache = async ($: EngineInterface, now: number): Promise<GithubCache | undefined> => {
  try {
    const home = await $.env.get('HOME')

    return home ? { dir: cacheDir(home), now, isForced: isReadForced, run: argv => $.process.run(argv, { timeoutMs: GH_TIMEOUT_MS }) } : undefined
  } catch {
    return undefined
  }
}

type Project = { remote: string | null; root: string }

const loadSource = async ($: EngineInterface, source: Source, project: Project, now: number): Promise<Loaded> => {
  if (source.type === 'github') return loadGithub(source, project.remote, argv => $.process.run(argv, { timeoutMs: GH_TIMEOUT_MS }), await githubCache($, now))
  if (source.type === 'markdown') {
    return loadMarkdown(source, project.root, async path => ((await $.fs.exists(path)) ? $.fs.read(path) : undefined))
  }

  return loadMcp(
    source,
    (server, tool, args) => $.mcp.call(server, tool, args),
    path => $.fs.read(path),
  )
}

/**
 * Tries the sources in order and resolves the first that reads, with the
 * failures of the ones before it. `loaded` is undefined when every source failed.
 */
const loadFirst = async ($: EngineInterface, sources: Source[], project: Project, now: number) => {
  const failures: Failure[] = []
  for (const source of sources) {
    try {
      // The order is the fallback order, so each source waits for the one before it.
      return { loaded: await loadSource($, source, project, now), failures }
    } catch (err) {
      failures.push({
        source: labelOf(source),
        error: err instanceof Error && err.message ? err.message : 'the call failed',
        shape: isRecord(err) && isRecord(err.shape) ? err.shape : null,
      })
    }
  }

  return { loaded: undefined, failures }
}

/**
 * Reads the tasks from the project's first working source. Resolves `loaded`
 * when a source read, or `error` with one line for the pane when none did or
 * the config file has a mistake. Records the failures (see recordFailures).
 */
const readTasks = async (
  $: EngineInterface,
  now: number,
): Promise<{ loaded?: Loaded; error: string | null; isAborted?: boolean }> => {
  try {
    const { sources, remote, root } = await readProject($)
    lastSources = { sources, root }
    const { loaded, failures } = await loadFirst($, sources, { remote, root }, now)
    if (!loaded || failures.some(f => f.shape !== null)) await recordFailures($, now, failures)
    if (loaded) return { loaded, error: null }

    // Every source was cut short by the engine: GitHub said nothing, so this is no failure to show.
    if (failures.length > 0 && failures.every(f => isAbortError(f.error))) return { error: null, isAborted: true }

    return { error: `Could not read tasks (${failures.map(f => `${f.source}: ${f.error}`).join('; ')}). Retrying in 2 min.` }
  } catch (err) {
    return { error: `${err instanceof Error ? err.message : 'The refresh failed.'} Retrying in 2 min.` }
  }
}

/**
 * Reads `parts` (the tasks and the ledger's questions, the ready PRs, or all of
 * them) once, and puts each in the pane's view as it arrives, so a slow one holds no
 * other back. Never throws: a part that cannot be read keeps its last good list
 * and sets its error line. Resolves true when the engine cut a read short (the
 * `$` it ran on lost its dispatch): that part of the view is left as it was, and
 * the caller may read again on a live `$`.
 */
const refreshOnce = async ($: EngineInterface, isDrawing: boolean, parts: Parts): Promise<boolean> => {
  let isCut = false
  try {
    const now = await $.clock.now()
    // The period is the tasks': a read of the PRs alone does not move it.
    if (parts !== 'prs') lastReadAt = now
    isPrsOwed = parts === 'local' || isDrawing
    // Taken while the `$` is surely live: a part that arrives late needs no other call to be drawn.
    if (isDrawing) drawn ??= await read($, view)
    // One write at a time, so a later part never starts from a view that lacks an earlier one.
    let written = Promise.resolve()
    const show = (part: Partial<OrchView>) => {
      written = written.then(async () => {
        // The engine refuses a state write while a `ui.render` hook draws: keep the view here, for this draw and the next.
        if (isDrawing) {
          drawn = { ...(drawn ?? EMPTY), ...part }

          return
        }
        // What a draw read is newer than the stored view.
        const held = drawn
        drawn = undefined
        try {
          await update($, view, prev => ({ ...(held ?? prev ?? EMPTY), ...part }))
        } catch {
          // The view could not be written; the next tick tries again.
          drawn = held
        }
      })

      return written
    }
    const cut = () => {
      isCut = true
    }
    let tasks: Promise<void> | undefined
    let ledger: Promise<void> | undefined
    if (parts !== 'prs') {
      tasks = readTasks($, now).then(({ loaded, error, isAborted }) =>
        isAborted ? cut() : show(loaded ? { loaded, error: null } : { error }),
      )
      ledger = readNeedsYou($).then(
        needsYou => show(needsYou ? { needsYou, isLedgerFailed: false } : { isLedgerFailed: true }),
        cut,
      )
    }
    let prs: Promise<void> | undefined
    if (parts !== 'local') {
      const isLive = isStateStale
      isStateStale = false
      // A live read that did not work is still owed.
      const owe = () => {
        isStateStale ||= isLive
      }
      prs = readReady($, isLive).then(
        ready => {
          isPrsOwed = false
          if (!ready) owe()

          return show(ready ? { ready, isPrsFailed: false } : { isPrsFailed: true })
        },
        () => {
          isPrsOwed = true
          owe()
          cut()
        },
      )
    }
    await Promise.all([tasks, ledger, prs])
  } catch {
    // The view could not be read; the next tick tries again.
  }

  return isCut
}

/** What one read covers. session.start reads `local`: GitHub may be slow, and the session waits for that hook. */
type Parts = 'all' | 'local' | 'prs'

/** The view a read made while a draw held it (a draw may not write state); a later state write replaces it. */
let drawn: OrchView | undefined

/** The read in progress; it resolves true when its last read was cut short. */
let running: Promise<boolean> | undefined
/** What the read in progress covers. */
let runningParts: Parts = 'all'
/**
 * Set when a draw has to see to the PRs before the next period: a read left them out, was cut short,
 * or is a draw's own, which a newer draw cuts. That newer draw waits for it, to read again if so.
 */
let isPrsOwed = false
let isStale = false
/** Set by a refresh that follows a write: the shared GitHub read may be reused only if it is under 30 seconds old. */
let isForced = false
/** The value of `isForced` that the read in progress started with. */
let isReadForced = false
/** Set by a write to the PRs or the ledger: the next read skips the saved PR rows. */
let isStateStale = false

/** Prunes the worker maps from the agent list, for when the Workers pane is not drawn. */
const pruneWorkers = async ($: EngineInterface) => trackAgents(await $.agent.list(), await $.clock.now())

/**
 * Refreshes the pane. One read runs at a time: a call during a read asks for
 * one more read after it, so a burst of task writes costs two reads, and the
 * last read always starts after the last write. Never throws.
 *
 * A read runs on the `$` of the call that started it, and the engine cuts a
 * `$` call short when its dispatch ends. A caller that joins a read cut short
 * therefore reads again on its own `$`, once, so it never ends with a doomed
 * answer.
 *
 * A caller that wants more than the read in progress covers does not ask it to
 * run again: it waits, then reads on its own `$`. A `prs` caller is a draw that
 * only wants the PRs in flight: it waits, and reads them itself if they are cut.
 */
const refresh = async ($: EngineInterface, isAfterWrite = false, canRetry = true, isDrawing = false, parts: Parts = 'all'): Promise<void> => {
  if (isAfterWrite) isForced = true
  if (running) {
    const isCovered = runningParts === 'all' || runningParts === parts
    // A draw that only wants the PRs in flight asks for no other read.
    if (isCovered && parts !== 'prs') isStale = true
    const isAborted = await running
    if (!isCovered) await refresh($, isAfterWrite, canRetry, isDrawing, parts)
    else if (isAborted && canRetry) await refresh($, isAfterWrite, false, isDrawing, parts)

    return
  }
  runningParts = parts
  const own = (async () => {
    let isAborted = false
    do {
      isStale = false
      isReadForced = isForced
      isForced = false
      isAborted = await refreshOnce($, isDrawing, parts)
    } while (isStale && !isAborted)

    return isAborted
  })().finally(() => {
    running = undefined
  })
  running = own
  await own
}

/**
 * Starts a refresh that a hook must not hold up (a tool call's result, say).
 * It runs from a timer, so no read is in flight when the hook's dispatch ends.
 */
const refreshLater = ($: EngineInterface, isAfterWrite: boolean) => {
  try {
    $.clock.after(0, () => void refresh($, isAfterWrite))
  } catch {
    // Without a timer the next tick refreshes.
  }
}

/**
 * When the last read began. A timer callback gets no `$`, and the `$` of session.start
 * dies with that dispatch, so the timer reads nothing itself: it only redraws the
 * pane (`$.ui.invalidate`). The pane's `ui.render` hook is given a live `$`, and it
 * starts the read when this says a period has passed.
 */
let lastReadAt = Number.NEGATIVE_INFINITY

let tick: Timer | undefined
let workersTick: Timer | undefined

export const register: Register = (on, options) => {
  // The worker pane and the PR status line are off until turned on in the plugin options.
  const isWorkerPane = options.workerPane === true
  const isPrStatus = options.prStatusLine === true
  const threshold = readThreshold(options.toolThreshold)

  on('session.start', async ($, e, next) => {
    await $.command.register({
      name: COMMAND,
      description: 'Show current work, pull requests ready to merge and questions in a pane',
    })
    tick?.cancel()
    try {
      tick = $.clock.every(TICK_MS, () => $.ui.invalidate('ui.render'))
    } catch {
      tick = undefined
    }
    void $.ui.open({ id: PANE, title: TITLE }).catch(() => undefined)
    // Awaited: a read left running when this hook returns is cut short with the dispatch. The PRs
    // are left to the first draw, so the session never waits for GitHub here.
    await refresh($, false, true, false, 'local')
    if (isWorkerPane) {
      try {
        await $.command.register({ name: WORKERS_COMMAND, description: "Show this session's subagents in a pane" })
        workersTick?.cancel()
        workersTick = $.clock.every(REDRAW_MS, () => $.ui.invalidate('ui.render'))
        void $.ui.open({ id: WORKERS_PANE, title: WORKERS_TITLE }).catch(() => undefined)
      } catch {
        workersTick = undefined
      }
    }
    if (isPrStatus) startPrStatus($)

    return next(e)
  })

  on('command.run', { command: COMMAND }, async $ => {
    await $.ui.open({ id: PANE, title: TITLE })
    isStateStale = true
    await refresh($, true)

    return { text: 'Orchestrator tasks pane opened and refreshed.' }
  })

  on('tool.call', { tool: MCP_TOOL }, async ($, e, next) => {
    const result = await next(e)
    if (isTrackerWrite(e.tool)) refreshLater($, true)

    return result
  }).catch(($, e, next) => next(e))

  on('tool.call', { tool: FILE_WRITE_TOOLS }, async ($, e, next) => {
    const result = await next(e)
    const path = 'file_path' in e ? e.file_path : 'notebook_path' in e ? e.notebook_path : undefined
    if (typeof path === 'string' && isChecklist(path)) refreshLater($, true)

    return result
  }).catch(($, e, next) => next(e))

  on('tool.call', { tool: 'Bash' }, async ($, e, next) => {
    const result = await next(e)
    if (typeof e.command === 'string') {
      const isTaskWrite = GH_WRITE.test(e.command)
      const isStateWrite = e.agentId === undefined && (PR_WRITE.test(e.command) || SCRIPT_WRITE.test(e.command))
      if (isStateWrite) isStateStale = true
      if (isTaskWrite || isStateWrite) refreshLater($, isTaskWrite)
    }
    if (isPrStatus) void refreshAfterCommand($, e.command, e.agentId).catch(() => undefined)

    return result
  }).catch(($, e, next) => next(e))

  on('tool.call', async ($, e, next) => {
    if (isWorkerPane && typeof e.agentId === 'string') {
      // The pane may never be drawn: a newly counted agent prunes the worker maps too.
      if (countToolCall(e.agentId)) void pruneWorkers($).catch(() => undefined)
    }

    return next(e)
  }).catch(($, e, next) => next(e))

  on('command.run', { command: WORKERS_COMMAND }, async $ => {
    await $.ui.open({ id: WORKERS_PANE, title: WORKERS_TITLE })

    return { text: 'Workers pane opened.' }
  })

  on('ui.render', { component: 'Pane', requestId: WORKERS_PANE }, async ($, e) => {
    const { Box, Text } = $.ui.resolve(e)
    const rows = buildRows(await $.agent.list().catch(() => []), await $.clock.now(), threshold)
    const width = Math.max(20, e.props.bodyColumns ?? 40)
    const activeCount = rows.filter(r => isActive({ status: r.state as AgentStatus })).length

    return (
      <Box flexDirection="column">
        <Text dimColor>{`${activeCount} active · ${rows.length} shown · warn over ${threshold} tools`}</Text>
        {rows.length === 0 && <Text dimColor>No subagents in the last hour.</Text>}
        {rows.map(r => (
          <Text color={r.isWarning ? 'warning' : undefined} dimColor={!isActive({ status: r.state as AgentStatus })}>
            {rowText(r, threshold).slice(0, width)}
          </Text>
        ))}
        <Text dimColor>Tool counts start when the mod loads.</Text>
      </Box>
    )
  })

  on('prompt.submit', async ($, e, next) => {
    try {
      notePrompt($, e)
    } catch {
      // Tracking questions is best effort and never holds a prompt back.
    }

    return next(e)
  })

  // A question dialog writes the ledger through hooks/question_ledger.py, a command hook of this
  // plugin. The engine runs command hooks beneath hooks modules, so `next` has waited for it.
  on('classic.PostToolUse', { tool_name: 'AskUserQuestion' }, async ($, e, next) => {
    const result = await next(e)
    if (e.agent_id === undefined) refreshLater($, false)

    return result
  }).catch(($, e, next) => next(e))

  on('classic.PostToolUseFailure', { tool_name: 'AskUserQuestion' }, async ($, e, next) => {
    const result = await next(e)
    if (e.agent_id === undefined) refreshLater($, false)

    return result
  }).catch(($, e, next) => next(e))

  on('turn.complete', async ($, e, next) => {
    // Taken before any await, so the next prompt cannot replace it.
    const taken = e.agentId === undefined ? takePending() : undefined
    if (e.agentId === undefined && e.reason === 'answer' && e.answer.trim() !== '') noteReply(e.answer)
    const result = await next(e)
    if (taken === undefined) return result
    void (async () => {
      const entry = await toEntry(taken, e.answer, e.reason === 'answer', e.turnId, await $.clock.now())
      if (entry === undefined) return
      await update($, questions, list => [...list.filter(q => q.id !== entry.id), entry].slice(-MAX_QUESTIONS))
      await $.ui.open({ id: PANE, title: TITLE })
    })().catch(() => undefined)

    return result
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Button, Link, Markdown, Text } = $.ui.resolve(e)
    // Awaited, so a read that ends in time is drawn. Past DRAW_BUDGET_MS the draw shows what is stored; the read is
    // cut short with this dispatch, sets no back-off, and the next draw (or a caller that joined it) reads again.
    const isDue = (await $.clock.now()) - lastReadAt >= REFRESH_MS * 0.9
    if (isDue || isPrsOwed) {
      let timer: { cancel: () => void } | undefined
      const budget = new Promise<void>(resolve => {
        timer = $.clock.after(DRAW_BUDGET_MS, resolve)
      })
      try {
        await Promise.race([refresh($, false, true, true, isDue ? 'all' : 'prs'), budget])
      } finally {
        timer?.cancel()
      }
    }
    const { loaded, error, ready, needsYou, isPrsFailed, isLedgerFailed } = drawn ?? (await read($, view))
    const scriptError = errorLine(isPrsFailed, isLedgerFailed)
    const asked = [...(await read($, questions))].reverse()
    const width = Math.max(12, e.props.bodyColumns ?? 40)
    const now = await $.clock.now()
    const working = (loaded?.groups ?? []).filter(g => WORKING.test(g.id)).flatMap(g => g.tasks)
    const agents = (await $.agent.list().catch(() => [])).filter(a => BUSY.has(a.status))
    const agentsOn = (task: TaskRow) => agents.filter(a => namesTask(a.description, task, working))
    // An agent on no task is work too; one that another agent started is part of that one's.
    const others = agents.filter(a => a.parentId === undefined && !working.some(t => namesTask(a.description, t, working)))
    const isWorking = working.length > 0 || others.length > 0
    const isEmpty = !isWorking && ready.length === 0 && needsYou.length === 0 && asked.length === 0
    // Before the first read of the tasks there is nothing to say yet, and a failed one says so itself.
    const quiet = loaded ? (isEmpty ? 'Nothing in progress.' : null) : error === null ? 'Loading…' : null
    const agentLine = (description: string, type: string, startTime: number) => {
      const tail = ` · ${type} · ${duration(now - startTime)}`

      return `${truncate(description.replace(/\s+/g, ' ').trim(), width - tail.length)}${tail}`
    }
    const needsLine = (text: string, created: number) => {
      const tail = ` (${age(now - created)})`

      return `${NEEDS_YOU}${truncate(firstLine(text), width - NEEDS_YOU.length - tail.length)}${tail}`
    }

    return (
      <Box flexDirection="column">
        {error !== null && <Text color="warning">{error}</Text>}
        {scriptError !== null && <Text color="warning">{truncate(scriptError, width)}</Text>}
        {quiet !== null && <Text dimColor>{quiet}</Text>}
        {isWorking && (
          <Box flexDirection="column">
            <Text bold>WORKING ON</Text>
            {working.map(task => (
              <Box flexDirection="column">
                <Text>
                  <Text color={task.tone}>{task.tag}</Text> {task.isBlocked ? '⊘ ' : ''}
                  {truncate(task.title, width - task.tag.length - 1 - (task.isBlocked ? 2 : 0))}
                </Text>
                {agentsOn(task).map(a => (
                  <Text dimColor>{truncate(`  ${a.type} · ${duration(now - a.startTime)}`, width)}</Text>
                ))}
              </Box>
            ))}
            {others.map(a => (
              <Text key={`agent-${a.id}`}>{agentLine(a.description, a.type, a.startTime)}</Text>
            ))}
          </Box>
        )}
        {ready.length > 0 && (
          <Box flexDirection="column" marginTop={isWorking ? 1 : 0}>
            <Text bold>READY TO MERGE</Text>
            {ready.map(pr => (
              <Text key={`pr-${pr.number}`}>
                <Link href={pr.url}>{truncate(`#${pr.number} ${pr.title.replace(/\s+/g, ' ')}`, width)}</Link>
              </Text>
            ))}
          </Box>
        )}
        {(needsYou.length > 0 || asked.length > 0) && (
          <Box flexDirection="column" marginTop={isWorking || ready.length > 0 ? 1 : 0}>
            <Text bold>QUESTIONS</Text>
            {needsYou.map(q => (
              <Text key={`ask-${q.id}`}>{needsLine(q.text, q.created)}</Text>
            ))}
            {asked.map(q => (
              <Box key={`q-${q.id}`} flexDirection="column">
                <Box flexDirection="row">
                  <Button key={`toggle-${q.id}`} plain onPress={() => toggle($, q.id)}>
                    {`${q.isOpen ? '▾' : '▸'} ${truncate(firstLine(q.question), width - 8)}`}
                  </Button>
                  <Text> </Text>
                  <Button key={`dismiss-${q.id}`} label="✕" onPress={() => dismiss($, q.id)} />
                </Box>
                {q.isOpen && (
                  <Box flexDirection="column" paddingLeft={2}>
                    <Markdown key={`answer-${q.id}`} text={q.answer} />
                  </Box>
                )}
              </Box>
            ))}
          </Box>
        )}
      </Box>
    )
  }).catch(($, e) => {
    // A throw or a refused tree would leave the pane blank; this always draws a header and the reason.
    const { Box, Text } = $.ui.resolve(e)

    return (
      <Box flexDirection="column">
        <Text dimColor>{TITLE}</Text>
        <Text color="warning">{DRAW_ERROR}</Text>
      </Box>
    )
  })
}

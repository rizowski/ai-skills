import { atom, read, update } from 'claude-code'
import type { AgentStatus, EngineInterface, Register, Timer } from 'claude-code'

import type { Loaded, OrchView } from '../types'
import { CONFIG_FILE, DEFAULT_SOURCES, parseConfig } from './config'
import type { Source } from './config'
import { isAbortError } from './cache'
import { GITHUB_LABEL, loadGithub } from './github'
import type { GithubCache } from './github'
import { isRecord } from './json'
import { loadMarkdown } from './markdown'
import type { TrackedQuestion } from '../types'
import { firstLine, MAX_QUESTIONS, notePrompt, takePending, toEntry } from './questions'
import { refreshAfterCommand, startPrStatus } from './prstatus'
import { EMPTY_TEXT, ERROR_TEXT, lineText, readLabel, refresh as refreshReview, refreshReviewAfterCommand, REVIEW_COMMAND, REVIEW_PANE, REVIEW_TITLE, startReview, view as reviewView } from './review'
import { clockTime, loadMcp, truncate } from './tasks'
import {
  buildRows,
  countToolCall,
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
/** The longest one `gh` or shell call may run. A timeout is a failed read (it backs off); only the engine's own abort is not. */
const GH_TIMEOUT_MS = 20000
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

const EMPTY: OrchView = { loaded: null, refreshedAt: null, error: null }
const view = atom({ plugin: 'orchestrator', key: 'view' } as const, EMPTY, { shape: 'view-2' })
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
 * Reads the tasks once and writes the pane's view. Never throws: when no
 * source reads, it keeps the last good list and sets `error`. Resolves true
 * when the engine cut the read short (the `$` it ran on lost its dispatch):
 * the view is left as it was, and the caller may read again on a live `$`.
 */
const refreshOnce = async ($: EngineInterface, isDrawing: boolean): Promise<boolean> => {
  try {
    const now = await $.clock.now()
    lastReadAt = now
    const { loaded, error, isAborted } = await readTasks($, now)
    if (isAborted) return true
    const next = (prev: OrchView | undefined): OrchView =>
      loaded ? { loaded, refreshedAt: now, error: null } : { ...(prev ?? EMPTY), error }
    if (isDrawing) {
      // The engine refuses a state write while a `ui.render` hook draws: keep the view here, for this draw and the next.
      drawn = next(drawn ?? (await read($, view)))
    } else {
      drawn = undefined
      await update($, view, next)
    }
  } catch {
    // The view could not be written either; the next tick tries again.
  }

  return false
}

/** The view a read made while a draw held it (a draw may not write state); a later state write replaces it. */
let drawn: OrchView | undefined

/** The read in progress; it resolves true when its last read was cut short. */
let running: Promise<boolean> | undefined
let isStale = false
/** Set by a refresh that follows a write: the shared GitHub read may be reused only if it is under 30 seconds old. */
let isForced = false
/** The value of `isForced` that the read in progress started with. */
let isReadForced = false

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
 */
const refresh = async ($: EngineInterface, isAfterWrite = false, canRetry = true, isDrawing = false): Promise<void> => {
  if (isAfterWrite) isForced = true
  if (running) {
    isStale = true
    const isAborted = await running
    if (isAborted && canRetry) await refresh($, isAfterWrite, false, isDrawing)

    return
  }
  const own = (async () => {
    let isAborted = false
    do {
      isStale = false
      isReadForced = isForced
      isForced = false
      isAborted = await refreshOnce($, isDrawing)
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
  const isReviewPane = options.reviewPane === true
  const reviewLabel = readLabel(options.reviewLabel)
  const threshold = readThreshold(options.toolThreshold)

  on('session.start', async ($, e, next) => {
    await $.command.register({
      name: COMMAND,
      description: "Show the orchestrator's tasks from the project's tracker in a pane",
    })
    tick?.cancel()
    try {
      tick = $.clock.every(REFRESH_MS, () => $.ui.invalidate('ui.render'))
    } catch {
      tick = undefined
    }
    void $.ui.open({ id: PANE, title: TITLE }).catch(() => undefined)
    // Awaited: a read left running when this hook returns is cut short with the dispatch.
    await refresh($)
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
    if (isReviewPane) {
      try {
        await $.command.register({ name: REVIEW_COMMAND, description: 'Show the pull requests that are ready for your review in a pane' })
        startReview($, reviewLabel)
        void $.ui.open({ id: REVIEW_PANE, title: REVIEW_TITLE }).catch(() => undefined)
      } catch {
        // The pane is optional: a failure here never stops the session.
      }
    }

    return next(e)
  })

  on('command.run', { command: COMMAND }, async $ => {
    await $.ui.open({ id: PANE, title: TITLE })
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
    if (typeof e.command === 'string' && GH_WRITE.test(e.command)) refreshLater($, true)
    if (isPrStatus) void refreshAfterCommand($, e.command, e.agentId).catch(() => undefined)
    if (isReviewPane) void refreshReviewAfterCommand($, e.command, e.agentId).catch(() => undefined)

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

  on('command.run', { command: REVIEW_COMMAND }, async $ => {
    await $.ui.open({ id: REVIEW_PANE, title: REVIEW_TITLE })
    void refreshReview($)

    return { text: 'Ready for review pane opened.' }
  })

  on('ui.render', { component: 'Pane', requestId: REVIEW_PANE }, async ($, e) => {
    const { Box, Text, Link } = $.ui.resolve(e)
    const width = Math.max(20, e.props.bodyColumns ?? 40)
    const { prs, failed } = reviewView

    return (
      <Box flexDirection="column">
        {failed && <Text color="warning">{ERROR_TEXT}</Text>}
        {prs?.length === 0 && !failed && <Text dimColor>{EMPTY_TEXT}</Text>}
        {prs?.map(pr => (
          <Text>
            <Link href={pr.url}>{lineText(pr, width)}</Link>
          </Text>
        ))}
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

  on('turn.complete', async ($, e, next) => {
    // Taken before any await, so the next prompt cannot replace it.
    const taken = e.agentId === undefined ? takePending() : undefined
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
    const { Box, Button, Markdown, Text } = $.ui.resolve(e)
    // Awaited, so a read that ends in time is drawn. Past DRAW_BUDGET_MS the draw shows what is stored; the read is
    // cut short with this dispatch, sets no back-off, and the next draw (or a caller that joined it) reads again.
    if ((await $.clock.now()) - lastReadAt >= REFRESH_MS * 0.9) {
      let timer: { cancel: () => void } | undefined
      const budget = new Promise<void>(resolve => {
        timer = $.clock.after(DRAW_BUDGET_MS, resolve)
      })
      try {
        await Promise.race([refresh($, false, true, true), budget])
      } finally {
        timer?.cancel()
      }
    }
    const { loaded, refreshedAt, error } = drawn ?? (await read($, view))
    const asked = [...(await read($, questions))].reverse()
    const width = Math.max(12, e.props.bodyColumns ?? 40)
    const groups = loaded?.groups ?? []
    const count = groups.reduce((sum, g) => sum + g.tasks.length, 0)
    const isGrouped = groups.length > 1 || loaded?.isAlwaysGrouped === true
    const header = loaded
      ? `${count} ${loaded.noun} · ${loaded.label}${refreshedAt === null ? '' : ` · refreshed ${clockTime(refreshedAt)}`}`
      : 'Loading…'

    return (
      <Box flexDirection="column">
        <Text dimColor>{truncate(header, width)}</Text>
        {error !== null && <Text color="warning">{error}</Text>}
        {loaded && groups.length === 0 && <Text dimColor>{truncate(loaded.emptyText, width)}</Text>}
        {groups.map(group => (
          <Box flexDirection="column">
            {isGrouped && <Text bold>{truncate(group.title, width)}</Text>}
            {group.tasks.length === 0 && <Text dimColor>No open tasks.</Text>}
            {group.tasks.map(task => (
              <Text>
                <Text color={task.tone}>{task.tag}</Text> {task.isBlocked ? '⊘ ' : ''}
                {truncate(task.title, width - task.tag.length - 1 - (task.isBlocked ? 2 : 0))}
              </Text>
            ))}
          </Box>
        ))}
        {asked.length > 0 && (
          <Box flexDirection="column" marginTop={1}>
            <Text dimColor>{`── Questions (${asked.length}) ${'─'.repeat(width)}`.slice(0, width)}</Text>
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

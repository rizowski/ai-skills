import { expect, mock, test } from 'claude-code/testing'
import type { TestBody } from 'claude-code/testing'

import { isQuestionText } from './questions'

const NOW = Date.UTC(2026, 10, 16, 12, 0)
const PANE = {
  plugin: 'orchestrator',
  component: 'Pane',
  requestId: 'orchestrator-tasks',
  props: { title: 'Orchestrator tasks', isFocused: false, bodyColumns: 60, placement: 'dock', scroll: { offset: 0, bodyRows: 30 }, view: {} },
} as const

const DOING = { id: 'shop#1', title: 'Fix the probe', status: 'doing' }
const REVIEW = { id: 'shop#2', title: 'Read the rollout', status: 'review' }
const TODO = { id: 'shop#3', title: 'Move the zone', status: 'todo' }

const row = (number: number, over: Record<string, unknown> = {}) => ({
  number,
  title: `PR ${number}`,
  url: `https://github.com/acme/shop/pull/${number}`,
  blocker: 'ready',
  since: 0,
  risk: null,
  draft: false,
  ...over,
})
const DRAFT_476 = row(476, { draft: true })
const READY_625 = row(625, { title: 'Ship the isolation switch' })

const question = (id: string, text: string, ageMinutes: number, kind = 'question') => ({
  id,
  kind,
  text,
  status: 'open',
  created: NOW / 1000 - ageMinutes * 60,
})
const Q1 = question('Q-1', 'isolation: per tenant or per site?', 180)

type World = {
  tasks?: unknown[]
  prs?: unknown[]
  open?: unknown[]
  /** `prs` or `ledger`: that script exits 1. */
  failing?: string[]
  /** `timeout`: the PR script hangs until `timeOut` is called, as at its limit. `forever`: it never ends. */
  hung?: 'timeout' | 'forever'
  timeOut?: () => void
  /** How many PR reads the engine cuts short. */
  cuts?: number
  /** While true, an MCP call gets no answer until `answerLate`. */
  isMcpHung?: boolean
  /** Answers the last hung MCP call with these tasks. */
  answerLate?: (tasks: unknown[]) => void
  /** While true, a PR read waits for `release`. */
  isHeld?: boolean
  release?: () => void
  /** The `timeoutMs` of each call of the PR script. */
  limits?: (number | undefined)[]
  /** What stands for the plugin's `question_ledger.py` hook on AskUserQuestion. */
  onAnswer?: () => Promise<void>
  /** The script calls are refused, as with no python3. */
  isNoPython?: boolean
  agents?: { id: string; description: string; type: string; status: string; startTime: number; parentId?: string }[]
  remote?: string | null
  label?: string
  calls: string[][]
  classified: string[]
}

const world = (over: Partial<World> = {}): World => ({ calls: [], classified: [], ...over })

const done = (stdout: string, exitCode = 0, stderr = '') => ({
  value: { exitCode, stdout, stderr, isStdoutTruncated: false, isStderrTruncated: false },
})

/** Begins a session without waiting for session.start: `started` resolves when it returns. */
const begin = async ($: Parameters<TestBody>[0], on: Parameters<TestBody>[1], w: World) => {
  const commands: string[] = []
  on('command.register', (_, e) => {
    commands.push(e.name)

    return { value: { command: e.name } }
  })
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  on('session.repo', () => ({
    value: { root: '/repo', remote: w.remote === undefined ? 'git@github.com:acme/shop.git' : w.remote, internal: false, name: 'acme/shop' },
  }))
  on('fs.exists', (_, e) => ({ value: e.path === '/repo/.claude/orchestrator-tasks.json' }))
  on('fs.read', () => ({ value: JSON.stringify({ sources: [{ type: 'mcp', server: 'kanzo', tool: 'list_tasks' }] }) }))
  const listed = (tasks: unknown[]) => ({ value: { content: [{ type: 'text' as const, text: JSON.stringify({ tasks }) }], isError: false } })
  on('mcp.call', () => {
    if (!w.isMcpHung) return listed(w.tasks ?? [])

    return new Promise<ReturnType<typeof listed>>(resolve => {
      w.answerLate = tasks => resolve(listed(tasks))
    })
  })
  on('agent.list', () => ({ value: (w.agents ?? []) as never }))
  on('tool.call', () => ({ result: { ok: true } }))
  on('prompt.submit', (_, e) => ({ text: e.text }))
  on('turn.complete', (_, e) => ({ text: e.answer }))
  on('model.classify', (_, e) => {
    w.classified.push(e.text)

    return { value: w.label ?? 'task' }
  })
  on('classic.PostToolUse', async () => {
    await w.onAnswer?.()

    return {}
  })
  on('classic.PostToolUseFailure', async () => {
    await w.onAnswer?.()

    return {}
  })
  on('process.run', (_, e) => {
    w.calls.push([...e.argv])
    if (w.isNoPython) return { deny: 'spawn python3 ENOENT' }
    const isPrs = e.argv[2]?.endsWith('/scripts/pr_ready.py') === true
    if (isPrs) w.limits?.push(e.init?.timeoutMs)
    if (isPrs && w.hung === 'forever') return new Promise<never>(() => undefined)
    if (isPrs && w.hung === 'timeout') {
      return new Promise<{ deny: string }>(resolve => {
        w.timeOut = () => resolve({ deny: 'the command timed out' })
      })
    }
    const cut = { deny: 'orchestrator: $.process.run(python3) aborted' }
    if (isPrs && (w.cuts ?? 0) > 0) {
      w.cuts = (w.cuts ?? 0) - 1

      return cut
    }
    if (isPrs && w.isHeld) {
      return new Promise<ReturnType<typeof done>>(resolve => {
        w.release = () => {
          w.isHeld = false
          resolve(done(JSON.stringify(w.prs ?? [])))
        }
      })
    }
    if (w.failing?.includes(isPrs ? 'prs' : 'ledger')) return done('', 1, 'gh: not found')

    return done(JSON.stringify(isPrs ? (w.prs ?? []) : (w.open ?? [])))
  })
  const clock = mock.clock(on, { now: NOW })
  const run = { isStarted: false }
  const started = $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true }).then(() => {
    run.isStarted = true
  })
  await clock.settle()

  return { clock, commands, run, started }
}

const start = async ($: Parameters<TestBody>[0], on: Parameters<TestBody>[1], w: World) => {
  const session = await begin($, on, w)
  await session.started
  await session.clock.settle()

  return session
}

/** Draws the pane and returns all of its text. `width` also makes the draw new input. */
const text = async ($: Parameters<TestBody>[0], width = 60, surface: 'terminal' | 'desktop' = 'terminal') => {
  const ui = await $.ui.mount({ ...PANE, props: { ...PANE.props, bodyColumns: width }, surface })
  const all = (await ui.find({ type: 'Box' }))?.text ?? ''
  await ui.unmount()

  return all
}

const draw = async ($: Parameters<TestBody>[0], on: Parameters<TestBody>[1], over: Partial<World>) => {
  await start($, on, world(over))

  return text($)
}

const line = async ($: Parameters<TestBody>[0], pattern: RegExp) => {
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  const found = (await ui.find({ type: 'Text', text: pattern }))?.text
  await ui.unmount()

  return found
}

const turn = async ($: Parameters<TestBody>[0], prompt: string, answer: string, turnId: string) => {
  await $.prompt.submit({ text: prompt, wait: false, origin: { kind: 'composer' } })
  await $.turn.complete({ answer, durationMs: 1, isAborted: false, turnId, reason: 'answer' })
}

test('a short reply is never a question', () => {
  for (const t of ['yes', 'Do it', 'ok merge', '  go   ahead now ', '']) expect(isQuestionText(t)).toBe(false)
  expect(isQuestionText('why?')).toBe(true)
  expect(isQuestionText('what is the state')).toBe(true)
})

test('draws only current work, ready PRs and questions', async ($, on) => {
  const all = await draw($, on, { tasks: [DOING, REVIEW, TODO], prs: [DRAFT_476, READY_625, row(9, { blocker: 'needs review' })], open: [Q1] })

  expect(all).toContain('WORKING ON')
  expect(all).toContain('Fix the probe')
  expect(all).toContain('READY TO MERGE')
  expect(all).toContain('#625')
  expect(all).toContain('QUESTIONS')
  expect(all).toContain('Needs you: isolation')
  expect(all.indexOf('WORKING ON')).toBeLessThan(all.indexOf('READY TO MERGE'))
  expect(all.indexOf('READY TO MERGE')).toBeLessThan(all.indexOf('QUESTIONS'))
  expect(all).not.toContain('#476')
  expect(all).not.toContain('#9 ')
  expect(all).not.toContain(REVIEW.title)
  expect(all).not.toContain(TODO.title)
  expect(all).not.toMatch(/refreshed|kanzo|Nothing in progress/)
})

test('the scripts run isolated, from the plugin\'s own folder, with a 120 s age for the PR rows', async ($, on) => {
  const w = world()
  const { clock } = await start($, on, w)
  expect(scripts(w)).toEqual(['ledger.py list --open --json', 'pr_ready.py status --json --max-age 120'])
  w.calls.length = 0
  await text($)

  // A draw reads nothing.
  expect(w.calls).toEqual([])
  await $.command.run({ command: 'orchestrator-tasks' })
  await clock.settle()

  const runs = w.calls.map(argv => [argv[0], argv[1], argv[2]?.replace(/^\/.*\/scripts\//, ''), ...argv.slice(3)].join(' '))
  expect(runs.sort()).toEqual(['python3 -I ledger.py list --open --json', 'python3 -I pr_ready.py status --json'])
  for (const argv of w.calls) expect(argv[2]).toMatch(/^\/.+\/scripts\/[a-z_]+\.py$/)
})

test('a ready PR is a link', async ($, on) => {
  await start($, on, world({ prs: [READY_625] }))

  for (const surface of ['terminal', 'desktop'] as const) {
    const ui = await $.ui.mount({ ...PANE, surface })
    expect(await ui.find({ type: 'Link', href: READY_625.url } as never)).toBeDefined()
    await ui.unmount()
  }
})

test('nothing to show is one line, with no section', async ($, on) => {
  const all = await draw($, on, { tasks: [TODO], prs: [DRAFT_476], open: [question('R-2', 'rename it', 5, 'request')] })

  expect(all).toContain('Nothing in progress.')
  expect(all).not.toMatch(/WORKING ON|READY TO MERGE|QUESTIONS|Needs you|Could not/)
})

test('only open questions of the ledger show, oldest first, with their age', async ($, on) => {
  const all = await draw($, on, {
    open: [
      question('Q-3', 'newest one', 7),
      question('L-4', 'a landing', 500, 'landing'),
      question('Q-5', 'oldest one', 72 * 60),
      question('R-6', 'a request', 500, 'request'),
      Q1,
    ],
  })

  expect(all).toContain('Needs you: oldest one (3d)')
  expect(all).toContain('(3h)')
  expect(all).toContain('Needs you: newest one (7m)')
  expect(all.indexOf('oldest one')).toBeLessThan(all.indexOf('isolation'))
  expect(all.indexOf('isolation')).toBeLessThan(all.indexOf('newest one'))
  expect(all).not.toMatch(/a landing|a request/)
})

test('a request that was asked again waits for the user, and one that was only recorded does not', async ($, on) => {
  const all = await draw($, on, {
    open: [
      { ...question('R-1', 'asked twice', 30, 'request'), asked: 2 },
      { ...question('R-2', 'only recorded', 30, 'request'), asked: 1 },
      { ...question('L-3', 'a landing', 30, 'landing'), asked: 2 },
    ],
  })

  expect(all).toContain('Needs you: asked twice (30m)')
  expect(all).not.toMatch(/only recorded|a landing/)
})

test('a title or a question longer than the pane is cut, and the age stays', async ($, on) => {
  await start($, on, world({ prs: [row(7, { title: 'x'.repeat(80) })], open: [question('Q-1', `${'y'.repeat(80)}\nmore`, 7)] }))

  const ui = await $.ui.mount({ ...PANE, props: { ...PANE.props, bodyColumns: 30 }, surface: 'terminal' })
  const pr = (await ui.find({ type: 'Text', text: /#7/ }))?.text ?? ''
  const asked = (await ui.find({ type: 'Text', text: /Needs you/ }))?.text ?? ''
  expect(pr).toContain(`#7 ${'x'.repeat(26)}…`)
  expect(pr).not.toContain('x'.repeat(27))
  expect(asked).toHaveLength(30)
  expect(asked).toMatch(/^Needs you: y+… \(7m\)$/)
  await ui.unmount()
})

test('a task in progress shows the active agent that names it, with its run time', async ($, on) => {
  const agent = (description: string, type: string, status: string, ms: number) => ({ id: type, description, type, status, startTime: NOW - ms })
  const all = await draw($, on, {
    tasks: [DOING, { id: 'shop#4', title: 'Fix the sync', status: 'In Progress' }],
    agents: [
      agent('Fix the probe (shop#1)', 'worker', 'running', 252_000),
      agent('shop#1 lookups', 'scout', 'completed', 252_000),
      agent('shop#12 other work', 'reviewer', 'running', 252_000),
      agent('no task id', 'general', 'running', 252_000),
    ],
  })

  expect(all).toContain('  worker · 4m12s')
  expect(all).toContain('Fix the sync')
  expect(all).not.toContain('scout')
  // Neither names shop#1: each is its own line, not one under the task.
  expect(all).toContain('shop#12 other work · reviewer · 4m12s')
  expect(all).toContain('no task id · general · 4m12s')
})

test('a failed read keeps the last good list, with one short error line', async ($, on) => {
  const w = world({ prs: [READY_625], open: [Q1] })
  const { clock } = await start($, on, w)
  expect(await text($)).toContain('#625')
  w.failing = ['prs']
  w.open = []
  await clock.advance(2 * 60 * 1000)

  const all = await text($, 61)
  expect(all).toContain('#625')
  expect(all).toContain('Could not read pull requests.')
  expect(all).not.toContain('Needs you')

  w.failing = ['ledger']
  w.prs = []
  await clock.advance(2 * 60 * 1000)
  const after = await text($, 62)
  expect(after).not.toContain('#625')
  expect(after).toContain('Could not read the ledger.')
  expect(after).not.toContain('pull requests')
})

test('without gh the questions and tasks still show', async ($, on) => {
  const all = await draw($, on, { tasks: [DOING], open: [Q1], failing: ['prs'] })

  expect(all).toContain('Fix the probe')
  expect(all).toContain('Needs you: isolation')
  expect(all).toContain('Could not read pull requests.')
})

test('without python3 the tasks still show', async ($, on) => {
  const all = await draw($, on, { tasks: [DOING], isNoPython: true })

  expect(all).toContain('Fix the probe')
  expect(all).toContain('Could not read pull requests and questions.')
})

test('a repository with no origin remote has no pull requests to read, and shows no error', async ($, on) => {
  const w = world({ remote: null, open: [Q1] })
  await start($, on, w)

  expect(w.calls.map(argv => argv[2]?.split('/').pop())).toEqual(['ledger.py'])
  expect(await text($)).not.toContain('Could not')
})

test('a remote that is not on GitHub has no pull requests to read, and shows no error', async ($, on) => {
  const w = world({ remote: 'https://gitlab.com/acme/shop.git', open: [Q1] })
  await start($, on, w)

  expect(w.calls.map(argv => argv[2]?.split('/').pop())).toEqual(['ledger.py'])
  expect(await text($)).not.toContain('Could not')
})

for (const remote of ['https://github.com/acme/shop.git', 'ssh://git@github.com/acme/shop', 'git@github.com-work:acme/shop.git']) {
  test(`the pull requests of ${remote} are read`, async ($, on) => {
    const w = world({ remote })
    await start($, on, w)

    expect(w.calls.map(argv => argv[2]?.split('/').pop()).sort()).toEqual(['ledger.py', 'pr_ready.py'])
  })
}

const scripts = (w: World) => w.calls.map(argv => `${argv[2]?.split('/').pop()} ${argv.slice(3).join(' ')}`)

test('a write to the PRs or the ledger from the main session reads again, live', async ($, on) => {
  const w = world()
  const { clock } = await start($, on, w)
  const run = async (command: string, agentId?: string) => {
    w.calls.length = 0
    await $.tool.call({ tool: 'Bash', command, ...(agentId ? { agentId } : {}) })
    await clock.settle()

    return scripts(w).sort()
  }
  const LIVE = ['ledger.py list --open --json', 'pr_ready.py status --json']

  expect(await run('python3 -I "$P/scripts/pr_ready.py" reviewed 12 --head abc1234')).toEqual(LIVE)
  expect(await run('python3 -I scripts/pr_ready.py hold 12 --after none')).toEqual(LIVE)
  expect(await run('python3 -I scripts/pr_ready.py rework 12')).toEqual(LIVE)
  expect(await run("python3 -I scripts/ledger.py add question 'ship it?'")).toEqual(LIVE)
  expect(await run('python3 -I scripts/ledger.py resolve Q-1 answered --answer yes')).toEqual(LIVE)
  expect(await run('gh pr merge 625 --squash')).toEqual(LIVE)
  expect(await run('python3 -I scripts/pr_ready.py status')).toEqual([])
  expect(await run('python3 -I scripts/ledger.py list --open')).toEqual([])
  expect(await run('gh pr view 625')).toEqual([])
  expect(await run('python3 -I scripts/ledger.py add request x', 'agent-1')).toEqual([])
})

test('a reply to the last answer goes to the classifier with its end, and a short one does not go at all', async ($, on) => {
  const w = world()
  await start($, on, w)
  const RULE = 'A reply that answers or approves something in the previous message is a "task".'

  await turn($, 'what does the gate check', `${'a'.repeat(500)}${'b'.repeat(999)}?`, 't1')
  await turn($, 'yes', 'Done.', 't2')
  await turn($, 'use the second option then', 'Ok.', 't3')

  expect(w.classified).toHaveLength(2)
  expect(w.classified[0]).toContain(RULE)
  expect(w.classified[1]).toContain(RULE)
  expect(w.classified[1]).toContain('Done.')
  expect(w.classified[1]).not.toContain('bbbb')

  await turn($, 'why does it fail', `${'a'.repeat(500)}${'b'.repeat(999)}?`, 't4')
  await $.turn.complete({ answer: 'subagent words', durationMs: 1, isAborted: false, turnId: 'a1', reason: 'answer', agentId: 'agent-1' })
  await $.turn.complete({ answer: '', durationMs: 1, isAborted: true, turnId: 't5', reason: 'aborted' })
  await turn($, 'and what about the rest', 'Ok.', 't6')

  const last = w.classified.at(-1) ?? ''
  expect(last).toContain(`Previous message:\n${'b'.repeat(999)}?\n`)
  expect(last).not.toContain('subagent words')
})

test('the review pane options of an older config are ignored', { options: { reviewPane: true, reviewLabel: 'needs me' } }, async ($, on) => {
  const { commands } = await start($, on, world())

  expect(commands).toEqual(['orchestrator-tasks'])
})

/** A running agent, started 4m12s ago; its type is its name in the assertions. */
const running = (type: string, description: string, over: { parentId?: string; status?: string } = {}) => ({
  id: type,
  type,
  description,
  status: 'running',
  startTime: NOW - 252_000,
  ...over,
})

const doing = (id: string, title: string) => ({ id, title, status: 'doing' })
/** The line of an agent that is under a task. */
const under = (type: string) => `  ${type} · 4m12s`
/** The line of an agent that matched no task. */
const own = (description: string, type: string) => `${description} · ${type} · 4m12s`

test('a GitHub task is named by owner/repo#7, repo#7 or #7', async ($, on) => {
  const all = await draw($, on, {
    tasks: [doing('acme/shop#7', 'Fix the probe')],
    agents: [
      running('full', 'work on acme/shop#7'),
      running('short', 'work on Shop#7'),
      running('plain', 'review (#7).'),
      running('other-number', 'work on #70'),
      running('other-repo', 'work on other#7'),
      running('other-owner', 'work on other/shop#7'),
      running('stuck', 'see PR#7'),
    ],
  })

  for (const type of ['full', 'short', 'plain']) expect(all).toContain(under(type))
  expect(all).toContain(own('work on #70', 'other-number'))
  expect(all).toContain(own('work on other#7', 'other-repo'))
  expect(all).toContain(own('work on other/shop#7', 'other-owner'))
  expect(all).toContain(own('see PR#7', 'stuck'))
  expect(all).not.toContain('review (#7).')
})

test('a plain #7 names no task when two shown tasks have that number', async ($, on) => {
  const all = await draw($, on, {
    tasks: [doing('acme/shop#7', 'Fix the probe'), doing('acme/web#7', 'Fix the page')],
    agents: [running('plain', 'work on #7'), running('web', 'work on web#7')],
  })

  expect(all).toContain(own('work on #7', 'plain'))
  expect(all).not.toContain(under('plain'))
  expect(all).toContain(under('web'))
  expect(all.indexOf('Fix the page')).toBeLessThan(all.indexOf(under('web')))
  expect(all.split(under('web'))).toHaveLength(2)
})

test('a TASKS.md task is named by its title, when the shorter text has 3 words or more', async ($, on) => {
  const all = await draw($, on, {
    tasks: [doing('line-3', 'Fix the  readiness probe of the worker'), doing('line-4', 'Rotate keys')],
    agents: [
      running('part', 'fix THE readiness   probe'),
      running('longer', 'Please fix the readiness probe of the worker today'),
      running('two-words', 'readiness probe'),
      running('short-title', 'Rotate keys for the zone'),
      running('by-id', 'work on line-3 now'),
      running('different', 'fix the liveness probe'),
    ],
  })

  expect(all).toContain(under('part'))
  expect(all).toContain(under('longer'))
  expect(all).toContain(own('readiness probe', 'two-words'))
  expect(all).toContain(own('Rotate keys for the zone', 'short-title'))
  expect(all).toContain(own('work on line-3 now', 'by-id'))
  expect(all).toContain(own('fix the liveness probe', 'different'))
})

test('an active agent with no task is current work on its own', async ($, on) => {
  const all = await draw($, on, {
    agents: [running('worker', 'look  at the\nlogs'), running('done', 'old work', { status: 'completed' })],
  })

  expect(all).toContain('WORKING ON')
  expect(all).toContain(own('look at the logs', 'worker'))
  expect(all).not.toMatch(/old work|Nothing in progress/)
})

test('an agent that another agent started gets no line of its own, and still shows under its task', async ($, on) => {
  const all = await draw($, on, {
    tasks: [doing('shop#1', 'Fix the probe')],
    agents: [running('child', 'read the logs', { parentId: 'a1' }), running('helper', 'check shop#1', { parentId: 'a1' })],
  })

  expect(all).not.toMatch(/read the logs|child/)
  expect(all).toContain(under('helper'))
})

test('only child agents and nothing else is nothing in progress', async ($, on) => {
  const all = await draw($, on, { agents: [running('child', 'read the logs', { parentId: 'a1' })] })

  expect(all).toContain('Nothing in progress.')
  expect(all).not.toContain('WORKING ON')
})

test('the description of an agent line is cut to the pane, and the type and time stay', async ($, on) => {
  await start($, on, world({ agents: [running('worker', 'z'.repeat(80))] }))

  const ui = await $.ui.mount({ ...PANE, props: { ...PANE.props, bodyColumns: 30 }, surface: 'terminal' })
  const found = (await ui.find({ type: 'Text', text: /zzz/ }))?.text ?? ''
  expect(found).toHaveLength(30)
  expect(found).toMatch(/^z+… · worker · 4m12s$/)
  await ui.unmount()
})

test('a long agent type is cut with its line, and the run time stays', async ($, on) => {
  const type = 'impeccable:impeccable-finish-reviewer'
  await start($, on, world({ agents: [running(type, 'read the logs of the sync worker'), running('b'.repeat(40), 'ok', { status: 'waiting' })] }))

  for (const width of [30, 12]) {
    const ui = await $.ui.mount({ ...PANE, props: { ...PANE.props, bodyColumns: width }, surface: 'terminal' })
    const [long, short] = [(await ui.find({ type: 'Text', text: /^r/ }))?.text ?? '', (await ui.find({ type: 'Text', text: /^(ok|…).*b/ }))?.text ?? '']
    expect(long.length).toBeLessThanOrEqual(width)
    if (width === 30) {
      expect(long).toBe('read the … · impeccab… · 4m12s')
      expect(short).toBe(`ok · ${'b'.repeat(16)}… · 4m12s`)
    }
    await ui.unmount()
  }
})

test('an idle teammate is not current work; a waiting or pending agent is', async ($, on) => {
  const w = world({
    tasks: [doing('shop#1', 'Fix the probe')],
    agents: [running('mate', 'resting on shop#1', { status: 'idle' }), running('other', 'waiting for mail', { status: 'idle' })],
  })
  const { clock } = await start($, on, w)
  const all = await text($)
  expect(all).not.toMatch(/mate|other|resting|waiting for mail/)

  w.tasks = []
  await clock.advance(2 * 60 * 1000)
  expect(await text($, 61)).toContain('Nothing in progress.')

  w.agents = [running('held', 'held by a dialog', { status: 'waiting' }), running('queued', 'not yet begun', { status: 'pending' })]
  const after = await text($, 62)
  expect(after).toContain('held by a dialog · held · 6m12s')
  expect(after).toContain('not yet begun · queued · 6m12s')
})

test('session.start does not wait for the PR read', async ($, on) => {
  const w = world({ hung: 'forever', tasks: [DOING], open: [Q1] })
  // A session.start that waited for the hung script would never resolve here.
  await start($, on, w)

  expect(scripts(w)).toEqual(['ledger.py list --open --json', 'pr_ready.py status --json --max-age 120'])
})

const prReads = (w: World) => scripts(w).filter(run => run.startsWith('pr_ready.py'))
const mountPane = ($: Parameters<TestBody>[0]) => $.ui.mount({ ...PANE, surface: 'terminal' })
const shown = async (ui: Awaited<ReturnType<typeof mountPane>>) => (await ui.find({ type: 'Box' }))?.text ?? ''

test('the first draw returns at once with the tasks and questions while the PR read hangs', async ($, on) => {
  const w = world({ hung: 'forever', tasks: [DOING], open: [Q1] })
  await start($, on, w)

  const all = await text($)
  expect(all).toContain('Fix the probe')
  expect(all).toContain('Needs you: isolation')
})

test('a PR read that hangs shows its error line at the 15 s limit, with no user action', async ($, on) => {
  const w = world({ hung: 'timeout', limits: [], tasks: [DOING] })
  const { clock } = await start($, on, w)
  const ui = await mountPane($)
  expect(await shown(ui)).not.toContain('Could not')
  expect(w.limits).toEqual([15_000])

  // The kit does not run the limit of a process call: the stub ends it.
  await clock.advance(15_000)
  w.timeOut?.()
  await clock.settle()

  expect(await shown(ui)).toContain('Could not read pull requests.')
  await ui.unmount()
})

test('redraws during a slow PR read neither cut it nor start another', { options: { workerPane: true } }, async ($, on) => {
  const w = world({ prs: [READY_625], isHeld: true })
  const { clock } = await start($, on, w)
  const ui = await mountPane($)
  // The Workers pane redraws every 5 s.
  await clock.advance(5_000)
  await clock.advance(5_000)
  expect(prReads(w)).toHaveLength(1)

  w.release?.()
  await clock.settle()

  expect(await shown(ui)).toContain('#625')
  expect(prReads(w)).toHaveLength(1)
  await ui.unmount()
})

test('each period reads once, with no pane drawn, also after session.start ran twice', async ($, on) => {
  const w = world()
  const { clock } = await start($, on, w)
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await clock.settle()

  for (let period = 0; period < 2; period++) {
    w.calls.length = 0
    await clock.advance(2 * 60 * 1000)
    expect(scripts(w).sort()).toEqual(['ledger.py list --open --json', 'pr_ready.py status --json --max-age 120'])
  }
})

test('a refresh asked for while a PR read runs is not lost, and holds no local read back', async ($, on) => {
  const w = world({ prs: [READY_625], isHeld: true })
  const { clock } = await start($, on, w)
  w.open = [Q1]
  await $.tool.call({ tool: 'Bash', command: 'gh pr merge 625' })
  await clock.settle()
  expect(await text($)).toContain('Needs you: isolation')
  expect(prReads(w)).toHaveLength(1)

  w.prs = []
  w.release?.()
  await clock.settle()

  expect(prReads(w)).toEqual(['pr_ready.py status --json --max-age 120', 'pr_ready.py status --json'])
  expect(await text($, 61)).not.toContain('#625')
})

test('a PR read that the engine cut shows no error, and the next period reads again', async ($, on) => {
  const w = world({ prs: [READY_625], cuts: 1 })
  const { clock } = await start($, on, w)
  expect(await text($)).not.toMatch(/#625|Could not/)

  await clock.advance(2 * 60 * 1000)
  expect(await text($, 61)).toContain('#625')
})

test('a read after a write shows the new questions while the PR read still runs, and keeps the drawn PRs', async ($, on) => {
  const w = world({ prs: [READY_625] })
  const { clock } = await start($, on, w)
  expect(await text($)).toContain('#625')
  w.open = [Q1]
  w.hung = 'forever'

  await $.tool.call({ tool: 'Bash', command: 'python3 -I scripts/ledger.py add question x' })
  await clock.settle()

  const all = await text($, 61)
  expect(all).toContain('Needs you: isolation')
  expect(all).toContain('#625')
})

test('a live read that fails stays live at the next read', async ($, on) => {
  const w = world({ prs: [READY_625] })
  const { clock } = await start($, on, w)
  await text($)
  w.failing = ['prs']
  await $.tool.call({ tool: 'Bash', command: 'gh pr merge 625' })
  await clock.settle()

  w.failing = []
  w.prs = []
  w.calls.length = 0
  await clock.advance(2 * 60 * 1000)
  await text($, 61)
  expect(scripts(w)).toContain('pr_ready.py status --json')

  // Once it has worked, the saved rows are good again.
  w.calls.length = 0
  await clock.advance(2 * 60 * 1000)
  await text($, 62)
  expect(scripts(w)).toContain('pr_ready.py status --json --max-age 120')
})

for (const event of ['PostToolUse', 'PostToolUseFailure'] as const) {
  test(`a question dialog reads the ledger again only after the ledger hook has run: ${event}`, async ($, on) => {
    const w = world({ open: [Q1] })
    const { clock } = await start($, on, w)
    let release = () => undefined as void
    w.onAnswer = () =>
      new Promise<void>(resolve => {
        release = () => {
          w.open = []
          resolve()
        }
      })
    w.calls.length = 0

    const asked = $.classic[event]({ tool_name: 'AskUserQuestion', tool_input: {}, tool_response: {}, tool_use_id: 'u1', error: 'closed' } as never)
    await clock.settle()
    expect(w.calls).toEqual([])
    release()
    await asked
    await clock.settle()

    expect(scripts(w)).toContain('ledger.py list --open --json')
    // An answer can end the hold of a PR, which the saved rows do not know yet.
    expect(prReads(w)).toEqual([event === 'PostToolUse' ? 'pr_ready.py status --json' : 'pr_ready.py status --json --max-age 120'])
    expect(await text($, 61)).not.toContain('Needs you')
  })
}

test('a dialog of a subagent, or another tool, reads nothing', async ($, on) => {
  const w = world()
  const { clock } = await start($, on, w)
  w.calls.length = 0
  const done_ = { tool_input: {}, tool_response: {}, tool_use_id: 'u1' }
  await $.classic.PostToolUse({ ...done_, tool_name: 'AskUserQuestion', agent_id: 'a1' } as never)
  await $.classic.PostToolUse({ ...done_, tool_name: 'Read' } as never)
  await clock.settle()

  expect(w.calls).toEqual([])
})

test('session.start waits for no read, and a hung MCP call holds no question back', async ($, on) => {
  const w = world({ isMcpHung: true, open: [Q1] })
  const { clock, run } = await begin($, on, w)
  expect(run.isStarted).toBe(true)
  expect(await text($)).toContain('Needs you: isolation')

  await clock.advance(20_000)

  const all = await text($, 61)
  expect(all).toContain('Could not read tasks (kanzo: no answer in 20 s)')
  expect(all).toContain('Needs you: isolation')
})

test('a hung MCP call keeps the last tasks, holds no later question, and the next period reads again', async ($, on) => {
  const w = world({ tasks: [DOING] })
  const { clock } = await start($, on, w)
  w.isMcpHung = true
  await clock.advance(2 * 60 * 1000)

  // A write while the task read still hangs shows its question at once.
  w.open = [Q1]
  await $.tool.call({ tool: 'Bash', command: 'python3 -I scripts/ledger.py add question x' })
  await clock.settle()
  expect(await text($)).toContain('Needs you: isolation')

  await clock.advance(20_000)
  const expired = await text($, 61)
  expect(expired).toContain('Fix the probe')
  expect(expired).toContain('Could not read tasks')

  w.open = []
  await clock.advance(2 * 60 * 1000)
  expect(await text($, 62)).not.toContain('Needs you')
})

test('a late answer of an expired task read is ignored, and the next period reads the tasks', async ($, on) => {
  const w = world({ tasks: [DOING] })
  const { clock } = await start($, on, w)
  w.isMcpHung = true
  await clock.advance(2 * 60 * 1000)
  await clock.advance(20_000)
  const answerLate = w.answerLate

  answerLate?.([{ id: 'shop#8', title: 'Stale answer', status: 'doing' }])
  await clock.settle()
  expect(await text($)).not.toContain('Stale answer')

  w.isMcpHung = false
  w.tasks = [{ id: 'shop#9', title: 'Fresh answer', status: 'doing' }]
  await clock.advance(2 * 60 * 1000)
  const all = await text($, 61)
  expect(all).toContain('Fresh answer')
  expect(all).not.toContain('Could not read')
})

/** What the command says: it has read nothing yet, so it claims no result. */
const COMMAND_TEXT = 'Orchestrator tasks pane opened. A refresh is starting; the pane shows its result.'

for (const isJoining of [false, true]) {
  test(`/orchestrator-tasks returns at once while every read hangs, joining a read: ${isJoining}`, async ($, on) => {
    const w = world()
    const { clock } = await start($, on, w)
    w.isMcpHung = true
    w.hung = 'forever'
    if (isJoining) await clock.advance(2 * 60 * 1000 + 5_000)

    // No clock step: a command that waited for a read would never resolve here.
    const answer = await $.command.run({ command: 'orchestrator-tasks' })

    expect(answer.text).toBe(COMMAND_TEXT)
  })
}

test('a slow task read that the command started finishes after it and is drawn', async ($, on) => {
  const w = world()
  const { clock } = await start($, on, w)
  w.isMcpHung = true
  await $.command.run({ command: 'orchestrator-tasks' })
  await clock.settle()
  await clock.advance(19_000)
  expect(await text($)).not.toContain('Fix the probe')

  w.answerLate?.([DOING])
  await clock.settle()

  const all = await text($, 61)
  expect(all).toContain('Fix the probe')
  expect(all).not.toContain('Could not')
})

test('a write during the refresh of the command leads to one more read after it', async ($, on) => {
  const w = world({ prs: [READY_625] })
  const { clock } = await start($, on, w)
  w.calls.length = 0
  w.isHeld = true
  await $.command.run({ command: 'orchestrator-tasks' })
  await clock.settle()
  expect(prReads(w)).toHaveLength(1)
  await $.tool.call({ tool: 'Bash', command: 'gh pr merge 625' })
  await clock.settle()
  expect(prReads(w)).toHaveLength(1)

  w.prs = []
  w.release?.()
  await clock.settle()

  expect(prReads(w)).toEqual(['pr_ready.py status --json', 'pr_ready.py status --json'])
  expect(await text($, 61)).not.toContain('#625')
})

test('an empty pane says Loading until the first PR read has ended', async ($, on) => {
  const w = world({ isHeld: true })
  const { clock } = await start($, on, w)
  const before = await text($)
  expect(before).toContain('Loading…')
  expect(before).not.toContain('Nothing in progress.')

  w.release?.()
  await clock.settle()
  expect(await text($, 61)).toBe('Nothing in progress.')
})

test('after /clear the pane reads every part again, with no period in between', async ($, on) => {
  const w = world({ tasks: [DOING], open: [Q1] })
  on('classic.SessionStart', () => ({}))
  const { clock } = await start($, on, w)
  w.calls.length = 0

  await $.classic.SessionStart({ source: 'compact' } as never)
  await clock.settle()
  expect(scripts(w)).toEqual([])

  await $.classic.SessionStart({ source: 'clear' } as never)
  await clock.settle()
  expect(scripts(w).sort()).toEqual(['ledger.py list --open --json', 'pr_ready.py status --json --max-age 120'])
})

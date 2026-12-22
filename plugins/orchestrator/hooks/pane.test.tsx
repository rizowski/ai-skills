import { expect, mock, test } from 'claude-code/testing'
import type { TestBody } from 'claude-code/testing'
import { isAbortError } from './cache'

const PANE = {
  plugin: 'orchestrator',
  component: 'Pane',
  requestId: 'orchestrator-tasks',
  props: {
    title: 'Orchestrator tasks',
    isFocused: false,
    bodyColumns: 60,
    placement: 'dock',
    scroll: { offset: 0, bodyRows: 30 },
    view: {},
  },
} as const

const HOME = '/home/someone'
const CONFIG_PATH = '/repo/.claude/orchestrator-tasks.json'
const ABORTED = 'orchestrator: $.process.run(gh) aborted'

const PROJECTS = { projects: [{ number: 1, title: 'Core', closed: false }] }
const ITEMS = {
  items: [{ status: 'Doing', title: 'Issue 7', content: { number: 7, title: 'Issue 7', repository: 'acme/shop', type: 'Issue' } }],
}

type Shell = {
  files: Map<string, string>
  ghCalls: string[]
  abortsLeft: number
  isDrawBroken?: boolean
  /** The `timeoutMs` of each gh call. */
  ghTimeouts?: (number | undefined)[]
  /** When set, every gh call is refused with this message. */
  ghError?: string
  /** When set, every gh call that is not `gh api` never answers. */
  isHanging?: boolean
}

/** Stands for a shell and `gh`. The first `abortsLeft` gh calls reject as the engine does when a dispatch ends. */
const shell = (on: Parameters<TestBody>[1], state: Shell) => {
  on('env.get', () => ({ value: HOME }))
  on('state.get', (_, e, next) => (state.isDrawBroken ? { deny: 'boom' } : next(e)))
  on('process.run', (_, e) => {
    const [cmd, ...rest] = e.argv
    const done = (stdout: string, exitCode = 0) => ({
      value: { exitCode, stdout, stderr: '', isStdoutTruncated: false, isStderrTruncated: false },
    })
    if (cmd === 'cat') {
      const text = state.files.get(rest[0] ?? '')

      return text === undefined ? done('', 1) : done(text)
    }
    // The pane's script reads of the PRs and the ledger; these tests are about the tasks.
    if (cmd === 'python3') return done('[]')
    if (cmd === 'rm') {
      state.files.delete(rest[1] ?? '')

      return done('')
    }
    if (cmd === 'sh') {
      const [, , script = '', , file = '', text = ''] = e.argv
      if (script.includes('stat -c')) return done('', 1)
      if (script.includes('rm -f')) return done('')
      if (script.includes('set -C')) {
        if (state.files.has(file)) return done('held\n')
        state.files.set(file, text)

        return done('taken\n')
      }
      state.files.set(file, text)

      return done('')
    }
    if (rest[0] === 'api') return done(JSON.stringify({ remaining: 4000, reset: Date.UTC(2026, 10, 16, 13, 0) / 1000 }))
    state.ghCalls.push(e.argv.join(' '))
    state.ghTimeouts?.push(e.init?.timeoutMs)
    if (state.isHanging) return new Promise<never>(() => undefined)
    if (state.ghError !== undefined) return { deny: state.ghError }
    if (state.abortsLeft > 0) {
      state.abortsLeft -= 1
      return { deny: ABORTED }
    }

    return done(JSON.stringify(rest[1] === 'list' ? PROJECTS : ITEMS))
  })
}

const start = async ($: Parameters<TestBody>[0], on: Parameters<TestBody>[1], state: Shell) => {
  shell(on, state)
  on('fs.exists', (_, e) => ({ value: e.path === CONFIG_PATH }))
  on('fs.read', () => ({ value: JSON.stringify({ sources: [{ type: 'github' }] }) }))
  on('command.register', (_, e) => ({ value: { command: e.name } }))
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  on('session.repo', () => ({ value: { root: '/repo', remote: 'git@github.com:acme/shop.git', internal: false, name: 'acme/shop' } }))
  const clock = mock.clock(on, { now: Date.UTC(2026, 10, 16, 12, 0) })
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })

  return clock
}

const fresh = (abortsLeft = 0): Shell => ({ files: new Map(), ghCalls: [], abortsLeft })

test('the first read is done when session.start resolves, so no read is left running on its dispatch', async ($, on) => {
  await start($, on, fresh())

  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await ui.find({ type: 'Text', text: /Issue 7/ }))?.text).toBe('#7 Issue 7')
  await ui.unmount()
})

test('a read cut short is no GitHub failure: no back-off, no lock left, and the command reads again at once', async ($, on) => {
  const state = fresh(1)
  const clock = await start($, on, state)
  await clock.settle()

  const entries = [...state.files.entries()]
  expect(entries.filter(([name]) => name.endsWith('.lock'))).toEqual([])
  expect(entries.filter(([, text]) => text.includes('backoffUntil'))).toEqual([])
  let ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await ui.find({ type: 'Text', text: /Loading/ }))?.text).toBe('Loading…')
  expect(await ui.find({ type: 'Text', text: /aborted|Could not read/ })).toBeUndefined()
  await ui.unmount()

  const before = state.ghCalls.length
  const answer = await $.command.run({ command: 'orchestrator-tasks' })
  expect(answer).toBeDefined()
  expect(state.ghCalls.length).toBeGreaterThan(before)
  ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await ui.find({ type: 'Text', text: /Issue 7/ }))?.text).toBe('#7 Issue 7')
  expect(await ui.find({ type: 'Text', text: /Could not read/ })).toBeUndefined()
  await ui.unmount()
})

test('a pane that fails to draw still shows its title and says so', async ($, on) => {
  const state = fresh()
  await start($, on, state)
  state.isDrawBroken = true

  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await ui.find({ type: 'Text', text: /Orchestrator tasks/ }))?.text).toBe('Orchestrator tasks')
  expect((await ui.find({ type: 'Text', text: /could not be drawn/ }))?.text).toMatch(/^The task list could not be drawn/)
  await ui.unmount()
})

test('the pane draws no prop that the Box does not take', async ($, on) => {
  await start($, on, fresh())

  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(JSON.stringify(await ui.find({ type: 'Box' }))).not.toContain('overflowY')
  await ui.unmount()
})

const backoffs = (state: Shell) => [...state.files.values()].filter(text => text.includes('backoffUntil'))

test('every gh call has a 20 second limit, and a call that times out is a failed read that backs off', async ($, on) => {
  const state: Shell = { ...fresh(), ghTimeouts: [], ghError: 'orchestrator: $.process.run(gh) timed out after 20000 ms' }
  await start($, on, state)

  expect(state.ghTimeouts).toEqual([20000])
  expect(backoffs(state)).toHaveLength(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await ui.find({ type: 'Text', text: /Could not read tasks/ }))?.text).toMatch(/timed out/)
  await ui.unmount()
})

test('an error that only says aborted, as gh may, still backs off; only the engine abort does not', async ($, on) => {
  const state: Shell = { ...fresh(), ghError: 'gh: connection aborted' }
  await start($, on, state)
  expect(backoffs(state)).toHaveLength(1)

  expect(isAbortError('orchestrator: $.process.run(gh) aborted')).toBe(true)
  expect(isAbortError('gh: connection aborted')).toBe(false)
  expect(isAbortError('request aborted by the server')).toBe(false)
})

test('a draw whose refresh never ends returns within its budget and still shows the last list', async ($, on) => {
  const state = fresh()
  const clock = await start($, on, state)
  await clock.settle()
  state.isHanging = true
  // Past the shared read's 10 minute cache, so the next draw runs gh.
  await clock.advance(11 * 60 * 1000)

  let isDone = false
  const drawing = $.ui.mount({ ...PANE, props: { ...PANE.props, bodyColumns: 61 }, surface: 'terminal' }).then(ui => {
    isDone = true

    return ui
  })
  await clock.advance(19 * 1000)
  expect(isDone).toBe(false)
  await clock.advance(2 * 1000)
  const ui = await drawing
  expect(isDone).toBe(true)
  expect((await ui.find({ type: 'Text', text: /Issue 7/ }))?.text).toBe('#7 Issue 7')
  await ui.unmount()
})

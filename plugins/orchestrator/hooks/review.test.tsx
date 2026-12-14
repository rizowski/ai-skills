import { expect, mock, test } from 'claude-code/testing'
import type { TestBody } from 'claude-code/testing'

const NOW = Date.UTC(2026, 10, 16, 12, 0)
const PANE = {
  plugin: 'orchestrator',
  component: 'Pane',
  requestId: 'orchestrator-review',
  props: { title: 'Ready for review', isFocused: false, bodyColumns: 40, placement: 'dock', scroll: { offset: 0, bodyRows: 30 }, view: {} },
} as const

const done = (exitCode: number, stdout: string) => ({ value: { exitCode, stdout, stderr: '', isStdoutTruncated: false, isStderrTruncated: false } })
const pr = (number: number, title: string, isDraft = false) => ({ number, title, url: `https://github.com/o/r/pull/${number}`, isDraft })

type State = { calls: string[]; answer: () => ReturnType<typeof done> }

const start = async ($: Parameters<TestBody>[0], on: Parameters<TestBody>[1], state: State) => {
  on('command.register', (_, e) => ({ value: { command: e.name } }))
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  on('session.repo', () => ({ value: undefined }))
  on('fs.exists', () => ({ value: false }))
  on('process.run', (_, e) => {
    state.calls.push(e.argv.join(' '))

    return e.argv[0] === 'gh' ? state.answer() : done(1, '')
  })
  const clock = mock.clock(on, { now: NOW })
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await clock.settle()

  return clock
}

const body = async (ui: { find: (q: { type: 'Text'; text: RegExp }) => Promise<{ text?: string } | undefined> }, pattern: RegExp) =>
  (await ui.find({ type: 'Text', text: pattern }))?.text

/** The words of a line. A terminal draws a link as an OSC 8 span, so the raw text carries the URL before the words. */
const words = (text: string | undefined) => text?.slice(text.indexOf('#'))

const options = { reviewPane: true }

test('lists the PRs newest first, as links, and skips drafts', { options }, async ($, on) => {
  const state: State = { calls: [], answer: () => done(0, JSON.stringify([pr(3, 'Old one'), pr(9, 'New one'), pr(5, 'A draft', true)])) }
  await start($, on, state)
  expect(state.calls).toContain('gh pr list --label ready for review --state open --limit 100 --json number,title,url,isDraft')
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await body(ui, /#9/)).toContain('https://github.com/o/r/pull/9')
  expect(words(await body(ui, /#9/))).toBe('#9 New one')
  expect(words(await body(ui, /#3/))).toBe('#3 Old one')
  expect(await body(ui, /#5/)).toBeUndefined()
  const link = await ui.find({ type: 'Link', href: 'https://github.com/o/r/pull/9' } as never)
  expect(link).toBeDefined()
  await ui.unmount()
})

test('the label is configurable', { options: { reviewPane: true, reviewLabel: 'needs me' } }, async ($, on) => {
  const state: State = { calls: [], answer: () => done(0, '[]') }
  await start($, on, state)
  expect(state.calls).toContain('gh pr list --label needs me --state open --limit 100 --json number,title,url,isDraft')
})

test('a long title is cut to the pane width', { options }, async ($, on) => {
  const state: State = { calls: [], answer: () => done(0, JSON.stringify([pr(7, 'x'.repeat(100))])) }
  await start($, on, state)
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  const text = words(await body(ui, /#7/)) ?? ''
  expect(text.length).toBe(40)
  expect(text.endsWith('…')).toBe(true)
  await ui.unmount()
})

test('an empty list says nothing waits', { options }, async ($, on) => {
  await start($, on, { calls: [], answer: () => done(0, JSON.stringify([pr(5, 'Draft', true)])) })
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await body(ui, /Nothing waits/)).toBe('Nothing waits for your review.')
  await ui.unmount()
})

test('a gh failure shows the error and keeps the last good list', { options }, async ($, on) => {
  const state: State = { calls: [], answer: () => done(0, JSON.stringify([pr(4, 'Kept')])) }
  const clock = await start($, on, state)
  state.answer = () => done(1, '')
  await clock.advance(61 * 1000)
  await clock.settle()
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await body(ui, /Could not read/)).toBe('Could not read pull requests.')
  expect(words(await body(ui, /#4/))).toBe('#4 Kept')
  await ui.unmount()
})

test('refreshes every 60 seconds and after a main-session git or gh command, at most once per 60 seconds', { options }, async ($, on) => {
  on('tool.call', () => ({ result: {} }))
  const state: State = { calls: [], answer: () => done(0, '[]') }
  const clock = await start($, on, state)
  const reads = () => state.calls.filter(c => c.startsWith('gh pr list')).length
  const base = reads()
  await clock.advance(61 * 1000)
  await clock.settle()
  expect(reads()).toBeGreaterThan(base)
  await $.tool.call({ tool: 'Bash', command: 'ls' })
  await $.tool.call({ tool: 'Bash', command: 'git push', agentId: 'a1' })
  await clock.settle()
  const idle = reads()
  await $.tool.call({ tool: 'Bash', command: 'git push origin b' })
  await clock.settle()
  expect(reads()).toBe(idle + 1)
  await $.tool.call({ tool: 'Bash', command: 'gh pr ready' })
  await clock.settle()
  expect(reads()).toBe(idle + 1)
})

test('the pane is off by default: no gh call', async ($, on) => {
  const state: State = { calls: [], answer: () => done(0, '[]') }
  await start($, on, state)
  expect(state.calls.filter(c => c.startsWith('gh pr list'))).toEqual([])
})

import { expect, mock, test } from 'claude-code/testing'
import type { TestBody } from 'claude-code/testing'
import { buildRows, countToolCall, trackAgents, trackedAgents } from './workers'

const PANE = {
  plugin: 'orchestrator',
  component: 'Pane',
  requestId: 'orchestrator-workers',
  props: {
    title: 'Workers',
    isFocused: false,
    bodyColumns: 100,
    placement: 'dock',
    scroll: { offset: 0, bodyRows: 30 },
    view: {},
  },
} as const

const NOW = Date.UTC(2026, 10, 16, 12, 0)
const MIN = 60 * 1000

const agent = (id: string, status: string, startMinutesAgo: number, extra: Record<string, unknown> = {}) => ({
  id,
  description: 'a task',
  type: 'orchestrator:worker',
  status,
  taskStatus: status === 'running' ? 'running' : 'completed',
  label: 'working',
  kind: 'local_agent',
  startTime: NOW - startMinutesAgo * MIN,
  cwd: '/repo',
  model: 'claude-sonnet-5-5',
  tokenCount: 0,
  tokenSamples: [],
  hasRow: true,
  ...extra,
})

const start = async ($: Parameters<TestBody>[0], on: Parameters<TestBody>[1], agents: unknown[]) => {
  on('command.register', (_, e) => ({ value: { command: e.name } }))
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  on('session.repo', () => ({ value: undefined }))
  on('fs.exists', () => ({ value: false }))
  on('process.run', () => ({ value: { exitCode: 1, stdout: '', stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }))
  on('agent.list', () => ({ value: agents }))
  const clock = mock.clock(on, { now: NOW })
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await clock.settle()

  return clock
}

const texts = async (ui: { find: (q: { type: 'Text'; text: RegExp }) => Promise<{ text?: string } | undefined> }, pattern: RegExp) =>
  (await ui.find({ type: 'Text', text: pattern }))?.text

test('lists running and recent subagents with type, model, state, tools and run time', { options: { workerPane: true } }, async ($, on) => {
  on('tool.call', () => ({ result: {} }))
  await start($, on, [
    agent('a1', 'running', 4),
    agent('a2', 'completed', 30),
    agent('old', 'completed', 300),
  ])
  await $.tool.call({ tool: 'Bash', command: 'ls', agentId: 'a1' })
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await texts(ui, /running/)).toBe('  orchestrator:worker · sonnet-5-5 · running · 1 tools · 4m00s')
  expect(await texts(ui, /completed/)).toMatch(/completed · 0 tools/)
  expect(await texts(ui, /^ *!/)).toBeUndefined()
  expect(await texts(ui, /1 active · 2 shown · warn over 60 tools/)).toBeDefined()
  await ui.unmount()
})

test('a worker over the threshold gets a warning mark, and the threshold is configurable', { options: { workerPane: true, toolThreshold: 3 } }, async ($, on) => {
  on('tool.call', () => ({ result: {} }))
  await start($, on, [agent('a1', 'running', 2)])
  for (let i = 0; i < 4; i += 1) await $.tool.call({ tool: 'Read', file_path: '/x', agentId: 'a1' })
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect(await texts(ui, /running/)).toBe('! orchestrator:worker · sonnet-5-5 · running · 4 tools (over 3) · 2m00s')
  await ui.unmount()
})

test('a main-loop tool call is not counted for any worker', { options: { workerPane: true } }, async ($, on) => {
  on('tool.call', () => ({ result: {} }))
  await start($, on, [agent('a1', 'running', 1)])
  await $.tool.call({ tool: 'Bash', command: 'ls' })
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await texts(ui, /running/)).toMatch(/0 tools/)
  await ui.unmount()
})

test('counts and end times of agents that finished over an hour ago are dropped', async () => {
  const mk = (id: string, status: string, startMinutesAgo: number) => ({ id, status, type: 'x', model: 'claude-sonnet-5-5', startTime: NOW - startMinutesAgo * MIN }) as never
  countToolCall('gone')
  countToolCall('live')
  buildRows([mk('gone', 'completed', 10), mk('live', 'running', 10)], NOW, 60)
  expect(trackedAgents()).toEqual({ counts: 2, ended: 1 })
  buildRows([mk('gone', 'completed', 10), mk('live', 'running', 10)], NOW + 61 * MIN, 60)
  expect(trackedAgents()).toEqual({ counts: 1, ended: 0 })
})

test('with no subagents the pane says so', { options: { workerPane: true } }, async ($, on) => {
  await start($, on, [])
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await texts(ui, /No subagents/)).toBe('No subagents in the last hour.')
  await ui.unmount()
})

test('the pane is off by default: no command, no pane opened', async ($, on) => {
  const names: string[] = []
  let opened = 0
  on('command.register', (_, e) => {
    names.push(e.name)

    return { value: { command: e.name } }
  })
  on('ui.open', () => {
    opened += 1

    return { value: { isPlaced: true } }
  })
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  on('session.repo', () => ({ value: undefined }))
  on('fs.exists', () => ({ value: false }))
  const clock = mock.clock(on, { now: NOW })
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await clock.settle()
  expect(names).toEqual(['orchestrator-tasks'])
  expect(opened).toBe(1)
})

test('counts of agents that the list no longer has are dropped', async () => {
  const mk = (id: string) => ({ id, status: 'running', type: 'x', model: 'claude-sonnet-5-5', startTime: NOW }) as never
  trackAgents([], NOW)
  countToolCall('ghost')
  countToolCall('live')
  buildRows([mk('ghost'), mk('live')], NOW, 60)
  expect(trackedAgents()).toEqual({ counts: 2, ended: 0 })
  buildRows([mk('live')], NOW, 60)
  expect(trackedAgents()).toEqual({ counts: 1, ended: 0 })
})

test('a count for an agent the list does not have yet is kept', async () => {
  const mk = (id: string) => ({ id, status: 'running', type: 'x', model: 'claude-sonnet-5-5', startTime: NOW }) as never
  trackAgents([], NOW)
  const before = trackedAgents().counts
  countToolCall('fresh')
  trackAgents([mk('other')], NOW)
  expect(trackedAgents().counts).toBe(before + 1)
  buildRows([mk('other'), mk('fresh')], NOW, 60)
  expect(trackedAgents().counts).toBe(before + 1)
  trackAgents([mk('other')], NOW)
  expect(trackedAgents().counts).toBe(before)
})

test('tool calls prune the maps while the pane is not drawn', { options: { workerPane: true } }, async ($, on) => {
  on('tool.call', () => ({ result: {} }))
  const gone = { id: 'gone', status: 'running', type: 'x', model: 'claude-sonnet-5-5', startTime: NOW } as never
  trackAgents([gone], NOW)
  const clock = await start($, on, [])
  await $.tool.call({ tool: 'Bash', command: 'ls', agentId: 'gone' })
  await clock.settle()
  expect(trackedAgents()).toEqual({ counts: 0, ended: 0 })
})

import { expect, mock, test } from 'claude-code/testing'
import type { TestBody } from 'claude-code/testing'

const NOW = Date.UTC(2026, 10, 16, 12, 0)
const ok = (stdout: string) => ({ value: { exitCode: 0, stdout, stderr: '', isStdoutTruncated: false, isStderrTruncated: false } })
const fail = () => ({ value: { exitCode: 1, stdout: '', stderr: 'no pull requests found', isStdoutTruncated: false, isStderrTruncated: false } })

const LINES: Record<string, string> = {
  draft: '#12 OPEN draft merge=MERGEABLE checks=PENDING review=NONE threads=0 comments=0 reviews=0 labels=- sha=abc1234',
  open: '#12 OPEN merge=MERGEABLE checks=SUCCESS review=APPROVED threads=0 comments=0 reviews=1 labels=ready sha=abc1234',
  failing: '#12 OPEN merge=MERGEABLE checks=FAILURE review=CHANGES_REQUESTED threads=2 comments=0 reviews=1 labels=- sha=abc1234',
  merged: '#12 MERGED merge=UNKNOWN checks=SUCCESS review=APPROVED threads=0 comments=0 reviews=1 labels=- sha=abc1234',
}

/** Starts a session with the status line on. `pr` is the snapshot line, or undefined for a branch with no PR. */
const start = async ($: Parameters<TestBody>[0], on: Parameters<TestBody>[1], state: { pr?: string; calls: string[]; status: Array<string | undefined> }) => {
  on('command.register', (_, e) => ({ value: { command: e.name } }))
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  on('session.repo', () => ({ value: undefined }))
  on('fs.exists', () => ({ value: false }))
  on('ui.status', (_, e) => {
    state.status.push(e.text)

    return { value: undefined }
  })
  on('process.run', (_, e) => {
    // The tasks pane's own script reads are not the status line's.
    if (/scripts\/(ledger|pr_ready)\.py$/.test(e.argv[2] ?? '')) return ok('[]\n')
    state.calls.push(e.argv.join(' '))
    if (e.argv[0] === 'git') return state.pr === undefined ? ok('\n') : ok('feature\n')
    if (e.argv[0] === 'gh') return state.pr === undefined ? fail() : ok('12\n')

    return ok(`${state.pr ?? ''}\n`)
  })
  const clock = mock.clock(on, { now: NOW })
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await clock.settle()

  return clock
}

for (const [name, text] of [
  ['draft', 'PR #12 draft · checks running · no review'],
  ['open', 'PR #12 open · checks pass · approved'],
  ['failing', 'PR #12 open · checks fail · changes requested'],
  ['merged', 'PR #12 merged'],
] as const) {
  test(`shows a ${name} PR`, { options: { prStatusLine: true } }, async ($, on) => {
    const state = { pr: LINES[name], calls: [] as string[], status: [] as Array<string | undefined> }
    await start($, on, state)
    expect(state.status.at(-1)).toBe(text)
    // The rules live in pr_watch.py: the mod runs its snapshot for the one PR.
    expect(state.calls.some(c => /python3 -I .*scripts\/pr_watch\.py --snapshot 12$/.test(c))).toBe(true)
  })
}

test('no read starts inside the hook that asks for it', { options: { prStatusLine: true } }, async ($, on) => {
  const state = { pr: LINES.draft, calls: [] as string[], status: [] as Array<string | undefined> }
  let isInHook = false
  let early = 0
  on('session.cwd', () => {
    if (isInHook) early += 1

    return { value: '/work/tree' }
  })
  on('tool.call', () => ({ result: {} }))
  const clock = await start($, on, state)
  const base = state.calls.length

  isInHook = true
  await $.tool.call({ tool: 'Bash', command: 'git push origin b' })
  for (let i = 0; i < 50; i++) await Promise.resolve()
  isInHook = false
  expect(early).toBe(0)
  await clock.settle()
  expect(state.calls.length).toBeGreaterThan(base)
})

test('a branch with no PR leaves no status line', { options: { prStatusLine: true } }, async ($, on) => {
  const state = { calls: [] as string[], status: [] as Array<string | undefined> }
  await start($, on, state)
  expect(state.status.at(-1)).toBeUndefined()
  expect(state.calls.some(c => c.includes('pr_watch.py'))).toBe(false)
})

test('refreshes every 60 seconds', { options: { prStatusLine: true } }, async ($, on) => {
  const state = { pr: LINES.draft, calls: [] as string[], status: [] as Array<string | undefined> }
  const clock = await start($, on, state)
  const before = state.calls.length
  await clock.advance(59 * 1000)
  expect(state.calls.length).toBe(before)
  await clock.advance(2 * 1000)
  expect(state.calls.length).toBeGreaterThan(before)
})

test('refreshes after a git or gh Bash command, not after another', { options: { prStatusLine: true } }, async ($, on) => {
  const state = { pr: LINES.draft, calls: [] as string[], status: [] as Array<string | undefined> }
  on('tool.call', () => ({ result: {} }))
  const clock = await start($, on, state)
  const base = state.calls.length
  await $.tool.call({ tool: 'Bash', command: 'ls -la' })
  await clock.settle()
  expect(state.calls.length).toBe(base)
  await $.tool.call({ tool: 'Bash', command: 'cd x && git push origin b' })
  await clock.settle()
  expect(state.calls.length).toBeGreaterThan(base)
  const afterGit = state.calls.length
  await $.tool.call({ tool: 'Bash', command: 'gh pr ready' })
  await clock.settle()
  expect(state.calls.length).toBe(afterGit) // within 60 seconds of the last one
  await clock.advance(61 * 1000)
  await clock.settle()
  const afterTick = state.calls.length
  await $.tool.call({ tool: 'Bash', command: 'gh pr ready' })
  await clock.settle()
  expect(state.calls.length).toBeGreaterThan(afterTick)
})

test('a subagent Bash command never refreshes the status line', { options: { prStatusLine: true } }, async ($, on) => {
  const state = { pr: LINES.draft, calls: [] as string[], status: [] as Array<string | undefined> }
  on('tool.call', () => ({ result: {} }))
  const clock = await start($, on, state)
  const base = state.calls.length
  await $.tool.call({ tool: 'Bash', command: 'git push origin b', agentId: 'a1' })
  await clock.settle()
  expect(state.calls.length).toBe(base)
})

test('the branch is read from the session folder', { options: { prStatusLine: true } }, async ($, on) => {
  const state = { pr: LINES.draft, calls: [] as string[], status: [] as Array<string | undefined> }
  on('session.cwd', () => ({ value: '/work/tree' }))
  await start($, on, state)
  expect(state.calls).toContain('git -C /work/tree branch --show-current')
  expect(state.calls).toContain('gh pr view feature --json number --jq .number')
})

test('the status line is off by default: nothing is run or shown', async ($, on) => {
  const state = { pr: LINES.draft, calls: [] as string[], status: [] as Array<string | undefined> }
  await start($, on, state)
  expect(state.calls).toEqual([])
  expect(state.status).toEqual([])
})

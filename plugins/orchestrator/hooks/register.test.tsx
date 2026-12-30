import { expect, mock, test } from 'claude-code/testing'
import type { TestBody } from 'claude-code/testing'
import type { McpToolResult } from 'claude-code'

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

const TASKS = [
  { id: 'shop#1', title: 'Low one', priority: 'low', status: 'doing' },
  { id: 'shop#2', title: 'High first', priority: 'High', status: 'doing' },
  { id: 'shop#3', title: 'Urgent blocked', priority: 'Urgent', isBlocked: true, status: 'review' },
  { id: 'shop#4', title: 'No priority', status: 'doing' },
  { id: 'shop#5', title: 'Done urgent', priority: 'Urgent', status: 'done' },
  { id: 'shop#6', title: 'Finished', done: true, status: 'doing', description: 'long description that must never be drawn' },
]

const answer = (tasks: unknown[]) => ({
  value: { content: [{ type: 'text', text: JSON.stringify({ tasks }) }], isError: false },
})

const CONFIG_PATH = '/repo/.claude/orchestrator-tasks.json'
const MCP = { type: 'mcp', server: 'kanzo', tool: 'list_tasks', args: { project: 'shop' } }
const MCP_CONFIG = JSON.stringify({ sources: [MCP] })
const GITHUB_CONFIG = JSON.stringify({ sources: [{ type: 'github' }] })

const GH_PROJECTS = {
  projects: [
    { number: 1, title: 'Core', closed: false },
    { number: 2, title: 'Shop', closed: false },
    { number: 3, title: 'Old', closed: true },
  ],
}

const ghItem = (number: number, status: string | null, repository = 'acme/shop') => ({
  status,
  title: `Issue ${number}`,
  content: { number, title: `Issue ${number}`, repository, type: 'Issue', body: 'long body that must never be drawn' },
})

type GhItems = Record<string, { items: Array<{ status: string | null; content: Record<string, unknown> }> }>

const GH_ITEMS: GhItems = {
  '1': { items: [ghItem(12, 'Review'), ghItem(7, 'Doing'), ghItem(9, 'Todo'), ghItem(30, 'Doing', 'acme/other')] },
  '2': { items: [ghItem(5, 'Review'), ghItem(8, null), { status: 'Doing', title: 'A draft', content: { type: 'DraftIssue', title: 'A draft' } }] },
}

/** One item of the fixtures as the GraphQL API gives it: a draft has no number or repository. */
const toNode = ({ status, content }: GhItems[string]['items'][number]) => ({
  fieldValueByName: status === null ? null : { name: status },
  content: typeof content.number === 'number' ? { number: content.number, title: content.title, repository: { nameWithOwner: content.repository } } : {},
})

/** The `-f name=value` variable of a `gh api graphql` call. */
const varOf = (argv: readonly string[], name: string) => argv.find(a => a.startsWith(`${name}=`))?.slice(name.length + 1)

/** The answer of `gh api graphql` to either query of the pane, with `size` items to a page. */
const graphql = (argv: readonly string[], projects = GH_PROJECTS, items: GhItems = GH_ITEMS, size = 100, rateLimit: { remaining: number; resetAt?: string } = { remaining: 4000 }) => {
  const page = (number: number, from: number) => {
    const all = items[String(number)]?.items ?? []

    return { pageInfo: { hasNextPage: from + size < all.length, endCursor: String(from + size) }, nodes: all.slice(from, from + size).map(toNode) }
  }
  const number = varOf(argv, 'number')
  const repositoryOwner =
    number === undefined
      ? { projectsV2: { nodes: projects.projects.map(p => ({ ...p, items: page(p.number, 0) })) } }
      : { projectV2: { items: page(Number(number), Number(varOf(argv, 'after'))) } }

  return JSON.stringify({ data: { rateLimit: { cost: 1, ...rateLimit }, repositoryOwner } })
}

/** A recorded `gh api graphql` call, without the text of the query. */
const label = (argv: readonly string[]) => argv.filter(a => a !== '-f' && a !== '-F' && !a.startsWith('query=')).join(' ')

const FILTER = 'q=repo:acme/shop status:"Doing","In progress","Review"'
const READ = `gh api graphql owner=acme ${FILTER}`

/** The answer to the pane's reads of the PRs and the ledger; state.test.tsx covers them. */
const NO_STATE = { value: { exitCode: 0, stdout: '[]', stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }

/** The tests whose `gh` or shell stub already answers `process.run`, which takes one hook. */
const shells = new WeakSet<Parameters<TestBody>[1]>()

const noState = (on: Parameters<TestBody>[1]) => {
  if (!shells.has(on)) on('process.run', () => NO_STATE)
}

/** Stands for the `gh` CLI: answers the GraphQL queries, and records each call. */
const gh = (on: Parameters<TestBody>[1], items: GhItems = GH_ITEMS, size = 100) => {
  const calls: string[] = []
  shells.add(on)
  on('process.run', (_, e) => {
    if (e.argv[0] === 'python3') return NO_STATE
    calls.push(label(e.argv))
    const stdout = graphql(e.argv, GH_PROJECTS, items, size)

    return { value: { exitCode: 0, stdout, stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }
  })

  return calls
}

/** All the text the pane draws. */
const drawn = async (ui: { find: (q: { type: 'Box' }) => Promise<{ text?: string } | undefined> }) =>
  (await ui.find({ type: 'Box' }))?.text ?? ''

/**
 * Starts a session with the pane loaded. `config` is the text of the
 * project's config file; the project has no such file when it is undefined.
 * `files` holds the other files, by absolute path; the test may change them
 * later. Reading a path in `denied` fails with EACCES.
 */
const start = async (
  $: Parameters<TestBody>[0],
  on: Parameters<TestBody>[1],
  config?: string,
  files: Record<string, string> = {},
  denied: string[] = [],
) => {
  const all = files
  if (config !== undefined) all[CONFIG_PATH] = config
  on('fs.exists', (_, e) => ({ value: e.path in all }))
  on('fs.read', (_, e) => {
    if (denied.includes(e.path)) return { deny: 'EACCES: permission denied' }
    const text = all[e.path]
    if (text === undefined) throw new Error(`ENOENT: ${e.path}`)

    return { value: text }
  })
  on('command.register', (_, e) => {
    expect(e.name).toBe('orchestrator-tasks')

    return { value: { command: e.name } }
  })
  on('ui.open', () => ({ value: { isPlaced: true } }))
  noState(on)
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  on('session.repo', () => ({ value: { root: '/repo', remote: 'git@github.com:acme/shop.git', internal: false, name: 'acme/shop' } }))
  const clock = mock.clock(on, { now: Date.UTC(2026, 10, 16, 12, 0) })
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await clock.settle()

  return clock
}

/** Lets the clock run, so the periodic reads happen, then draws the pane. */
const advance = async ($: Parameters<TestBody>[0], clock: ReturnType<typeof mock.clock>, ms: number) => {
  await clock.advance(ms)
  // A new width, so the draw is new input and the engine does not reuse an earlier answer.
  const ui = await $.ui.mount({ ...PANE, props: { ...PANE.props, bodyColumns: 61 }, surface: 'terminal' })
  await ui.unmount()
}

const rowTexts = async (ui: { find: (q: { type: 'Text'; text: RegExp }) => Promise<{ text?: string } | undefined> }, titles: string[]) =>
  Promise.all(titles.map(async t => (await ui.find({ type: 'Text', text: new RegExp(t) }))?.text))

test('with no config file and no TASKS.md, the pane reads nothing else and shows no error', async ($, on) => {
  let mcpCalls = 0
  on('mcp.call', () => {
    mcpCalls += 1

    return answer(TASKS)
  })
  const calls = gh(on)
  await start($, on)

  expect(mcpCalls).toBe(0)
  expect(calls).toEqual([])
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await ui.find({ type: 'Text', text: /Could not read/ })).toBeUndefined()
  expect(await drawn(ui)).toBe('Nothing in progress.')
  await ui.unmount()
})

const CHECKLIST = [
  '# Tasks',
  '',
  '- [ ] [Low] No heading yet',
  '## Doing',
  '- [ ] [High] Fix the probe',
  '  - [ ] an indented line is a note, not a task',
  '- [ ] [blocked] [Urgent] Wait for the switch',
  '- [x] Checked off',
  '- a plain item is not a task',
  '## Review',
  '* [ ] Read the PR',
  '## Done',
  '- [ ] Left open under Done',
].join('\n')

test('reads TASKS.md: headings are statuses, tags set priority and blocked, only Doing is drawn', async ($, on) => {
  await start($, on, undefined, { '/repo/TASKS.md': CHECKLIST })

  for (const surface of ['terminal', 'desktop'] as const) {
    const ui = await $.ui.mount({ ...PANE, surface })
    expect(await rowTexts(ui, ['Wait for the switch', 'Fix the probe'])).toEqual(['URG  ⊘ Wait for the switch', 'HIGH Fix the probe'])
    const all = await drawn(ui)
    expect(all.indexOf('Wait for the switch')).toBeLessThan(all.indexOf('Fix the probe'))
    expect(await ui.find({ type: 'Text', text: /No heading yet|Read the PR|indented|Checked off|plain item|Left open/ })).toBeUndefined()
    await ui.unmount()
  }
})

test('a markdown source names its own path and statuses', async ($, on) => {
  await start($, on, JSON.stringify({ sources: [{ type: 'markdown', path: 'docs/todo.md', statuses: ['Review', 'Doing'] }] }), {
    '/repo/docs/todo.md': CHECKLIST,
  })

  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await ui.find({ type: 'Text', text: /Fix the probe/ }))?.text).toBe('HIGH Fix the probe')
  expect(await ui.find({ type: 'Text', text: /No heading yet|Read the PR/ })).toBeUndefined()
  await ui.unmount()
})

test('an edit of the checklist file refreshes the pane, and an edit of another file does not', async ($, on) => {
  const files: Record<string, string> = { '/repo/TASKS.md': '## Doing\n- [ ] One' }
  on('tool.call', () => ({ result: { ok: true } }))
  const clock = await start($, on, undefined, files)
  files['/repo/TASKS.md'] = '## Doing\n- [ ] One\n- [ ] Two'

  await $.tool.call({ tool: 'Edit', file_path: '/repo/README.md', old_string: 'a', new_string: 'b' })
  await clock.settle()
  let ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await ui.find({ type: 'Text', text: /Two/ })).toBeUndefined()
  await ui.unmount()

  await $.tool.call({ tool: 'Edit', file_path: '/repo/./TASKS.md', old_string: 'a', new_string: 'b' })
  await clock.settle()
  ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await ui.find({ type: 'Text', text: /Two/ }))?.text).toBe('--   Two')
  await ui.unmount()
})

test('an mcp source lists the tasks being worked on, sorted by priority, done and waiting ones left out', async ($, on) => {
  const seen: unknown[] = []
  on('mcp.call', (_, e) => {
    seen.push(e)

    return answer(TASKS)
  })
  await start($, on, MCP_CONFIG)

  expect(seen).toEqual([{ server: 'kanzo', tool: 'list_tasks', args: { project: 'shop' } }])
  for (const surface of ['terminal', 'desktop'] as const) {
    const ui = await $.ui.mount({ ...PANE, surface })
    expect(await rowTexts(ui, ['High first', 'Low one', 'No priority'])).toEqual(['HIGH High first', 'LOW  Low one', '#4 No priority'])
    const all = await drawn(ui)
    expect(all.indexOf('High first')).toBeLessThan(all.indexOf('Low one'))
    expect(all.indexOf('Low one')).toBeLessThan(all.indexOf('No priority'))
    expect(await ui.find({ type: 'Text', text: /Urgent blocked|Done urgent|Finished|long description/ })).toBeUndefined()
    await ui.unmount()
  }
})

test('an mcp tool that answers in text lines is read line by line (the Kanzo form)', async ($, on) => {
  on('mcp.call', () => ({
    value: {
      content: [
        {
          type: 'text',
          text: 'shop#103 [doing] Close the gaps {board, follow-up} (3 comments)\nshop#87 [in progress] Design roles {board} (8 comments)\n(1 human task not shown: for the user, not for agents)',
        },
      ],
      isError: false,
    },
  }))
  await start($, on, JSON.stringify({ sources: [{ ...MCP, statuses: ['in progress', 'doing'] }] }))

  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await rowTexts(ui, ['Design roles', 'Close the gaps'])).toEqual(['#87 Design roles', '#103 Close the gaps'])
  expect(await ui.find({ type: 'Text', text: /human task|comments|follow-up/ })).toBeUndefined()
  await ui.unmount()
})

test('a failed refresh keeps the last good list and shows an error line', async ($, on) => {
  let isFailing = false
  on('mcp.call', () => {
    if (isFailing) return { deny: 'server not connected' }

    return answer(TASKS)
  })
  const clock = await start($, on, MCP_CONFIG)

  isFailing = true
  await advance($, clock, 2 * 60 * 1000)

  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await ui.find({ type: 'Text', text: /Could not read tasks/ }))?.text).toBe(
    'Could not read tasks (kanzo: orchestrator: $.mcp.call: server not connected). Retrying in 2 min.',
  )
  expect((await ui.find({ type: 'Text', text: /High first/ }))?.text).toBe('HIGH High first')
  await ui.unmount()

  isFailing = false
  await advance($, clock, 2 * 60 * 1000)
  const after = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await after.find({ type: 'Text', text: /Could not read/ })).toBeUndefined()
  await after.unmount()
})

test('a tool error is an error with a shape summary, and the full shape is written', async ($, on) => {
  const writes: { path: string; text: string }[] = []
  on('fs.write', (_, e) => {
    writes.push({ path: e.path, text: e.text })

    return { value: undefined }
  })
  on('env.get', () => ({ value: '/home/someone' }))
  on('mcp.call', () => ({ value: { content: [{ type: 'text', text: 'unknown project' }], isError: true } }))
  await start($, on, MCP_CONFIG)

  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await ui.find({ type: 'Text', text: /Could not read/ }))?.text).toBe(
    'Could not read tasks (kanzo: the tool returned an error; blocks: text(15) | structured: no | starts: "unknown project"). Retrying in 2 min.',
  )
  expect(writes).toHaveLength(1)
  expect(writes[0]?.path).toBe('/home/someone/.claude/dev-mods/orchestrator-tasks-diagnostics/last-parse-failure.json')
  expect(JSON.parse(writes[0]?.text ?? '{}').failures[0].shape.blocks[0]).toEqual({ type: 'text', length: 15, head: 'unknown project' })
  expect(await ui.find({ type: 'Text', text: /Loading|Nothing in progress/ })).toBeUndefined()
  await ui.unmount()
})

test("a write to the tracker's server refreshes the pane and passes the result through; other servers do not", async ($, on) => {
  let calls = 0
  on('mcp.call', () => {
    calls += 1

    return answer(TASKS)
  })
  on('tool.call', () => ({ result: { ok: true } }))
  const clock = await start($, on, MCP_CONFIG)
  const before = calls

  // MCP tool names are typed from the servers connected where the types were made, so cast.
  const ran = await $.tool.call({ tool: 'mcp__kanzo__update_task', id: 'x', status: 'done' } as never)
  await clock.settle()
  expect(ran).toEqual(expect.objectContaining({ result: { ok: true } }))
  expect(calls).toBe(before + 1)

  await $.tool.call({ tool: 'mcp__kanzo__list_tasks', project: 'shop' } as never)
  await $.tool.call({ tool: 'mcp__unifi__list_hosts' } as never)
  await clock.settle()
  expect(calls).toBe(before + 1)
})

const loadsWith = (name: string, value: () => McpToolResult, files: Record<string, string> = {}) =>
  test(`reads the task list from ${name}`, async ($, on) => {
    on('mcp.call', () => ({ value: value() }))
    await start($, on, MCP_CONFIG, files)

    const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
    expect(await ui.find({ type: 'Text', text: /Could not read/ })).toBeUndefined()
    expect(await rowTexts(ui, ['High first', 'Low one', 'No priority'])).toEqual(['HIGH High first', 'LOW  Low one', '#4 No priority'])
    await ui.unmount()
  })

const JSON_TEXT = JSON.stringify({ tasks: TASKS })
const text = (t: string) => ({ type: 'text', text: t })

loadsWith('text split across several blocks', () => ({
  content: [text(JSON_TEXT.slice(0, 100)), text(JSON_TEXT.slice(100, 400)), text(JSON_TEXT.slice(400))],
  isError: false,
}))
loadsWith('a double-encoded text block', () => ({ content: [text(JSON.stringify(JSON_TEXT))], isError: false }))
loadsWith('text with a prefix and suffix', () => ({
  content: [text(`Tasks for you:\n${JSON.stringify({ tasks: TASKS }, null, 2)}\n(end)`)],
  isError: false,
}))
loadsWith('a top-level array in text', () => ({ content: [text(JSON.stringify(TASKS))], isError: false }))
loadsWith('structuredContent as the array', () => ({ content: [], structuredContent: TASKS, isError: false }))
loadsWith('structuredContent under data', () => ({ content: [text('see structured')], structuredContent: { data: TASKS }, isError: false }))
loadsWith(
  'a saved-to-file notice',
  () => ({
    content: [
      text('Error: result (71,908 characters across 1,822 lines) exceeds maximum allowed tokens. Output has been saved to /tmp/out/tasks.txt'),
    ],
    isError: false,
  }),
  { '/tmp/out/tasks.txt': JSON.stringify([text(JSON_TEXT)]) },
)

test('a saved-to-file notice the mod cannot read says so', async ($, on) => {
  on('mcp.call', () => ({
    value: { content: [text('Output has been saved to /secret/tasks.txt')], isError: false },
  }))
  await start($, on, MCP_CONFIG, {}, ['/secret/tasks.txt'])

  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await ui.find({ type: 'Text', text: /Could not read/ }))?.text).toMatch(
    /result saved to a file the mod cannot read \(.*EACCES.*\)/,
  )
  await ui.unmount()
})

test('falls back to GitHub Projects when the mcp source does not answer', async ($, on) => {
  on('mcp.call', () => {
    throw new Error('no connected MCP tool "list_tasks" on a server named "kanzo"')
  })
  const calls = gh(on)
  await start($, on, JSON.stringify({ sources: [MCP, { type: 'github' }] }))

  expect(calls).toEqual([READ])
  for (const surface of ['terminal', 'desktop'] as const) {
    const ui = await $.ui.mount({ ...PANE, surface })
    expect((await ui.find({ type: 'Text', text: /Issue 7/ }))?.text).toBe('#7 Issue 7')
    expect(await ui.find({ type: 'Text', text: /Issue (5|12|9|30|8)|draft|long body|Could not read/ })).toBeUndefined()
    await ui.unmount()
  }
})

test('the project config file picks the owner, the projects and the statuses', async ($, on) => {
  let mcpCalls = 0
  on('mcp.call', () => {
    mcpCalls += 1

    return answer(TASKS)
  })
  const calls = gh(on)
  await start($, on, JSON.stringify({ sources: [{ type: 'github', owner: 'other-org', projects: ['Shop'], statuses: ['Review'] }] }))

  expect(mcpCalls).toBe(0)
  expect(calls).toEqual(['gh api graphql owner=other-org q=repo:acme/shop status:"Review"'])
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await drawn(ui)).toBe('Nothing in progress.')
  await ui.unmount()
})

test('a GitHub board with the column In Progress shows its tasks with no `statuses`, and an issue of two boards once', async ($, on) => {
  shells.add(on)
  on('process.run', (_, e) => {
    if (e.argv[0] === 'python3') return NO_STATE
    const items: GhItems = {
      '1': { items: [ghItem(7, 'In Progress'), ghItem(8, 'Todo'), ghItem(9, 'doing')] },
      '2': { items: [ghItem(7, 'Doing')] },
    }

    return { value: { exitCode: 0, stdout: graphql(e.argv, GH_PROJECTS, items), stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }
  })
  await start($, on, GITHUB_CONFIG)

  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  const all = await drawn(ui)
  expect(all.split('Issue 7')).toHaveLength(2)
  expect(all).toContain('Issue 9')
  expect(all).not.toContain('Issue 8')
  await ui.unmount()
})

const configError = (name: string, sources: unknown[], reason: string) =>
  test(`a config file with a mistake is an error line, and no source is read: ${name}`, async ($, on) => {
    let mcpCalls = 0
    on('mcp.call', () => {
      mcpCalls += 1

      return answer(TASKS)
    })
    await start($, on, JSON.stringify({ sources }))

    expect(mcpCalls).toBe(0)
    const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
    expect((await ui.find({ type: 'Text', text: /Could not read/ }))?.text).toBe(
      `Could not read .claude/orchestrator-tasks.json (${reason}). Retrying in 2 min.`,
    )
    await ui.unmount()
  })

configError('the old work type', [{ type: 'work' }], 'sources[0].type must be "markdown", "github" or "mcp"')
configError('a tool that writes', [{ ...MCP, tool: 'create_task' }], 'sources[0].tool must start with list, get, search, read or find')
configError('a tool that sends', [{ ...MCP, tool: 'send_message' }], 'sources[0].tool must start with list, get, search, read or find')
configError('a database query tool', [{ ...MCP, tool: 'query' }], 'sources[0].tool must start with list, get, search, read or find')
configError('a path outside the repository', [{ type: 'markdown', path: '../other/TASKS.md' }], 'sources[0].path must be relative to the repository, with no ".."')
configError('an absolute path', [{ type: 'markdown', path: '/etc/hosts' }], 'sources[0].path must be relative to the repository, with no ".."')
configError('args that are not an object', [{ ...MCP, args: ['shop'] }], 'sources[0].args must be an object')

test('a configured Project title that does not exist is an error', async ($, on) => {
  gh(on)
  await start($, on, JSON.stringify({ sources: [{ type: 'github', projects: ['Missing'] }] }))

  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await ui.find({ type: 'Text', text: /Could not read/ }))?.text).toBe(
    'Could not read tasks (GitHub: acme has no open Project titled "Missing"). Retrying in 2 min.',
  )
  await ui.unmount()
})

test('a gh command that moves an issue refreshes the pane, and another command does not', async ($, on) => {
  const calls = gh(on)
  on('tool.call', () => ({ result: { ok: true } }))
  const clock = await start($, on, GITHUB_CONFIG)
  const before = calls.length

  await $.tool.call({ tool: 'Bash', command: 'ls' })
  await clock.settle()
  expect(calls.length).toBe(before)

  await $.tool.call({ tool: 'Bash', command: 'gh project item-edit 2 --owner acme --url u --field Status --value Doing' })
  await clock.settle()
  expect(calls.length).toBe(before + 1)
})

const CACHE = '/home/someone/.claude/dev-mods/orchestrator-tasks-cache'
const CACHE_FILE = `${CACHE}/github-v2-acme__shop_____Doing,In_progress,Review.json`
const MINUTE = 60 * 1000

/**
 * Stands for the shell and `gh` of a machine whose home is `/home/someone`:
 * `files` holds the cache and lock files, `limit` is the GraphQL points left,
 * `isFailing` makes every `gh api graphql` command fail with a rate limit error,
 * and `isCut` has the engine cut every command from the next `gh api graphql` on.
 * Records each `gh api graphql` call in `calls`.
 */
const sharedGh = (on: Parameters<TestBody>[1], files: Map<string, string>, state: { remaining: number; isFailing: boolean; isCut?: boolean; projects?: typeof GH_PROJECTS; lockMtime?: number; onLock?: () => void; graphql?: { remaining: number; resetAt: string } }) => {
  const calls: string[] = []
  let isDead = false
  shells.add(on)
  on('env.get', () => ({ value: '/home/someone' }))
  on('process.run', (_, e) => {
    if (e.argv[0] === 'python3') return NO_STATE
    const [cmd, ...rest] = e.argv
    isDead = state.isCut === true && (isDead || (cmd === 'gh' && rest[1] === 'graphql'))
    if (isDead) return { deny: `orchestrator: $.process.run(${cmd}) aborted` }
    const done = (stdout: string, exitCode = 0, stderr = '') => ({
      value: { exitCode, stdout, stderr, isStdoutTruncated: false, isStderrTruncated: false },
    })
    if (cmd === 'cat') {
      const text = files.get(rest[0] ?? '')

      return text === undefined ? done('', 1) : done(text)
    }
    if (cmd === 'rm') {
      files.delete(rest[1] ?? '')

      return done('')
    }
    if (cmd === 'sh') {
      const [, , script = '', , file = '', text = ''] = e.argv
      if (script.includes('stat -c')) return state.lockMtime === undefined ? done('', 1) : done(`${state.lockMtime / 1000}\n`)
      if (script.includes('rm -f')) {
        if (files.get(file) === text) files.delete(file)

        return done('')
      }
      if (script.includes('set -C')) {
        if (files.has(file)) return done('held\n')
        files.set(file, text)
        state.onLock?.()

        return done('taken\n')
      }
      files.set(file, text)

      return done('')
    }
    if (rest[1] === 'rate_limit') {
      return done(JSON.stringify({ limit: 5000, remaining: state.remaining, used: 5000 - state.remaining, reset: Date.UTC(2026, 10, 16, 13, 0) / 1000 }))
    }
    calls.push(label(e.argv))
    if (state.isFailing) return done('', 1, 'GraphQL: API rate limit already exceeded for user ID 1')

    return done(graphql(e.argv, state.projects, GH_ITEMS, 100, state.graphql))
  })

  return calls
}

const FULL_SCAN = [READ]

test('one GitHub read serves every tick for ten minutes, then one query reads every Project again', async ($, on) => {
  const files = new Map<string, string>()
  const calls = sharedGh(on, files, { remaining: 4000, isFailing: false })
  const clock = await start($, on, GITHUB_CONFIG)
  expect(calls).toEqual(FULL_SCAN)

  await advance($, clock, 8 * MINUTE)
  expect(calls).toHaveLength(1)
  expect(files.has(`${CACHE_FILE}.lock`)).toBe(false)

  await advance($, clock, 4 * MINUTE)
  expect(calls.slice(1)).toEqual(FULL_SCAN)
})

test('a Project that is new since the last read is in the next read', async ($, on) => {
  const files = new Map<string, string>()
  const state = { remaining: 4000, isFailing: false, projects: { projects: GH_PROJECTS.projects.filter(p => p.number !== 1) } }
  const calls = sharedGh(on, files, state)
  const clock = await start($, on, GITHUB_CONFIG)
  const shown = async () => {
    const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
    const text = await drawn(ui)
    await ui.unmount()

    return text
  }
  expect(await shown()).not.toContain('Issue 7')

  state.projects = GH_PROJECTS
  await advance($, clock, 12 * MINUTE)
  expect(calls).toEqual([READ, READ])
  expect(await shown()).toContain('Issue 7')
})

test('a Project with more items than one page is read to its end', async ($, on) => {
  const calls = gh(on, { '1': { items: [ghItem(7, 'Doing'), ghItem(9, 'Doing'), ghItem(12, 'Doing')] } }, 2)
  await start($, on, GITHUB_CONFIG)

  expect(calls).toEqual([READ, `gh api graphql owner=acme ${FILTER} number=1 after=2`])
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await drawn(ui)).toContain('Issue 12')
  await ui.unmount()
})

test('a session that finds a fresh shared cache reads nothing from GitHub', async ($, on) => {
  const loaded = {
    groups: [{ id: 'Doing', tasks: [1, 2, 3].map(n => ({ id: `acme/shop#${n}`, title: `T${n}`, tag: `#${n}`, tone: 'subtle', isBlocked: false })) }],
  }
  const entry = { fetchedAt: Date.UTC(2026, 10, 16, 12, 0) - MINUTE, loaded, relevant: [1, 2], scannedAt: Date.UTC(2026, 10, 16, 12, 0) - MINUTE }
  const files = new Map<string, string>([[CACHE_FILE, JSON.stringify(entry)]])
  const calls = sharedGh(on, files, { remaining: 4000, isFailing: false })
  await start($, on, GITHUB_CONFIG)

  expect(calls).toEqual([])
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await rowTexts(ui, ['T1', 'T2', 'T3'])).toEqual(['#1 T1', '#2 T2', '#3 T3'])
  await ui.unmount()
})

test('a rate limit error stops every read until the back-off ends, and never retries at once', async ($, on) => {
  const files = new Map<string, string>()
  const state = { remaining: 4000, isFailing: true }
  const calls = sharedGh(on, files, state)
  const clock = await start($, on, GITHUB_CONFIG)
  expect(calls).toEqual(FULL_SCAN)

  await advance($, clock, 20 * MINUTE)
  expect(calls).toHaveLength(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await ui.find({ type: 'Text', text: /Not asking again until/ }))?.text).toMatch(/rate limit already exceeded/)
  await ui.unmount()

  state.isFailing = false
  await advance($, clock, 15 * MINUTE)
  expect(calls.slice(1)).toEqual(FULL_SCAN)
})

test('few GraphQL points left means no read before the reset', async ($, on) => {
  const files = new Map<string, string>()
  const state = { remaining: 120, isFailing: false }
  const calls = sharedGh(on, files, state)
  const clock = await start($, on, GITHUB_CONFIG)
  expect(calls).toEqual([])

  await advance($, clock, 30 * MINUTE)
  expect(calls).toEqual([])
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await ui.find({ type: 'Text', text: /Only 120 GitHub GraphQL points/ }))?.text).toBeDefined()
  await ui.unmount()
})

test('a session waits for the lock that another session holds and reads nothing', async ($, on) => {
  const files = new Map<string, string>([[`${CACHE_FILE}.lock`, String(Date.UTC(2026, 10, 16, 12, 0))]])
  const calls = sharedGh(on, files, { remaining: 4000, isFailing: false })
  await start($, on, GITHUB_CONFIG)

  expect(calls).toEqual([])
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await ui.find({ type: 'Text', text: /Another session is reading GitHub/ }))?.text).toBeDefined()
  await ui.unmount()
})

test('a lock file that is still empty is not stale, so the session does not take it', async ($, on) => {
  const files = new Map<string, string>([[`${CACHE_FILE}.lock`, '']])
  const calls = sharedGh(on, files, { remaining: 4000, isFailing: false })
  await start($, on, GITHUB_CONFIG)

  expect(calls).toEqual([])
  expect(files.get(`${CACHE_FILE}.lock`)).toBe('')
})

test('a lock file that stays empty past the stale time is broken, and the session reads', async ($, on) => {
  const files = new Map<string, string>([[`${CACHE_FILE}.lock`, '']])
  const calls = sharedGh(on, files, { remaining: 4000, isFailing: false, lockMtime: Date.UTC(2026, 10, 16, 12, 0) - 5 * MINUTE })
  await start($, on, GITHUB_CONFIG)

  expect(calls).toEqual(FULL_SCAN)
  expect(files.has(`${CACHE_FILE}.lock`)).toBe(false)
})

test('a gh write right after a read does not read again, and a write after 60 seconds does', async ($, on) => {
  on('tool.call', () => ({ result: { ok: true } }))
  const files = new Map<string, string>()
  const calls = sharedGh(on, files, { remaining: 4000, isFailing: false })
  const clock = await start($, on, GITHUB_CONFIG)
  expect(calls).toHaveLength(1)

  const edit = 'gh project item-edit 2 --owner acme --url u --field Status --value Doing'
  await $.tool.call({ tool: 'Bash', command: edit })
  await clock.settle()
  expect(calls).toHaveLength(1)

  await advance($, clock, MINUTE)
  await $.tool.call({ tool: 'Bash', command: edit })
  await clock.settle()
  expect(calls).toHaveLength(2)
})

test('a forced read skipped for the 60 second gap follows once, when the gap has passed', async ($, on) => {
  on('tool.call', () => ({ result: { ok: true } }))
  const calls = sharedGh(on, new Map(), { remaining: 4000, isFailing: false })
  const clock = await start($, on, GITHUB_CONFIG)
  await $.tool.call({ tool: 'Bash', command: 'gh issue close 7' })
  await clock.settle()
  expect(calls).toHaveLength(1)

  await advance($, clock, 2 * MINUTE)
  expect(calls).toHaveLength(2)
  await advance($, clock, 4 * MINUTE)
  expect(calls).toHaveLength(2)
})

test('a forced read that finds a fresh cache after taking the lock is still owed', async ($, on) => {
  on('tool.call', () => ({ result: { ok: true } }))
  const files = new Map<string, string>()
  const state: Parameters<typeof sharedGh>[2] = { remaining: 4000, isFailing: false }
  const calls = sharedGh(on, files, state)
  const clock = await start($, on, GITHUB_CONFIG)
  await advance($, clock, 8 * MINUTE)

  // Another session writes its read between this session's look at the cache and its lock.
  state.onLock = () => {
    state.onLock = undefined
    files.set(CACHE_FILE, JSON.stringify({ fetchedAt: Date.UTC(2026, 10, 16, 12, 8), loaded: { groups: [] } }))
  }
  await $.tool.call({ tool: 'Bash', command: 'gh issue close 7' })
  await clock.settle()
  expect(calls).toHaveLength(1)

  await advance($, clock, 2 * MINUTE)
  expect(calls).toHaveLength(2)
})

test('the points left in the last GraphQL answer stop reads, whatever gh api rate_limit says', async ($, on) => {
  const state = { remaining: 4000, isFailing: false, graphql: { remaining: 81, resetAt: '2026-11-16T12:40:00Z' } }
  const calls = sharedGh(on, new Map(), state)
  const clock = await start($, on, GITHUB_CONFIG)
  await advance($, clock, 12 * MINUTE)
  expect(calls).toHaveLength(1)
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await ui.find({ type: 'Text', text: /Only 81 GitHub GraphQL points/ }))?.text).toBeDefined()
  await ui.unmount()

  // After the reset the old answer says nothing.
  await advance($, clock, 32 * MINUTE)
  expect(calls).toHaveLength(2)
})

test('a low gh api rate_limit does not stop a read when the last GraphQL answer had points left', async ($, on) => {
  const state = { remaining: 4000, isFailing: false, graphql: { remaining: 3433, resetAt: '2026-11-16T13:00:00Z' } }
  const calls = sharedGh(on, new Map(), state)
  const clock = await start($, on, GITHUB_CONFIG)
  state.remaining = 81
  await advance($, clock, 12 * MINUTE)
  expect(calls).toHaveLength(2)
})

test('a forced read that the engine cut is still owed, also when it left its lock', async ($, on) => {
  const files = new Map<string, string>()
  const state = { remaining: 4000, isFailing: false, isCut: false }
  const calls = sharedGh(on, files, state)
  const clock = await start($, on, GITHUB_CONFIG)
  await advance($, clock, MINUTE)
  calls.length = 0

  // The person interrupts the command: its read is cut, and so is the removal of the lock.
  state.isCut = true
  await $.command.run({ command: 'orchestrator-tasks' })
  await clock.settle()
  expect(files.has(`${CACHE_FILE}.lock`)).toBe(true)
  state.isCut = false

  // The shared read is under ten minutes old, so only a forced read asks GitHub.
  await advance($, clock, 4 * MINUTE)
  expect(calls).toEqual(FULL_SCAN)
  await advance($, clock, 2 * MINUTE)
  expect(calls).toEqual(FULL_SCAN)
})

test('session.start does not wait for a GitHub task source', async ($, on) => {
  shells.add(on)
  on('process.run', (_, e) => (e.argv[0] === 'gh' ? new Promise<never>(() => undefined) : NO_STATE))

  // A session.start that waited for the hung scan would never resolve here.
  await start($, on, GITHUB_CONFIG)
})

/** Answers the small model's label for each prompt, and records what it was asked. */
const labels = (on: Parameters<TestBody>[1], label: string) => {
  const asked: string[] = []
  on('model.classify', (_, e) => {
    asked.push(e.text)

    return { value: label }
  })

  return asked
}

const TYPED = { kind: 'composer' } as const

/** Raises one turn of the main loop: the prompt as the person typed it, then the turn's end with `answer`. */
const turn = async ($: Parameters<TestBody>[0], on: Parameters<TestBody>[1], prompt: string, answer: string, turnId: string) => {
  await $.prompt.submit({ text: prompt, wait: false, origin: TYPED })
  await $.turn.complete({ answer, durationMs: 1000, isAborted: false, turnId, reason: 'answer' })
}

const answerTurns = (on: Parameters<TestBody>[1]) => {
  on('prompt.submit', (_, e) => ({ text: e.text }))
  on('turn.complete', (_, e) => ({ text: e.answer }))
}

test('a question and its answer show under the tasks, collapsed, and expand and dismiss on press', async ($, on) => {
  const asked = labels(on, 'question')
  answerTurns(on)
  const clock = await start($, on, undefined, { '/repo/TASKS.md': '## Doing\n- [ ] One task' })
  await turn($, on, 'What does ban_time do in pgcat?\nIt keeps failing.', 'It bans a **server** for 60 seconds.', 't1')
  await clock.settle()

  expect(asked).toHaveLength(1)
  expect(asked[0]).toContain('A polite request phrased as a question is a task')
  expect(asked[0]).toContain('What does ban_time do in pgcat?')
  for (const surface of ['terminal', 'desktop'] as const) {
    const ui = await $.ui.mount({ ...PANE, surface })
    expect((await ui.find({ type: 'Text', text: /One task/ }))?.text).toBe('--   One task')
    expect((await ui.find({ type: 'Text', text: /^QUESTIONS$/ }))?.text).toBe('QUESTIONS')
    expect(await ui.find({ type: 'Button', key: 'toggle-t1' })).toEqual(
      expect.objectContaining({ text: '▸ What does ban_time do in pgcat?' }),
    )
    expect(await ui.find({ type: 'Button', key: 'dismiss-t1' })).toEqual(expect.objectContaining({ text: '✕' }))
    expect(await ui.find({ type: 'Markdown', key: 'answer-t1' })).toBeUndefined()

    await ui.press({ key: 'toggle-t1' })
    expect(await ui.find({ type: 'Button', key: 'toggle-t1' })).toEqual(
      expect.objectContaining({ text: '▾ What does ban_time do in pgcat?' }),
    )
    expect(await ui.find({ type: 'Markdown', key: 'answer-t1' })).toEqual(
      expect.objectContaining({ text: 'It bans a **server** for 60 seconds.' }),
    )
    await ui.press({ key: 'toggle-t1' })
    expect(await ui.find({ type: 'Markdown', key: 'answer-t1' })).toBeUndefined()
    await ui.unmount()
  }

  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  await ui.press({ key: 'dismiss-t1' })
  expect(await ui.find({ type: 'Text', text: /QUESTIONS/ })).toBeUndefined()
  expect(await ui.find({ type: 'Button', key: 'toggle-t1' })).toBeUndefined()
  await ui.unmount()
})

test('a task, a polite request the model labels task, is not tracked', async ($, on) => {
  labels(on, 'task')
  answerTurns(on)
  const clock = await start($, on)
  await turn($, on, 'Can we remove the Work source?', 'Done. I removed it.', 't1')
  await clock.settle()

  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await ui.find({ type: 'Text', text: /QUESTIONS/ })).toBeUndefined()
  await ui.unmount()
})

test('slash commands, shell lines, notifications, subagent turns, aborted turns and a failed label are not tracked', async ($, on) => {
  let isFailing = false
  const asked: string[] = []
  on('model.classify', (_, e) => {
    asked.push(e.text)

    return isFailing ? { deny: 'model unavailable' } : { value: 'question' }
  })
  answerTurns(on)
  const clock = await start($, on)

  await turn($, on, '/orchestrator-tasks', 'Opened.', 't1')
  await turn($, on, '! ls', 'a b', 't2')
  await $.prompt.submit({ text: 'What finished?', wait: false, origin: { kind: 'task-notification' } })
  await $.turn.complete({ answer: 'The build.', durationMs: 1, isAborted: false, turnId: 't2b', reason: 'answer' })
  await $.prompt.submit({ text: 'Why is the sky blue?', wait: false, origin: TYPED })
  await $.turn.complete({ answer: 'Rayleigh scattering.', durationMs: 1, isAborted: false, turnId: 'a1', reason: 'answer', agentId: 'agent-1' })
  await $.turn.complete({ answer: '', durationMs: 1, isAborted: true, turnId: 't3', reason: 'aborted' })
  isFailing = true
  await turn($, on, 'What is a PDB?', 'A PodDisruptionBudget.', 't4')
  await clock.settle()

  expect(asked).toHaveLength(2)
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await ui.find({ type: 'Text', text: /QUESTIONS/ })).toBeUndefined()
  await ui.unmount()
})

test('the newest question is drawn first, and at most ten are kept', async ($, on) => {
  labels(on, 'question')
  answerTurns(on)
  const clock = await start($, on)
  for (let i = 1; i <= 12; i += 1) await turn($, on, `Question ${i}?`, `Answer ${i}.`, `t${i}`)
  await clock.settle()

  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await ui.find({ type: 'Button', key: 'toggle-t1' })).toBeUndefined()
  expect(await ui.find({ type: 'Button', key: 'toggle-t2' })).toBeUndefined()
  expect(await ui.find({ type: 'Button', key: 'toggle-t3' })).toBeDefined()
  const all = await drawn(ui)
  expect(all.indexOf('Question 12?')).toBeLessThan(all.indexOf('Question 11?'))
  expect(await ui.find({ type: 'Button', key: 'toggle-t12' })).toEqual(expect.objectContaining({ text: '▸ Question 12?' }))
  await ui.unmount()
})

test('outside a git repository with no config file, the pane reads TASKS.md in the folder and shows no error', async ($, on) => {
  let mcpCalls = 0
  on('mcp.call', () => {
    mcpCalls += 1

    return answer(TASKS)
  })
  const calls = gh(on)
  on('fs.exists', (_, e) => ({ value: e.path === '/home/someone/notes/TASKS.md' }))
  on('fs.read', (_, e) => ({ value: e.path === '/home/someone/notes/TASKS.md' ? '## Doing\n- [ ] [High] Call the ISP' : '' }))
  noState(on)
  on('command.register', (_, e) => {
    expect(e.name).toBe('orchestrator-tasks')

    return { value: { command: e.name } }
  })
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  on('session.repo', () => ({ value: null }))
  on('session.cwd', () => ({ value: '/home/someone/notes' }))
  const clock = mock.clock(on, { now: Date.UTC(2026, 10, 16, 12, 0) })
  await $.session.start({ cwd: '/home/someone/notes', surface: 'terminal', isInteractive: true })
  await clock.settle()

  expect(mcpCalls).toBe(0)
  expect(calls).toEqual([])
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await ui.find({ type: 'Text', text: /Could not read/ })).toBeUndefined()
  expect((await ui.find({ type: 'Text', text: /Call the ISP/ }))?.text).toBe('HIGH Call the ISP')
  await ui.unmount()
})

test('text with no task line is an error, not an empty list', async ($, on) => {
  on('mcp.call', () => ({ value: { content: [{ type: 'text', text: 'Project not found: shop' }], isError: false } }))
  await start($, on, MCP_CONFIG)

  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await ui.find({ type: 'Text', text: /Could not read/ }))?.text).toMatch(/^Could not read tasks \(kanzo: no task list; /)
  expect(await ui.find({ type: 'Text', text: /Loading|Nothing in progress/ })).toBeUndefined()
  await ui.unmount()
})

test('a "no tasks" answer is an empty list, and statuses that differ only in case are one group', async ($, on) => {
  let reply = 'No tasks.'
  on('mcp.call', () => ({ value: { content: [{ type: 'text', text: reply }], isError: false } }))
  const clock = await start($, on, MCP_CONFIG)

  let ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await ui.find({ type: 'Text', text: /Could not read/ })).toBeUndefined()
  expect(await drawn(ui)).toBe('Nothing in progress.')
  await ui.unmount()

  reply = 'shop#1 [Doing] One\nshop#2 [doing] Two\nshop#3 [review] Three'
  await advance($, clock, 2 * 60 * 1000)
  ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await rowTexts(ui, ['One', 'Two'])).toEqual(['#1 One', '#2 Two'])
  expect(await ui.find({ type: 'Text', text: /Three/ })).toBeUndefined()
  await ui.unmount()
})

test('the period timer reads on the session.start $, and a draw reads nothing', async ($, on) => {
  let reply = 'shop#1 [Doing] One'
  let mcpCalls = 0
  on('mcp.call', () => {
    mcpCalls += 1

    return { value: { content: [{ type: 'text', text: reply }], isError: false } }
  })
  const clock = await start($, on, MCP_CONFIG)
  expect(mcpCalls).toBe(1)

  reply = 'shop#1 [Doing] One\nshop#2 [Doing] Two'
  await clock.advance(2 * 60 * 1000)
  expect(mcpCalls).toBe(2)

  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(mcpCalls).toBe(2)
  expect((await ui.find({ type: 'Text', text: /Two/ }))?.text).toBe('#2 Two')
  await ui.unmount()
})

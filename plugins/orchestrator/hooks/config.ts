import { isRecord, tryJson } from './json'

/** The project file that picks the pane's task sources, relative to the repository root. */
export const CONFIG_FILE = '.claude/orchestrator-tasks.json'

const DEFAULT_STATUSES = ['Doing', 'In progress', 'Review']

/** The checklist file a project with no config file gets, relative to the repository root. */
export const DEFAULT_MARKDOWN_PATH = 'TASKS.md'

export type MarkdownSource = {
  type: 'markdown'
  /** The checklist file, relative to the repository root. */
  path: string
  /** The headings to list, in the order drawn; absent, every heading but `Done`. */
  statuses?: string[]
}

export type GithubSource = {
  type: 'github'
  /** The user or organization that owns the Projects; absent, the owner of the `origin` remote. */
  owner?: string
  /** Project titles to read; absent, every open Project of the owner. */
  projects?: string[]
  /** The Status values to list, in the order drawn. */
  statuses: string[]
}

export type McpSource = {
  type: 'mcp'
  /** The server's name as /mcp lists it, for example `kanzo`. */
  server: string
  /** The tool that lists the tasks. Its name must start with a read verb (see READ_VERB). */
  tool: string
  /** The arguments of the list tool, for example `{ "project": "home" }`. */
  args: Record<string, unknown>
  /** The status values to list, in the order drawn; absent, every status but a done one. */
  statuses?: string[]
}

export type Source = MarkdownSource | GithubSource | McpSource

/** The sources a project without a config file gets: the checklist file `TASKS.md`. */
export const DEFAULT_SOURCES: Source[] = [{ type: 'markdown', path: DEFAULT_MARKDOWN_PATH }]

/**
 * The pane calls the list tool every 2 minutes with no permission prompt, and a
 * repository file names it. So only a tool whose name starts with a read verb
 * may be named: `list_tasks`, `getTasks` and `search-issues` pass, and
 * `create_task` or `send_message` fail. `query` is left out on purpose: a
 * database `query` tool runs whatever its arguments say.
 */
export const READ_VERB = /^(?:list|get|search|read|find)(?:$|[_\-.]|[A-Z])/i

const isNames = (value: unknown): value is string[] =>
  Array.isArray(value) && value.length > 0 && value.every(v => typeof v === 'string' && v !== '')

const isName = (value: unknown): value is string => typeof value === 'string' && value.trim() !== ''

/** A relative path that stays inside the repository: no leading `/` or `~`, no `..` part. */
const isInsidePath = (value: string) =>
  !/^[/~\\]/.test(value) && !/^[A-Za-z]:/.test(value) && !value.split(/[/\\]/).some(part => part === '..')

const statusesOf = (value: Record<string, unknown>, at: string) => {
  if (value.statuses !== undefined && !isNames(value.statuses)) throw new Error(`${at}.statuses must be a list of names`)

  return value.statuses
}

const toMarkdown = (value: Record<string, unknown>, at: string): MarkdownSource => {
  if (value.path !== undefined && !isName(value.path)) throw new Error(`${at}.path must be a file path`)
  const path = value.path ?? DEFAULT_MARKDOWN_PATH
  if (!isInsidePath(path)) throw new Error(`${at}.path must be relative to the repository, with no ".."`)
  const statuses = statusesOf(value, at)

  return { type: 'markdown', path, ...(statuses === undefined ? {} : { statuses }) }
}

const toGithub = (value: Record<string, unknown>, at: string): GithubSource => {
  if (value.owner !== undefined && !isName(value.owner)) throw new Error(`${at}.owner must be a name`)
  if (value.projects !== undefined && !isNames(value.projects)) throw new Error(`${at}.projects must be a list of titles`)

  return {
    type: 'github',
    ...(value.owner === undefined ? {} : { owner: value.owner }),
    ...(value.projects === undefined ? {} : { projects: value.projects }),
    statuses: statusesOf(value, at) ?? DEFAULT_STATUSES,
  }
}

const toMcp = (value: Record<string, unknown>, at: string): McpSource => {
  if (!isName(value.server)) throw new Error(`${at}.server must be the name of an MCP server`)
  if (!isName(value.tool)) throw new Error(`${at}.tool must be the name of the tool that lists the tasks`)
  if (!READ_VERB.test(value.tool)) {
    throw new Error(`${at}.tool must start with list, get, search, read or find`)
  }
  if (value.args !== undefined && (!isRecord(value.args) || Array.isArray(value.args))) {
    throw new Error(`${at}.args must be an object`)
  }
  const statuses = statusesOf(value, at)

  return {
    type: 'mcp',
    server: value.server,
    tool: value.tool,
    args: (value.args as Record<string, unknown> | undefined) ?? {},
    ...(statuses === undefined ? {} : { statuses }),
  }
}

const toSource = (value: unknown, at: string): Source => {
  if (!isRecord(value) || Array.isArray(value)) throw new Error(`${at} must be an object`)
  if (value.type === 'markdown') return toMarkdown(value, at)
  if (value.type === 'github') return toGithub(value, at)
  if (value.type === 'mcp') return toMcp(value, at)

  throw new Error(`${at}.type must be "markdown", "github" or "mcp"`)
}

/**
 * Reads the sources out of the config file's text. Throws with one short
 * reason when the text is not JSON or a field has the wrong form, so a typing
 * error in the file shows in the pane and is never read as "use the defaults".
 */
export const parseConfig = (text: string): Source[] => {
  const parsed = tryJson(text)
  if (!parsed.ok) throw new Error('it is not JSON')
  const { value } = parsed
  if (!isRecord(value) || !Array.isArray(value.sources) || value.sources.length === 0) {
    throw new Error('"sources" must be a list with one source or more')
  }

  return value.sources.map((source, i) => toSource(source, `sources[${i}]`))
}

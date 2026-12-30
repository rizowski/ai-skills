import type { Loaded, TaskGroup, TaskRow } from '../types'
import type { GithubSource } from './config'
import { readCached } from './cache'
import type { Cached, Limit, Run } from './cache'
import { isRecord, tryJson } from './json'

export const GITHUB_LABEL = 'GitHub'

export type { Run }

type Item = { number: number; title: string; status: string; repository: string }

/**
 * Reads `owner/name` out of a git remote URL on any host, in the https or
 * the ssh form. Resolves undefined when the URL has neither form.
 */
const repoOfRemote = (remote: string | null | undefined) => {
  const found = /[/:]([^/:]+)\/([^/]+?)(?:\.git)?\/?$/.exec(remote ?? '')

  return found?.[1] === undefined || found[2] === undefined ? undefined : { owner: found[1], name: found[2] }
}

/** Runs `gh` and parses its JSON; throws with the first line of stderr when it fails. */
const ghJson = async (run: Run, args: string[]): Promise<unknown> => {
  const command = `gh ${args.slice(0, 2).join(' ')}`
  const { exitCode, stdout, stderr } = await run(['gh', ...args])
  if (exitCode !== 0) {
    const why = stderr.trim().split('\n')[0]?.slice(0, 120) ?? ''
    throw new Error(`${command} failed${why === '' ? '' : `: ${why}`}`)
  }
  const parsed = tryJson(stdout)
  if (!parsed.ok) throw new Error(`${command} did not answer JSON`)

  return parsed.value
}

// Both queries ask for `rateLimit`: the cache stops reading when few points are left.

/** The fields of an item that the pane uses. Draft items have no number, so `content` is empty for them. */
const ITEM_PAGE = `pageInfo{hasNextPage endCursor} nodes{fieldValueByName(name:"Status"){... on ProjectV2ItemFieldSingleSelectValue{name}} content{... on Issue{number title repository{nameWithOwner}} ... on PullRequest{number title repository{nameWithOwner}}}}`

/** Every Project of the owner with its first page of items. Both queries take `$q`, a Project view filter that GitHub applies. */
const PROJECTS_QUERY = `query($owner:String!,$q:String!){rateLimit{cost remaining resetAt} repositoryOwner(login:$owner){... on ProjectV2Owner{projectsV2(first:100){nodes{number title closed items(first:100,query:$q){${ITEM_PAGE}}}}}}}`

const PAGE_QUERY = `query($owner:String!,$q:String!,$number:Int!,$after:String!){rateLimit{cost remaining resetAt} repositoryOwner(login:$owner){... on ProjectV2Owner{projectV2(number:$number){items(first:100,after:$after,query:$q){${ITEM_PAGE}}}}}}`

/** Runs one query and returns `data.repositoryOwner`. */
const ghOwner = async (run: Run, query: string, vars: string[], onLimit?: (limit: Limit) => void) => {
  const answer = await ghJson(run, ['api', 'graphql', ...vars, '-f', `query=${query}`])
  const data = isRecord(answer) && isRecord(answer.data) ? answer.data : undefined
  if (isRecord(data?.rateLimit)) {
    const { remaining, resetAt } = data.rateLimit
    const reset = typeof resetAt === 'string' ? Date.parse(resetAt) : NaN
    if (typeof remaining === 'number' && Number.isFinite(reset)) onLimit?.({ remaining, resetAt: reset })
  }
  if (!isRecord(data?.repositoryOwner)) throw new Error('gh api graphql gave no owner')

  return data.repositoryOwner
}

const toProject = (value: unknown) =>
  isRecord(value) && typeof value.number === 'number' && typeof value.title === 'string' && value.closed !== true
    ? [{ number: value.number, title: value.title, items: value.items }]
    : []

const toItem = (value: unknown): Item[] => {
  if (!isRecord(value) || !isRecord(value.content)) return []
  const { number, title, repository } = value.content
  const status = isRecord(value.fieldValueByName) ? value.fieldValueByName.name : undefined

  return typeof number === 'number' && typeof title === 'string' && isRecord(repository) && typeof repository.nameWithOwner === 'string'
    ? [{ number, title, repository: repository.nameWithOwner, status: typeof status === 'string' ? status : '' }]
    : []
}

/** The items of one page of a Project, and the cursor of the next page when there is one. */
const toPage = (page: unknown) => {
  const nodes = isRecord(page) && Array.isArray(page.nodes) ? page.nodes : []
  const info = isRecord(page) && isRecord(page.pageInfo) ? page.pageInfo : undefined

  return {
    items: nodes.flatMap(toItem),
    after: info?.hasNextPage === true && typeof info.endCursor === 'string' ? info.endCursor : undefined,
  }
}

/** Groups the items by Status in the order of `statuses` (matched without regard to case), each group sorted by issue number. */
const groupByStatus = (items: Item[], statuses: string[]): TaskGroup[] =>
  statuses
    .map(status => ({
      id: status,
      tasks: items
        .filter(item => item.status.toLowerCase() === status.toLowerCase())
        .sort((a, b) => a.number - b.number)
        .map(
          ({ number, title, repository }): TaskRow => ({
            id: `${repository}#${number}`,
            title,
            tag: `#${number}`,
            tone: 'subtle',
            isBlocked: false,
          }),
        )
        .filter((row, i, rows) => rows.findIndex(r => r.id === row.id) === i),
    }))
    .filter(group => group.tasks.length > 0)

/** The cache a read goes through; `key` is built here from the source and the repository. */
export type GithubCache = Omit<Cached, 'key'>

const cacheKey = (source: GithubSource, owner: string, name: string | undefined) =>
  `github-v2-${[owner, name ?? '', (source.projects ?? ['*']).join(','), source.statuses.join(',')].join('__').replace(/[^A-Za-z0-9._,-]/g, '_')}.json`

/**
 * Reads the issues and pull requests of this repository from the owner's
 * GitHub Projects with `gh api graphql`, and keeps those whose Status is listed.
 * GitHub filters by repository and Status, so one query (1 point) reads every
 * Project; a Project with more than 100 matching items costs one more query
 * for each further page. Throws when `gh` fails, when no owner is known, or
 * when a listed Project title does not exist.
 */
const readProjects = async (
  source: GithubSource,
  remote: string | null | undefined,
  run: Run,
  onLimit?: (limit: Limit) => void,
): Promise<Loaded> => {
  const repo = repoOfRemote(remote)
  const owner = source.owner ?? repo?.owner
  if (owner === undefined) throw new Error('no owner: the repository has no origin remote')

  const here = repo === undefined ? undefined : `${repo.owner}/${repo.name}`.toLowerCase()
  const statuses = source.statuses.map(status => `"${status.replace(/"/g, '')}"`).join(',')
  const filter = [...(here === undefined ? [] : [`repo:${here}`]), `status:${statuses}`].join(' ')
  const vars = ['-f', `owner=${owner}`, '-f', `q=${filter}`]

  const { projectsV2 } = await ghOwner(run, PROJECTS_QUERY, vars, onLimit)
  const open = isRecord(projectsV2) && Array.isArray(projectsV2.nodes) ? projectsV2.nodes.flatMap(toProject) : []
  const missing = (source.projects ?? []).filter(title => !open.some(p => p.title === title))
  if (missing.length > 0) throw new Error(`${owner} has no open Project titled "${missing.join('", "')}"`)
  const wanted = source.projects === undefined ? open : open.filter(p => source.projects?.includes(p.title))

  const lists = await Promise.all(
    wanted.map(async p => {
      let { items, after } = toPage(p.items)
      while (after !== undefined) {
        // -F makes the number an Int; the strings go with -f, so an all-digit one stays a string.
        const { projectV2 } = await ghOwner(run, PAGE_QUERY, [...vars, '-F', `number=${p.number}`, '-f', `after=${after}`], onLimit)
        const next = toPage(isRecord(projectV2) ? projectV2.items : undefined)
        items = items.concat(next.items)
        after = next.after
      }

      return items
    }),
  )
  const items = lists.flat().filter(item => here === undefined || item.repository.toLowerCase() === here)

  return { groups: groupByStatus(items, source.statuses) }
}

/**
 * Reads the tasks of the GitHub source. With `cache`, every session shares one
 * read (see readCached); without it, every call reads GitHub.
 */
export const loadGithub = async (
  source: GithubSource,
  remote: string | null | undefined,
  run: Run,
  cache?: GithubCache,
): Promise<Loaded> => {
  if (cache === undefined) return readProjects(source, remote, run)
  const repo = repoOfRemote(remote)
  const owner = source.owner ?? repo?.owner
  if (owner === undefined) throw new Error('no owner: the repository has no origin remote')

  return readCached({ ...cache, key: cacheKey(source, owner, repo?.name) }, onLimit => readProjects(source, remote, run, onLimit))
}

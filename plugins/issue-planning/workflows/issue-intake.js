export const meta = {
  name: "issue-intake",
  description:
    "Read-only intake for a feature request or bug report: related GitHub issues, current code, open questions",
  whenToUse:
    'Called by the feature-planning and bug-report skills of the issue-planning plugin. Requires args {kind: "feature"|"bug", repo, title, summary}; repo is owner/name; optional {group, paths, keywords}; group is a group label from the repo tracking doc, if the repo has groups. It never writes to GitHub or to files; the calling session asks the user and files the issue.',
  phases: [
    { title: "Scout", detail: "GitHub issues and current code, side by side" },
    { title: "Questions", detail: "one critic lists what is still unclear" },
  ],
};

// `args` can arrive as a JSON string, depending on the caller. Accept both.
const ARGS =
  typeof args === "string"
    ? (() => {
        try {
          return JSON.parse(args);
        } catch {
          throw new Error("issue-intake: args is not valid JSON");
        }
      })()
    : args;

const kind = ARGS && ARGS.kind;
if (kind !== "feature" && kind !== "bug") {
  throw new Error('issue-intake requires args.kind: "feature" or "bug"');
}
for (const key of ["repo", "title", "summary"]) {
  if (!ARGS[key] || typeof ARGS[key] !== "string") {
    throw new Error(`issue-intake requires args.${key} as a string`);
  }
}
if (!/^[^/\s]+\/[^/\s]+$/.test(ARGS.repo)) {
  throw new Error("issue-intake: args.repo must be owner/name (it has no \"/\")");
}
// A string or a list of strings. Anything else gives an empty list.
const toList = (v) =>
  (Array.isArray(v) ? v : typeof v === "string" ? [v] : []).filter(
    (x) => typeof x === "string" && x.trim(),
  );
const group = typeof ARGS.group === "string" && ARGS.group ? ARGS.group : null;
const paths = toList(ARGS.paths);
const keywords = toList(ARGS.keywords);

const request = [
  `Kind: ${kind}`,
  `Repository: ${ARGS.repo}`,
  `Group label: ${group ?? "(none: this repo has no group label)"}`,
  `Title: ${ARGS.title}`,
  `Summary: ${ARGS.summary}`,
  `Paths: ${paths.length ? paths.join(", ") : "(none given)"}`,
  `Keywords: ${keywords.length ? keywords.join(", ") : "(none given)"}`,
].join("\n");

const MATCH = {
  type: "object",
  properties: {
    id: { type: "string" },
    title: { type: "string" },
    status: { type: "string" },
    why: { type: "string" },
  },
  required: ["id", "title", "why"],
};

const BOARD_SCHEMA = {
  type: "object",
  properties: {
    duplicates: { type: "array", items: MATCH },
    related: { type: "array", items: MATCH },
  },
  required: ["duplicates", "related"],
};

const CODE_SCHEMA = {
  type: "object",
  properties: {
    findings: {
      type: "array",
      items: {
        type: "object",
        properties: {
          path: { type: "string" },
          what: { type: "string" },
        },
        required: ["path", "what"],
      },
    },
    notes: { type: "string" },
  },
  required: ["findings"],
};

const QUESTIONS_SCHEMA = {
  type: "object",
  properties: {
    questions: {
      type: "array",
      items: {
        type: "object",
        properties: {
          question: { type: "string" },
          why: { type: "string" },
          options: { type: "array", items: { type: "string" } },
        },
        required: ["question", "why"],
      },
    },
  },
  required: ["questions"],
};

const codeTask =
  kind === "feature"
    ? "Find what exists today that this feature would extend or change: screens, routes, endpoints, schema tables, shared packages. Note anything that already does part of it."
    : "Find the code that most likely runs on the path of this fault: the screen or route, the endpoint, the data access. Note any obvious cause, but do not claim it is confirmed.";

phase("Scout");
// A failed scout gives null, so it cannot reject `parallel` and lose the other result.
const orNull = async (run, name) => {
  try {
    return await run();
  } catch (e) {
    log(`${name} failed: ${e && e.message ? e.message : e}`);
    return null;
  }
};
const [board, code] = await parallel([
  () =>
    orNull(() =>
      agent(`Find GitHub issues that duplicate or relate to this ${kind}.\n\n${request}`, {
        label: "scout:issues",
        phase: "Scout",
        // A plugin agent has a namespaced type.
        agentType: "issue-planning:issue-scout",
        schema: BOARD_SCHEMA,
      }),
      "issue scout",
    ),
  () =>
    orNull(() =>
      agent(
        `Read-only. Search this repository, starting from the given paths, and from the keywords if no path fits. ${codeTask} Give repository-relative paths. Do not edit anything.\n\n${request}`,
        { label: "scout:code", phase: "Scout", agentType: "Explore", schema: CODE_SCHEMA },
      ),
      "code scout",
    ),
]);

// A session that began before the plugin was installed cannot find the agent.
if (!board)
  log("Issue scout returned nothing; related issues are unknown, search by hand (issue-filing.md)");
if (!code) log("Code scout returned nothing; current code is unknown");

const checklist =
  kind === "feature"
    ? "who it is for; the problem today; scope in and out; data and where it lives; permissions and tenants; error, empty and offline cases; platforms; whether it needs a design; how to know that it works (acceptance criteria)"
    : "steps to reproduce; expected result; actual result; environment (app or service, platform, version or commit, local or production); how often it happens; severity; evidence such as error text or logs";

phase("Questions");
const critic = await agent(
  [
    `You review a draft ${kind} before it is filed. Use no tools; work only from the text below.`,
    `List the questions that the user must still answer. Cover this checklist: ${checklist}.`,
    "Leave out what the summary or the scout results already answer. Each question must change the plan or the report. Give two to four short options when the answer is a choice. At most eight questions, most important first.",
    "",
    request,
    "",
    `Issue scout result: ${JSON.stringify(board)}`,
    `Code scout result: ${JSON.stringify(code)}`,
  ].join("\n"),
  { label: "critic", phase: "Questions", schema: QUESTIONS_SCHEMA, effort: "low" },
);

return {
  kind,
  repo: ARGS.repo,
  group,
  // "failed" means the issue scout returned nothing. Null lists then do NOT mean "no duplicates".
  issueSearch: board ? "ok" : "failed",
  duplicates: board?.duplicates ?? null,
  related: board?.related ?? null,
  code: code?.findings ?? null,
  codeNotes: code?.notes ?? null,
  questions: critic?.questions ?? null,
};

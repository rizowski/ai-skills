/** The longest one `gh` or shell call may run. A timeout is a failed read (it backs off); only the engine's own abort is not. */
export const GH_TIMEOUT_MS = 20000

export const truncate = (text: string, width: number) =>
  text.length <= width ? text : `${text.slice(0, Math.max(1, width - 1))}…`

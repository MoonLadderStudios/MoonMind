// Shared fetch fixture for page tests: a route table instead of copy-pasted
// `if (url.includes(...)) return Promise.resolve({ ok, json })` chains.

export type FetchMatcher = string | RegExp | ((url: string, init?: RequestInit) => boolean);
type FetchReplyFn = (url: string, init: RequestInit | undefined, input: RequestInfo | URL) => unknown;
/** A JSON body, a Response-like object, or a function that returns either per call. */
export type FetchReply = FetchReplyFn | object | string | number | boolean | null | undefined;
export type FetchRoute = readonly [FetchMatcher, FetchReply];

/** The minimal `{ ok, json }` response the dashboard code reads. */
export function jsonResponse(body: unknown, { ok = true, status }: { ok?: boolean; status?: number } = {}): Response {
  return { ok, ...(status === undefined ? {} : { status }), json: async () => body } as Response;
}

function isResponseLike(value: unknown): boolean {
  return typeof value === 'object' && value !== null
    && (typeof (value as { then?: unknown }).then === 'function' || typeof (value as { json?: unknown }).json === 'function');
}

function reply(value: FetchReply, url: string, init: RequestInit | undefined, input: RequestInfo | URL): Promise<Response> {
  const resolved = typeof value === 'function' ? (value as FetchReplyFn)(url, init, input) : value;
  return Promise.resolve(isResponseLike(resolved) ? resolved as Response | Promise<Response> : jsonResponse(resolved));
}

function matches(matcher: FetchMatcher, url: string, init?: RequestInit): boolean {
  if (typeof matcher === 'string') return url.includes(matcher);
  if (matcher instanceof RegExp) return matcher.test(url);
  return matcher(url, init);
}

/**
 * A fetch implementation that answers with the first route whose matcher fits
 * the URL. A string matches a URL containing it. Unmatched requests get the
 * fallback reply (an empty JSON object unless given).
 */
export function routeFetch(routes: readonly FetchRoute[], fallback: FetchReply = {}) {
  return (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const url = String(input);
    const route = routes.find(([matcher]) => matches(matcher, url, init));
    return reply(route ? route[1] : fallback, url, init, input);
  };
}

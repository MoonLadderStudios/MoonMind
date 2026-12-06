import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  ApiError,
  apiErrorKind,
  fetchApi,
  fetchApiResponse,
  responseError,
} from './client';

function stubFetch(response: Response) {
  const fetchMock = vi.fn().mockResolvedValue(response);
  vi.stubGlobal('fetch', fetchMock);
  return fetchMock;
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('responseError', () => {
  it('exposes the status and the FastAPI string detail as a readable message', async () => {
    const error = await responseError(
      new Response(JSON.stringify({ detail: 'Workflow not found' }), {
        status: 404,
        statusText: 'Not Found',
        headers: { 'Content-Type': 'application/json' },
      }),
    );

    expect(error).toBeInstanceOf(ApiError);
    expect(error.status).toBe(404);
    expect(error.detail).toBe('Workflow not found');
    expect(error.message).toBe('Workflow not found');
  });

  it('reads a structured detail message and code, prefixed with the caller context', async () => {
    const error = await responseError(
      new Response(
        JSON.stringify({ detail: { code: 'invalid_execution_query', message: 'bad state' } }),
        { status: 422, statusText: 'Unprocessable Entity', headers: { 'Content-Type': 'application/json' } },
      ),
      'Failed to fetch workflows',
    );

    expect(error.code).toBe('invalid_execution_query');
    expect(error.detail).toEqual({ code: 'invalid_execution_query', message: 'bad state' });
    expect(error.message).toBe('Failed to fetch workflows: bad state');
  });

  it('summarizes validation-error arrays', async () => {
    const error = await responseError(
      new Response(JSON.stringify({ detail: [{ loc: ['body', 'title'], msg: 'Field required' }] }), {
        status: 422,
        headers: { 'Content-Type': 'application/json' },
      }),
    );

    expect(error.message).toBe('Field required');
  });

  it('falls back to the status text instead of echoing an HTML error page', async () => {
    const error = await responseError(
      new Response('<html><body><h1>502 Bad Gateway</h1></body></html>', {
        status: 502,
        statusText: 'Bad Gateway',
        headers: { 'Content-Type': 'text/html' },
      }),
      'Failed to fetch workflow',
    );

    expect(error.message).toBe('Failed to fetch workflow: Bad Gateway');
    expect(error.body).toContain('502 Bad Gateway');
  });

  it('describes an empty error response by its status code', async () => {
    const error = await responseError(new Response(null, { status: 503 }));

    expect(error.message).toBe('Request failed with HTTP 503');
  });
});

describe('apiErrorKind', () => {
  it('classifies errors by HTTP status', () => {
    expect(apiErrorKind(new ApiError(404, 'Not Found', ''))).toBe('not_found');
    expect(apiErrorKind(new ApiError(410, 'Gone', ''))).toBe('not_found');
    expect(apiErrorKind(new ApiError(401, 'Unauthorized', ''))).toBe('unauthorized');
    expect(apiErrorKind(new ApiError(403, 'Forbidden', ''))).toBe('forbidden');
    expect(apiErrorKind(new ApiError(422, 'Unprocessable', ''))).toBe('client');
    expect(apiErrorKind(new ApiError(503, 'Unavailable', ''))).toBe('unavailable');
    expect(apiErrorKind(new TypeError('Failed to fetch'))).toBe('network');
  });
});

describe('fetchApi', () => {
  it('returns undefined for an empty successful body', async () => {
    stubFetch(new Response('', { status: 200, headers: { 'Content-Type': 'application/json' } }));

    await expect(fetchApi('/api/thing', { method: 'DELETE' })).resolves.toBeUndefined();
  });

  it('returns text for a non-JSON successful body', async () => {
    stubFetch(new Response('plain words', { status: 200, headers: { 'Content-Type': 'text/plain' } }));

    await expect(fetchApi<string>('/api/thing')).resolves.toBe('plain words');
  });

  it('parses JSON bodies', async () => {
    stubFetch(new Response(JSON.stringify({ ok: true }), {
      status: 200,
      headers: { 'Content-Type': 'application/json; charset=utf-8' },
    }));

    await expect(fetchApi<{ ok: boolean }>('/api/thing')).resolves.toEqual({ ok: true });
  });

  it('throws a typed ApiError with the structured detail', async () => {
    stubFetch(new Response(JSON.stringify({ detail: 'Not allowed' }), {
      status: 403,
      statusText: 'Forbidden',
      headers: { 'Content-Type': 'application/json' },
    }));

    const error = await fetchApi('/api/thing').catch((caught: unknown) => caught);

    expect(error).toBeInstanceOf(ApiError);
    expect((error as ApiError).status).toBe(403);
    expect((error as ApiError).message).toBe('Not allowed');
  });
});

describe('fetchApiResponse', () => {
  it('returns the unread response so streaming callers can consume the body', async () => {
    stubFetch(new Response('chunk-1chunk-2', { status: 200, headers: { 'Content-Type': 'text/event-stream' } }));

    const response = await fetchApiResponse('/api/stream');

    expect(response.bodyUsed).toBe(false);
    await expect(response.text()).resolves.toBe('chunk-1chunk-2');
  });

  it('rejects non-2xx responses with a typed error', async () => {
    stubFetch(new Response('', { status: 500, statusText: 'Internal Server Error' }));

    await expect(fetchApiResponse('/api/stream')).rejects.toMatchObject({ status: 500 });
  });

  it('passes the caller URL and request options to fetch unchanged', async () => {
    const fetchMock = stubFetch(new Response(null, { status: 204 }));
    const init = { method: 'POST', headers: { Accept: 'application/json' }, body: '{"a":1}' };

    await fetchApiResponse('/api/thing');
    await fetchApiResponse('https://uploads.example.test/object?sig=1', init);

    expect(fetchMock.mock.calls[0]).toEqual(['/api/thing']);
    expect(fetchMock.mock.calls[1]).toEqual(['https://uploads.example.test/object?sig=1', init]);
  });

  it('prefixes context to the response reason', async () => {
    stubFetch(new Response(JSON.stringify({ detail: 'Not allowed' }), {
      status: 403,
      statusText: 'Forbidden',
      headers: { 'Content-Type': 'application/json' },
    }));

    await expect(fetchApiResponse('/api/thing', undefined, 'Failed to load skills')).rejects.toMatchObject({
      status: 403,
      message: 'Failed to load skills: Not allowed',
    });
  });

  it('lets the caller word the message from what the response said', async () => {
    const word = (failure: { status: number; reason: string | null; code: string | null }) =>
      `${failure.reason ?? 'Failed to load skills.'} (${failure.status}${failure.code ? `, ${failure.code}` : ''})`;
    stubFetch(new Response(JSON.stringify({ detail: { code: 'inactive', message: 'Account inactive' } }), {
      status: 403,
      headers: { 'Content-Type': 'application/json' },
    }));
    const worded = await fetchApiResponse('/api/thing', undefined, word).catch((caught: unknown) => caught);
    stubFetch(new Response('', { status: 401 }));
    const fallback = await fetchApiResponse('/api/thing', undefined, word).catch((caught: unknown) => caught);

    expect(worded).toMatchObject({ status: 403, code: 'inactive', message: 'Account inactive (403, inactive)' });
    expect(fallback).toMatchObject({ status: 401, message: 'Failed to load skills. (401)' });
  });

  it('offers the default message to callers that add the status to it', async () => {
    stubFetch(new Response('', { status: 503, statusText: 'Service Unavailable' }));

    await expect(
      fetchApiResponse('/api/thing', undefined, (failure) => `Agents request failed (${failure.status}): ${failure.message}`),
    ).rejects.toMatchObject({ message: 'Agents request failed (503): Service Unavailable' });
  });

  it('keeps the status of a response that has no status text or readable body', async () => {
    stubFetch({ ok: false, status: 404 } as Response);

    await expect(fetchApiResponse('/api/thing')).rejects.toMatchObject({
      status: 404,
      message: 'Request failed with HTTP 404',
    });
  });
});

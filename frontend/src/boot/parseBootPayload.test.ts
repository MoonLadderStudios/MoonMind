// @vitest-environment node
import { describe, it, expect } from 'vitest';
import { BootPayloadSchema } from './parseBootPayload';

describe('parseBootPayload', () => {
  it('parses the payload the server renders', () => {
    expect(BootPayloadSchema.parse({ page: 'dashboard', apiBase: '/api' })).toEqual({
      page: 'dashboard',
      apiBase: '/api',
    });
  });

  it('defaults apiBase', () => {
    expect(BootPayloadSchema.parse({ page: 'test' }).apiBase).toBe('/api');
  });

  it('fails to parse without a page', () => {
    const invalid = { apiBase: '/api' };
    expect(() => BootPayloadSchema.parse(invalid)).toThrow();
  });
});

import { afterEach, describe, expect, it, vi } from 'vitest'

import { ApiError, api } from './client'

describe('api client', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('sends JSON headers and parses response payload', async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ ok: true }), { status: 200 }),
    )
    vi.stubGlobal('fetch', fetchMock)

    const result = await api<{ ok: boolean }>('/api/v1/test', {
      method: 'POST',
      body: JSON.stringify({ hello: 'world' }),
    })

    expect(result).toEqual({ ok: true })
    const [, init] = fetchMock.mock.calls[0]
    const headers = init.headers as Headers
    expect(headers.get('Accept')).toBe('application/json')
    expect(headers.get('Content-Type')).toBe('application/json')
  })

  it('returns undefined on 204 No Content', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(null, { status: 204 })))
    const result = await api<void>('/api/v1/auth/logout', { method: 'POST' })
    expect(result).toBeUndefined()
  })

  it('throws ApiError with backend detail message on non-OK response', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        new Response(JSON.stringify({ detail: 'Требуется одноразовый код 2FA' }), { status: 401 }),
      ),
    )

    await expect(api('/api/v1/auth/login', { method: 'POST' })).rejects.toMatchObject({
      name: 'Error',
      status: 401,
      message: 'Требуется одноразовый код 2FA',
    })
    expect(new ApiError(429, 'Locked')).toBeInstanceOf(Error)
  })
})

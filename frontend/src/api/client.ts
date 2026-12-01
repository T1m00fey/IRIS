export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message)
  }
}

export async function api<T>(path: string, options?: RequestInit): Promise<T> {
  const headers = new Headers(options?.headers)
  headers.set('Accept', 'application/json')
  if (options?.body) headers.set('Content-Type', 'application/json')
  const timeout = AbortSignal.timeout(12000)
  const signal = options?.signal ? AbortSignal.any([options.signal, timeout]) : timeout
  try {
    const response = await fetch(path, { ...options, headers, signal })
    if (!response.ok) {
      const body = await response.json().catch(() => null)
      if (signal.aborted) throw signal.reason
      throw new ApiError(response.status, typeof body?.detail === 'string'
        ? body.detail : 'Не удалось выполнить запрос (' + response.status + ')')
    }
    if (response.status === 204) return undefined as T
    return await response.json() as T
  } catch (error) {
    if (options?.signal?.aborted) throw error
    if (timeout.aborted) throw new ApiError(408, 'Сервер IRIS не ответил вовремя. Проверьте состояние операции перед повтором.')
    if (error instanceof TypeError) {
      throw new ApiError(0, navigator.onLine ? 'Сервер IRIS недоступен.' : 'Нет подключения к интернету.')
    }
    throw error
  }
}

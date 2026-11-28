import { createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode } from 'react'

const FRAME_BYTES = 320
const MAX_QUEUED_BYTES = FRAME_BYTES * 10
const SOCKET_TIMEOUT_MS = 12000

type AudioStatus = 'preparing' | 'connecting' | 'connected' | 'error'
type AudioState = { assignmentId: string; status: AudioStatus; error?: string }
type Session = {
  assignmentId: string
  context: AudioContext
  stream?: MediaStream
  source?: MediaStreamAudioSourceNode
  worklet?: AudioWorkletNode
  socket?: WebSocket
  timer?: number
}
type BrowserCallAudio = {
  state: AudioState | null
  connect: (assignmentId: string, accept?: () => Promise<unknown>) => Promise<void>
}

const BrowserAudioContext = createContext<BrowserCallAudio | null>(null)

export function useBrowserCallAudio() {
  const audio = useContext(BrowserAudioContext)
  if (!audio) throw new Error('Browser audio requires the operator workspace')
  return audio
}

export function BrowserCallAudioProvider({ assignmentId, children }: { assignmentId?: string; children: ReactNode }) {
  const current = useRef<Session | null>(null)
  const [state, setState] = useState<AudioState | null>(null)

  const release = useCallback((session: Session) => {
    if (current.current === session) current.current = null
    window.clearTimeout(session.timer)
    const socket = session.socket
    if (socket) {
      socket.onopen = socket.onerror = socket.onclose = socket.onmessage = null
      socket.close(1000)
    }
    if (session.worklet) {
      session.worklet.onprocessorerror = null
      session.worklet.port.close()
      session.worklet.disconnect()
    }
    session.source?.disconnect()
    for (const track of session.stream?.getTracks() ?? []) track.stop()
    void session.context.close().catch(() => {})
  }, [])

  useEffect(() => {
    return () => { if (current.current) release(current.current) }
  }, [release])

  useEffect(() => {
    if (current.current && current.current.assignmentId !== assignmentId) release(current.current)
  }, [assignmentId, release])

  async function connect(id: string, accept?: () => Promise<unknown>) {
    if (current.current) return
    if (!navigator.mediaDevices?.getUserMedia || !window.AudioContext || !window.AudioWorkletNode) {
      setState({ assignmentId: id, status: 'error', error: 'Откройте кабинет через HTTPS или на localhost для доступа к микрофону.' })
      return
    }
    setState({ assignmentId: id, status: 'preparing' })
    let context: AudioContext
    try {
      context = new AudioContext()
    } catch {
      setState({ assignmentId: id, status: 'error', error: 'Браузер не смог запустить обработку звука.' })
      return
    }
    const session: Session = { assignmentId: id, context }
    current.current = session
    const fail = (message: string) => {
      if (current.current !== session) return
      release(session)
      setState({ assignmentId: id, status: 'error', error: message })
    }
    try {
      const resumed = session.context.resume()
      void resumed.catch(() => {})
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      })
      if (current.current !== session) {
        for (const track of stream.getTracks()) track.stop()
        return
      }
      session.stream = stream
      await resumed
      if (!session.context.audioWorklet) throw new Error('В этом браузере недоступна обработка звука.')
      await session.context.audioWorklet.addModule('/operator-audio.worklet.js')
      if (current.current !== session) return
      session.source = session.context.createMediaStreamSource(stream)
      const worklet = new AudioWorkletNode(session.context, 'iris-operator-call-audio', {
        channelCount: 1, channelCountMode: 'explicit', outputChannelCount: [1],
      })
      session.worklet = worklet
      session.source.connect(worklet).connect(session.context.destination)
      worklet.onprocessorerror = () => fail('Обработка звука прервалась. Подключите звук снова.')
      for (const track of stream.getAudioTracks()) {
        track.addEventListener('ended', () => fail('Микрофон отключился. Подключите звук снова.'), { once: true })
      }

      if (accept) await accept()
      if (current.current !== session) return
      setState({ assignmentId: id, status: 'connecting' })
      const url = new URL('/iris-audio/' + encodeURIComponent(id), window.location.href)
      url.protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
      const socket = new WebSocket(url)
      socket.binaryType = 'arraybuffer'
      session.socket = socket
      session.timer = window.setTimeout(() => fail('Сервер не подтвердил подключение звука. Подключите звук снова.'), SOCKET_TIMEOUT_MS)
      worklet.port.onmessage = ({ data }) => {
        if (socket.readyState === WebSocket.OPEN && socket.bufferedAmount < MAX_QUEUED_BYTES) socket.send(data)
      }
      socket.onmessage = ({ data }) => {
        if (current.current !== session) return
        if (data instanceof ArrayBuffer && data.byteLength === FRAME_BYTES) {
          worklet.port.postMessage(data, [data])
        } else if (typeof data === 'string') {
          try {
            if (JSON.parse(data)?.type === 'connected') {
              window.clearTimeout(session.timer)
              setState({ assignmentId: id, status: 'connected' })
            }
          } catch { /* Other WebSocket messages carry no audio state. */ }
        }
      }
      socket.onerror = () => fail('Не удалось подключить звук. Проверьте соединение с кабинетом и повторите попытку.')
      socket.onclose = ({ code }) => {
        if (code !== 1000) {
          fail('Звук отключился. Если звонок ещё активен, подключите звук снова.')
        } else if (current.current === session) {
          release(session)
          setState(null)
        }
      }
    } catch (error) {
      if (error instanceof DOMException && ['NotAllowedError', 'SecurityError'].includes(error.name)) {
        fail('Разрешите доступ к микрофону в браузере и примите звонок снова.')
      } else if (error instanceof DOMException && ['NotFoundError', 'NotReadableError'].includes(error.name)) {
        fail('Микрофон недоступен. Проверьте устройство и повторите попытку.')
      } else {
        fail(error instanceof Error ? error.message : 'Не удалось подключить микрофон.')
      }
    }
  }

  return <BrowserAudioContext.Provider value={{ state, connect }}>{children}</BrowserAudioContext.Provider>
}

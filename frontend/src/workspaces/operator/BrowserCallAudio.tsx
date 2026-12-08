import { createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode } from 'react'

const FRAME_BYTES = 320
const MAX_QUEUED_BYTES = FRAME_BYTES * 10
const SOCKET_TIMEOUT_MS = 12000
const PREPARATION_TIMEOUT_MS = 30000
const MICROPHONE_CONSTRAINTS = {
  audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
}

function microphoneError(error?: unknown) {
  if (!window.isSecureContext) return 'Для микрофона откройте кабинет через HTTPS или на localhost.'
  if (!navigator.mediaDevices?.getUserMedia) return 'Этот браузер не предоставляет доступ к микрофону. Откройте кабинет в Chrome или Safari.'
  if (error instanceof DOMException) {
    if (['NotAllowedError', 'SecurityError'].includes(error.name)) {
      return 'Разрешите микрофон для сайта. Если встроенный браузер не запрашивает доступ, откройте кабинет в Chrome или Safari.'
    }
    if (error.name === 'NotFoundError') return 'Микрофон не найден. Подключите его и повторите попытку.'
    if (error.name === 'NotReadableError') return 'Не удалось включить микрофон. Проверьте устройство и повторите попытку.'
  }
  return 'Не удалось получить доступ к микрофону. Проверьте разрешения и повторите попытку.'
}

type AudioStatus = 'preparing' | 'connecting' | 'connected' | 'error'
type AudioState = { assignmentId: string; status: AudioStatus; error?: string }
type MicrophoneState = { status: 'checking' | 'ready' | 'error'; error?: string }
type Session = {
  assignmentId: string
  context: AudioContext
  stream?: MediaStream
  source?: MediaStreamAudioSourceNode
  worklet?: AudioWorkletNode
  socket?: WebSocket
  timer?: number
  removeOfflineListener?: () => void
}
type BrowserCallAudio = {
  state: AudioState | null
  microphone: MicrophoneState | null
  checkMicrophone: () => Promise<void>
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
  const [microphone, setMicrophone] = useState<MicrophoneState | null>(null)
  const microphoneCheck = useRef(false)

  const release = useCallback((session: Session) => {
    if (current.current === session) current.current = null
    window.clearTimeout(session.timer)
    session.removeOfflineListener?.()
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

  async function checkMicrophone() {
    if (microphoneCheck.current || current.current) return
    microphoneCheck.current = true
    setMicrophone({ status: 'checking' })
    try {
      const stream = await navigator.mediaDevices.getUserMedia(MICROPHONE_CONSTRAINTS)
      for (const track of stream.getTracks()) track.stop()
      setMicrophone({ status: 'ready' })
    } catch (error) {
      setMicrophone({ status: 'error', error: microphoneError(error) })
    } finally {
      microphoneCheck.current = false
    }
  }

  async function connect(id: string, accept?: () => Promise<unknown>) {
    if (current.current || microphoneCheck.current) return
    if (!navigator.mediaDevices?.getUserMedia) {
      setMicrophone({ status: 'error', error: microphoneError() })
      return
    }
    if (!window.AudioContext || !window.AudioWorkletNode) {
      setState({ assignmentId: id, status: 'error', error: 'В этом браузере недоступна обработка звука. Откройте кабинет в Chrome или Safari.' })
      return
    }
    setMicrophone(null)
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
    session.timer = window.setTimeout(() => {
      fail('Подготовка звука заняла слишком много времени. Проверьте разрешение микрофона и повторите попытку.')
    }, PREPARATION_TIMEOUT_MS)
    try {
      const resumed = session.context.resume()
      void resumed.catch(() => {})
      let stream: MediaStream
      try {
        stream = await navigator.mediaDevices.getUserMedia(MICROPHONE_CONSTRAINTS)
      } catch (error) {
        if (current.current === session) {
          release(session)
          setState(null)
          setMicrophone({ status: 'error', error: microphoneError(error) })
        }
        return
      }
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

      setMicrophone({ status: 'ready' })
      if (accept) await accept()
      if (current.current !== session) return
      window.clearTimeout(session.timer)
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
      let connected = false
      const watchAudio = () => {
        window.clearTimeout(session.timer)
        session.timer = window.setTimeout(() => fail('Аудиоканал перестал отвечать. Проверьте соединение.'), 20000)
      }
      const offline = () => fail('Нет подключения к интернету. Связь со звонком прервана.')
      window.addEventListener('offline', offline)
      session.removeOfflineListener = () => window.removeEventListener('offline', offline)
      socket.onmessage = ({ data }) => {
        if (current.current !== session) return
        if (data instanceof ArrayBuffer && data.byteLength === FRAME_BYTES) {
          worklet.port.postMessage(data, [data])
        } else if (typeof data === 'string') {
          try {
            const event = JSON.parse(data)?.type
            if (event === 'connected') {
              connected = true
              watchAudio()
              setState({ assignmentId: id, status: 'connected' })
            } else if (event === 'heartbeat' && connected) {
              watchAudio()
            }
          } catch { /* Other WebSocket messages carry no audio state. */ }
        }
      }
      socket.onerror = () => fail('Не удалось подключить звук. Проверьте соединение с кабинетом и повторите попытку.')
      socket.onclose = ({ code }) => {
        if (code !== 1000) {
          fail('Звук отключился. Если звонок ещё активен, подключите звук снова.')
        } else if (!connected) {
          fail('Аудиоканал закрылся до подключения. Проверьте состояние звонка.')
        } else if (current.current === session) {
          release(session)
          setState(null)
        }
      }
    } catch (error) {
      fail(error instanceof Error ? error.message : 'Не удалось подключить звук.')
    }
  }

  return <BrowserAudioContext.Provider value={{ state, microphone, checkMicrophone, connect }}>{children}</BrowserAudioContext.Provider>
}

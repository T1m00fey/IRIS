import { useEffect, useRef, useState } from 'react'
import { CircleCheck, Mic } from 'lucide-react'
import { Button } from '../../components/ui/button'
import { MicrophonePlayback, type MicrophoneRecording } from './MicrophonePlayback'
import './settings.css'

const testSeconds = 10
const meterSteps = 12
const waveformBars = 36

function microphoneError(error: unknown) {
  if (error instanceof DOMException) {
    if (error.name === 'NotAllowedError') return 'Разрешите доступ к микрофону в браузере.'
    if (error.name === 'NotFoundError') return 'Подключите микрофон и повторите проверку.'
    if (error.name === 'NotReadableError') return 'Микрофон занят или недоступен.'
  }
  return 'Не удалось записать звук. Повторите проверку.'
}

export function MicrophoneTest({ dialog = false }: { dialog?: boolean }) {
  const media = navigator.mediaDevices
  const supported = typeof media?.getUserMedia === 'function'
    && typeof window.AudioContext === 'function' && typeof window.MediaRecorder === 'function'
  const [status, setStatus] = useState<'idle' | 'requesting' | 'recording'>('idle')
  const [level, setLevel] = useState(0)
  const [seconds, setSeconds] = useState(0)
  const [signalDetected, setSignalDetected] = useState<boolean>()
  const [error, setError] = useState('')
  const [recording, setRecording] = useState<MicrophoneRecording>()
  const operation = useRef<AbortController | null>(null)
  const finish = useRef<() => void>(undefined)

  useEffect(() => () => operation.current?.abort(), [])
  useEffect(() => () => { if (recording) URL.revokeObjectURL(recording.url) }, [recording])

  function cancel() {
    operation.current?.abort()
    operation.current = null
    finish.current = undefined
    setLevel(0)
    setStatus('idle')
  }

  async function start() {
    if (!supported || operation.current) return
    const test = new AbortController()
    operation.current = test
    setStatus('requesting')
    setRecording(undefined)
    setSignalDetected(undefined)
    setError('')
    setSeconds(0)

    let context: AudioContext | undefined
    let stream: MediaStream | undefined
    let recorder: MediaRecorder | undefined
    let frame = 0
    let timeout = 0
    function release() {
      cancelAnimationFrame(frame)
      window.clearTimeout(timeout)
      if (recorder && recorder.state !== 'inactive') recorder.stop()
      stream?.getTracks().forEach(track => track.stop())
      if (context && context.state !== 'closed') void context.close().catch(() => undefined)
    }
    test.signal.addEventListener('abort', release, { once: true })

    try {
      context = new AudioContext()
      const resumed = context.resume().catch(() => undefined)
      stream = await media.getUserMedia({ audio: true })
      if (test.signal.aborted) {
        release()
        return
      }
      await resumed
      if (test.signal.aborted) return
      if (context.state !== 'running') await context.resume()
      if (test.signal.aborted) return

      const analyser = context.createAnalyser()
      context.createMediaStreamSource(stream).connect(analyser)
      const samples = new Float32Array(analyser.fftSize)
      const chunks: Blob[] = []
      const levels: number[] = []
      let heard = false
      let meterLevel = 0
      let duration = 0
      const capture = new MediaRecorder(stream)
      recorder = capture
      const started = performance.now()
      capture.ondataavailable = event => { if (event.data.size) chunks.push(event.data) }
      capture.onstop = () => {
        if (test.signal.aborted) return
        if (chunks.length && duration > 0) {
          const displayLevels = Array.from({ length: waveformBars }, (_, index) => {
            const start = Math.floor(index * levels.length / waveformBars)
            const end = Math.ceil((index + 1) * levels.length / waveformBars)
            return Math.max(0, ...levels.slice(start, end))
          })
          setRecording({ url: URL.createObjectURL(new Blob(chunks, { type: capture.mimeType })), duration, levels: displayLevels })
          setSignalDetected(heard)
        } else {
          setError('Запись не сохранилась. Повторите проверку.')
        }
        cancel()
      }
      capture.onerror = () => {
        if (test.signal.aborted) return
        cancel()
        setError('Не удалось записать звук. Повторите проверку.')
      }
      capture.start()
      setStatus('recording')
      finish.current = () => {
        if (capture.state === 'recording') {
          duration = Math.max(.1, (performance.now() - started) / 1000)
          capture.stop()
        }
      }

      function measure(now: number) {
        analyser.getFloatTimeDomainData(samples)
        const rms = Math.sqrt(samples.reduce((sum, sample) => sum + sample * sample, 0) / samples.length)
        heard ||= rms >= 0.015
        const strength = Math.min(1, rms * 10)
        levels.push(strength)
        meterLevel += (strength - meterLevel) * (strength > meterLevel ? .24 : .12)
        setLevel(Math.round(meterSteps * meterLevel))
        setSeconds(Math.min(testSeconds, Math.floor((now - started) / 1000)))
        frame = requestAnimationFrame(measure)
      }
      frame = requestAnimationFrame(measure)
      timeout = window.setTimeout(() => finish.current?.(), testSeconds * 1000)
    } catch (cause) {
      if (test.signal.aborted) return
      cancel()
      setError(microphoneError(cause))
    }
  }

  return <div className="iris-mic-test">
    <div className="iris-mic-heading">
      <span className="iris-settings-icon"><Mic size={19} aria-hidden="true" /></span>
      <div>{!dialog && <strong>Проверка микрофона</strong>}<small>Запишите до 10 секунд и прослушайте запись.</small></div>
    </div>
    <div className="iris-mic-controls">
      <div className="iris-mic-level">
        <div className="iris-mic-level-heading"><span>Уровень сигнала</span>
          {status === 'recording' && <span className="iris-mic-timer">00:{String(seconds).padStart(2, '0')}</span>}
        </div>
        <div className="iris-mic-meter" role="meter" aria-valuemin={0} aria-valuemax={meterSteps} aria-valuenow={level} aria-label="Уровень сигнала микрофона">
          {Array.from({ length: meterSteps }, (_, step) => <span key={step} data-active={step < level} aria-hidden="true" />)}
        </div>
      </div>
      <Button variant={status === 'requesting' ? 'default' : 'primary'} disabled={!supported} onClick={() => {
        if (status === 'recording') finish.current?.()
        else if (status === 'requesting') cancel()
        else void start()
      }}>{status === 'recording' ? 'Остановить' : status === 'requesting' ? 'Отменить' : recording ? 'Записать заново' : 'Записать голос'}</Button>
    </div>
    {status === 'requesting' && <p className="iris-settings-note" role="status">Ожидаем разрешения на доступ к микрофону.</p>}
    {signalDetected !== undefined && <p className="iris-mic-result" data-success={signalDetected} role="status">
      {signalDetected && <CircleCheck size={16} aria-hidden="true" />}{signalDetected ? 'Сигнал обнаружен.' : 'Сигнал не обнаружен.'}
    </p>}
    {recording && <MicrophonePlayback key={recording.url} recording={recording} />}
    {!supported && <p className="iris-settings-note">Для записи нужен браузер с доступом к микрофону по защищённому соединению.</p>}
    {error && <p className="alert iris-settings-note" role="alert">{error}</p>}
  </div>
}

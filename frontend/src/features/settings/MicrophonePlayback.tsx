import { useEffect, useRef, useState, type CSSProperties } from 'react'
import { Pause, Play, Volume2, VolumeX } from 'lucide-react'
import { Button } from '../../components/ui/button'

export interface MicrophoneRecording {
  url: string
  duration: number
  levels: number[]
}

function clock(seconds: number) {
  const whole = Math.floor(seconds)
  return Math.floor(whole / 60) + ':' + String(whole % 60).padStart(2, '0')
}

export function MicrophonePlayback({ recording }: { recording: MicrophoneRecording }) {
  const audio = useRef<HTMLAudioElement>(null)
  const [duration, setDuration] = useState(recording.duration)
  const [position, setPosition] = useState(0)
  const [ready, setReady] = useState(false)
  const [playing, setPlaying] = useState(false)
  const [volume, setVolume] = useState(1)
  const [muted, setMuted] = useState(false)
  const [error, setError] = useState('')
  const progress = Math.min(1, position / duration)
  const totalLabel = clock(Math.max(1, Math.round(duration)))
  const positionLabel = progress === 1 || audio.current?.ended ? totalLabel : clock(position)
  const PlaybackIcon = playing ? Pause : Play
  const VolumeIcon = muted || volume === 0 ? VolumeX : Volume2
  const bars = recording.levels.map((level, index) => <span key={index} style={{ height: (12 + 88 * level) + '%' }} />)

  useEffect(() => {
    if (!playing) return
    const element = audio.current
    if (!element) return
    let frame = 0
    const update = () => {
      setPosition(element.currentTime)
      frame = requestAnimationFrame(update)
    }
    frame = requestAnimationFrame(update)
    return () => cancelAnimationFrame(frame)
  }, [playing])

  function syncTime(element: HTMLAudioElement) {
    if (Number.isFinite(element.duration) && element.duration > 0) setDuration(element.duration)
    setPosition(element.currentTime)
  }

  async function togglePlayback() {
    const element = audio.current
    if (!element) return
    if (!element.paused) {
      element.pause()
      return
    }
    setError('')
    if (element.ended) element.currentTime = 0
    try {
      await element.play()
    } catch (cause) {
      if (!(cause instanceof DOMException && cause.name === 'AbortError')) {
        setError('Не удалось воспроизвести запись.')
      }
    }
  }

  return <div className="iris-mic-playback" role="group" aria-label="Запись микрофона">
    <audio ref={audio} src={recording.url} preload="auto" hidden
      onLoadedData={() => setReady(true)}
      onDurationChange={event => syncTime(event.currentTarget)}
      onTimeUpdate={event => syncTime(event.currentTarget)}
      onPlay={() => setPlaying(true)} onPause={event => { setPlaying(false); syncTime(event.currentTarget) }}
      onEnded={event => { setPlaying(false); syncTime(event.currentTarget) }}
      onError={() => { setReady(false); setPlaying(false); setError('Не удалось загрузить запись.') }} />
    <Button variant="primary" className="iris-mic-play" disabled={!ready}
      aria-label={playing ? 'Приостановить запись' : 'Прослушать запись'} onClick={() => void togglePlayback()}>
      <PlaybackIcon size={17} aria-hidden="true" />
    </Button>
    <div className="iris-mic-timeline" style={{ '--mic-played': (progress * 100) + '%' } as CSSProperties}>
      <div className="iris-mic-waveform" aria-hidden="true">{bars}</div>
      <div className="iris-mic-waveform iris-mic-waveform-played" aria-hidden="true">{bars}</div>
      {ready && <span className="iris-mic-playhead" aria-hidden="true" />}
      <input className="iris-mic-seek" type="range" min={0} max={duration} step="any"
        aria-label="Позиция записи" aria-valuetext={positionLabel + ' из ' + totalLabel}
        value={Math.min(position, duration)} disabled={!ready}
        onChange={event => {
          if (audio.current) audio.current.currentTime = event.currentTarget.valueAsNumber
          setPosition(event.currentTarget.valueAsNumber)
        }} />
      <div className="iris-mic-times" aria-hidden="true"><span>{positionLabel}</span><span>{totalLabel}</span></div>
    </div>
    <div className="iris-mic-volume">
      <Button variant="ghost" className="iris-mic-mute" aria-label={muted ? 'Включить звук записи' : 'Выключить звук записи'}
        disabled={!ready} onClick={() => { if (audio.current) { audio.current.muted = !muted; setMuted(!muted) } }}>
        <VolumeIcon size={17} aria-hidden="true" />
      </Button>
      <input className="iris-mic-volume-range" type="range" min={0} max={1} step={.05}
        aria-label="Громкость записи" value={muted ? 0 : volume} disabled={!ready}
        onChange={event => {
          const next = event.currentTarget.valueAsNumber
          if (audio.current) { audio.current.volume = next; audio.current.muted = false }
          setVolume(next)
          setMuted(false)
        }} />
    </div>
    {error && <p className="iris-mic-playback-error" role="alert">{error}</p>}
  </div>
}

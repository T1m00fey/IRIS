import { useEffect, useRef, useState } from 'react'
import { Headphones, Mic, Play, Volume2 } from 'lucide-react'
import { Button } from '../../components/ui/button'
import { MicrophoneTest } from './MicrophoneTest'
import { SettingRow, SettingsSection } from './SettingsControls'

export function AudioSettings() {
  const media = navigator.mediaDevices
  const canTest = typeof window.AudioContext === 'function'
  const [devices, setDevices] = useState<MediaDeviceInfo[]>([])
  const [error, setError] = useState('')
  const [playing, setPlaying] = useState(false)
  const outputTest = useRef<AudioContext | null>(null)

  useEffect(() => {
    if (!media?.enumerateDevices) return
    let active = true
    const refresh = () => void media.enumerateDevices().then(items => {
      if (active) setDevices(items)
    }).catch(() => undefined)
    refresh()
    media.addEventListener('devicechange', refresh)
    return () => {
      active = false
      media.removeEventListener('devicechange', refresh)
    }
  }, [media])

  useEffect(() => () => {
    const output = outputTest.current
    outputTest.current = null
    if (output) void output.close().catch(() => undefined)
  }, [])

  async function checkOutput() {
    if (!canTest || outputTest.current) return
    setError('')
    setPlaying(true)
    let context: AudioContext | undefined
    try {
      context = new AudioContext()
      outputTest.current = context
      await context.resume()
      if (outputTest.current !== context) return
      const tone = context.createOscillator()
      const gain = context.createGain()
      const now = context.currentTime
      tone.frequency.value = 440
      gain.gain.setValueAtTime(0, now)
      gain.gain.linearRampToValueAtTime(0.12, now + 0.04)
      gain.gain.linearRampToValueAtTime(0, now + 0.55)
      tone.connect(gain).connect(context.destination)
      await new Promise<void>(resolve => {
        tone.onended = () => resolve()
        tone.start(now)
        tone.stop(now + 0.55)
      })
    } catch {
      if (outputTest.current === context || !context) setError('Не удалось воспроизвести сигнал. Проверьте устройство вывода.')
    } finally {
      if (outputTest.current === context || !context) {
        outputTest.current = null
        setPlaying(false)
        if (context) void context.close().catch(() => undefined)
      }
    }
  }

  const input = devices.find(device => device.kind === 'audioinput' && device.deviceId === 'default')
  const output = devices.find(device => device.kind === 'audiooutput' && device.deviceId === 'default')
  return <SettingsSection id="audio" title="Аудиоустройства" icon={Headphones}>
    <SettingRow title="Микрофон" icon={Mic}>
      <span className="iris-settings-value">{input?.label || 'По умолчанию'}</span>
    </SettingRow>
    <SettingRow title="Динамики" icon={Volume2}>
      <span className="iris-settings-value">{output?.label || 'По умолчанию'}</span>
      <Button className="iris-settings-audio-play" aria-label="Проверить звук динамиков" disabled={!canTest || playing}
        onClick={() => void checkOutput()}><Play size={16} aria-hidden="true" /></Button>
    </SettingRow>
    <MicrophoneTest />
    {!canTest && <p className="iris-settings-note">Браузер не поддерживает проверку динамиков.</p>}
    {error && <p className="alert iris-settings-note" role="alert">{error}</p>}
  </SettingsSection>
}

const sampleRateHz = 8000
const frameSamples = 160
const frameBytes = frameSamples * 2

class OperatorCallAudio extends AudioWorkletProcessor {
  constructor() {
    super()
    this.inputStep = sampleRate / sampleRateHz
    this.outputStep = sampleRateHz / sampleRate
    this.captureWeight = 0
    this.captureSum = 0
    this.captureFrame = new DataView(new ArrayBuffer(frameBytes))
    this.captureOffset = 0
    this.playback = new Float32Array(frameSamples * 10)
    this.playbackHead = 0
    this.playbackLength = 0
    this.playbackFraction = 0
    this.playing = false
    this.port.onmessage = ({ data }) => {
      if (!(data instanceof ArrayBuffer) || data.byteLength !== frameBytes) return
      this.enqueuePlayback(new DataView(data))
    }
  }

  enqueuePlayback(frame) {
    if (this.playbackLength + frameSamples > this.playback.length) {
      this.playbackHead = (this.playbackHead + frameSamples) % this.playback.length
      this.playbackLength -= frameSamples
    }
    for (let i = 0; i < frameSamples; i++) {
      const index = (this.playbackHead + this.playbackLength + i) % this.playback.length
      this.playback[index] = frame.getInt16(i * 2, true) / 32768
    }
    this.playbackLength += frameSamples
  }

  capture(input) {
    for (const sample of input) {
      let remaining = 1
      while (remaining > 1e-8) {
        const weight = Math.min(remaining, this.inputStep - this.captureWeight)
        remaining -= weight
        this.captureWeight += weight
        this.captureSum += sample * weight
        if (this.captureWeight + 1e-8 < this.inputStep) continue

        const averaged = this.captureSum / this.inputStep
        const clamped = Math.min(1, Math.max(-1, averaged))
        this.captureFrame.setInt16(this.captureOffset, Math.round(clamped * (clamped < 0 ? 32768 : 32767)), true)
        this.captureWeight = 0
        this.captureSum = 0
        this.captureOffset += 2
        if (this.captureOffset === frameBytes) {
          this.port.postMessage(this.captureFrame.buffer, [this.captureFrame.buffer])
          this.captureFrame = new DataView(new ArrayBuffer(frameBytes))
          this.captureOffset = 0
        }
      }
    }
  }

  render(output) {
    if (!this.playing && this.playbackLength >= frameSamples * 3) this.playing = true
    if (!this.playing) return
    for (let i = 0; i < output.length; i++) {
      if (this.playbackLength < 2) {
        this.playing = false
        this.playbackFraction = 0
        return
      }
      const next = (this.playbackHead + 1) % this.playback.length
      output[i] = this.playback[this.playbackHead] * (1 - this.playbackFraction)
        + this.playback[next] * this.playbackFraction
      this.playbackFraction += this.outputStep
      const consumed = Math.floor(this.playbackFraction)
      this.playbackFraction -= consumed
      this.playbackHead = (this.playbackHead + consumed) % this.playback.length
      this.playbackLength -= consumed
    }
  }

  process(inputs, outputs) {
    const input = inputs[0]?.[0]
    if (input) this.capture(input)
    this.render(outputs[0][0])
    return true
  }
}

registerProcessor('iris-operator-call-audio', OperatorCallAudio)

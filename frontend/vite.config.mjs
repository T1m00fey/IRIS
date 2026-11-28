import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'

const target = process.env.IRIS_API_TARGET || 'http://127.0.0.1:8000'
const proxy = {
  '/api': { target, changeOrigin: false },
  '/iris-audio': { target, changeOrigin: false, ws: true },
}

export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: { proxy },
  preview: { proxy },
})

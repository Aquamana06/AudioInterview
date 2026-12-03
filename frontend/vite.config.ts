import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig(({ mode }) => {
  const apiTarget = process.env.AUDIOINTERVIEW_API_TARGET
    || (mode === 'gemma-local' ? 'http://127.0.0.1:8111' : 'http://127.0.0.1:8000')
  return {
    plugins: [react()],
    server: {
      watch: { ignored: ['**/.venv/**'] },
      proxy: {
        '/api': apiTarget,
        '/health': apiTarget,
      },
    },
  }
})

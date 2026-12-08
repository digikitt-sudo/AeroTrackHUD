import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// SPA is built to web/dist and served by the FastAPI service (single port, plain HTTP).
export default defineConfig({
  plugins: [react()],
  build: { outDir: 'dist', emptyOutDir: true },
})

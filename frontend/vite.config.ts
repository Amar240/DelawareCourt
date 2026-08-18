import path from "node:path"
import { defineConfig } from "vite"
import react from "@vitejs/plugin-react"
import tailwindcss from "@tailwindcss/vite"

// https://vite.dev/config/
export default defineConfig({
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: {
      // import.meta.dirname over __dirname: Vite 8's upcoming native config
      // loader doesn't polyfill __dirname in an ESM config file.
      "@": path.resolve(import.meta.dirname, "./src"),
    },
  },
  server: {
    port: 5173,
    proxy: {
      // Same-origin in dev, so the backend's permissive `*` CORS default never
      // has to be relied on and can be tightened later with no frontend change.
      // Target is the dotted-quad, not "localhost": api/__main__.py binds
      // 127.0.0.1 (IPv4 only), and Node commonly resolves "localhost" to ::1
      // first, which would look like the backend is down.
      "/api": {
        target: "http://127.0.0.1:8000",
        changeOrigin: true,
        rewrite: (p) => p.replace(/^\/api/, ""),
      },
    },
  },
})

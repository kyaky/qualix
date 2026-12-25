import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The production build is written into the Python package and served at /app/.
// During `npm run dev`, /api and /static are proxied to `qualix serve`.
export default defineConfig({
  plugins: [react()],
  base: "/app/",
  build: {
    outDir: "../src/qualix/web/static_next",
    emptyOutDir: true,
  },
  server: {
    port: 5173,
    proxy: {
      "/api": "http://127.0.0.1:8765",
      "/static": "http://127.0.0.1:8765",
    },
  },
});

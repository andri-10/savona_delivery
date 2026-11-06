/// <reference types="vitest/config" />
import { readFileSync } from "node:fs";
import path from "node:path";
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

export default defineConfig({
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: { "@": path.resolve(__dirname, "src") },
  },
  server: {
    port: 5173,
    proxy: {
      "/api": { target: "http://localhost:8000", changeOrigin: true },
    },
  },
  test: {
    environment: "jsdom",
    globals: true,
    setupFiles: ["./src/test/setup.ts"],
    css: false,
    // The exported contract, for the test that checks every operation has a mock. Read only
    // under Vitest: the Docker build context (frontend/) does not contain docs/.
    provide: process.env.VITEST
      ? { openapiSpec: readFileSync(path.resolve(__dirname, "../docs/openapi.json"), "utf8") }
      : {},
  },
});

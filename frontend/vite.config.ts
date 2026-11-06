/// <reference types="vitest/config" />
import { readFileSync, rmSync } from "node:fs";
import path from "node:path";
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig, loadEnv, type Plugin } from "vite";

/** The MSW worker in public/ is only for `pnpm dev:mock`; keep it out of real builds. */
function dropMockWorker(): Plugin {
  let outDir = "";
  return {
    name: "drop-msw-worker",
    apply: "build",
    configResolved(config) {
      outDir = path.resolve(config.root, config.build.outDir);
    },
    closeBundle() {
      rmSync(path.join(outDir, "mockServiceWorker.js"), { force: true });
    },
  };
}

export default defineConfig(({ command, mode }) => {
  const env = loadEnv(mode, __dirname, "VITE_");
  if (command === "build" && env.VITE_USE_MOCKS === "true") {
    throw new Error("VITE_USE_MOCKS=true is for `pnpm dev:mock` only; refusing to build with mocks.");
  }

  return {
    plugins: [react(), tailwindcss(), dropMockWorker()],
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
  };
});

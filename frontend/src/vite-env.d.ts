/// <reference types="vite/client" />

interface ImportMetaEnv {
  /** "true" serves every API call from the MSW demo data (`pnpm dev:mock`). */
  readonly VITE_USE_MOCKS?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}

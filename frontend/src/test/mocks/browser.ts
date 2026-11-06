import { setupWorker } from "msw/browser";

import { handlers } from "./handlers";

/** Browser mocks for `pnpm dev:mock` (VITE_USE_MOCKS=true). Never part of a normal build. */
export const worker = setupWorker(...handlers);

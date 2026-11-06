import createClient from "openapi-fetch";

import type { components, paths } from "./schema";

export type ErrorOut = components["schemas"]["ErrorOut"];

/** The only way the frontend talks to the backend. Types come from `pnpm gen:api`. */
export const api = createClient<paths>({
  // Absolute origin so the same client works in the browser (via the Vite proxy) and in tests.
  baseUrl: globalThis.location?.origin ?? "",
  // Resolve fetch per request (not at import) so test interceptors like MSW are honoured.
  fetch: (request) => globalThis.fetch(request),
});

/** Error thrown by query functions; carries the backend's `{code, message, details}`. */
export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly details: unknown;

  constructor(status: number, body?: Partial<ErrorOut>) {
    super(body?.message ?? `Request failed with status ${status}`);
    this.name = "ApiError";
    this.status = status;
    this.code = body?.code ?? "http_error";
    this.details = body?.details;
  }
}

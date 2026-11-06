import { createOpenApiHttp } from "openapi-msw";

import type { components, paths } from "@/api/schema";

/** Type-checked MSW `http`: paths, params, bodies and responses must match the OpenAPI spec. */
export const http = createOpenApiHttp<paths>({ baseUrl: "*" });

export type Schemas = components["schemas"];

export function paginate<T>(items: T[], url: string) {
  const params = new URL(url).searchParams;
  const page = Math.max(1, Number(params.get("page") ?? 1));
  const size = Math.min(100, Math.max(1, Number(params.get("size") ?? 20)));
  return { items: items.slice((page - 1) * size, page * size), total: items.length, page, size };
}

export function notFound(what: string): Schemas["ErrorOut"] {
  return { code: "not_found", message: `${what} not found`, details: null };
}

/** Server-sent events: emits `next()` every `everyMs` until the client disconnects. */
export function sseStream(next: () => { type: string } | null, everyMs = 2000): ReadableStream {
  const encoder = new TextEncoder();
  let timer: ReturnType<typeof setInterval> | undefined;
  return new ReadableStream({
    start(controller) {
      const send = () => {
        const event = next();
        if (event) {
          controller.enqueue(encoder.encode(`event: ${event.type}\ndata: ${JSON.stringify(event)}\n\n`));
        }
      };
      send();
      timer = setInterval(send, everyMs);
    },
    cancel() {
      clearInterval(timer);
    },
  });
}

export const sseHeaders = { "Content-Type": "text/event-stream", "Cache-Control": "no-cache" };

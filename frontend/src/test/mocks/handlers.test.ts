import { getResponse } from "msw";
import { inject } from "vitest";

import { handlers } from "./handlers";

declare module "vitest" {
  export interface ProvidedContext {
    openapiSpec: string;
  }
}

type Operation = object;
const spec = JSON.parse(inject("openapiSpec")) as {
  paths: Record<string, Record<string, Operation>>;
};

const operations = Object.entries(spec.paths).flatMap(([path, item]) =>
  Object.keys(item).map((method) => ({ method: method.toUpperCase(), path })),
);

const SAMPLE_ID = "00000000-0000-4000-8000-000000000000";

describe("MSW mocks", () => {
  it("cover every operation in docs/openapi.json", async () => {
    const unhandled: string[] = [];
    for (const { method, path } of operations) {
      const url = `http://localhost${path.replace(/\{[^}]+\}/g, SAMPLE_ID)}`;
      const request = new Request(url, { method });
      const matches = await Promise.all(
        handlers.map((h) => h.test({ request, resolutionContext: { baseUrl: "http://localhost" } })),
      );
      if (!matches.some(Boolean)) unhandled.push(`${method} ${path}`);
    }

    expect(unhandled).toEqual([]);
  });

  it("answer list endpoints with the page envelope", async () => {
    const response = await getResponse(handlers, new Request("http://localhost/api/v1/admin/parcels?size=2"));
    const body = await response!.json();

    expect(Object.keys(body).sort()).toEqual(["items", "page", "size", "total"]);
    expect(body.items).toHaveLength(2);
    expect(body.total).toBeGreaterThan(2);
  });

  it("only mock paths that exist in the spec", () => {
    const specPaths = new Set(
      operations.map(({ method, path }) => `${method} */${path.replace(/^\//, "").replace(/\{([^}]+)\}/g, ":$1")}`),
    );
    const mocked = handlers.map((h) => `${h.info.method} ${String(h.info.path)}`);

    expect(mocked.filter((m) => !specPaths.has(m))).toEqual([]);
  });
});

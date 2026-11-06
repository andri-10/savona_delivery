import { setupServer } from "msw/node";

import { handlers } from "./mocks/handlers";

/** Shared MSW server with every endpoint mocked; tests override with `server.use(...)`. */
export const server = setupServer(...handlers);

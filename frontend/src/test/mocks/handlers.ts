import { adminHandlers } from "./admin";
import { authHandlers } from "./auth";
import { courierHandlers } from "./courier";
import { customerHandlers } from "./customer";

/** Every API endpoint, mocked with the demo data in `data.ts` (one file per role). */
export const handlers = [...authHandlers, ...courierHandlers, ...customerHandlers, ...adminHandlers];

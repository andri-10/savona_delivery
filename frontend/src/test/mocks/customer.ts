/** Customer endpoints for the signed-in mock customer (Giulia Rossi, building B2). */
import { HttpResponse } from "msw";

import {
  accessCodes,
  at,
  ids,
  notifications,
  parcels,
  robots,
  timeWindows,
  toCustomerParcel,
  toCustomerParcelDetail,
} from "./data";
import { http, notFound, paginate, sseHeaders, sseStream, type Schemas } from "./http";

const own = () => parcels.filter((p) => p.customer_id === ids.customers.giulia);
let windowsUpdatedAt: string | null = at(-60 * 24 * 7);

export const customerHandlers = [
  http.get("/api/v1/customer/parcels", ({ request, query, response }) => {
    const states = query.getAll("state");
    const rows = own()
      .filter((p) => states.length === 0 || states.includes(p.state))
      .map(toCustomerParcel);
    return response(200).json(paginate(rows, request.url));
  }),

  http.get("/api/v1/customer/parcels/{parcel_id}", ({ params, response }) => {
    const parcel = own().find((p) => p.id === params.parcel_id);
    return parcel ? response(200).json(toCustomerParcelDetail(parcel)) : response(404).json(notFound("Parcel"));
  }),

  http.get("/api/v1/customer/parcels/{parcel_id}/access-code", ({ params, response }) => {
    const parcel = own().find((p) => p.id === params.parcel_id);
    const code = parcel && toCustomerParcelDetail(parcel).access_code_available ? accessCodes[parcel.id] : undefined;
    if (!parcel || !code) return response(404).json(notFound("Access code"));
    return response(200).json({ parcel_id: parcel.id, code, expires_at: null });
  }),

  http.get("/api/v1/customer/time-windows", ({ response }) =>
    response(200).json({ windows: timeWindows, updated_at: windowsUpdatedAt }),
  ),

  http.put("/api/v1/customer/time-windows", async ({ request, response }) => {
    const body = await request.json();
    const tooShort = body.windows.find((w) => w.end <= w.start);
    if (tooShort) {
      return response(422).json({
        code: "time_window_invalid",
        message: "Each window must end after it starts and last at least 2 hours",
        details: [{ loc: ["body", "windows", body.windows.indexOf(tooShort)], msg: "invalid window", type: "value_error" }],
      });
    }
    timeWindows.splice(0, timeWindows.length, ...body.windows.map((w) => ({ ...w, weekday: w.weekday ?? null, date: w.date ?? null, id: crypto.randomUUID() })));
    windowsUpdatedAt = new Date().toISOString();
    return response(200).json({ windows: timeWindows, updated_at: windowsUpdatedAt });
  }),

  http.get("/api/v1/customer/notifications", ({ request, query, response }) => {
    const unreadOnly = query.get("unread_only") === "true";
    const rows = notifications.filter((n) => !unreadOnly || n.read_at === null);
    return response(200).json(paginate(rows, request.url));
  }),

  http.post("/api/v1/customer/notifications/{notification_id}/read", ({ params, response }) => {
    const n = notifications.find((x) => x.id === params.notification_id);
    if (!n) return response(404).json(notFound("Notification"));
    n.read_at ??= new Date().toISOString();
    return response(204).empty();
  }),

  // The robot carrying the locked parcel drives toward B2 and reports its position.
  http.get("/api/v1/customer/stream", () => {
    const robot = robots.find((r) => r.id === ids.robots.tr41)!;
    let step = 0;
    const stream = sseStream(() => {
      step = Math.min(step + 1, 20);
      const event: Schemas["RobotPositionEvent"] = {
        type: "robot.position",
        robot: {
          robot_id: robot.id,
          state: robot.state,
          x: (robot.x ?? 0) + step * 1.3,
          y: (robot.y ?? 0) + step * 0.47,
          yaw: robot.yaw,
          battery_pct: robot.battery_pct,
          speed_mps: step < 20 ? 0.8 : 0,
          ts: new Date().toISOString(),
        },
      };
      return event;
    });
    return new HttpResponse(stream, { headers: sseHeaders });
  }),
];

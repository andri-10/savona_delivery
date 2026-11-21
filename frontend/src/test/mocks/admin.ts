/** Admin endpoints: monitoring (AD-1..AD-5), buildings ↔ destinations, robot actions. */
import { HttpResponse } from "msw";

import {
  alerts,
  at,
  buildings,
  customerDetail,
  customers,
  destinations,
  energyOverview,
  energySettings,
  kpis,
  missions,
  parcels,
  planningRuns,
  robotDetail,
  robots,
  telemetry,
  toAdminParcel,
  toAdminParcelDetail,
  toMission,
  toRun,
} from "./data";
import { http, notFound, paginate, sseHeaders, sseStream, type Schemas } from "./http";

const lastDestinationSync: Schemas["DestinationSyncOut"] = {
  id: "00000000-0000-4000-8000-0000000000d5",
  status: "succeeded",
  started_at: new Date(Date.now() - 86_400_000).toISOString(),
  synced_at: new Date(Date.now() - 86_400_000).toISOString(),
  created: 0,
  updated: 1,
  unchanged: destinations.length - 1,
  stale: 0,
  deleted: 0,
  invalid: 0,
  conflicts: [],
  sources_ok: 3,
  sources_failed: 0,
  error: null,
};

const accepted = (robot_id: string, action: Schemas["RobotActionOut"]["action"]) => ({
  robot_id,
  action,
  accepted_at: new Date().toISOString(),
});

export const adminHandlers = [
  // ---- parcels (AD-1)
  http.get("/api/v1/admin/parcels", ({ request, query, response }) => {
    const states = query.getAll("state");
    const customerId = query.get("customer_id");
    const robotId = query.get("robot_id");
    const locked = query.get("requires_locked");
    const onHold = query.get("on_hold");
    const q = query.get("q")?.toLowerCase();
    const rows = parcels
      .filter((p) => states.length === 0 || states.includes(p.state))
      .filter((p) => !customerId || p.customer_id === customerId)
      .filter((p) => !robotId || p.robot_id === robotId)
      .filter((p) => locked === null || (p.delivery_method === "locked") === (locked === "true"))
      .filter((p) => onHold === null || p.on_hold === (onHold === "true"))
      .filter((p) => !q || p.tracking_code.toLowerCase().includes(q))
      .map(toAdminParcel);
    return response(200).json(paginate(rows, request.url));
  }),
  http.get("/api/v1/admin/parcels/{parcel_id}", ({ params, response }) => {
    const p = parcels.find((x) => x.id === params.parcel_id);
    return p ? response(200).json(toAdminParcelDetail(p)) : response(404).json(notFound("Parcel"));
  }),
  // D18: parcels held at the retry limit wait for an admin (release or close)
  http.post("/api/v1/admin/parcels/{parcel_id}/release", ({ params, response }) => {
    const p = parcels.find((x) => x.id === params.parcel_id);
    if (!p) return response(404).json(notFound("Parcel"));
    if (p.state !== "AT_DEPOT" || !p.on_hold) {
      return response(409).json({ code: "parcel_not_on_hold", message: "Only a parcel held at the depot can be released", details: null });
    }
    p.on_hold = false;
    p.timeline.push({ state: "AT_DEPOT", at: at(0), note: "Released by the campus staff for another delivery attempt" });
    return response(200).json(toAdminParcelDetail(p));
  }),
  http.post("/api/v1/admin/parcels/{parcel_id}/close", async ({ params, request, response }) => {
    const p = parcels.find((x) => x.id === params.parcel_id);
    if (!p) return response(404).json(notFound("Parcel"));
    const { reason } = await request.json();
    if (p.state !== "AT_DEPOT" && p.state !== "FAILED") {
      return response(409).json({ code: "parcel_not_closable", message: "Only a parcel at the depot or a failed one can be closed", details: { state: p.state } });
    }
    const notes = { returned_to_sender: "Returned to the sender", collected_at_depot: "Collected at the campus depot", lost: "Closed by the campus staff: it could not be delivered" };
    p.state = "CLOSED";
    p.closed_reason = reason;
    p.on_hold = false;
    p.timeline.push({ state: "CLOSED", at: at(0), note: notes[reason] });
    return response(200).json(toAdminParcelDetail(p));
  }),

  // ---- customers & buildings (AD-2)
  http.get("/api/v1/admin/customers", ({ request, query, response }) => {
    const building = query.get("building_id");
    const q = query.get("q")?.toLowerCase();
    const rows = customers
      .filter((c) => !building || c.building_id === building)
      .filter((c) => !q || c.display_name.toLowerCase().includes(q) || c.email.includes(q));
    return response(200).json(paginate(rows, request.url));
  }),
  http.get("/api/v1/admin/customers/{customer_id}", ({ params, response }) => {
    const c = customerDetail(params.customer_id);
    return c ? response(200).json(c) : response(404).json(notFound("Customer"));
  }),
  http.get("/api/v1/admin/buildings", ({ request, response }) =>
    response(200).json(paginate(buildings, request.url)),
  ),
  http.post("/api/v1/admin/buildings", async ({ request, response }) => {
    const body = await request.json();
    const dest = destinations.find((d) => d.id === body.destination_id);
    const building = {
      id: crypto.randomUUID(),
      name: body.name,
      campus_x: body.campus_x,
      campus_y: body.campus_y,
      destination_id: dest?.id ?? null,
      destination_name: dest?.name ?? null,
      allowed_models: body.allowed_models ?? ["TR3", "TR4"],
      customer_count: 0,
    } satisfies Schemas["BuildingAdminOut"];
    buildings.push(building);
    return response(201).json(building);
  }),
  http.get("/api/v1/admin/buildings/{building_id}", ({ params, response }) => {
    const b = buildings.find((x) => x.id === params.building_id);
    return b ? response(200).json(b) : response(404).json(notFound("Building"));
  }),
  http.patch("/api/v1/admin/buildings/{building_id}", async ({ params, request, response }) => {
    const b = buildings.find((x) => x.id === params.building_id);
    if (!b) return response(404).json(notFound("Building"));
    const body = await request.json();
    if (body.destination_id !== undefined) {
      const dest = destinations.find((d) => d.id === body.destination_id);
      b.destination_id = dest?.id ?? null;
      b.destination_name = dest?.name ?? null;
    }
    b.name = body.name ?? b.name;
    b.campus_x = body.campus_x ?? b.campus_x;
    b.campus_y = body.campus_y ?? b.campus_y;
    b.allowed_models = body.allowed_models ?? b.allowed_models;
    return response(200).json(b);
  }),
  http.delete("/api/v1/admin/buildings/{building_id}", ({ params, response }) => {
    const b = buildings.find((x) => x.id === params.building_id);
    if (!b) return response(404).json(notFound("Building"));
    if (b.customer_count > 0) {
      return response(409).json({ code: "building_in_use", message: `${b.customer_count} customers live in this building`, details: null });
    }
    buildings.splice(buildings.indexOf(b), 1);
    return response(204).empty();
  }),

  // ---- fleet (AD-3, AD-4)
  http.get("/api/v1/admin/robots", ({ request, response }) => response(200).json(paginate(robots, request.url))),
  http.get("/api/v1/admin/robots/{robot_id}", ({ params, response }) => {
    const r = robotDetail(params.robot_id);
    return r ? response(200).json(r) : response(404).json(notFound("Robot"));
  }),
  // Return point / charger only (real map after the destination sync); 409 while it drives.
  http.patch("/api/v1/admin/robots/{robot_id}", async ({ params, request, response }) => {
    const r = robotDetail(params.robot_id);
    if (!r) return response(404).json(notFound("Robot"));
    if (r.current_mission_id !== null || ["DELIVERING", "RETURNING", "GOING_TO_CHARGE"].includes(r.state)) {
      return response(409).json({ code: "robot_busy", message: `${r.name} has an open mission`, details: null });
    }
    const body = (await request.json()) as Schemas["RobotUpdateIn"];
    const name = (id: string | null | undefined) => destinations.find((d) => d.id === id && !d.stale)?.name;
    for (const id of [body.return_destination_id, body.charging_destination_id]) {
      if (id && !name(id)) {
        return response(422).json({ code: "unknown_destination", message: "Unknown or stale destination", details: { destination_id: id } });
      }
    }
    return response(200).json({
      ...r,
      return_destination_name: name(body.return_destination_id) ?? r.return_destination_name,
      charging_destination_name:
        "charging_destination_id" in body ? (name(body.charging_destination_id) ?? null) : r.charging_destination_name,
    });
  }),
  http.get("/api/v1/admin/robots/{robot_id}/telemetry", ({ params, response }) =>
    robots.some((r) => r.id === params.robot_id)
      ? response(200).json(telemetry(params.robot_id))
      : response(404).json(notFound("Robot")),
  ),
  // Stop is always forwarded to the robot (never refused because of our records).
  http.post("/api/v1/admin/robots/{robot_id}/stop", ({ params, response }) => {
    const r = robots.find((x) => x.id === params.robot_id);
    if (!r) return response(404).json(notFound("Robot"));
    if (r.state === "OFFLINE") {
      return response(502).json({ code: "robot_unreachable", message: `${r.name} did not answer`, details: null });
    }
    return response(200).json({
      robot_id: r.id,
      acknowledged_at: new Date().toISOString(),
      had_active_mission: r.current_mission_id !== null,
    });
  }),
  http.post("/api/v1/admin/robots/{robot_id}/charge", ({ params, response }) => {
    const r = robots.find((x) => x.id === params.robot_id);
    if (!r) return response(404).json(notFound("Robot"));
    if (r.state !== "IDLE") {
      return response(409).json({ code: "robot_busy", message: `${r.name} is ${r.state.toLowerCase()}`, details: null });
    }
    return response(202).json(accepted(r.id, "charge"));
  }),
  http.post("/api/v1/admin/robots/{robot_id}/home", ({ params, response }) => {
    const r = robots.find((x) => x.id === params.robot_id);
    if (!r) return response(404).json(notFound("Robot"));
    if (r.state !== "IDLE") {
      return response(409).json({ code: "robot_busy", message: `${r.name} is ${r.state.toLowerCase()}`, details: null });
    }
    return response(202).json(accepted(r.id, "home"));
  }),
  http.post("/api/v1/admin/robots/{robot_id}/say", ({ params, response }) =>
    robots.some((r) => r.id === params.robot_id)
      ? response(202).json(accepted(params.robot_id, "say"))
      : response(404).json(notFound("Robot")),
  ),
  http.post("/api/v1/admin/robots/{robot_id}/hold", ({ params, response }) => {
    const r = robots.find((x) => x.id === params.robot_id);
    if (!r) return response(404).json(notFound("Robot"));
    r.on_hold = true;
    r.hold_reason = "admin: manual";
    return response(200).json({ robot_id: r.id, action: "hold", accepted_at: at(0) });
  }),
  http.post("/api/v1/admin/robots/{robot_id}/release", ({ params, response }) => {
    const r = robots.find((x) => x.id === params.robot_id);
    if (!r) return response(404).json(notFound("Robot"));
    r.on_hold = false;
    r.hold_reason = null;
    return response(200).json({ robot_id: r.id, action: "release", accepted_at: at(0) });
  }),
  http.post("/api/v1/admin/missions/{mission_id}/loaded", ({ params, response }) => {
    const m = missions.find((x) => x.id === params.mission_id);
    if (!m) return response(404).json(notFound("Mission"));
    if (m.state !== "PLANNED") {
      return response(409).json({ code: "mission_not_planned", message: "Only a planned mission waits for loading", details: null });
    }
    m.loaded_at = m.loaded_at ?? at(0);
    return response(200).json(toMission(m));
  }),
  // Mission recovery: records only (the mock robots never answer, so DELIVERING ones refuse)
  http.post("/api/v1/admin/missions/{mission_id}/resolve", ({ params, response }) => {
    const m = missions.find((x) => x.id === params.mission_id);
    if (!m) return response(404).json(notFound("Mission"));
    if (!["DISPATCHING", "DISPATCHED", "IN_PROGRESS"].includes(m.state)) {
      return response(409).json({ code: "mission_not_running", message: "Only a mission that left PLANNED and has not ended can be resolved", details: { state: m.state } });
    }
    const robot = robots.find((r) => r.id === m.robot_id);
    if (robot && ["DELIVERING", "RETURNING", "GOING_TO_CHARGE"].includes(robot.state)) {
      return response(409).json({ code: "robot_reports_mission", message: "Telemetry shows the robot driving a mission: stop it instead", details: null });
    }
    m.state = "ABORTED";
    m.aborted_reason = "resolved_by_admin";
    m.finished_at = at(0);
    if (robot) {
      robot.on_hold = true;
      robot.hold_reason = "admin: mission resolved";
    }
    return response(200).json(m);
  }),
  http.post("/api/v1/admin/missions/{mission_id}/parcels-back", ({ params, response }) => {
    const m = missions.find((x) => x.id === params.mission_id);
    if (!m) return response(404).json(notFound("Mission"));
    if (m.state !== "ABORTED") {
      return response(409).json({ code: "mission_not_aborted", message: "Only the parcels of an aborted mission are held for their robot", details: { state: m.state } });
    }
    const moved = parcels.filter((p) => p.mission_id === m.id && p.state === "FAILED");
    for (const p of moved) {
      p.state = "AT_DEPOT";
      p.timeline.push({ state: "AT_DEPOT", at: at(0), note: "Back at the depot (confirmed by the campus staff)" });
    }
    return response(200).json({ mission_id: m.id, parcel_ids: moved.map((p) => p.id) });
  }),
  http.get("/api/v1/admin/missions", ({ request, query, response }) => {
    const robotId = query.get("robot_id");
    const states = query.getAll("state");
    const rows = missions
      .filter((m) => !robotId || m.robot_id === robotId)
      .filter((m) => states.length === 0 || states.includes(m.state))
      .map(toMission);
    return response(200).json(paginate(rows, request.url));
  }),
  http.get("/api/v1/admin/missions/{mission_id}", ({ params, response }) => {
    const m = missions.find((x) => x.id === params.mission_id);
    return m ? response(200).json(m) : response(404).json(notFound("Mission"));
  }),
  http.get("/api/v1/admin/destinations", ({ request, query, response }) => {
    const kind = query.get("kind");
    return response(200).json(paginate(destinations.filter((d) => !kind || d.kind === kind), request.url));
  }),
  http.post("/api/v1/admin/destinations/sync", ({ response }) => {
    const now = new Date().toISOString();
    Object.assign(lastDestinationSync, { id: crypto.randomUUID(), started_at: now, synced_at: now });
    return response(200).json(lastDestinationSync);
  }),
  http.get("/api/v1/admin/destinations/sync", ({ response }) => response(200).json(lastDestinationSync)),

  // ---- energy (AD-3)
  http.get("/api/v1/admin/energy", ({ response }) => response(200).json(energyOverview())),
  http.put("/api/v1/admin/energy/settings", async ({ request, response }) => {
    const body = await request.json();
    Object.assign(energySettings, body, { updated_at: new Date().toISOString() });
    return response(200).json(energySettings);
  }),

  // ---- deployment info (admin-only since the /health contract change)
  http.get("/api/v1/admin/system", ({ response }) =>
    response(200).json({
      version: "0.1.0-mock",
      environment: "dev",
      database: "ok",
      robot_mode: "fake",
      planner_mode: "reference",
      notify_email: "smtp",
      energy_provider: "static",
      time: new Date().toISOString(),
    }),
  ),

  // ---- planning (AD-5)
  http.get("/api/v1/admin/planning/status", ({ response }) =>
    response(200).json({
      state: "idle",
      planner_mode: "reference",
      current_run_id: null,
      pending_triggers: 0,
      last_run: toRun(planningRuns[0]),
      last_update: planningRuns[0].started_at,
    }),
  ),
  http.get("/api/v1/admin/planning/runs", ({ request, query, response }) => {
    const status = query.get("status");
    const rows = planningRuns.filter((r) => !status || r.status === status).map(toRun);
    return response(200).json(paginate(rows, request.url));
  }),
  http.get("/api/v1/admin/planning/runs/{run_id}", ({ params, response }) => {
    const run = planningRuns.find((r) => r.id === params.run_id);
    return run ? response(200).json(run) : response(404).json(notFound("Planning run"));
  }),
  http.post("/api/v1/admin/planning/trigger", ({ response }) =>
    response(202).json({ accepted_at: new Date().toISOString(), coalesced: false }),
  ),
  http.get("/api/v1/admin/planning/kpis", ({ query, response }) =>
    response(200).json(kpis(query.get("from") ?? at(-60 * 12), query.get("to") ?? at(0))),
  ),

  // ---- alerts (deduplicated per code and parcel/robot until resolved)
  http.get("/api/v1/admin/alerts", ({ request, query, response }) => {
    const states = query.getAll("state");
    const wanted = states.length ? states : ["open", "acknowledged"];
    const code = query.get("code");
    const robotId = query.get("robot_id");
    const parcelId = query.get("parcel_id");
    const rows = alerts
      .filter((a) => wanted.includes(a.state))
      .filter((a) => !code || a.code === code)
      .filter((a) => !robotId || a.robot_id === robotId)
      .filter((a) => !parcelId || a.parcel_id === parcelId);
    return response(200).json(paginate(rows, request.url));
  }),
  http.post("/api/v1/admin/alerts/{alert_id}/acknowledge", ({ params, response }) => {
    const a = alerts.find((x) => x.id === params.alert_id);
    if (!a) return response(404).json(notFound("Alert"));
    if (a.state === "resolved") {
      return response(409).json({ code: "alert_resolved", message: "The alert is already resolved", details: null });
    }
    if (a.state === "open") {
      a.state = "acknowledged";
      a.acknowledged_at = at(0);
    }
    return response(200).json(a);
  }),
  http.post("/api/v1/admin/alerts/{alert_id}/resolve", ({ params, response }) => {
    const a = alerts.find((x) => x.id === params.alert_id);
    if (!a) return response(404).json(notFound("Alert"));
    if (a.state !== "resolved") {
      a.acknowledged_at ??= at(0);
      a.state = "resolved";
      a.resolved_at = at(0);
    }
    return response(200).json(a);
  }),

  // ---- live updates: robots on a mission move a little every 2 s
  http.get("/api/v1/admin/stream", () => {
    let tick = 0;
    const stream = sseStream(() => {
      const moving = robots.filter((r) => r.state === "DELIVERING");
      const robot = moving[tick % moving.length];
      tick += 1;
      const event: Schemas["RobotPositionEvent"] = {
        type: "robot.position",
        robot: {
          robot_id: robot.id,
          state: robot.state,
          x: (robot.x ?? 0) + tick * 0.6,
          y: (robot.y ?? 0) + tick * 0.3,
          yaw: robot.yaw,
          battery_pct: Math.max(0, (robot.battery_pct ?? 50) - tick * 0.05),
          speed_mps: robot.speed_mps,
          ts: new Date().toISOString(),
        },
      };
      return event;
    });
    return new HttpResponse(stream, { headers: sseHeaders });
  }),
];

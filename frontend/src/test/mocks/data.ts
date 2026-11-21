/**
 * Demo world for MSW: one consistent snapshot of the campus (5 buildings, 3 robots, parcels in
 * every state). Times are relative to page load so the UI always looks "live".
 * Values are illustrative, not real campus or customer data.
 */
import type { Schemas } from "./http";

const now = Date.now();
/** ISO timestamp `minutes` from now (negative = past). */
export const at = (minutes: number) => new Date(now + minutes * 60_000).toISOString();

const uuid = (group: string, n: number) =>
  `${group}000000-0000-4000-8000-${n.toString().padStart(12, "0")}`;

export const ids = {
  users: { customer: uuid("aa", 1), courier: uuid("aa", 2), admin: uuid("aa", 3) },
  buildings: { b1: uuid("bb", 1), b2: uuid("bb", 2), b3: uuid("bb", 3), b4: uuid("bb", 4), b5: uuid("bb", 5) },
  destinations: {
    depot: uuid("dd", 100),
    charger: uuid("dd", 101),
    b1: uuid("dd", 1),
    b2: uuid("dd", 2),
    b3: uuid("dd", 3),
    b4: uuid("dd", 4),
    b5: uuid("dd", 5),
  },
  robots: { tr31: uuid("ff", 31), tr32: uuid("ff", 32), tr41: uuid("ff", 41) },
  customers: { giulia: uuid("cc", 1), marco: uuid("cc", 2), sara: uuid("cc", 3) },
  arrivals: { today: uuid("ee", 1), later: uuid("ee", 2) },
  parcels: {
    giuliaLocked: uuid("a1", 1),
    giuliaOpen: uuid("a1", 2),
    giuliaDelivered: uuid("a1", 3),
    marco: uuid("a1", 4),
    sara: uuid("a1", 5),
    unmatched: uuid("a1", 6),
    saraDelivered: uuid("a1", 7),
  },
  missions: { tr31: uuid("a2", 1), tr41: uuid("a2", 2), done: uuid("a2", 3) },
  runs: { latest: uuid("a3", 1), skipped: uuid("a3", 2), manual: uuid("a3", 3) },
  notifications: { onItsWay: uuid("a4", 1), atDepot: uuid("a4", 2), delivered: uuid("a4", 3) },
  equipment: { pv: uuid("a5", 1), base: uuid("a5", 2), storage: uuid("a5", 3) },
  windows: { mon: uuid("a6", 1), wed: uuid("a6", 2), fri: uuid("a6", 3) },
  alerts: { unmatched: uuid("a7", 1), battery: uuid("a7", 2) },
} as const;

// ---------- buildings & destinations (meters in the robot map frame) ----------

const B = ids.buildings;
const D = ids.destinations;

export const buildings: Schemas["BuildingAdminOut"][] = [
  { id: B.b1, name: "B1 – Lecture halls", campus_x: 40, campus_y: 12, destination_id: D.b1, destination_name: "B1_ENTRANCE", allowed_models: ["TR3", "TR4"], customer_count: 41 },
  { id: B.b2, name: "B2 – Library", campus_x: 72, campus_y: 30, destination_id: D.b2, destination_name: "B2_ENTRANCE", allowed_models: ["TR3", "TR4"], customer_count: 58 },
  { id: B.b3, name: "B3 – Laboratories", campus_x: 95, campus_y: 18, destination_id: D.b3, destination_name: "B3_ENTRANCE", allowed_models: ["TR4"], customer_count: 23 },
  { id: B.b4, name: "B4 – Residence hall", campus_x: 60, campus_y: 64, destination_id: D.b4, destination_name: "B4_ENTRANCE", allowed_models: ["TR3", "TR4"], customer_count: 96 },
  { id: B.b5, name: "B5 – Administration", campus_x: 18, campus_y: 50, destination_id: null, destination_name: null, allowed_models: ["TR3", "TR4"], customer_count: 12 },
];

export const publicBuildings: Schemas["BuildingOut"][] = buildings.map(
  ({ id, name, campus_x, campus_y }) => ({ id, name, campus_x, campus_y }),
);

const buildingName = (id: string) => buildings.find((b) => b.id === id)?.name ?? "";

const synced = at(-60 * 24);
export const destinations: Schemas["DestinationOut"][] = [
  { id: D.depot, name: "DEPOT", x: 0, y: 0, yaw: 0, kind: "parking", building_id: null, building_name: null, synced_at: synced, stale: false },
  { id: D.charger, name: "CHARGER_1", x: -2.5, y: 1.2, yaw: 3.14, kind: "charging", building_id: null, building_name: null, synced_at: synced, stale: false },
  { id: D.b1, name: "B1_ENTRANCE", x: 38.2, y: 10.4, yaw: 1.57, kind: "delivery", building_id: B.b1, building_name: buildingName(B.b1), synced_at: synced, stale: false },
  { id: D.b2, name: "B2_ENTRANCE", x: 70.5, y: 28.9, yaw: 0.7, kind: "delivery", building_id: B.b2, building_name: buildingName(B.b2), synced_at: synced, stale: false },
  { id: D.b3, name: "B3_ENTRANCE", x: 93.1, y: 16.0, yaw: 0, kind: "delivery", building_id: B.b3, building_name: buildingName(B.b3), synced_at: synced, stale: false },
  { id: D.b4, name: "B4_ENTRANCE", x: 58.7, y: 61.3, yaw: -1.57, kind: "delivery", building_id: B.b4, building_name: buildingName(B.b4), synced_at: synced, stale: false },
  { id: D.b5, name: "B5_SIDE_DOOR", x: 17.0, y: 47.5, yaw: 3.14, kind: "delivery", building_id: null, building_name: null, synced_at: synced, stale: false },
];

const point = (destId: string): Schemas["PointOut"] => {
  const d = destinations.find((x) => x.id === destId)!;
  return { name: d.name, x: d.x, y: d.y, yaw: d.yaw };
};

export const mapConfig: Schemas["MapConfigOut"] = {
  image_url: null,
  width_px: 2200,
  height_px: 1500,
  scale_px_per_m: 20,
  origin_px: [200, 1350],
  rotation_deg: 0,
};

// ---------- robots ----------

const R = ids.robots;
const healthy: Schemas["RobotHealthOut"] = {
  localization_ok: true,
  navigation_ok: true,
  configuration_ok: true,
  network_ok: true,
  cameras_ok: true,
  cloud_ok: true,
  error_message: "",
};

export const robots: Schemas["RobotOut"][] = [
  { id: R.tr31, name: "tr3-1", model: "TR3", state: "DELIVERING", battery_pct: 68, speed_mps: 0.8, x: 52.4, y: 40.1, yaw: 0.9, open_shelves: 3, locked_compartments: 0, current_mission_id: ids.missions.tr31, last_seen_at: at(0), on_hold: false, hold_reason: null },
  { id: R.tr32, name: "tr3-2", model: "TR3", state: "CHARGING", battery_pct: 34, speed_mps: 0, x: -2.5, y: 1.2, yaw: 3.14, open_shelves: 3, locked_compartments: 0, current_mission_id: null, last_seen_at: at(0), on_hold: false, hold_reason: null },
  { id: R.tr41, name: "tr4-1", model: "TR4", state: "DELIVERING", battery_pct: 81, speed_mps: 0.8, x: 44.0, y: 19.6, yaw: 0.6, open_shelves: 1, locked_compartments: 1, current_mission_id: ids.missions.tr41, last_seen_at: at(0), on_hold: false, hold_reason: null },
];

// ---------- parcels ----------

const P = ids.parcels;
const C = ids.customers;

type Parcel = Schemas["AdminParcelDetailOut"] & {
  customer_user_id: string | null;
  eta: string | null;
};

const timeline = (...entries: [Schemas["ParcelState"], number, string?][]): Schemas["TimelineEntryOut"][] =>
  entries.map(([state, minutes, note]) => ({ state, at: at(minutes), note: note ?? null }));

export const parcels: Parcel[] = [
  {
    id: P.giuliaLocked, tracking_code: "RVX-2026-118734", state: "OUT_FOR_DELIVERY", delivery_method: "locked", weight_kg: 2.4,
    customer_id: C.giulia, customer_user_id: ids.users.customer, customer_name: "Giulia Rossi", building_name: buildingName(B.b2),
    robot_id: R.tr41, robot_name: "tr4-1", mission_id: ids.missions.tr41, attempts: 1, on_hold: false, closed_reason: null, arrived_at: at(-95), delivered_at: null, updated_at: at(-6),
    recipient_email: "giulia.rossi@example.org", van_arrival_id: ids.arrivals.today, courier_company: "Riviera Express",
    shelf: "locked", stop_seq: 1, eta: at(4),
    timeline: timeline(["ANNOUNCED", -180], ["AT_DEPOT", -95], ["ASSIGNED", -12], ["OUT_FOR_DELIVERY", -6]),
  },
  {
    id: P.giuliaOpen, tracking_code: "RVX-2026-118735", state: "AT_DEPOT", delivery_method: "open", weight_kg: 0.8,
    customer_id: C.giulia, customer_user_id: ids.users.customer, customer_name: "Giulia Rossi", building_name: buildingName(B.b2),
    robot_id: null, robot_name: null, mission_id: null, attempts: 0, on_hold: false, closed_reason: null, arrived_at: at(-95), delivered_at: null, updated_at: at(-95),
    recipient_email: "giulia.rossi@example.org", van_arrival_id: ids.arrivals.today, courier_company: "Riviera Express",
    shelf: null, stop_seq: null, eta: null,
    timeline: timeline(["ANNOUNCED", -180], ["AT_DEPOT", -95]),
  },
  {
    id: P.giuliaDelivered, tracking_code: "RVX-2026-117002", state: "DELIVERED", delivery_method: "open", weight_kg: 1.1,
    customer_id: C.giulia, customer_user_id: ids.users.customer, customer_name: "Giulia Rossi", building_name: buildingName(B.b2),
    robot_id: R.tr32, robot_name: "tr3-2", mission_id: ids.missions.done, attempts: 1, on_hold: false, closed_reason: null, arrived_at: at(-60 * 26), delivered_at: at(-60 * 24), updated_at: at(-60 * 24),
    recipient_email: "giulia.rossi@example.org", van_arrival_id: ids.arrivals.today, courier_company: "Riviera Express",
    shelf: "top", stop_seq: 1, eta: null,
    timeline: timeline(["ANNOUNCED", -60 * 27], ["AT_DEPOT", -60 * 26], ["ASSIGNED", -60 * 24 - 30], ["OUT_FOR_DELIVERY", -60 * 24 - 25], ["DELIVERED", -60 * 24]),
  },
  {
    id: P.marco, tracking_code: "RVX-2026-118736", state: "OUT_FOR_DELIVERY", delivery_method: "open", weight_kg: 4.9,
    customer_id: C.marco, customer_user_id: null, customer_name: "Marco Bianchi", building_name: buildingName(B.b4),
    robot_id: R.tr31, robot_name: "tr3-1", mission_id: ids.missions.tr31, attempts: 1, on_hold: false, closed_reason: null, arrived_at: at(-95), delivered_at: null, updated_at: at(-9),
    recipient_email: "marco.bianchi@example.org", van_arrival_id: ids.arrivals.today, courier_company: "Riviera Express",
    shelf: "middle", stop_seq: 2, eta: at(7),
    timeline: timeline(["ANNOUNCED", -180], ["AT_DEPOT", -95], ["ASSIGNED", -14], ["OUT_FOR_DELIVERY", -9]),
  },
  {
    id: P.sara, tracking_code: "RVX-2026-118737", state: "AT_DEPOT", delivery_method: "open", weight_kg: 3.2,
    customer_id: C.sara, customer_user_id: null, customer_name: "Sara Conti", building_name: buildingName(B.b1),
    robot_id: null, robot_name: null, mission_id: null, attempts: 1, on_hold: false, closed_reason: null, arrived_at: at(-95), delivered_at: null, updated_at: at(-20),
    recipient_email: "sara.conti@example.org", van_arrival_id: ids.arrivals.today, courier_company: "Riviera Express",
    shelf: null, stop_seq: null, eta: null,
    timeline: timeline(["ANNOUNCED", -180], ["AT_DEPOT", -95], ["ASSIGNED", -60], ["OUT_FOR_DELIVERY", -55], ["FAILED", -22, "Not collected within the wait time"], ["AT_DEPOT", -20, "Back at the depot, will be re-planned"]),
  },
  {
    id: P.saraDelivered, tracking_code: "RVX-2026-118739", state: "DELIVERED", delivery_method: "open", weight_kg: 1.7,
    customer_id: C.sara, customer_user_id: null, customer_name: "Sara Conti", building_name: buildingName(B.b1),
    robot_id: R.tr31, robot_name: "tr3-1", mission_id: ids.missions.tr31, attempts: 1, on_hold: false, closed_reason: null, arrived_at: at(-95), delivered_at: at(-1), updated_at: at(-1),
    recipient_email: "sara.conti@example.org", van_arrival_id: ids.arrivals.today, courier_company: "Riviera Express",
    shelf: "top", stop_seq: 1, eta: null,
    timeline: timeline(["ANNOUNCED", -180], ["AT_DEPOT", -95], ["ASSIGNED", -14], ["OUT_FOR_DELIVERY", -9], ["DELIVERED", -1]),
  },
  {
    id: P.unmatched, tracking_code: "RVX-2026-118738", state: "ANNOUNCED", delivery_method: "open", weight_kg: 0.5,
    customer_id: null, customer_user_id: null, customer_name: null, building_name: null,
    robot_id: null, robot_name: null, mission_id: null, attempts: 0, on_hold: false, closed_reason: null, arrived_at: null, delivered_at: null, updated_at: at(-180),
    recipient_email: "unknown.person@example.org", van_arrival_id: ids.arrivals.later, courier_company: "Riviera Express",
    shelf: null, stop_seq: null, eta: null,
    timeline: timeline(["ANNOUNCED", -180]),
  },
];

export function toAdminParcel(p: Parcel): Schemas["AdminParcelOut"] {
  const { recipient_email: _e, van_arrival_id: _v, courier_company: _c, shelf: _s, stop_seq: _q, timeline: _t, customer_user_id: _u, eta: _eta, ...rest } = p;
  return rest;
}

export function toAdminParcelDetail(p: Parcel): Schemas["AdminParcelDetailOut"] {
  const { customer_user_id: _u, eta: _eta, ...rest } = p;
  return rest;
}

export function toCustomerParcel(p: Parcel): Schemas["CustomerParcelOut"] {
  return {
    id: p.id,
    tracking_code: p.tracking_code,
    state: p.state,
    delivery_method: p.delivery_method,
    courier_company: p.courier_company,
    building_name: p.building_name ?? "",
    arrived_at: p.arrived_at,
    delivered_at: p.delivered_at,
    eta: p.eta,
    updated_at: p.updated_at,
  };
}

export function toCustomerParcelDetail(p: Parcel): Schemas["CustomerParcelDetailOut"] {
  const robot = robots.find((r) => r.id === p.robot_id);
  const onRoute = robot && p.shelf && p.stop_seq && p.state !== "DELIVERED";
  return {
    ...toCustomerParcel(p),
    timeline: p.timeline,
    robot: onRoute
      ? { id: robot.id, name: robot.name, model: robot.model, x: robot.x, y: robot.y, battery_pct: robot.battery_pct, stop_seq: p.stop_seq!, shelf: p.shelf!, eta: p.eta }
      : null,
    access_code_available: p.delivery_method === "locked" && p.state === "OUT_FOR_DELIVERY",
  };
}

export const toSummary = (p: Parcel): Schemas["ParcelSummaryOut"] => ({
  id: p.id,
  tracking_code: p.tracking_code,
  state: p.state,
  delivery_method: p.delivery_method,
  updated_at: p.updated_at,
});

export const accessCodes: Record<string, string> = { [P.giuliaLocked]: "482913" };

// ---------- customers & time windows ----------

export const timeWindows: Schemas["TimeWindowOut"][] = [
  { id: ids.windows.mon, weekday: 0, date: null, start: "10:00:00", end: "12:00:00" },
  { id: ids.windows.wed, weekday: 2, date: null, start: "14:00:00", end: "17:00:00" },
  { id: ids.windows.fri, weekday: 4, date: null, start: "09:00:00", end: "13:00:00" },
];

const customerParcels = (customerId: string) => parcels.filter((p) => p.customer_id === customerId);

const customerRow = (id: string, display_name: string, email: string, building_id: string, phone: string | null, windows: number): Schemas["AdminCustomerOut"] => ({
  id,
  display_name,
  email,
  phone,
  building_id,
  building_name: buildingName(building_id),
  parcel_count: customerParcels(id).length,
  active_parcel_count: customerParcels(id).filter((p) => p.state !== "DELIVERED").length,
  time_window_count: windows,
});

export const customers: Schemas["AdminCustomerOut"][] = [
  customerRow(C.giulia, "Giulia Rossi", "giulia.rossi@example.org", B.b2, "+39 333 000 0001", 3),
  customerRow(C.marco, "Marco Bianchi", "marco.bianchi@example.org", B.b4, null, 1),
  customerRow(C.sara, "Sara Conti", "sara.conti@example.org", B.b1, null, 2),
];

export function customerDetail(id: string): Schemas["AdminCustomerDetailOut"] | undefined {
  const row = customers.find((c) => c.id === id);
  if (!row) return undefined;
  return {
    ...row,
    time_windows: id === C.giulia ? timeWindows : timeWindows.slice(0, row.time_window_count),
    parcels: customerParcels(id).map(toSummary),
  };
}

// ---------- courier ----------

export const arrivals: Schemas["VanArrivalDetailOut"][] = [
  {
    id: ids.arrivals.today, status: "arrived", expected_at: at(-100), arrived_at: at(-95), vehicle_plate: "GE 482 SV", note: null, created_at: at(-200),
    parcel_count: 6,
    parcels: parcels.filter((p) => p.van_arrival_id === ids.arrivals.today).map((p) => ({
      id: p.id, tracking_code: p.tracking_code, recipient_email: p.recipient_email, requires_locked: p.delivery_method === "locked",
      weight_kg: p.weight_kg, state: p.state, customer_matched: p.customer_id !== null,
    })),
  },
  {
    id: ids.arrivals.later, status: "expected", expected_at: at(140), arrived_at: null, vehicle_plate: "GE 113 KT", note: "Second round, afternoon", created_at: at(-185),
    parcel_count: 1,
    parcels: [{ id: P.unmatched, tracking_code: "RVX-2026-118738", recipient_email: "unknown.person@example.org", requires_locked: false, weight_kg: 0.5, state: "ANNOUNCED", customer_matched: false }],
  },
];

// ---------- missions ----------

const stop = (seq: number, destId: string, shelf: Schemas["Shelf"] | null, parcelIds: string[], arrived: number | null, left: number | null, outcome: Schemas["StopOutcome"] | null): Schemas["MissionStopOut"] => {
  const d = destinations.find((x) => x.id === destId)!;
  return {
    seq, destination_id: destId, destination_name: d.name, building_name: d.building_name, is_return: shelf === null,
    shelf, parcel_ids: parcelIds, arrived_at: arrived === null ? null : at(arrived), left_at: left === null ? null : at(left), outcome,
  };
};

export const missions: Schemas["MissionDetailOut"][] = [
  {
    id: ids.missions.tr31, robot_id: R.tr31, robot_name: "tr3-1", planning_run_id: ids.runs.latest, type: "delivery", state: "IN_PROGRESS",
    stop_count: 2, parcel_count: 2, created_at: at(-14), loaded_at: null, started_at: at(-9), finished_at: null, aborted_reason: null,
    stops: [
      stop(1, D.b1, "top", [P.saraDelivered], -3, -1, "CONFIRMED"),
      stop(2, D.b4, "middle", [P.marco], null, null, "PENDING"),
      stop(3, D.depot, null, [], null, null, null),
    ],
  },
  {
    id: ids.missions.tr41, robot_id: R.tr41, robot_name: "tr4-1", planning_run_id: ids.runs.latest, type: "delivery", state: "IN_PROGRESS",
    stop_count: 1, parcel_count: 1, created_at: at(-12), loaded_at: null, started_at: at(-6), finished_at: null, aborted_reason: null,
    stops: [stop(1, D.b2, "locked", [P.giuliaLocked], null, null, "PENDING"), stop(2, D.depot, null, [], null, null, null)],
  },
  {
    id: ids.missions.done, robot_id: R.tr32, robot_name: "tr3-2", planning_run_id: ids.runs.manual, type: "delivery", state: "COMPLETED",
    stop_count: 1, parcel_count: 1, created_at: at(-60 * 24 - 30), loaded_at: null, started_at: at(-60 * 24 - 25), finished_at: at(-60 * 24 + 6), aborted_reason: null,
    stops: [stop(1, D.b2, "top", [P.giuliaDelivered], -60 * 24 - 2, -60 * 24, "CONFIRMED"), stop(2, D.depot, null, [], -60 * 24 + 6, null, null)],
  },
];

export const toMission = ({ stops: _s, aborted_reason: _a, ...m }: Schemas["MissionDetailOut"]): Schemas["MissionOut"] => m;

export function robotDetail(id: string): Schemas["RobotDetailOut"] | undefined {
  const r = robots.find((x) => x.id === id);
  if (!r) return undefined;
  const mission = missions.find((m) => m.id === r.current_mission_id);
  return {
    ...r,
    health: healthy,
    max_speed_mps: 1.2,
    battery_capacity_wh: 576,
    charging: r.state === "CHARGING",
    wait_remaining_s: null,
    current_mission: mission ? toMission(mission) : null,
    route: mission ? mission.stops.map((s) => point(s.destination_id)) : [],
    return_destination_name: "DEPOT",
    charging_destination_name: "CHARGER_1",
  };
}

export function telemetry(robotId: string): Schemas["TelemetryOut"] {
  const r = robots.find((x) => x.id === robotId)!;
  const samples = Array.from({ length: 60 }, (_, i) => {
    const minutes = -60 + i;
    return {
      ts: at(minutes),
      x: r.x === null ? null : r.x - (60 - i) * 0.4,
      y: r.y === null ? null : r.y - (60 - i) * 0.25,
      yaw: r.yaw,
      battery_pct: Math.min(100, (r.battery_pct ?? 50) + (60 - i) * 0.3),
      speed_mps: i % 7 === 0 ? 0 : 0.8,
      state: i < 40 ? ("IDLE" as const) : r.state,
    };
  });
  return { robot_id: robotId, from: at(-60), to: at(0), samples };
}

// ---------- notifications ----------

export const notifications: Schemas["NotificationOut"][] = [
  {
    id: ids.notifications.onItsWay, type: "parcel_on_its_way", title: "Your parcel is on its way",
    body: "Robot tr4-1 left the depot with parcel RVX-2026-118734. Open the parcel page to see the code for the locked compartment.",
    payload: { parcel_id: P.giuliaLocked, robot_id: R.tr41 }, read_at: null, created_at: at(-6),
  },
  {
    id: ids.notifications.atDepot, type: "parcel_at_depot", title: "Parcel arrived at the depot",
    body: "Parcel RVX-2026-118735 is at the campus depot and will be delivered to B2 – Library in your time window.",
    payload: { parcel_id: P.giuliaOpen }, read_at: at(-90), created_at: at(-95),
  },
  {
    id: ids.notifications.delivered, type: "parcel_delivered", title: "Parcel delivered",
    body: "You collected parcel RVX-2026-117002. Thank you!",
    payload: { parcel_id: P.giuliaDelivered }, read_at: at(-60 * 23), created_at: at(-60 * 24),
  },
];

// ---------- energy (Table I of the ITSC2026 paper; fixed values, no real EMS) ----------

const levelOf = [1, 1, 1, 1, 2, 3, 4, 4, 3, 2, 2, 1];
export const energySettings: Schemas["EnergySettingsOut"] = {
  thresholds: [
    { level: 1, e_min_pct: 5, e_max_pct: 75 },
    { level: 2, e_min_pct: 10, e_max_pct: 85 },
    { level: 3, e_min_pct: 15, e_max_pct: 95 },
    { level: 4, e_min_pct: 20, e_max_pct: 100 },
  ],
  schedule: levelOf.map((level, i) => ({
    start: `${String(i * 2).padStart(2, "0")}:00:00`,
    end: `${String(((i + 1) * 2) % 24).padStart(2, "0")}:00:00`,
    level,
  })),
  updated_at: at(-60 * 24 * 3),
};

export function energyOverview(): Schemas["EnergyOverviewOut"] {
  const level = levelOf[Math.floor(new Date(now).getHours() / 2)];
  return {
    provider: "static",
    current_level: level,
    current_threshold: energySettings.thresholds[level - 1],
    settings: energySettings,
    equipment: [
      { id: ids.equipment.pv, name: "PV array (depot roof)", type: "pv", specs: { peak_power_kw: 20, panels: 50, orientation: "south" } },
      { id: ids.equipment.base, name: "Robot charging base", type: "charging_base", specs: { power_w: 512, apriltag: true, robots: 1 } },
      { id: ids.equipment.storage, name: "Depot battery storage", type: "battery", specs: { capacity_kwh: 15, chemistry: "LiFePO4" } },
    ],
    robots: robots.map((r) => ({
      robot_id: r.id, robot_name: r.name, model: r.model, state: r.state, battery_pct: r.battery_pct,
      battery_capacity_wh: 576, charging: r.state === "CHARGING", last_charge_ended_at: r.state === "CHARGING" ? null : at(-150),
    })),
  };
}

// ---------- planning ----------

export const planningRuns: Schemas["PlanningRunDetailOut"][] = [
  {
    id: ids.runs.latest, trigger_event: "ParcelsArrived", coalesced_triggers: 2, status: "SUCCEEDED", dry_run: false, planner: "reference",
    started_at: at(-14), duration_ms: 132, missions_planned: 2, parcels_assigned: 3, charging_decisions: 1, error: null,
    request: { planning_time: at(-14), trigger: "ParcelsArrived", energy: { level: 3, e_min_pct: 15, e_max_pct: 95 }, robots: 3, parcels: 5 },
    response: { missions: [{ robot_id: "tr3-1", stops: 2 }, { robot_id: "tr4-1", stops: 1 }], charging: [{ robot_id: "tr3-2", action: "start" }], meta: { solver_ms: 118 } },
    validation_errors: [], mission_ids: [ids.missions.tr31, ids.missions.tr41], unassigned_parcel_ids: [P.giuliaOpen, P.sara],
  },
  {
    id: ids.runs.skipped, trigger_event: "BatteryLow", coalesced_triggers: 1, status: "SKIPPED", dry_run: false, planner: "reference",
    started_at: at(-40), duration_ms: 9, missions_planned: 0, parcels_assigned: 0, charging_decisions: 0, error: null,
    request: { planning_time: at(-40), trigger: "BatteryLow", robots: 3, parcels: 0 }, response: null,
    validation_errors: [], mission_ids: [], unassigned_parcel_ids: [],
  },
  {
    id: ids.runs.manual, trigger_event: "Manual", coalesced_triggers: 1, status: "SUCCEEDED", dry_run: false, planner: "reference",
    started_at: at(-60 * 24 - 30), duration_ms: 87, missions_planned: 1, parcels_assigned: 1, charging_decisions: 0, error: null,
    request: { planning_time: at(-60 * 24 - 30), trigger: "Manual", robots: 3, parcels: 1 }, response: { missions: [{ robot_id: "tr3-2", stops: 1 }] },
    validation_errors: [], mission_ids: [ids.missions.done], unassigned_parcel_ids: [],
  },
];

export const toRun = ({ request: _q, response: _r, validation_errors: _v, mission_ids: _m, unassigned_parcel_ids: _u, ...run }: Schemas["PlanningRunDetailOut"]): Schemas["PlanningRunOut"] => run;

export function kpis(from: string, to: string): Schemas["KpisOut"] {
  return {
    from, to,
    parcels_total: 42, parcels_delivered: 35, parcels_failed: 3, undelivered_pct: 9.5, completion_rate: 0.93,
    avg_waiting_time: { overall_s: 2460, open_s: 2280, locked_s: 3120 },
    avg_delivery_delay_s: 540, fleet_travel_time_s: 15840,
    robots: [
      { robot_id: R.tr31, robot_name: "tr3-1", travel_time_s: 6420, utilization: 0.61, missions: 9 },
      { robot_id: R.tr32, robot_name: "tr3-2", travel_time_s: 5880, utilization: 0.55, missions: 8 },
      { robot_id: R.tr41, robot_name: "tr4-1", travel_time_s: 3540, utilization: 0.38, missions: 6 },
    ],
    charging_per_level: [
      { level: 1, charging_time_s: 0 },
      { level: 2, charging_time_s: 1800 },
      { level: 3, charging_time_s: 3300 },
      { level: 4, charging_time_s: 5400 },
    ],
    planner_avg_ms: 104, planning_runs: 17,
  };
}

// ---------- accounts ----------

export const me: Record<"customer" | "courier" | "admin", Schemas["MeOut"]> = {
  customer: {
    id: ids.users.customer, email: "giulia.rossi@example.org", role: "customer", email_verified: true, notify_email: false,
    customer: { display_name: "Giulia Rossi", building_id: B.b2, building_name: buildingName(B.b2), phone: "+39 333 000 0001" },
    courier: null, created_at: at(-60 * 24 * 30),
  },
  courier: {
    id: ids.users.courier, email: "luca.ferrari@example.org", role: "courier", email_verified: true, notify_email: false,
    customer: null, courier: { display_name: "Luca Ferrari", company_name: "Riviera Express" }, created_at: at(-60 * 24 * 60),
  },
  admin: {
    id: ids.users.admin, email: "admin@example.org", role: "admin", email_verified: true, notify_email: true,
    customer: null, courier: null, created_at: at(-60 * 24 * 90),
  },
};

// ---------- admin alerts (one per code and parcel/robot until resolved) ----------

export const alerts: Schemas["AlertOut"][] = [
  {
    id: ids.alerts.unmatched,
    severity: "warning",
    code: "unmatched_recipient",
    message: "A parcel was entered for an email without a verified customer; it will not be delivered until that customer signs up and verifies.",
    robot_id: null,
    parcel_id: ids.parcels.unmatched,
    mission_id: null,
    state: "open",
    count: 1,
    at: at(-95),
    last_at: at(-95),
    acknowledged_at: null,
    resolved_at: null,
  },
  {
    id: ids.alerts.battery,
    severity: "warning",
    code: "battery_low",
    message: "A robot's battery is low.",
    robot_id: ids.robots.tr32,
    parcel_id: null,
    mission_id: null,
    state: "acknowledged",
    count: 2,
    at: at(-50),
    last_at: at(-20),
    acknowledged_at: at(-45),
    resolved_at: null,
  },
];

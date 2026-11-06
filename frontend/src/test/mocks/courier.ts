/** Courier endpoints: van arrivals and parcel intake (stateful within the page session). */
import { arrivals } from "./data";
import { http, notFound, paginate } from "./http";

const summary = ({ parcels: _p, ...a }: (typeof arrivals)[number]) => a;

export const courierHandlers = [
  http.post("/api/v1/courier/van-arrivals", async ({ request, response }) => {
    const body = await request.json();
    const arrival = {
      id: crypto.randomUUID(),
      status: "expected" as const,
      expected_at: body.expected_at,
      arrived_at: null,
      vehicle_plate: body.vehicle_plate ?? null,
      note: body.note ?? null,
      parcel_count: 0,
      created_at: new Date().toISOString(),
      parcels: [],
    };
    arrivals.unshift(arrival);
    return response(201).json(summary(arrival));
  }),

  http.get("/api/v1/courier/van-arrivals", ({ request, query, response }) => {
    const status = query.get("status");
    const rows = arrivals.filter((a) => !status || a.status === status).map(summary);
    return response(200).json(paginate(rows, request.url));
  }),

  http.get("/api/v1/courier/van-arrivals/{arrival_id}", ({ params, response }) => {
    const arrival = arrivals.find((a) => a.id === params.arrival_id);
    return arrival ? response(200).json(arrival) : response(404).json(notFound("Van arrival"));
  }),

  http.post("/api/v1/courier/van-arrivals/{arrival_id}/arrive", ({ params, response }) => {
    const arrival = arrivals.find((a) => a.id === params.arrival_id);
    if (!arrival) return response(404).json(notFound("Van arrival"));
    if (arrival.status === "arrived") {
      return response(409).json({ code: "already_arrived", message: "This van is already at the depot", details: null });
    }
    arrival.status = "arrived";
    arrival.arrived_at = new Date().toISOString();
    for (const p of arrival.parcels) if (p.customer_matched) p.state = "AT_DEPOT";
    return response(200).json(summary(arrival));
  }),

  http.post("/api/v1/courier/van-arrivals/{arrival_id}/parcels", async ({ params, request, response }) => {
    const arrival = arrivals.find((a) => a.id === params.arrival_id);
    if (!arrival) return response(404).json(notFound("Van arrival"));
    const body = await request.json();
    const known = new Set(arrivals.flatMap((a) => a.parcels.map((p) => p.tracking_code)));
    const created = [];
    const duplicates = [];
    for (const row of body.parcels) {
      if (known.has(row.tracking_code)) {
        duplicates.push(row.tracking_code);
        continue;
      }
      known.add(row.tracking_code);
      created.push({
        id: crypto.randomUUID(),
        tracking_code: row.tracking_code,
        recipient_email: row.recipient_email,
        requires_locked: row.requires_locked ?? false,
        weight_kg: row.weight_kg,
        state: arrival.status === "arrived" ? ("AT_DEPOT" as const) : ("ANNOUNCED" as const),
        customer_matched: row.recipient_email.endsWith("@example.org"),
      });
    }
    arrival.parcels.push(...created);
    arrival.parcel_count = arrival.parcels.length;
    return response(201).json({ created, duplicates });
  }),
  http.delete("/api/v1/courier/van-arrivals/{arrival_id}", ({ params, response }) => {
    const arrival = arrivals.find((a) => a.id === params.arrival_id);
    if (!arrival) return response(404).json(notFound("Van arrival"));
    if (arrival.status === "arrived") {
      return response(409).json({ code: "already_arrived", message: "This van is already at the depot", details: null });
    }
    arrivals.splice(arrivals.indexOf(arrival), 1);
    return response(204).empty();
  }),

  http.delete("/api/v1/courier/van-arrivals/{arrival_id}/parcels/{parcel_id}", ({ params, response }) => {
    const arrival = arrivals.find((a) => a.id === params.arrival_id);
    if (!arrival) return response(404).json(notFound("Van arrival"));
    const parcel = arrival.parcels.find((p) => p.id === params.parcel_id);
    if (!parcel) return response(404).json(notFound("Parcel"));
    if (arrival.status === "arrived") {
      return response(409).json({ code: "already_arrived", message: "Parcels can only be removed before the van arrives", details: null });
    }
    arrival.parcels.splice(arrival.parcels.indexOf(parcel), 1);
    arrival.parcel_count = arrival.parcels.length;
    return response(204).empty();
  }),
];

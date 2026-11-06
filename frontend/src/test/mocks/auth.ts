/** Public, auth and account endpoints (any role), plus health and shared config. */
import { ids, mapConfig, me, publicBuildings } from "./data";
import { http, type Schemas } from "./http";

type MockRole = "customer" | "courier" | "admin";

/** Role of the mock session; chosen by the login email: admin@… → admin, courier@… or *courier* → courier. */
export const session: { role: MockRole } = { role: "customer" };

function roleFor(email: string): MockRole {
  if (email.startsWith("admin")) return "admin";
  if (email.includes("courier") || email.startsWith("luca")) return "courier";
  return "customer";
}

const token = (role: MockRole): Schemas["TokenOut"] => ({
  access_token: `mock-access-token.${role}`,
  token_type: "bearer",
  expires_in: 900,
  role,
});

export const authHandlers = [
  http.get("/api/v1/health", ({ response }) =>
    response(200).json({
      status: "ok",
      database: "ok",
      version: "0.1.0-mock",
      environment: "dev",
      robot_mode: "fake",
      planner_mode: "reference",
      time: new Date().toISOString(),
    }),
  ),

  http.post("/api/v1/auth/register", async ({ request, response }) => {
    const body = await request.json();
    if (body.email.startsWith("taken")) {
      return response(409).json({ code: "email_taken", message: "This email is already registered", details: null });
    }
    return response(201).json({
      id: ids.users.customer,
      email: body.email,
      role: body.role,
      email_verified: false,
      created_at: new Date().toISOString(),
    });
  }),

  http.post("/api/v1/auth/verify-email", async ({ request, response }) => {
    const body = await request.json();
    if (body.code !== "123456") {
      return response(400).json({ code: "invalid_code", message: "Wrong or expired code (mock: use 123456)", details: null });
    }
    return response(204).empty();
  }),

  http.post("/api/v1/auth/login", async ({ request, response }) => {
    const body = await request.json();
    if (body.password === "wrong-password") {
      return response(401).json({ code: "invalid_credentials", message: "Email or password is wrong", details: null });
    }
    session.role = roleFor(body.email);
    return response(200).json(token(session.role));
  }),

  http.post("/api/v1/auth/refresh", ({ response }) => response(200).json(token(session.role))),
  http.post("/api/v1/auth/logout", ({ response }) => response(204).empty()),
  http.post("/api/v1/auth/password-reset", ({ response }) => response(202).empty()),
  http.post("/api/v1/auth/password-reset/confirm", ({ response }) => response(204).empty()),

  http.get("/api/v1/me", ({ response }) => response(200).json(me[session.role])),
  http.patch("/api/v1/me", async ({ request, response }) => {
    const body = await request.json();
    const current = me[session.role];
    current.notify_email = body.notify_email ?? current.notify_email;
    if (current.customer) {
      current.customer.display_name = body.display_name ?? current.customer.display_name;
      current.customer.phone = body.phone ?? current.customer.phone;
    }
    return response(200).json(current);
  }),
  http.post("/api/v1/auth/stream-token", ({ response }) =>
    response(200).json({ token: `mock-stream-token.${session.role}`, expires_in: 60 }),
  ),

  http.get("/api/v1/buildings", ({ response }) => response(200).json(publicBuildings)),
  http.get("/api/v1/config/map", ({ response }) => response(200).json(mapConfig)),
];

export const loginEmails: Record<MockRole, string> = {
  customer: me.customer.email,
  courier: me.courier.email,
  admin: me.admin.email,
};

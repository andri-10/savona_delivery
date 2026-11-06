import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";

import { server } from "@/test/msw";
import { renderRoute } from "@/test/render";

const healthy = {
  status: "ok",
  database: "ok",
  version: "0.1.0",
  environment: "test",
  robot_mode: "fake",
  planner_mode: "reference",
  time: "2026-11-20T10:15:00Z",
};

describe("LandingPage", () => {
  it("shows the backend as operational when health is ok", async () => {
    server.use(http.get("*/api/v1/health", () => HttpResponse.json(healthy)));

    renderRoute("/");

    expect(await screen.findByText("Operational")).toBeInTheDocument();
    expect(screen.getByText("Connected")).toBeInTheDocument();
    expect(screen.getByText("Simulated")).toBeInTheDocument();
  });

  it("shows degraded when the database is down (503)", async () => {
    server.use(
      http.get("*/api/v1/health", () =>
        HttpResponse.json({ ...healthy, status: "degraded", database: "down" }, { status: 503 }),
      ),
    );

    renderRoute("/");

    expect(await screen.findByText("Degraded")).toBeInTheDocument();
    expect(screen.getByText("Down")).toBeInTheDocument();
  });

  it("shows an error with retry when the backend fails", async () => {
    server.use(
      http.get("*/api/v1/health", () =>
        HttpResponse.json(
          { code: "internal_error", message: "Internal server error", details: null },
          { status: 500 },
        ),
      ),
    );

    renderRoute("/");

    expect(await screen.findByRole("alert")).toHaveTextContent("Internal server error");

    server.use(http.get("*/api/v1/health", () => HttpResponse.json(healthy)));
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("Operational")).toBeInTheDocument();
  });
});

describe("router", () => {
  it("renders the not-found page for unknown paths", async () => {
    renderRoute("/does-not-exist");

    expect(await screen.findByText("Page not found")).toBeInTheDocument();
  });
});

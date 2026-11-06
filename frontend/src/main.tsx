import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { RouterProvider } from "react-router";

import { Providers } from "./app/providers";
import { router } from "./app/router";
import "./index.css";

async function enableMocks() {
  // Statically false in normal builds, so the mocks are tree-shaken out of the bundle.
  if (import.meta.env.VITE_USE_MOCKS !== "true") return;
  const { worker } = await import("./test/mocks/browser");
  await worker.start({ onUnhandledRequest: "bypass", quiet: false });
}

enableMocks().then(() => {
  createRoot(document.getElementById("root")!).render(
    <StrictMode>
      <Providers>
        <RouterProvider router={router} />
      </Providers>
    </StrictMode>,
  );
});

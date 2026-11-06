import { createBrowserRouter, type RouteObject } from "react-router";

import { LandingPage } from "@/features/auth/landing/LandingPage";

import { PublicLayout } from "./layouts/PublicLayout";
import { NotFoundPage } from "./NotFoundPage";

// Role layouts (courier, customer, admin) and their guards arrive with identity in phase 1.
export const routes: RouteObject[] = [
  {
    element: <PublicLayout />,
    children: [
      { index: true, element: <LandingPage /> },
      { path: "*", element: <NotFoundPage /> },
    ],
  },
];

export const router = createBrowserRouter(routes);

import type { ReactElement } from "react";

import type { AppRoute } from "../../app/routeTypes";
import { AdminOnly } from "../../auth/AdminOnly";
import { PersonnelGate } from "./components/PersonnelGate";
import { DirectoryPage } from "./pages/DirectoryPage";
import { PersonnelDetailPage } from "./pages/PersonnelDetailPage";
import { PersonnelFormPage } from "./pages/PersonnelFormPage";
import { PersonnelSettingsPage } from "./settings/PersonnelSettingsPage";

// Decision D-030: Personnel / Members management is for Organization Admins only, and every page needs the page
// unlock (the Admin's password) first; the directory shows the member counter above its own gate.
const locked = (page: ReactElement) => (
  <AdminOnly>
    <PersonnelGate>{page}</PersonnelGate>
  </AdminOnly>
);

export const personnelRoutes: AppRoute[] = [
  { path: "/personnel", element: <AdminOnly><DirectoryPage /></AdminOnly> },
  { path: "/personnel/new", element: locked(<PersonnelFormPage />) },
  { path: "/personnel/settings", element: locked(<PersonnelSettingsPage />) },
  { path: "/personnel/:id", element: locked(<PersonnelDetailPage />) },
  { path: "/personnel/:id/edit", element: locked(<PersonnelFormPage />) },
];

import type { ReactElement } from "react";

import type { AppRoute } from "../../app/routeTypes";
import { AdminOnly } from "../../auth/AdminOnly";
import { PersonnelGate } from "../personnel";
import { ImportHistoryPage } from "./pages/ImportHistoryPage";
import { ImportWizardPage } from "./pages/ImportWizardPage";

// Every import page needs the Personnel page unlock (decision D-030).
const locked = (page: ReactElement) => (
  <AdminOnly>
    <PersonnelGate>{page}</PersonnelGate>
  </AdminOnly>
);

export const personnelImportRoutes: AppRoute[] = [
  { path: "/personnel/imports", element: locked(<ImportHistoryPage />) },
  { path: "/personnel/imports/new", element: locked(<ImportWizardPage />) },
  { path: "/personnel/imports/:id", element: locked(<ImportWizardPage />) },
];

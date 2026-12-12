import { createFileRoute, Outlet } from "@tanstack/react-router";

// The flows list (flows.index.tsx) and the editor (flows.new.tsx,
// flows.$flowId.edit.tsx) render here.
export const Route = createFileRoute("/flows")({
  component: () => <Outlet />,
});

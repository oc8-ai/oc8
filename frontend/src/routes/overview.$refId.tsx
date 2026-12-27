import { createFileRoute } from "@tanstack/react-router";

import { ThingPage } from "@/components/world/thing-page";

export const Route = createFileRoute("/overview/$refId")({
  component: ThingRoute,
});

function ThingRoute() {
  const { refId } = Route.useParams();
  // What was opened or asked belongs to one thing.
  return <ThingPage key={refId} refId={refId} />;
}

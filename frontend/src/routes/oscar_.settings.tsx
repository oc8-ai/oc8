import { createFileRoute } from "@tanstack/react-router";
import { OscarSettingsPage } from "@/components/oscar/settings-page";

export const Route = createFileRoute("/oscar_/settings")({
  component: OscarSettingsPage,
});

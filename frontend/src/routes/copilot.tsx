import { createFileRoute, redirect } from "@tanstack/react-router";

// The Copilot is called Oscar, and its page moved to /oscar -- kept as a
// redirect so a bookmark, an old notification link or an installed app that
// starts here lands on the same conversation. The whole search goes along
// (session, pin, work); /oscar checks it.
export const Route = createFileRoute("/copilot")({
  beforeLoad: ({ location }) => {
    throw redirect({ to: "/oscar", search: location.search, replace: true });
  },
});

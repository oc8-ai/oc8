// Freigaben — the approvals and questions waiting on you, full screen. A push
// notification for one approval opens this page on it (`?approval=<id>`), one
// for a question on that question (`?question=<id>`).

import { createFileRoute } from "@tanstack/react-router";
import { urlId } from "@/lib/ids";
import { ApprovalsWidgetBody } from "@/components/dashboard/widgets/approvals-widget";

export interface ApprovalsSearch {
  /** The approval to open in place of the list -- where a tapped push lands. */
  approval?: string;
  /** The question to open in the same way -- where a tapped question push lands. */
  question?: string;
}

export const Route = createFileRoute("/approvals")({
  validateSearch: (search: Record<string, unknown>): ApprovalsSearch => {
    const approval = urlId(search.approval);
    const question = urlId(search.question);
    return { ...(approval ? { approval } : {}), ...(question ? { question } : {}) };
  },
  component: ApprovalsRoute,
});

function ApprovalsRoute() {
  const { approval, question } = Route.useSearch();
  return <ApprovalsPage approval={approval ?? question} isQuestion={!approval && !!question} />;
}

const NO_CONFIG: Record<string, unknown> = {};
const ignore = () => {};

export function ApprovalsPage({
  approval,
  isQuestion = false,
}: {
  approval?: string;
  isQuestion?: boolean;
}) {
  return (
    // The shell gives this page a bounded column (`fillsHeight` in
    // app-shell.tsx): the list and an opened item scroll inside it, and an
    // item's decision bar stays on screen.
    <div className="flex min-h-0 flex-1 flex-col px-2 py-3 md:px-8 md:py-6">
      {/* Keyed on the linked approval: a second push tapped while the page is
          open opens that one, not the one the page first mounted with. */}
      <ApprovalsWidgetBody
        key={approval ?? ""}
        inline
        initialSelectedId={approval}
        initialIsQuestion={isQuestion}
        config={NO_CONFIG}
        onConfigChange={ignore}
      />
    </div>
  );
}

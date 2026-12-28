// Who gets to see the company overview, and what everybody else reads instead.
import type { ReactNode } from "react";
import { Link } from "@tanstack/react-router";

import { Panel } from "@/components/app-shell";
import { LoadFailed, LoadingLine } from "@/components/data-rights/states";
import { ApiError } from "@/lib/api";
import { useGovernance, useMay } from "@/lib/governance-hooks";
import { useAuth } from "@/lib/hooks";
import { useT } from "@/lib/i18n";
import { useWorldSources } from "@/lib/world-api";
import { useWorldState, type WorldState } from "@/lib/world-map-api";
import { nothingText } from "./world-texts";

/** Shows `children` to who has the overview or something of their own in it, and to
 *  everybody else why not, with `left`: what is theirs all the same. */
export function OverviewGate({
  children,
  left,
}: {
  children: (state: WorldState) => ReactNode;
  left?: ReactNode;
}) {
  const governance = useGovernance();
  const me = useAuth();
  const may = useMay();
  const state = useWorldState();

  const mayView = may("world:view");
  // Only a refusal says that there is nothing for them; any other failure passes.
  if (!state.data && state.error instanceof ApiError && state.error.status === 403) {
    return (
      <>
        <NothingVisible />
        {left}
      </>
    );
  }
  const failed = [governance, me, state].find((one) => one.isError && !one.data);
  if (failed) {
    return (
      <Notice>
        <LoadFailed onRetry={() => void failed.refetch()} />
      </Notice>
    );
  }
  if (!governance.data || !state.data) {
    return (
      <Notice>
        <LoadingLine />
      </Notice>
    );
  }
  if (!state.data.on && !state.data.own) {
    return (
      <>
        {mayView && may("world:manage") ? <NotOn /> : <NothingVisible />}
        {left}
      </>
    );
  }
  return <>{children(state.data)}</>;
}

export function Notice({ children }: { children: ReactNode }) {
  return <Panel className="space-y-2 p-6">{children}</Panel>;
}

/** Says the same whether there is a map or not. */
function NothingVisible() {
  const t = useT();
  return (
    <Notice>
      <p className="text-sm">{nothingText(t)}</p>
      <p className="text-sm text-muted-foreground">
        {t(
          "An administrator can release data to your department. If you have your own login to a system, add it under Connections.",
          "Wer oc8 verwaltet, kann deiner Abteilung Daten freigeben. Hast du einen eigenen Zugang zu einem System, füge ihn unter Verbindungen hinzu.",
        )}
      </p>
    </Notice>
  );
}

/** For who may switch it on. It may be on and only show them nothing. */
export function NotOn() {
  const t = useT();
  const sources = useWorldSources();
  if (sources.data?.length) return <NothingVisible />;
  if (!sources.data) {
    return (
      <Notice>
        {sources.isError ? <LoadFailed onRetry={() => void sources.refetch()} /> : <LoadingLine />}
      </Notice>
    );
  }
  return (
    <Notice>
      <p className="text-sm">
        {t(
          "The company overview is not switched on yet.",
          "Die Firmenübersicht ist noch nicht eingeschaltet.",
        )}
      </p>
      <p className="text-sm text-muted-foreground">
        {t(
          "It brings customers, projects and tickets from your systems together in one place. Choose under Connections which systems belong in it.",
          "Sie bringt Kunden, Projekte und Tickets aus deinen Systemen an einem Ort zusammen. Wähle unter Verbindungen, welche Systeme dazugehören.",
        )}
      </p>
      <Link
        to="/connections"
        search={{ tab: "organisation" }}
        className="inline-flex rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground transition hover:opacity-90"
      >
        {t("Go to Connections", "Zu den Verbindungen")}
      </Link>
    </Notice>
  );
}

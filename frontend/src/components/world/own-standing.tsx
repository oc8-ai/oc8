// How the person's accounts stand, and so whether "nothing there" may be said of what
// was read of them: only once every one that is on has answered and was read in full.
import type { ReactNode } from "react";
import { Link } from "@tanstack/react-router";

import { LoadFailed, LoadingLine } from "@/components/data-rights/states";
import { useT } from "@/lib/i18n";
import {
  helpFor,
  isRead,
  useOwnSources,
  useReadOwnAnew,
  useSwitchOwn,
  type OwnSource,
} from "@/lib/world-own-api";
import { BUTTON, Note } from "./thing-parts";

/** `stopped`: only the person can help. `held`: does not answer, and there is more to
 *  come of it. `late`: does not answer now, and was read before. */
type Standing = "unknown" | "stopped" | "held" | "filling" | "late" | "loading" | "fine";

function standingOf(source: OwnSource): Standing {
  const help = helpFor(source);
  if (source.state === "paused") return help === "wait" ? "held" : "stopped";
  if (source.state === "filling") return help === null ? "filling" : "held";
  return help === null ? "fine" : "late";
}

/** What matters most comes first: only one of them is told. */
const IN_ORDER: Standing[] = ["stopped", "held", "filling", "late"];

export function useOwnStanding() {
  const query = useOwnSources();
  const { data, isError, refetch } = query;
  const readAnew = useReadOwnAnew();
  const { mutate } = useSwitchOwn();
  const on = data?.filter(isRead);
  const each = on?.map(standingOf);
  const standing: Standing = isError
    ? "unknown"
    : !each
      ? "loading"
      : (IN_ORDER.find((one) => each.includes(one)) ?? "fine");
  const retry = () => {
    const held = on?.filter((one) => one.state === "paused" && standingOf(one) === "held") ?? [];
    // Goes on at once, and all is read anew with it.
    if (held.length > 0) return mutate({ ids: held.map((one) => one.id), on: true });
    void refetch();
    readAnew();
  };
  return { sources: data, standing, retry };
}

type OwnStanding = ReturnType<typeof useOwnStanding>;

function Again({ onRetry }: { onRetry: () => void }) {
  const t = useT();
  return (
    <button type="button" onClick={onRetry} className={BUTTON}>
      {t("Try again", "Erneut versuchen")}
    </button>
  );
}

/** Beside something of the company only what keeps entries away is told. */
export const isTold = (standing: Standing, quiet: boolean) =>
  !["fine", "loading", ...(quiet ? ["late", "unknown"] : [])].includes(standing);

/** One line on what is missing. Its place is always there, so that it is read out. */
export function StandingLine({
  own: { standing, retry },
  quiet = false,
}: {
  own: OwnStanding;
  quiet?: boolean;
}) {
  const t = useT();
  const told = isTold(standing, quiet);
  const line = "flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground";
  return (
    <div role="status" className="empty:hidden">
      {told && standing === "filling" && (
        <Note>
          {t(
            "Your account is still being read. More will appear here.",
            "Dein Konto wird noch eingelesen. Hier kommt noch mehr dazu.",
          )}
        </Note>
      )}
      {told && standing === "stopped" && (
        <p className={line}>
          {t("One of your accounts is not being read.", "Eines deiner Konten wird nicht gelesen.")}
          <Link
            to="/connections"
            className="underline underline-offset-2 transition hover:text-foreground"
          >
            {t("Go to Connections", "Zu den Verbindungen")}
          </Link>
        </p>
      )}
      {told && (standing === "held" || standing === "late") && (
        <p className={line}>
          {t(
            "One of your accounts does not answer right now.",
            "Eines deiner Konten antwortet gerade nicht.",
          )}
          <Again onRetry={retry} />
        </p>
      )}
      {told && standing === "unknown" && (
        <p className={line}>
          {t("oc8 could not check your accounts.", "oc8 konnte deine Konten nicht prüfen.")}
          <Again onRetry={retry} />
        </p>
      )}
    </div>
  );
}

/** In place of a list that is empty. `known`: it was read, to its end. `again`: with the
 *  way to ask again, where no line on the accounts has it. */
export function Nothing({
  own: { standing, retry },
  known,
  again = false,
  children,
}: {
  own: OwnStanding;
  known: boolean;
  again?: boolean;
  children: ReactNode;
}) {
  const t = useT();
  if (standing === "loading") return <LoadingLine />;
  if (known && standing === "fine") {
    return <p className="text-sm text-muted-foreground">{children}</p>;
  }
  return (
    <div className="flex flex-wrap items-center gap-3">
      <p className="text-sm text-muted-foreground">
        {t("Something may still be missing here.", "Hier kann noch etwas fehlen.")}
      </p>
      {again && <Again onRetry={retry} />}
    </div>
  );
}

interface Pages {
  entries: unknown[] | undefined;
  isError: boolean;
  isFetching: boolean;
  isFetchNextPageError: boolean;
  refetch: () => unknown;
  fetchNextPage: () => unknown;
}

/** A reading that failed; what was read before stays. */
export const hasFailed = (query: Pages) => query.isError && !query.isFetching;

export function ReadAgain({ queries }: { queries: Pages[] }) {
  const failed = queries.filter(hasFailed);
  if (failed.length === 0) return null;
  return (
    <LoadFailed
      outdated={failed.every((one) => one.entries !== undefined && !one.isFetchNextPageError)}
      onRetry={() =>
        failed.forEach(
          (one) => void (one.isFetchNextPageError ? one.fetchNextPage() : one.refetch()),
        )
      }
    />
  );
}

// How the person's accounts stand, and so whether "nothing there" may be said of what
// was read of them: only once every one that is on has answered and was read in full.
import type { ReactNode } from "react";
import { Link } from "@tanstack/react-router";
import { toast } from "sonner";

import { LoadFailed, LoadingLine } from "@/components/data-rights/states";
import { refusalCode } from "@/lib/data-rights-api";
import { useT } from "@/lib/i18n";
import {
  helpFor,
  mayBring,
  useOwnSources,
  useReadOwnAnew,
  useSwitchOwn,
  type OwnSource,
} from "@/lib/world-own-api";
import { tooBroadText } from "./own-texts";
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

export function useOwnStanding(isAwaited?: (sources: OwnSource[]) => boolean) {
  const query = useOwnSources(isAwaited);
  const { data, isError, refetch } = query;
  const readAnew = useReadOwnAnew();
  const t = useT();
  const { mutateAsync, isOnItsWay } = useSwitchOwn();
  const on = data?.filter(mayBring);
  const each = on?.map(standingOf);
  const standing: Standing = isError
    ? "unknown"
    : !each
      ? "loading"
      : (IN_ORDER.find((one) => each.includes(one)) ?? "fine");
  const retry = async () => {
    if (isOnItsWay()) return;
    const held = on?.filter((one) => one.state === "paused" && standingOf(one) === "held") ?? [];
    try {
      if (held.length > 0) {
        // Goes on at once, and all is read anew with it.
        await mutateAsync({ ids: held.map((one) => one.id), on: true });
      } else {
        readAnew();
        await refetch({ throwOnError: true });
      }
    } catch {
      toast.error(
        t(
          "That did not work. Please try again.",
          "Das hat nicht geklappt. Bitte versuch es erneut.",
        ),
      );
    }
  };
  return { sources: data, standing, retry };
}

type OwnStanding = ReturnType<typeof useOwnStanding>;

function Again({ onRetry }: { onRetry: () => unknown }) {
  const t = useT();
  return (
    <button type="button" onClick={() => void onRetry()} className={BUTTON}>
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

/** In place of a part that is empty. The one place that says there is nothing: only when
 *  every account is fine, and `lists` were asked for since that is known and read to their
 *  end. `reached`: more to come of them does not belong here. `again`: with the way to ask
 *  again, where no line on the accounts has it. */
export function Nothing({
  own: { standing, retry },
  lists,
  reached = false,
  again = false,
  children,
}: {
  own: OwnStanding;
  lists: Pages[];
  reached?: boolean;
  again?: boolean;
  children: ReactNode;
}) {
  const t = useT();
  const toTheEnd = lists.every((one) => !one.isError && (reached || !one.hasNextPage));
  const isOld = lists.some((one) => one.isOld && !hasFailed(one));
  if (standing === "loading" || (standing === "fine" && isOld)) return <LoadingLine />;
  if (standing === "fine" && toTheEnd) {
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
  isOld: boolean;
  hasNextPage: boolean;
  isError: boolean;
  error: unknown;
  isFetching: boolean;
  isFetchNextPageError: boolean;
  refetch: () => unknown;
  fetchNextPage: () => unknown;
}

/** A reading that failed; what was read before stays. */
export const hasFailed = (query: Pages) => query.isError && !query.isFetching;

export function ReadAgain({ queries }: { queries: Pages[] }) {
  const t = useT();
  const failed = queries.filter(hasFailed);
  if (failed.length === 0) return null;
  return (
    <LoadFailed
      text={
        failed.some((one) => refusalCode(one.error) === "too_broad") ? tooBroadText(t) : undefined
      }
      outdated={failed.every((one) => one.entries !== undefined && !one.isFetchNextPageError)}
      onRetry={() =>
        failed.forEach(
          (one) => void (one.isFetchNextPageError ? one.fetchNextPage() : one.refetch()),
        )
      }
    />
  );
}

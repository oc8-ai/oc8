// What the person themselves has to do with a thing: their appointments and mails with
// somebody of it. Loaded by itself, so that nothing of the page waits for it.
import { useState } from "react";
import { Lock } from "lucide-react";

import { LoadFailed, LoadingLine } from "@/components/data-rights/states";
import { useT } from "@/lib/i18n";
import { useOwnAhead, useOwnBefore } from "@/lib/world-own-api";
import { LoadMore, useFocusAfterMore } from "./load-more";
import { OwnRows } from "./own-rows";
import { bySoonest, isAhead, localIso, onlyYouText } from "./own-texts";
import { BUTTON, Note, Section } from "./thing-parts";
import { heldUpText } from "./world-texts";

const FEW_AHEAD = 3;
const now = () => localIso(new Date());

export function OwnSection({ refId }: { refId: string }) {
  const t = useT();
  const [all, setAll] = useState(false);
  const next = useFocusAfterMore<HTMLUListElement>();
  const earlier = useFocusAfterMore<HTMLUListElement>();
  const ahead = useOwnAhead(refId, now);
  const before = useOwnBefore(refId, now);

  // One that runs right now is in both answers.
  const at = new Date();
  const coming = bySoonest(ahead.entries ?? []).filter((one) => isAhead(one, at));
  const shown = new Set(ahead.entries?.map((one) => one.id));
  const past = (before.entries ?? []).filter((one) => !shown.has(one.id) || !isAhead(one, at));

  const queries = [ahead, before];
  const failed = queries.filter((one) => one.isError && !one.isFetching);
  const loading = queries.some((one) => one.isFetching && one.data === undefined);
  const heldUp = heldUpText(ahead, t) ?? heldUpText(before, t);
  const nothing =
    coming.length + past.length === 0 &&
    !loading &&
    failed.length === 0 &&
    !queries.some((one) => one.hasNextPage);
  return (
    <Section
      title={onlyYouText(t)}
      icon={<Lock className="size-3.5 text-muted-foreground" aria-hidden />}
    >
      {(coming.length > 0 || ahead.hasNextPage) && (
        <div className="space-y-2">
          <h4 className="text-xs font-medium text-muted-foreground">
            {t("Coming up", "Demnächst")}
          </h4>
          <OwnRows list={next.list} entries={all ? coming : coming.slice(0, FEW_AHEAD)} />
          {!all && (coming.length > FEW_AHEAD || ahead.hasNextPage) && (
            <button
              type="button"
              onClick={(event) => {
                next.leaving(event.currentTarget);
                setAll(true);
              }}
              className={BUTTON}
            >
              {t("Show more", "Mehr zeigen")}
            </button>
          )}
          {all && ahead.hasNextPage && !ahead.isFetchNextPageError && (
            <LoadMore
              loading={ahead.isFetching}
              onClick={(button) => {
                next.leaving(button);
                void ahead.fetchNextPage();
              }}
              className={BUTTON}
            />
          )}
        </div>
      )}
      {(past.length > 0 || before.hasNextPage) && (
        <div className="space-y-2">
          <h4 className="text-xs font-medium text-muted-foreground">
            {t("Mails and past appointments", "Mails und frühere Termine")}
          </h4>
          <OwnRows list={earlier.list} entries={past} />
          {before.hasNextPage && !before.isFetchNextPageError && (
            <LoadMore
              loading={before.isFetching}
              onClick={(button) => {
                earlier.leaving(button);
                void before.fetchNextPage();
              }}
              className={BUTTON}
            />
          )}
        </div>
      )}
      {loading && <LoadingLine text={heldUp ?? undefined} />}
      {!loading && heldUp && <Note>{heldUp}</Note>}
      {failed.length > 0 && (
        <LoadFailed
          onRetry={() =>
            failed.forEach(
              (one) => void (one.isFetchNextPageError ? one.fetchNextPage() : one.refetch()),
            )
          }
        />
      )}
      {nothing && (
        <Note>
          {t("No appointments or mails of yours here.", "Hier hast du keine Termine oder Mails.")}
        </Note>
      )}
    </Section>
  );
}

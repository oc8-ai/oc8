// What the person themselves has to do with a thing: their appointments, mails and
// chats with somebody of it. Loaded by itself, so that nothing of the page waits for it.
import { useState } from "react";
import { Lock } from "lucide-react";

import { LoadingLine } from "@/components/data-rights/states";
import { useT } from "@/lib/i18n";
import type { WorldThing } from "@/lib/world-map-api";
import { useOwnAhead, useOwnBefore } from "@/lib/world-own-api";
import { LoadMore, useFocusAfterMore } from "./load-more";
import { OwnRows } from "./own-rows";
import { useSharing } from "./share-dialog";
import {
  Nothing,
  ReadAgain,
  StandingLine,
  hasFailed,
  isTold,
  useOwnStanding,
} from "./own-standing";
import { bySoonest, isAhead, localIso, onlyYouText } from "./own-texts";
import { BUTTON, Note, Section } from "./thing-parts";
import { heldUpText } from "./world-texts";

const FEW_AHEAD = 3;
const now = () => localIso(new Date());

/** `refId`: what the page was opened with; what is shared from here goes to that record. */
export function OwnSection({ thing, refId }: { thing: WorldThing; refId: string }) {
  const t = useT();
  const sharing = useSharing({ thing, refId });
  const [all, setAll] = useState(false);
  const next = useFocusAfterMore<HTMLUListElement>();
  const earlier = useFocusAfterMore<HTMLUListElement>();
  const own = useOwnStanding();
  const ahead = useOwnAhead(refId, now);
  const before = useOwnBefore(refId, now);

  // One that runs right now is in both answers.
  const at = new Date();
  const coming = bySoonest(ahead.entries ?? []).filter((one) => isAhead(one, at));
  const isComing = new Set(coming.map((one) => one.id));
  const earlierOnes = (before.entries ?? []).filter((one) => !isComing.has(one.id));
  const isEarlier = new Set(earlierOnes.map((one) => one.id));
  // What ended since the page was opened is in neither list of the server's.
  const ended = bySoonest(ahead.entries ?? []).filter(
    (one) => !isComing.has(one.id) && !isEarlier.has(one.id),
  );
  const past = [...ended.reverse(), ...earlierOnes];

  const queries = [ahead, before];
  const loading = queries.some((one) => one.isFetching && one.data === undefined);
  const heldUp = heldUpText(ahead, t) ?? heldUpText(before, t);
  const nothing =
    coming.length + past.length === 0 &&
    !loading &&
    !queries.some(hasFailed) &&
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
          <OwnRows
            list={next.list}
            entries={all ? coming : coming.slice(0, FEW_AHEAD)}
            onShare={sharing.onShare}
          />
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
              loading={ahead.isFetchingNextPage}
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
            {t("Mails, chats and past appointments", "Mails, Chats und frühere Termine")}
          </h4>
          <OwnRows list={earlier.list} entries={past} onShare={sharing.onShare} />
          {before.hasNextPage && !before.isFetchNextPageError && (
            <LoadMore
              loading={before.isFetchingNextPage}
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
      <ReadAgain queries={queries} />
      {/* One line is enough: that on the accounts, or that something may be missing. */}
      {nothing && !isTold(own.standing, true) && (
        <Nothing own={own} lists={queries} again>
          {t(
            "No appointments, mails or chats of yours here.",
            "Hier hast du keine Termine, Mails oder Chats.",
          )}
        </Nothing>
      )}
      <StandingLine own={own} quiet />
      {sharing.dialog}
    </Section>
  );
}

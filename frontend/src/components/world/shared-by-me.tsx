// What the person has shared out of their own things, wherever it stands: also at an entry
// they can no longer see, and that others may still read.
import { useRef, useId } from "react";
import { Link } from "@tanstack/react-router";
import { toast } from "sonner";

import { LoadFailed, LoadingLine } from "@/components/data-rights/states";
import { useConfirm } from "@/hooks/use-confirm";
import { ApiError } from "@/lib/api";
import { useLang, useT } from "@/lib/i18n";
import { useSharedByMe, useTakeBack, type SharedByMe as Shared } from "@/lib/world-map-api";
import { LoadMore, useFocusAfterMore } from "./load-more";
import { Outside } from "./own-outside";
import { sharedByMeTitle, sharedFromText, takeBackQuestion } from "./own-texts";
import { useSeenShared } from "./maybe-shared";
import { BUTTON, LIST, Note, Section } from "./thing-parts";
import { formatWhen, heldUpText, problemText } from "./world-texts";

/** `always`: also while there is nothing in it. */
export function SharedByMe({ always }: { always: boolean }) {
  const t = useT();
  const query = useSharedByMe();
  const takeBack = useTakeBack();
  const { confirm, ConfirmDialog } = useConfirm();
  const { list, leaving } = useFocusAfterMore<HTMLUListElement>();
  // Where the focus goes when the row it was in is gone.
  const place = useRef<HTMLDivElement>(null);
  const notes = query.data?.pages.flatMap((page) => page.notes) ?? [];
  useSeenShared(notes.map(({ text, thing }) => ({ text, refId: thing?.refId })));
  const failed = query.isError && !query.isFetching;
  // Nothing of theirs is here for who may see no overview at all.
  const refused = query.error instanceof ApiError && query.error.status === 403;
  if (notes.length === 0 && (refused || (!always && !failed))) return null;

  const remove = async (id: string) => {
    if (!(await confirm(takeBackQuestion(t)))) return;
    try {
      await takeBack.mutateAsync(id);
      place.current?.focus({ preventScroll: true });
    } catch {
      toast.error(problemText(null, t));
    }
  };
  return (
    <Section title={sharedByMeTitle(t)}>
      <div ref={place} tabIndex={-1} className="outline-none empty:hidden">
        {notes.length > 0 && (
          <ul ref={list} className={LIST}>
            {notes.map((one) => (
              <Row
                key={one.id}
                note={one}
                isBusy={takeBack.isPending}
                onTakeBack={() => void remove(one.id)}
              />
            ))}
          </ul>
        )}
        {query.data && notes.length === 0 && !query.hasNextPage && (
          <Note>{t("You have not shared anything.", "Du hast nichts geteilt.")}</Note>
        )}
      </div>
      {failed ? (
        <LoadFailed
          outdated={!!query.data}
          onRetry={() =>
            void (query.isFetchNextPageError ? query.fetchNextPage() : query.refetch())
          }
        />
      ) : !query.data ? (
        <LoadingLine text={heldUpText(query, t) ?? undefined} />
      ) : (
        query.hasNextPage && (
          <LoadMore
            loading={query.isFetchingNextPage}
            onClick={(button) => {
              leaving(button);
              void query.fetchNextPage();
            }}
            className={BUTTON}
          />
        )
      )}
      {ConfirmDialog}
    </Section>
  );
}

function Row({
  note: { text, sharedFrom, createdAt, thing },
  isBusy,
  onTakeBack,
}: {
  note: Shared;
  isBusy: boolean;
  onTakeBack: () => void;
}) {
  const t = useT();
  const { lang } = useLang();
  const id = useId();
  return (
    <li className="space-y-1 py-2 outline-none first:pt-0 last:pb-0">
      <p id={id} className="whitespace-pre-line text-sm [overflow-wrap:anywhere]">
        {text}
      </p>
      <div className="flex items-baseline justify-between gap-3">
        <div className="min-w-0 text-xs text-muted-foreground [overflow-wrap:anywhere]">
          {thing ? (
            <Link
              to="/overview/$refId"
              params={{ refId: thing.refId }}
              className="underline underline-offset-2 transition hover:text-foreground"
            >
              <Outside>{thing.name}</Outside>
            </Link>
          ) : (
            <p>
              {t(
                "You can't see the entry any more. Others may still read your sentence there.",
                "Du siehst den Eintrag nicht mehr. Andere können deinen Satz dort vielleicht noch lesen.",
              )}
            </p>
          )}
          <p>{`${sharedFromText(sharedFrom, t)} · ${formatWhen(createdAt, lang)}`}</p>
        </div>
        <button
          type="button"
          // Not `disabled`: that would take the focus away.
          aria-disabled={isBusy}
          aria-describedby={id}
          onClick={() => !isBusy && onTakeBack()}
          className={`${BUTTON} shrink-0`}
        >
          {t("Take back", "Zurücknehmen")}
        </button>
      </div>
    </li>
  );
}

// Sharing one sentence out of what is a person's own. They write it themselves: nothing of
// the appointment, the mail or the chat is filled in, sent along or put into a key.
import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import { onlineManager } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { toast } from "sonner";

import { fill } from "@/components/connections/texts";
import { LoadFailed, LoadingLine } from "@/components/data-rights/states";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Textarea } from "@/components/ui/textarea";
import { ApiError } from "@/lib/api";
import { refusalCode } from "@/lib/data-rights-api";
import { useAuth } from "@/lib/hooks";
import { useLang, useT } from "@/lib/i18n";
import {
  LONGEST_NOTE,
  isUnclear,
  usePerson,
  useWorldSearch,
  useWriteNote,
  type WorldCard,
  type WorldThing,
} from "@/lib/world-map-api";
import type { OwnEntry, OwnKind } from "@/lib/world-own-api";
import { Outside } from "./own-outside";
import {
  notReachedText,
  plainText,
  sharedByMeTitle,
  sharedFromText,
  writerName,
} from "./own-texts";
import { useMaybeShared, type MaybeShared } from "./maybe-shared";
import { useReturnFocus } from "./return-focus";
import { SearchBox } from "./search-box";
import { BUTTON, LIST, Note } from "./thing-parts";
import {
  busyText,
  formatCount,
  heldUpText,
  kindName,
  nothingText,
  problemText,
  silentIn,
  silentText,
} from "./world-texts";

type T = (en: string, de: string) => string;

/** An entry of the overview. `at`: which record it is, where that is known. */
interface Target {
  refId: string;
  name: string;
  kind: string;
  at?: string;
}

const targetOf = ({ refId, name, kind, system, record }: WorldCard): Target => ({
  refId,
  name,
  kind,
  at: `${system} ${record}`,
});

const aboutOf = ({ kind, at }: Target, t: T) => [kindName(kind, t), at].filter(Boolean).join(" · ");

function staysText(kind: OwnKind, t: T): string {
  switch (kind) {
    case "appointment":
      return t(
        "Others see only what you write here. The appointment itself stays with you alone.",
        "Andere sehen nur, was du hier schreibst. Der Termin selbst bleibt nur bei dir.",
      );
    case "mail":
      return t(
        "Others see only what you write here. The mail itself stays with you alone.",
        "Andere sehen nur, was du hier schreibst. Die Mail selbst bleibt nur bei dir.",
      );
    default:
      return t(
        "Others see only what you write here. The chat itself stays with you alone.",
        "Andere sehen nur, was du hier schreibst. Der Chat selbst bleibt nur bei dir.",
      );
  }
}

function noEntryText(kind: OwnKind, t: T): string {
  switch (kind) {
    case "appointment":
      return t(
        "There is no appointment of yours here just now to share from.",
        "Es gibt hier gerade keinen Termin von dir, aus dem du teilen könntest.",
      );
    case "mail":
      return t(
        "There is no mail of yours here just now to share from.",
        "Es gibt hier gerade keine Mail von dir, aus der du teilen könntest.",
      );
    default:
      return t(
        "There is no chat of yours here just now to share from.",
        "Es gibt hier gerade keinen Chat von dir, aus dem du teilen könntest.",
      );
  }
}

const notSharedText = (t: T) => t("Nothing was shared.", "Es wurde nichts geteilt.");

/** What stood in the way, and what to do. Never the server's own words. `mayBeThere`: an
 *  earlier sentence may be, so that nobody is told that nothing was shared. */
function refusalText(error: unknown, kind: OwnKind, mayBeThere: boolean, t: T): string {
  if (isUnclear(error)) {
    return t(
      "No clear answer came back. Look under “What you have shared” on “My day”, or at the notes of the entry, whether your sentence is there before you share it again.",
      "Es kam keine klare Antwort. Sieh unter „Was du geteilt hast“ in „Mein Tag“ oder bei den Notizen des Eintrags nach, ob dein Satz dort steht, bevor du ihn noch einmal teilst.",
    );
  }
  const notShared = (why: string) => (mayBeThere ? why : `${why} ${notSharedText(t)}`);
  switch (refusalCode(error)) {
    case "no_own_source":
      return notShared(
        t(
          "None of your own accounts is connected any more, so there is nothing to share from.",
          "Keins deiner eigenen Konten ist mehr verbunden, deshalb gibt es nichts, woraus du teilen könntest.",
        ),
      );
    case "no_own_entry":
      return notShared(noEntryText(kind, t));
    case "bad_note":
      return t(
        "This sentence cannot be shared. It may hold no password, key or access code, because others read it.",
        "Dieser Satz lässt sich nicht teilen. Er darf kein Passwort, keinen Schlüssel und keinen Zugangscode enthalten, weil andere ihn lesen.",
      );
    case "nothing_to_see": {
      const silent = silentIn(error);
      return silent.length > 0 ? `${nothingText(t)} ${silentText(silent, t)}` : nothingText(t);
    }
  }
  switch ((error as ApiError).status) {
    case 429:
      return busyText(t);
    default:
      return problemText(null, t);
  }
}

/** The page it is shared from, whose record is the first choice. */
interface Here {
  refId: string;
  thing: WorldThing | undefined;
  /** The thing is hidden by now, or not there any more. */
  gone: boolean;
}

/** `dialog` outlives what was on the page: a sentence that may be there is not lost with it. */
export function useSharing(here?: Here) {
  const person = usePerson();
  const [from, setFrom] = useState<{ person: string | null; entry: OwnEntry } | null>(null);
  const [open, setOpen] = useState(false);
  const { openedBy, onCloseAutoFocus } = useReturnFocus();
  const entry = from?.person === person ? from.entry : undefined;
  return {
    onShare: (entry: OwnEntry, button: HTMLElement) => {
      openedBy(button);
      setFrom({ person, entry });
      setOpen(true);
    },
    dialog: entry && (
      <ShareDialog
        // What was typed for one entry never stands at another.
        key={`${here?.refId} ${entry.id}`}
        kind={entry.kind}
        choice={choiceOf(entry, here)}
        hereRefId={here?.refId}
        isGone={here?.gone ?? false}
        open={open}
        onOpenChange={setOpen}
        onCloseAutoFocus={onCloseAutoFocus}
      />
    ),
  };
}

export type Sharing = ReturnType<typeof useSharing>;

function choiceOf({ things }: OwnEntry, here?: Here): Target[] {
  if (!here?.thing) return things;
  const { records } = here.thing;
  const record = records.find((one) => one.refId === here.refId) ?? records[0];
  if (!record) return things;
  const own = new Set(records.map((one) => one.refId));
  return [targetOf(record), ...things.filter((one) => !own.has(one.refId))];
}

/** It stays mounted while it is closed, so that a slip does not lose the text. */
function ShareDialog({
  kind,
  choice,
  hereRefId,
  isGone,
  open,
  onOpenChange,
  onCloseAutoFocus,
}: {
  kind: OwnKind;
  choice: Target[];
  hereRefId: string | undefined;
  isGone: boolean;
  onCloseAutoFocus: (event: Event) => void;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const t = useT();
  const { lang } = useLang();
  const id = useId();
  const me = useAuth().data?.displayName;
  const [target, setTarget] = useState<Target | null>(
    hereRefId !== undefined || choice.length === 1 ? (choice[0] ?? null) : null,
  );
  const [text, setText] = useState("");
  const [sharedAt, setSharedAt] = useState<Target | null>(null);
  const [isOffline, setIsOffline] = useState(false);
  const maybe = useMaybeShared();
  // What got no clear answer here. It stays when it is found behind this dialog, which lies
  // over it, until it was shared for sure or the person puts it away.
  const [unclear, setUnclear] = useState<MaybeShared[]>([]);
  const isSame = (a: MaybeShared, b: MaybeShared) => a.refId === b.refId && a.text === b.text;
  const settle = (one: MaybeShared) => {
    maybe.settle(one);
    setUnclear((now) => now.filter((other) => !isSame(one, other)));
  };
  const isThere = unclear.filter((one) => !maybe.all.some((other) => isSame(one, other)));
  const mayBeThere = maybe.all.length > 0 || unclear.length > 0;
  const field = useRef<HTMLTextAreaElement>(null);
  const write = useWriteNote(target?.refId ?? "", kind);
  // A click may come before the button knows that it is on its way.
  const isOnItsWay = useRef(false);
  const isSeen = useRef(open);
  useEffect(() => {
    isSeen.current = open;
    return () => {
      isSeen.current = false;
    };
  }, [open]);

  const words = text.trim();
  // As the server counts: characters, not halves of them.
  const over = [...words].length - LONGEST_NOTE;
  const isReady = target !== null && words !== "" && over <= 0;

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (!isReady || isOnItsWay.current || write.isOnItsWay()) return;
    // Known before anything is sent, so there is nothing to look for.
    setIsOffline(!onlineManager.isOnline());
    if (!onlineManager.isOnline()) {
      write.reset();
      return;
    }
    isOnItsWay.current = true;
    const one = { refId: target.refId, name: target.name, text: words };
    try {
      await write.mutateAsync(words);
      settle(one);
      if (isSeen.current) setSharedAt(target);
      else toast.success(sharedText(target, t));
      // What was typed since is not in it.
      setText((now) => (now === text ? "" : now));
    } catch (error) {
      if (isUnclear(error)) {
        maybe.add(one);
        setUnclear((now) => [...now.filter((other) => !isSame(one, other)), one]);
      }
      // Said below, or here if nobody would see it there.
      if (!isSeen.current) toast.error(refusalText(error, kind, mayBeThere, t));
    } finally {
      isOnItsWay.current = false;
    }
  };

  const close = () => {
    onOpenChange(false);
    // What was found is in sight now, and may be taken back.
    setUnclear((now) => now.filter((one) => !isThere.includes(one)));
    if (isOnItsWay.current) return;
    setSharedAt(null);
    setIsOffline(false);
    write.reset();
  };

  return (
    <Dialog open={open} onOpenChange={(next) => (next ? onOpenChange(true) : close())}>
      <DialogContent onCloseAutoFocus={onCloseAutoFocus}>
        <DialogHeader>
          <DialogTitle>{t("Share a sentence", "Einen Satz teilen")}</DialogTitle>
          <DialogDescription>{staysText(kind, t)}</DialogDescription>
        </DialogHeader>
        {sharedAt ? (
          <Shared target={sharedAt} isHere={sharedAt.refId === hereRefId} onClose={close} />
        ) : (
          <div className="min-w-0 space-y-4">
            <WhereTo
              choice={choice}
              target={target}
              onTarget={(next) => {
                if (isOnItsWay.current) return;
                setTarget(next);
                write.reset();
              }}
            />
            <form onSubmit={(event) => void submit(event)} className="space-y-4">
              <div className="space-y-1.5">
                <label htmlFor={id} className="text-sm font-medium">
                  {t("Your sentence", "Dein Satz")}
                </label>
                <Textarea
                  ref={field}
                  id={id}
                  rows={3}
                  value={text}
                  autoComplete="off"
                  onChange={(event) => setText(event.target.value)}
                  aria-describedby={`${id}-who`}
                  aria-invalid={over > 0}
                />
                {over > 0 && (
                  <p role="status" className="text-xs text-destructive">
                    {fill(t("{n} characters too long", "{n} Zeichen zu lang"), {
                      n: formatCount(over, lang),
                    })}
                  </p>
                )}
              </div>
              <div
                id={`${id}-who`}
                className="space-y-1.5 text-xs text-muted-foreground [overflow-wrap:anywhere]"
              >
                <p>
                  {t(
                    "Everybody who may see this entry can read it. So can agents, also those that run on a schedule, and they may use it in their work, even in what they write to people outside.",
                    "Alle, die diesen Eintrag sehen dürfen, können ihn lesen. Agenten auch, selbst solche, die nach einem Zeitplan laufen. Sie dürfen ihn für ihre Arbeit nutzen, sogar in dem, was sie nach außen schreiben.",
                  )}
                </p>
                <p>
                  {t("Beside it stands:", "Daneben steht:")}{" "}
                  <span className="font-medium text-foreground">
                    {writerName(me, t)} · {sharedFromText(kind, t)}
                  </span>
                </p>
                <p>
                  {t(
                    "You can take it back under “What you have shared” on “My day”.",
                    "Zurücknehmen kannst du ihn unter „Was du geteilt hast“ in „Mein Tag“.",
                  )}
                </p>
              </div>
              <details className="text-xs text-muted-foreground">
                <summary className="cursor-pointer">{t("More on this", "Mehr dazu")}</summary>
                <ul className="mt-1.5 list-disc space-y-1 pl-4">
                  <li>
                    {t("If you take it back:", "Wenn du ihn zurücknimmst:")} {notReachedText(t)}
                  </li>
                  <li>
                    {t(
                      "It stays when your account is no longer connected. After you have left, it stays without your name.",
                      "Er bleibt, wenn dein Konto nicht mehr verbunden ist. Wenn du nicht mehr dabei bist, bleibt er ohne deinen Namen stehen.",
                    )}
                  </li>
                </ul>
              </details>
              {isGone && <p className="text-sm">{nothingText(t)}</p>}
              {/* An answer that was not clear just now says it itself. */}
              {!(write.isError && isUnclear(write.error)) &&
                [...maybe.all, ...isThere].map((one) => (
                  <Earlier
                    key={`${one.refId} ${one.text}`}
                    one={one}
                    isThere={isThere.includes(one)}
                    onDone={() => {
                      settle(one);
                      // The button goes, and the focus with it.
                      field.current?.focus();
                    }}
                  />
                ))}
              {(isOffline || write.isError) && (
                <p role="alert" className="text-sm text-destructive">
                  {isOffline
                    ? [
                        t("There is no connection.", "Es gibt keine Verbindung."),
                        !mayBeThere && notSharedText(t),
                        t(
                          "Try again once it is back.",
                          "Versuch es noch einmal, sobald sie wieder da ist.",
                        ),
                      ]
                        .filter(Boolean)
                        .join(" ")
                    : refusalText(write.error, kind, mayBeThere, t)}
                </p>
              )}
              <DialogFooter>
                <Button
                  type="submit"
                  // Not `disabled`: that would take the focus away.
                  aria-disabled={!isReady || write.isSaving}
                  className="aria-disabled:opacity-50"
                >
                  {t("Share", "Teilen")}
                </Button>
              </DialogFooter>
            </form>
          </div>
        )}
      </DialogContent>
    </Dialog>
  );
}

/** One that got no clear answer. `isThere`: it was found meanwhile. */
function Earlier({
  one,
  isThere,
  onDone,
}: {
  one: MaybeShared;
  isThere: boolean;
  onDone: () => void;
}) {
  const t = useT();
  const id = useId();
  return (
    <div className="space-y-1.5">
      <p id={id} className="text-sm [overflow-wrap:anywhere]">
        {fill(
          isThere
            ? t(
                "No clear answer came back before, but “{text}” stands at {name}.",
                "Vorhin kam keine klare Antwort, aber „{text}“ steht bei {name}.",
              )
            : t(
                "No clear answer came back before: “{text}” may already stand at {name}. Look under “What you have shared” on “My day”.",
                "Vorhin kam keine klare Antwort: „{text}“ steht vielleicht schon bei {name}. Sieh unter „Was du geteilt hast“ in „Mein Tag“ nach.",
              ),
          { text: inShort(one.text), name: plainText(one.name) },
        )}
      </p>
      <button type="button" aria-describedby={id} onClick={onDone} className={BUTTON}>
        {isThere
          ? t("Do not show again", "Nicht mehr zeigen")
          : t("I have looked", "Ich habe nachgesehen")}
      </button>
    </div>
  );
}

function WhereTo({
  choice,
  target,
  onTarget,
}: {
  choice: Target[];
  target: Target | null;
  onTarget: (target: Target | null) => void;
}) {
  const t = useT();
  const id = useId();
  const place = useRef<HTMLDivElement>(null);
  // The button that was pressed is gone, and the focus with it.
  const pressed = useRef(false);
  useEffect(() => {
    if (!pressed.current) return;
    pressed.current = false;
    place.current?.querySelector<HTMLElement>("button, input")?.focus();
  }, [target]);
  const take = (next: Target | null) => {
    pressed.current = true;
    onTarget(next);
  };
  return (
    <div ref={place} role="group" aria-labelledby={id} className="space-y-1.5">
      <p id={id} className="text-sm font-medium">
        {t("At which entry?", "Bei welchem Eintrag?")}
      </p>
      {target ? (
        <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1.5">
          <p className="min-w-0 text-sm [overflow-wrap:anywhere]">
            <Outside>{target.name}</Outside> ({aboutOf(target, t)})
          </p>
          <button type="button" onClick={() => take(null)} className={BUTTON}>
            {t("Choose another entry", "Anderen Eintrag wählen")}
          </button>
        </div>
      ) : (
        <>
          <Choice targets={choice} onTarget={take} />
          <Search onTarget={take} />
        </>
      )}
    </div>
  );
}

function Choice({ targets, onTarget }: { targets: Target[]; onTarget: (target: Target) => void }) {
  const t = useT();
  if (targets.length === 0) return null;
  return (
    <ul className={LIST}>
      {targets.map((one) => (
        <li key={one.refId}>
          <button
            type="button"
            onClick={() => onTarget(one)}
            className="block w-full py-2 text-left transition hover:text-primary"
          >
            <span className="block text-sm [overflow-wrap:anywhere]">
              <Outside>{one.name}</Outside>
            </span>{" "}
            <span className="block text-xs text-muted-foreground [overflow-wrap:anywhere]">
              {aboutOf(one, t)}
            </span>
          </button>
        </li>
      ))}
    </ul>
  );
}

const FEW_HITS = 5;

function Search({ onTarget }: { onTarget: (target: Target) => void }) {
  const t = useT();
  const [word, setWord] = useState<string>();
  const query = useWorldSearch(word ?? "", { limit: FEW_HITS });
  const { data } = query;
  const heldUp = heldUpText(query, t);
  return (
    <div className="space-y-2">
      <SearchBox word={word} onWord={setWord} />
      {word !== undefined &&
        (data ? (
          <>
            <Choice targets={data.hits.map((hit) => targetOf(hit.record))} onTarget={onTarget} />
            <div role="status" className="space-y-1">
              {data.hits.length === 0 && <Note>{nothingText(t)}</Note>}
              {data.silent.length > 0 && <Note>{silentText(data.silent, t)}</Note>}
              {data.more && (
                <Note>
                  {t(
                    "There may be more than is shown here. Type more of the name.",
                    "Es kann mehr geben, als hier steht. Schreib mehr vom Namen.",
                  )}
                </Note>
              )}
            </div>
          </>
        ) : query.isError && !query.isFetching ? (
          <LoadFailed onRetry={() => void query.refetch()} />
        ) : (
          <LoadingLine text={heldUp ?? undefined} />
        ))}
    </div>
  );
}

/** Enough to know which one it was. */
const inShort = (text: string) => {
  const signs = [...plainText(text)];
  return signs.length > 80 ? `${signs.slice(0, 80).join("")} …` : signs.join("");
};

const sharedText = ({ name }: Target, t: T) =>
  fill(t("Shared at {name}.", "Geteilt bei {name}."), { name: plainText(name) });

function Shared({
  target,
  isHere,
  onClose,
}: {
  target: Target;
  isHere: boolean;
  onClose: () => void;
}) {
  const t = useT();
  // The button that was pressed is gone, and the focus with it.
  const next = useRef<HTMLElement | null>(null);
  useEffect(() => next.current?.focus(), []);
  return (
    <div className="space-y-3 text-sm">
      <p role="status" className="[overflow-wrap:anywhere]">
        {sharedText(target, t)}
      </p>
      <p>
        {t("You can take it back under", "Zurücknehmen kannst du das unter")}{" "}
        <Link
          to="/overview"
          search={{ tab: "mine" }}
          onClick={onClose}
          className="text-primary hover:underline"
        >
          {fill(t("“{list}” on “My day”", "„{list}“ in „Mein Tag“"), { list: sharedByMeTitle(t) })}
        </Link>
        .
      </p>
      {isHere ? (
        <Button
          ref={(at) => {
            next.current = at;
          }}
          type="button"
          variant="outline"
          onClick={onClose}
        >
          {t("Done", "Fertig")}
        </Button>
      ) : (
        <Link
          ref={(at: HTMLAnchorElement | null) => {
            next.current = at;
          }}
          to="/overview/$refId"
          params={{ refId: target.refId }}
          onClick={onClose}
          className="text-primary hover:underline"
        >
          {t("To the entry", "Zum Eintrag")}
        </Link>
      )}
    </div>
  );
}

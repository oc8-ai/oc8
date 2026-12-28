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
import { isVisible, plainText, sharedFromText } from "./own-texts";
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

/** What stood in the way, and what to do. Never the server's own words. */
function refusalText(error: unknown, t: T): string {
  if (isUnclear(error)) {
    return t(
      "No clear answer came back. Look at the notes of the entry whether your sentence is there before you share it again.",
      "Es kam keine klare Antwort. Sieh bei den Notizen des Eintrags nach, ob dein Satz dort steht, bevor du ihn noch einmal teilst.",
    );
  }
  switch (refusalCode(error)) {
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
    case 422:
      return t(
        "Your account for this is no longer connected. Nothing was shared.",
        "Dein Konto dafür ist nicht mehr verbunden. Es wurde nichts geteilt.",
      );
    case 429:
      return busyText(t);
    default:
      return problemText(null, t);
  }
}

/** `here`: the page it is shared from, whose record is the first choice. */
export function useSharing(here?: { thing: WorldThing; refId: string }) {
  const person = usePerson();
  const [from, setFrom] = useState<{ person: string | null; entry: OwnEntry } | null>(null);
  const [open, setOpen] = useState(false);
  const entry = from?.person === person ? from.entry : undefined;
  return {
    onShare: (entry: OwnEntry) => {
      setFrom({ person, entry });
      setOpen(true);
    },
    dialog: entry && (
      <ShareDialog
        // What was typed for one entry never stands at another.
        key={entry.id}
        kind={entry.kind}
        choice={choiceOf(entry, here)}
        hereRefId={here?.refId}
        open={open}
        onOpenChange={setOpen}
      />
    ),
  };
}

export type Sharing = ReturnType<typeof useSharing>;

function choiceOf({ things }: OwnEntry, here?: { thing: WorldThing; refId: string }): Target[] {
  if (!here) return things;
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
  open,
  onOpenChange,
}: {
  kind: OwnKind;
  choice: Target[];
  hereRefId: string | undefined;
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
    try {
      await write.mutateAsync(words);
      if (isSeen.current) setSharedAt(target);
      else toast.success(sharedText(target, t));
      // What was typed since is not in it.
      setText((now) => (now === text ? "" : now));
    } catch (error) {
      // Said below, or here if nobody would see it there.
      if (!isSeen.current) toast.error(refusalText(error, t));
    } finally {
      isOnItsWay.current = false;
    }
  };

  const close = () => {
    onOpenChange(false);
    if (isOnItsWay.current) return;
    setSharedAt(null);
    setIsOffline(false);
    write.reset();
  };

  return (
    <Dialog open={open} onOpenChange={(next) => (next ? onOpenChange(true) : close())}>
      <DialogContent>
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
                    "Whoever may see this entry can read it: colleagues, and agents that work for them. Nobody from outside.",
                    "Wer diesen Eintrag sehen darf, kann ihn lesen: Kolleginnen und Kollegen und Agenten, die für sie arbeiten. Niemand von außerhalb.",
                  )}
                </p>
                <p>
                  {t("Beside it stands:", "Daneben steht:")}{" "}
                  <span className="font-medium text-foreground">
                    {isVisible(me ?? null) ? me : t("Your name", "Dein Name")} ·{" "}
                    {sharedFromText(kind, t)}
                  </span>
                </p>
                <p>
                  {t(
                    "You can take it back at the notes of the entry. This does not reach answers already given, what an agent has remembered, and older backups.",
                    "Du kannst ihn bei den Notizen des Eintrags zurücknehmen. Das erreicht nicht: schon gegebene Antworten, was sich ein Agent gemerkt hat, und ältere Sicherungen.",
                  )}
                </p>
              </div>
              {(isOffline || write.isError) && (
                <p role="alert" className="text-sm text-destructive">
                  {isOffline
                    ? t(
                        "There is no connection. Nothing was shared. Try again once it is back.",
                        "Es gibt keine Verbindung. Es wurde nichts geteilt. Versuch es noch einmal, sobald sie wieder da ist.",
                      )
                    : refusalText(write.error, t)}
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

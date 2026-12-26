// Putting right which records are the same thing. It changes the overview of
// the whole organisation, so every step is confirmed first.
import { useState, type ReactNode } from "react";
import { toast } from "sonner";

import { LoadFailed, LoadingLine } from "@/components/data-rights/states";
import { fill } from "@/components/connections/texts";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { useConfirm } from "@/hooks/use-confirm";
import { refusalCode } from "@/lib/data-rights-api";
import { useT } from "@/lib/i18n";
import {
  useCorrectWorld,
  useWithdrawCorrection,
  useWorldSearch,
  type WorldCard,
  type WorldRecord,
  type WorldThing,
} from "@/lib/world-map-api";
import { SearchBox } from "./search-box";
import { BUTTON, LIST, Note, Section, SystemLink } from "./thing-parts";
import {
  heldUpText,
  nothingText,
  problemText,
  reasonText,
  recordName,
  silentText,
} from "./world-texts";

export interface Correcting {
  /** `others`: the thing has more records than these two. */
  separate: (a: WorldCard, b: WorldCard, others?: boolean) => void;
  join: (a: WorldCard, b: WorldCard) => void;
  /** `a`: the address of the one record. */
  takeBack: (a: string, b: WorldCard) => void;
  busy: boolean;
  dialog: ReactNode;
}

/** `isReading`: the thing is being read anew. What it shows may be settled by
 *  the correction before, so none is taken until then. */
export function useCorrecting(isReading: boolean): Correcting {
  const t = useT();
  const { confirm, ConfirmDialog } = useConfirm();
  const correct = useCorrectWorld();
  const withdraw = useWithdrawCorrection();

  const refusal = (error: unknown): string => {
    switch (refusalCode(error)) {
      case "try_again":
        return t(
          "The company overview is being updated right now. Try again shortly.",
          "Die Firmenübersicht wird gerade aktualisiert. Versuch es gleich noch einmal.",
        );
      case "not_comparable":
        return t(
          "These two cannot be compared with each other.",
          "Diese beiden lassen sich nicht miteinander vergleichen.",
        );
      case "nothing_to_see":
        return nothingText(t);
      case "too_many_queries":
        return problemText("busy", t);
      default:
        return problemText(null, t);
    }
  };
  const run = async (
    title: string,
    what: string,
    confirmLabel: string,
    act: () => Promise<unknown>,
  ) => {
    const everybody = t(
      "This holds for everybody in the organisation.",
      "Das gilt für alle in der Organisation.",
    );
    const yes = await confirm({
      title,
      description: `${what} ${everybody}`,
      confirmLabel,
      cancelLabel: t("Cancel", "Abbrechen"),
      destructive: false,
    });
    if (!yes) return;
    try {
      await act();
      toast.success(t("Corrected.", "Korrigiert."));
    } catch (error) {
      toast.error(refusal(error));
    }
  };

  const canBeUndone = t("This can be taken back.", "Das lässt sich zurücknehmen.");
  return {
    separate: (a, b, others = false) =>
      void run(
        t("Not the same?", "Nicht dasselbe?"),
        [
          fill(t("{a} and {b} are kept apart.", "{a} und {b} werden getrennt."), {
            a: recordName(a),
            b: recordName(b),
          }),
          others &&
            t(
              "oc8 decides anew where the others belong.",
              "oc8 entscheidet neu, wohin die anderen gehören.",
            ),
          canBeUndone,
        ]
          .filter(Boolean)
          .join(" "),
        t("Separate", "Trennen"),
        () => correct.mutateAsync({ a: a.refId, b: b.refId, verdict: "different" }),
      ),
    join: (a, b) =>
      void run(
        t("Do these belong together?", "Gehören die zusammen?"),
        `${fill(t("{a} and {b} are shown as one.", "{a} und {b} werden als eins gezeigt."), {
          a: recordName(a),
          b: recordName(b),
        })} ${canBeUndone}`,
        t("Join", "Zusammenlegen"),
        () => correct.mutateAsync({ a: a.refId, b: b.refId, verdict: "same" }),
      ),
    takeBack: (a, b) =>
      void run(
        t("Take this correction back?", "Diese Korrektur zurücknehmen?"),
        fill(
          t(
            "oc8 decides by itself again whether {b} belongs to it.",
            "oc8 entscheidet wieder selbst, ob {b} dazugehört.",
          ),
          { b: recordName(b) },
        ),
        t("Take back", "Zurücknehmen"),
        () => withdraw.mutateAsync({ a, b: b.refId }),
      ),
    busy: isReading || correct.isPending || withdraw.isPending,
    dialog: ConfirmDialog,
  };
}

/** On one of several records: which other one it is not. */
export function NotTheSame({
  record,
  records,
  correcting,
}: {
  record: WorldRecord;
  records: WorldRecord[];
  correcting: Correcting;
}) {
  const t = useT();
  const others = records.filter((one) => one.refId !== record.refId);
  const label = t("Not the same", "Nicht dasselbe");
  if (others.length === 1) {
    return (
      <button
        type="button"
        disabled={correcting.busy}
        onClick={() => correcting.separate(record, others[0])}
        className={BUTTON}
      >
        {label}
      </button>
    );
  }
  return (
    <DropdownMenu>
      <DropdownMenuTrigger disabled={correcting.busy} className={BUTTON}>
        {label}
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" className="max-w-[min(90vw,24rem)]">
        {others.map((other) => (
          <DropdownMenuItem
            key={other.refId}
            onSelect={() => correcting.separate(record, other, true)}
            className="[overflow-wrap:anywhere]"
          >
            {fill(t("as {record}", "wie {record}"), { record: recordName(other) })}
          </DropdownMenuItem>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

export function SuggestionsSection({
  thing,
  correcting,
}: {
  thing: WorldThing;
  correcting: Correcting;
}) {
  const t = useT();
  if (thing.suggestions.length === 0) return null;
  return (
    <Section title={t("Is this the same?", "Ist das dasselbe?")}>
      <ul className={LIST}>
        {thing.suggestions.map(({ a, b, reason }) => (
          <li key={`${a.refId} ${b.refId}`} className="space-y-2 py-2 first:pt-0 last:pb-0">
            <div className="flex items-baseline justify-between gap-3">
              <span className="min-w-0 text-sm [overflow-wrap:anywhere]">{b.name}</span>
              <span className="max-w-[45%] shrink-0">
                <SystemLink card={b} />
              </span>
            </div>
            <Note>{reasonText(reason, t)}</Note>
            <div className="flex flex-wrap gap-2">
              <button
                type="button"
                disabled={correcting.busy}
                onClick={() => correcting.join(a, b)}
                className={BUTTON}
              >
                {t("Yes, the same", "Ja, dasselbe")}
              </button>
              <button
                type="button"
                disabled={correcting.busy}
                onClick={() => correcting.separate(a, b)}
                className={BUTTON}
              >
                {t("No", "Nein")}
              </button>
            </div>
          </li>
        ))}
      </ul>
    </Section>
  );
}

export function CorrectionsSection({
  thing,
  correcting,
}: {
  thing: WorldThing;
  correcting: Correcting;
}) {
  const t = useT();
  if (thing.corrections.length === 0) return null;
  const here = new Set(thing.records.map((record) => record.refId));
  return (
    <Section title={t("Corrected by hand", "Von Hand korrigiert")}>
      <ul className={LIST}>
        {thing.corrections.map(({ refId, other, verdict }) => (
          <li
            key={`${refId} ${other.refId}`}
            className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1 py-2 first:pt-0 last:pb-0"
          >
            <span className="min-w-0 flex-1 basis-48 text-sm [overflow-wrap:anywhere]">
              {fill(
                verdict === "same"
                  ? t("Belongs together: {record}", "Gehört zusammen: {record}")
                  : t("Not the same: {record}", "Nicht dasselbe: {record}"),
                { record: recordName(other) },
              )}
              {verdict === "same" && !here.has(other.refId) && (
                <Note>
                  {t(
                    "The two are still separate, because something else speaks against it.",
                    "Die beiden sind noch getrennt, weil etwas anderes dagegenspricht.",
                  )}
                </Note>
              )}
            </span>
            <button
              type="button"
              disabled={correcting.busy}
              onClick={() => correcting.takeBack(refId, other)}
              className={BUTTON}
            >
              {t("Take back", "Zurücknehmen")}
            </button>
          </li>
        ))}
      </ul>
    </Section>
  );
}

/** Finds the other record; only one of the same kind can be the same thing. */
export function BelongsTogether({
  thing,
  correcting,
}: {
  thing: WorldThing;
  correcting: Correcting;
}) {
  const t = useT();
  const [open, setOpen] = useState(false);
  const record = thing.records.find((one) => one.refId === thing.refId) ?? thing.records[0];
  if (!record) return null;
  return (
    <>
      <button
        type="button"
        disabled={correcting.busy}
        onClick={() => setOpen(true)}
        className={BUTTON}
      >
        {t("Belongs together with…", "Gehört zusammen mit…")}
      </button>
      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t("What belongs together?", "Was gehört zusammen?")}</DialogTitle>
            <DialogDescription className="[overflow-wrap:anywhere]">
              {fill(
                t(
                  "Search for the other record that is the same as {name}.",
                  "Such den anderen Datensatz, der dasselbe ist wie {name}.",
                ),
                { name: thing.name },
              )}
            </DialogDescription>
          </DialogHeader>
          <Others
            thing={thing}
            onChoose={(other) => {
              setOpen(false);
              correcting.join(record, other);
            }}
          />
        </DialogContent>
      </Dialog>
    </>
  );
}

function Others({ thing, onChoose }: { thing: WorldThing; onChoose: (other: WorldCard) => void }) {
  const t = useT();
  const [word, setWord] = useState<string>();
  const query = useWorldSearch(word ?? "", { kind: thing.kind, limit: 20 });
  const here = new Set(thing.records.map((record) => record.refId));
  const found = query.data?.hits.filter((hit) => !here.has(hit.record.refId));
  return (
    <div className="min-w-0 space-y-3">
      <SearchBox word={word} onWord={setWord} />
      {word && !found && query.isError && !query.isFetching && (
        <LoadFailed onRetry={() => void query.refetch()} />
      )}
      {word && !found && !(query.isError && !query.isFetching) && (
        <LoadingLine text={heldUpText(query, t) ?? undefined} />
      )}
      {found?.length === 0 && <p className="text-sm">{nothingText(t)}</p>}
      {found && found.length > 0 && (
        <ul className={`${LIST} max-h-[45dvh] overflow-y-auto`}>
          {found.map(({ record }) => (
            <li key={record.refId}>
              <button
                type="button"
                onClick={() => onChoose(record)}
                className="block w-full px-1 py-2 text-left transition hover:bg-primary/5"
              >
                <span className="block text-sm [overflow-wrap:anywhere]">{record.name}</span>
                <span className="block text-xs text-muted-foreground [overflow-wrap:anywhere]">
                  {record.system} {record.record}
                </span>
              </button>
            </li>
          ))}
        </ul>
      )}
      {query.data && query.data.silent.length > 0 && (
        <Note>{silentText(query.data.silent, t)}</Note>
      )}
    </div>
  );
}

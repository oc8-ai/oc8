// For who manages the members: the switch, the reading from Microsoft and the entries.
import { useRef, useState, type ReactNode, type RefObject } from "react";
import { toast } from "sonner";

import { Panel } from "@/components/app-shell";
import { fill } from "@/components/connections/texts";
import { Button } from "@/components/ui/button";
import { useFocusAfterMore } from "@/components/world/load-more";
import { Outside } from "@/components/world/own-outside";
import { BUTTON, Note, Section } from "@/components/world/thing-parts";
import { useConfirm } from "@/hooks/use-confirm";
import {
  useChangeEntry,
  useDirectoryEntries,
  useSwitchDirectory,
  type DirectoryEntry,
  type DirectoryNow,
  type EntryChange,
} from "@/lib/directory-api";
import { useMay } from "@/lib/governance-hooks";
import { useT } from "@/lib/i18n";
import {
  directoryName,
  entryErrorText,
  failedText,
  isRefused,
  mayShowAgainText,
  namelessText,
  withoutMicrosoftText,
} from "./directory-texts";
import { EntryDialog } from "./entry-dialog";
import { Microsoft } from "./microsoft";
import { PagedList } from "./paged-list";

export function ManageDirectory({ settings }: { settings: DirectoryNow }) {
  const t = useT();
  const [onlyHidden, setOnlyHidden] = useState(false);
  const choice = useRef<HTMLButtonElement>(null);
  const check = (
    <div className="space-y-1 text-sm">
      <p>{mayShowAgainText(t)}</p>
      <button
        type="button"
        className={BUTTON}
        onClick={() => {
          setOnlyHidden(true);
          // It lies further down.
          choice.current?.focus();
        }}
      >
        {t("See who is hidden", "Ausgeblendete ansehen")}
      </button>
    </div>
  );
  return (
    <div className="space-y-4">
      <Switch settings={settings} check={check} />
      {settings.enabled && (
        <Microsoft source={settings.source ?? null} stopped={settings.stopped} check={check} />
      )}
      <Entries onlyHidden={onlyHidden} onOnlyHidden={setOnlyHidden} choice={choice} />
    </div>
  );
}

function Switch({
  settings: { enabled, source },
  check,
}: {
  settings: DirectoryNow;
  check: ReactNode;
}) {
  const t = useT();
  const change = useSwitchDirectory();
  const { confirm, ConfirmDialog } = useConfirm();

  const press = async () => {
    if (change.isPending) return;
    if (enabled) {
      const ok = await confirm({
        title: t("Switch off “Who's who”?", "„Wer ist wer“ ausschalten?"),
        description: `${t(
          "Then only who manages the users sees this page. What was read from Microsoft is deleted. What was typed stays.",
          "Dann sieht diese Seite nur noch, wer die Benutzer verwaltet. Was aus Microsoft gelesen wurde, wird gelöscht. Was eingetippt wurde, bleibt.",
        )} ${mayShowAgainText(t)}`,
        confirmLabel: t("Switch off", "Ausschalten"),
        cancelLabel: t("Cancel", "Abbrechen"),
      });
      if (!ok) return;
    }
    try {
      await change.mutateAsync(!enabled);
    } catch {
      toast.error(failedText(t));
    }
  };

  return (
    <Panel className="flex flex-wrap items-center gap-x-6 gap-y-3 p-4">
      {ConfirmDialog}
      <div className="min-w-0 flex-1 basis-60 space-y-1">
        <h3 className="text-sm font-semibold">{directoryName(t)}</h3>
        <p role="status" className="text-sm">
          {enabled ? t("Switched on", "Eingeschaltet") : t("Switched off", "Ausgeschaltet")}
        </p>
        {!enabled && (
          <p className="text-sm text-muted-foreground">
            {t(
              "Everybody who may see the company overview will then see the name, department and job title of all colleagues, and nothing else.",
              "Alle, die die Firmenübersicht sehen dürfen, sehen dann Name, Abteilung und Position aller Kollegen, sonst nichts.",
            )}
          </p>
        )}
        {!enabled && !source && (
          <p className="text-sm text-muted-foreground">{withoutMicrosoftText(t)}</p>
        )}
        {!enabled && source && (
          <p className="text-sm text-muted-foreground">
            {t(
              "oc8 then also reads your colleagues from Microsoft.",
              "oc8 liest die Kollegen dann auch aus Microsoft.",
            )}{" "}
            {t(
              "Until people were read from Microsoft, everybody with access to oc8 is listed by name.",
              "Bis Personen aus Microsoft gelesen sind, stehen alle mit Zugang zu oc8 mit Namen in der Liste.",
            )}
          </p>
        )}
        {!enabled && source && check}
      </div>
      <Button
        size="sm"
        variant={enabled ? "outline" : "default"}
        // Not `disabled`: that would take the focus away.
        aria-disabled={change.isPending}
        className="aria-disabled:opacity-50"
        onClick={() => void press()}
      >
        {enabled ? t("Switch off", "Ausschalten") : t("Switch on", "Einschalten")}
      </Button>
    </Panel>
  );
}

function Entries({
  onlyHidden,
  onOnlyHidden,
  choice,
}: {
  onlyHidden: boolean;
  onOnlyHidden: (only: boolean) => void;
  /** The button for the hidden ones. */
  choice: RefObject<HTMLButtonElement | null>;
}) {
  const t = useT();
  const [word, setWord] = useState<string | undefined>();
  const query = useDirectoryEntries(word, onlyHidden);
  const focus = useFocusAfterMore<HTMLUListElement>();
  const change = useChangeEntry();
  const mayListMembers = useMay()("member:view");
  const { confirm, ConfirmDialog } = useConfirm();
  const add = useRef<HTMLButtonElement>(null);
  /** null: a new one. */
  const [open, setOpen] = useState<DirectoryEntry | null | undefined>(undefined);
  const opener = useRef<HTMLElement | null>(null);

  const edit = (button: HTMLElement, entry: DirectoryEntry | null) => {
    // One that hangs may be saved yet: typed a second time, it would be there twice.
    if (change.isOnItsWay()) return;
    // A new one would not be seen among the hidden.
    if (entry === null) onOnlyHidden(false);
    opener.current = button;
    setOpen(entry);
  };

  const send = async (button: HTMLElement, to: EntryChange, goes = false) => {
    if (change.isOnItsWay()) return;
    focus.leaving(button);
    try {
      await change.mutateAsync(to);
      // The row goes, and the button that had the focus with it.
      if (goes) add.current?.focus();
    } catch (error) {
      if (isRefused(error)) toast.error(entryErrorText(error, t));
      else {
        toast.warning(
          t(
            "It is not known whether that worked. Please look in the list how the entry stands now.",
            "Es ist nicht bekannt, ob das geklappt hat. Bitte sieh in der Liste nach, wie der Eintrag jetzt steht.",
          ),
        );
      }
    }
  };
  const remove = async (button: HTMLElement, entry: DirectoryEntry) => {
    // Before it asks: a yes must not be for nothing.
    if (change.isOnItsWay()) return;
    const ok = await confirm({
      title: fill(t("Delete {name}?", "{name} löschen?"), { name: entry.name ?? namelessText(t) }),
      description: entry.hidden
        ? t(
            "The name is not kept. The person stays hidden as far as oc8 knows them by their Microsoft ID or their oc8 account. If you want them back in the list, show them again first.",
            "Der Name wird nicht gespeichert. Die Person bleibt ausgeblendet, soweit oc8 sie über ihre Microsoft-Kennung oder ihr oc8-Konto kennt. Soll sie wieder in der Liste stehen, zeig sie zuerst wieder.",
          )
        : `${t(
            "This deletes only the typed entry. Whoever was read from Microsoft is still listed.",
            "Das löscht nur den eingetippten Eintrag. Wer aus Microsoft gelesen wurde, steht weiter in der Liste.",
          )} ${withoutMicrosoftText(t)}`,
      confirmLabel: t("Delete", "Löschen"),
      cancelLabel: t("Cancel", "Abbrechen"),
    });
    if (ok) await send(button, { remove: entry.id }, true);
  };

  return (
    <Section title={t("Entries", "Einträge")}>
      {ConfirmDialog}
      {open !== undefined && (
        <EntryDialog
          entry={open}
          onClose={() => setOpen(undefined)}
          onClosed={() => (opener.current?.isConnected ? opener : add).current?.focus()}
        />
      )}
      <Note>
        {t(
          "Hiding takes out the whole person, as far as oc8 knows which entries are theirs.",
          "Ausblenden nimmt die ganze Person heraus, soweit oc8 weiß, welche Einträge zu ihr gehören.",
        )}{" "}
        {mayListMembers
          ? t(
              "To hide somebody who is listed without an entry, add one, choose who it is in oc8, and hide it.",
              "Steht jemand ohne Eintrag in der Liste, trag die Person ein, wähle, wer sie in oc8 ist, und blende sie dann aus.",
            )
          : t(
              "Somebody listed without an entry can only be hidden by who may also see the users.",
              "Wer ohne Eintrag in der Liste steht, lässt sich nur von jemandem ausblenden, der auch die Benutzer sehen darf.",
            )}
      </Note>
      <Button
        ref={add}
        size="sm"
        // Not `disabled`: that would take the focus away.
        aria-disabled={change.isBusy}
        className="aria-disabled:opacity-50"
        onClick={(event) => edit(event.currentTarget, null)}
      >
        {t("Add somebody", "Person eintragen")}
      </Button>
      <div
        role="group"
        aria-label={t("Which entries", "Welche Einträge")}
        className="flex flex-wrap gap-2"
      >
        {[false, true].map((only) => (
          <Button
            key={String(only)}
            ref={only ? choice : undefined}
            size="sm"
            variant={only === onlyHidden ? "secondary" : "outline"}
            aria-pressed={only === onlyHidden}
            onClick={() => onOnlyHidden(only)}
          >
            {only ? t("Hidden", "Ausgeblendet") : t("All", "Alle")}
          </Button>
        ))}
      </div>
      <PagedList
        word={word}
        onWord={setWord}
        label={t("Search entries", "Einträge suchen")}
        query={query}
        empty={
          onlyHidden
            ? t("Nobody is hidden.", "Niemand ist ausgeblendet.")
            : t("No entries yet.", "Noch keine Einträge.")
        }
        focus={focus}
      >
        {query.items?.map((entry) => (
          <Row
            key={entry.id}
            entry={entry}
            busy={change.isBusy}
            onChange={(button) => edit(button, entry)}
            onRemove={(button) => void remove(button, entry)}
            onHide={(button) =>
              void send(
                button,
                { id: entry.id, change: { hidden: !entry.hidden } },
                // Of a nameless one nothing is left to show.
                entry.name === null || onlyHidden,
              )
            }
          />
        ))}
      </PagedList>
    </Section>
  );
}

function Row({
  entry,
  busy,
  onChange,
  onRemove,
  onHide,
}: {
  entry: DirectoryEntry;
  busy: boolean;
  onChange: (button: HTMLElement) => void;
  onRemove: (button: HTMLElement) => void;
  onHide: (button: HTMLElement) => void;
}) {
  const t = useT();
  const { department, jobTitle, hidden, source } = entry;
  const nameless = entry.name === null;
  const name = entry.name ?? namelessText(t);
  const typed = source === "hand" && !nameless;
  const about = [department, jobTitle].filter((one) => one !== null);
  const standing = [
    typed ? t("Typed", "Eingetippt") : t("From Microsoft", "Aus Microsoft"),
    ...(hidden ? [t("Hidden", "Ausgeblendet")] : []),
  ];
  const named = (text: string) => fill(text, { name });
  const small = "aria-disabled:opacity-50";
  return (
    <li className="flex flex-wrap items-center gap-x-4 gap-y-2 py-3">
      <div className="min-w-0 flex-1 basis-48 [overflow-wrap:anywhere]">
        <p className={`text-sm font-medium ${hidden ? "text-muted-foreground" : ""}`}>
          <Outside>{name}</Outside>
        </p>
        {about.length > 0 && (
          <p className="text-xs text-muted-foreground">
            <Outside>{about.join(" · ")}</Outside>
          </p>
        )}
        {/* Of a nameless one it is not known, and the name says the rest. */}
        {!nameless && <p className="text-xs text-muted-foreground">{standing.join(" · ")}</p>}
      </div>
      <div className="flex flex-wrap gap-2">
        {typed && (
          <Button
            size="sm"
            variant="outline"
            aria-disabled={busy}
            className={small}
            aria-label={named(t("Change {name}", "{name} ändern"))}
            onClick={(event) => onChange(event.currentTarget)}
          >
            {t("Change", "Ändern")}
          </Button>
        )}
        <Button
          size="sm"
          variant="outline"
          // Not `disabled`: that would take the focus away.
          aria-disabled={busy}
          className={small}
          aria-label={named(
            nameless
              ? t("Show the hidden person again", "Ausgeblendete Person wieder zeigen")
              : hidden
                ? t("Show {name} again", "{name} wieder zeigen")
                : t("Hide {name}", "{name} ausblenden"),
          )}
          onClick={(event) => onHide(event.currentTarget)}
        >
          {hidden ? t("Show again", "Wieder zeigen") : t("Hide", "Ausblenden")}
        </Button>
        {typed && (
          <Button
            size="sm"
            variant="outline"
            aria-disabled={busy}
            className={small}
            aria-label={named(t("Delete {name}", "{name} löschen"))}
            onClick={(event) => onRemove(event.currentTarget)}
          >
            {t("Delete", "Löschen")}
          </Button>
        )}
      </div>
    </li>
  );
}

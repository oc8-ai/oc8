// For who manages the members: the switch, the reading from Microsoft and the entries.
import { useRef, useState } from "react";
import { toast } from "sonner";

import { Panel } from "@/components/app-shell";
import { fill } from "@/components/connections/texts";
import { Button } from "@/components/ui/button";
import { useFocusAfterMore } from "@/components/world/load-more";
import { Outside } from "@/components/world/own-outside";
import { Note, Section } from "@/components/world/thing-parts";
import { useConfirm } from "@/hooks/use-confirm";
import {
  useChangeEntry,
  useDirectoryEntries,
  useSwitchDirectory,
  type DirectoryEntry,
  type DirectorySettings,
  type EntryChange,
} from "@/lib/directory-api";
import { useT } from "@/lib/i18n";
import { directoryName, entryErrorText, failedText, namelessText } from "./directory-texts";
import { EntryDialog } from "./entry-dialog";
import { Microsoft } from "./microsoft";
import { PagedList } from "./paged-list";

export function ManageDirectory({ settings }: { settings: DirectorySettings }) {
  return (
    <div className="space-y-4">
      <Switch settings={settings} />
      {settings.enabled && <Microsoft source={settings.source ?? null} />}
      <Entries />
    </div>
  );
}

function Switch({ settings: { enabled, source } }: { settings: DirectorySettings }) {
  const t = useT();
  const change = useSwitchDirectory();
  const { confirm, ConfirmDialog } = useConfirm();

  const press = async () => {
    if (change.isPending) return;
    if (enabled) {
      const ok = await confirm({
        title: t("Switch off “Who's who”?", "„Wer ist wer“ ausschalten?"),
        description: t(
          "Then only who manages the users sees this page. What was read from Microsoft is deleted. What was typed stays.",
          "Dann sieht diese Seite nur noch, wer die Benutzer verwaltet. Was aus Microsoft gelesen wurde, wird gelöscht. Was eingetippt wurde, bleibt.",
        ),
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
              "Everybody who may see the company overview will then see the name, department and job title of all colleagues. Nobody sees email addresses, or who uses oc8.",
              "Alle, die die Firmenübersicht sehen dürfen, sehen dann Name, Abteilung und Position aller Kollegen. Weder E-Mail-Adressen noch, wer oc8 nutzt, sind dort zu sehen.",
            )}
          </p>
        )}
        {!enabled && source && (
          <p className="text-sm text-muted-foreground">
            {t(
              "oc8 then also reads your colleagues from Microsoft.",
              "oc8 liest die Kollegen dann auch aus Microsoft.",
            )}
          </p>
        )}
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

function Entries() {
  const t = useT();
  const [word, setWord] = useState<string | undefined>();
  const query = useDirectoryEntries(word);
  const focus = useFocusAfterMore<HTMLUListElement>();
  const change = useChangeEntry();
  const { confirm, ConfirmDialog } = useConfirm();
  const add = useRef<HTMLButtonElement>(null);
  /** null: a new one. */
  const [open, setOpen] = useState<DirectoryEntry | null | undefined>(undefined);
  const opener = useRef<HTMLElement | null>(null);

  const edit = (button: HTMLElement, entry: DirectoryEntry | null) => {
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
      toast.error(entryErrorText(error, t));
    }
  };
  const remove = async (button: HTMLElement, entry: DirectoryEntry) => {
    // Before it asks: a yes must not be for nothing.
    if (change.isOnItsWay()) return;
    const ok = await confirm({
      title: fill(t("Delete {name}?", "{name} löschen?"), { name: entry.name ?? namelessText(t) }),
      description: entry.hidden
        ? t(
            "The person stays hidden, oc8 remembers that internally. But afterwards nobody can see who this entry was. If you want them back in the list, show them again first.",
            "Die Person bleibt ausgeblendet, das merkt sich oc8 intern. Danach kann aber niemand mehr sehen, wer dieser Eintrag war. Soll sie wieder in der Liste stehen, zeig sie zuerst wieder.",
          )
        : t(
            "This deletes only the typed entry. Whoever is in oc8 or in Microsoft is still listed.",
            "Das löscht nur den eingetippten Eintrag. Wer in oc8 oder in Microsoft ist, steht weiter in der Liste.",
          ),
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
          "Hiding takes out the whole person, with every entry of the same address. If several people share an address, such as info@, it hides all of them. Whoever is in oc8 is listed without an entry: to hide them, add one with their email address and hide it.",
          "Ausblenden nimmt die ganze Person heraus, mit jedem Eintrag derselben Adresse. Teilen sich mehrere eine Adresse, etwa info@, blendet es alle aus. Wer in oc8 ist, steht auch ohne Eintrag in der Liste: Zum Ausblenden trag die Person mit ihrer E-Mail-Adresse ein und blende sie dann aus.",
        )}
      </Note>
      <Button ref={add} size="sm" onClick={(event) => edit(event.currentTarget, null)}>
        {t("Add somebody", "Person eintragen")}
      </Button>
      <PagedList
        word={word}
        onWord={setWord}
        label={t("Search entries", "Einträge suchen")}
        query={query}
        empty={t("No entries yet.", "Noch keine Einträge.")}
        focus={focus}
      >
        {query.items?.map((entry) => (
          <Row
            key={entry.id}
            entry={entry}
            busy={change.isBusy}
            onChange={(button) => !change.isOnItsWay() && edit(button, entry)}
            onRemove={(button) => void remove(button, entry)}
            onHide={(button) =>
              void send(
                button,
                { id: entry.id, change: { hidden: !entry.hidden } },
                // Of a nameless one nothing is left to show.
                entry.name === null,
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

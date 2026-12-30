// What administrators set for Oscar (Settings, `settings:manage`). Switches and names only:
// nothing here loads a chat, a note or anything else a person has with him.
import { Link } from "@tanstack/react-router";
import type { ReactNode } from "react";
import { toast } from "sonner";
import { Switch } from "@/components/ui/switch";
import { useConfirm } from "@/hooks/use-confirm";
import { useMay } from "@/lib/governance-hooks";
import { useAvailableChannels, useBlockableSystems, useBlockSystem } from "@/lib/hooks";
import { useT } from "@/lib/i18n";
import { ASSIGNEE_LIMIT, useAssignees, useCreateMember } from "@/lib/roles-hooks";

const SMALL = "text-[11px] text-muted-foreground";

function NotLoaded({ children }: { children: string }) {
  return (
    <p role="alert" className="mt-2 text-xs text-muted-foreground">
      {children}
    </p>
  );
}

function Part({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div className="mt-5 border-t border-border pt-4">
      <h4 className="text-sm font-medium">{title}</h4>
      {children}
    </div>
  );
}

function BlockedSystems() {
  const t = useT();
  const { data: systems, isError } = useBlockableSystems();
  const block = useBlockSystem();
  const { confirm, ConfirmDialog } = useConfirm();

  const change = async (one: { toolKey: string; label: string }, blocked: boolean) => {
    if (
      blocked &&
      !(await confirm({
        title: t(`Block ${one.label}?`, `${one.label} sperren?`),
        description: t(
          "Nobody can use their own logins to it any more, and Oscar does not use it at all. Agents go on with the organisation's login.",
          "Niemand kann mehr eigene Logins dafür nutzen, und Oscar nutzt es gar nicht mehr. Agenten arbeiten mit dem Login der Organisation weiter.",
        ),
        body: (
          <>
            <p>
              {t(
                "Until you open it again, people also no longer see Oscar's earlier answers and notes from it. Answers that drew on several systems and a second connection of the same capa are hidden too.",
                "Bis du es wieder öffnest, sehen Personen auch Oscars frühere Antworten und Notizen daraus nicht mehr. Das gilt auch für Antworten aus mehreren Systemen und für eine zweite Verbindung derselben Capa.",
              )}
            </p>
            <p>
              {t(
                "What Oscar told from the company overview, or from a person's own mails, appointments and chats, stays in their chat.",
                "Was Oscar aus der Firmenübersicht oder aus eigenen Mails, Terminen und Chats einer Person erzählt hat, bleibt in ihrem Chat.",
              )}
            </p>
          </>
        ),
        bodyDescribes: true,
        confirmLabel: t("Block", "Sperren"),
        cancelLabel: t("Cancel", "Abbrechen"),
      }))
    )
      return;
    block.mutate(
      { toolKey: one.toolKey, blocked },
      {
        onError: () =>
          toast.error(
            t(
              `Could not change ${one.label}. Nothing was changed.`,
              `${one.label} konnte nicht geändert werden. Es bleibt, wie es war.`,
            ),
          ),
      },
    );
  };

  return (
    <Part title={t("Blocked systems", "Gesperrte Systeme")}>
      <p className={`mt-1 ${SMALL}`}>
        {t(
          "A blocked system is open to nobody's own login, and not to Oscar.",
          "Ein gesperrtes System ist für keinen eigenen Login offen, und für Oscar nicht.",
        )}
      </p>
      {isError ? (
        <NotLoaded>
          {t("The systems could not be loaded.", "Die Systeme konnten nicht geladen werden.")}
        </NotLoaded>
      ) : !systems ? (
        <p className="mt-2 text-xs text-muted-foreground">{t("Loading…", "Wird geladen…")}</p>
      ) : systems.length === 0 ? (
        <p className="mt-2 text-xs text-muted-foreground">
          {t("No system is connected yet.", "Noch ist kein System verbunden.")}
        </p>
      ) : (
        <ul className="mt-2 divide-y divide-border">
          {systems.map((one) => (
            <li key={one.toolKey} className="flex items-center justify-between gap-3 py-2">
              <span className="min-w-0 break-words text-sm">
                {one.label}
                {!one.blocked && !!one.blockedBy?.length && (
                  <span className={`block ${SMALL}`}>
                    {t(
                      `Blocked by the entry “${one.blockedBy.join(", ")}”, as it is the same system. Switch the block off there.`,
                      `Durch den Eintrag „${one.blockedBy.join(", ")}“ gesperrt, da es dasselbe System ist. Hebe die Sperre dort auf.`,
                    )}
                  </span>
                )}
              </span>
              <Switch
                checked={one.blocked}
                disabled={block.isPending}
                onCheckedChange={(blocked) => void change(one, blocked)}
                aria-label={t(`Block ${one.label}`, `${one.label} sperren`)}
              />
            </li>
          ))}
        </ul>
      )}
      {ConfirmDialog}
    </Part>
  );
}

/** What arrives on each messenger. Shown, not set: the one switch is in the capa's setup. */
function Messengers() {
  const t = useT();
  const { data: channels, isError } = useAvailableChannels();
  const title = t("Oscar on messengers", "Oscar auf Messengern");
  if (isError)
    return (
      <Part title={title}>
        <NotLoaded>
          {t("The messengers could not be loaded.", "Die Messenger konnten nicht geladen werden.")}
        </NotLoaded>
      </Part>
    );
  if (!channels || channels.length === 0) return null;
  return (
    <Part title={title}>
      <ul className="mt-2 divide-y divide-border">
        {channels.map((one) => (
          <li
            key={one.id}
            className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1 py-2"
          >
            <span className="text-sm">{one.label}</span>
            <span className={SMALL}>
              {one.carriesContent
                ? t(
                    "Sends text, up to the level set in its setup",
                    "Schickt Text, bis zu der Stufe in seiner Einrichtung",
                  )
                : t(
                    "Sends only a hint that something waits",
                    "Schickt nur einen Hinweis, dass etwas wartet",
                  )}
            </span>
          </li>
        ))}
      </ul>
      <Link to="/capas" className="text-xs underline">
        {t("Change it in the setup of a messenger", "In der Einrichtung eines Messengers ändern")}
      </Link>
    </Part>
  );
}

/** Who decides in every department only because they once linked a messenger (before 0.92.0).
 *  Linking gives no right any more; what it gave stays until it is taken back. */
export function DecideByLinking() {
  const t = useT();
  const may = useMay();
  const { data, isError } = useAssignees(may("member:view"));
  const save = useCreateMember();
  const { confirm, ConfirmDialog } = useConfirm();
  const members = Array.isArray(data?.items) ? data.items : [];
  const holders = members.filter((one) => one.allDepartmentsByLinking);
  const cut = (data?.totalCount ?? 0) > members.length;
  if (holders.length === 0 && !cut && !isError) return null;

  const takeBack = async (subject: string, name: string) => {
    const sure = await confirm({
      title: t(`Take it back from ${name}?`, `${name} das Recht entziehen?`),
      description: t(
        "They then see and decide only what their role and their departments give them, on the web and on a messenger. The link itself stays.",
        "Die Person sieht und entscheidet dann nur noch, was ihre Rolle und ihre Abteilungen erlauben, im Web und im Messenger. Die Verknüpfung selbst bleibt.",
      ),
      confirmLabel: t("Take back", "Entziehen"),
      cancelLabel: t("Cancel", "Abbrechen"),
    });
    if (!sure) return;
    save.mutate(
      { subject, allDepartments: false },
      {
        onError: () =>
          toast.error(
            t(
              `Could not take it back from ${name}.`,
              `${name} behält das Recht: Fehler beim Entziehen.`,
            ),
          ),
      },
    );
  };

  return (
    <Part
      title={t(
        "Decide in every department since linking a messenger",
        "Entscheiden seit dem Verknüpfen eines Messengers in jeder Abteilung",
      )}
    >
      <p className={`mt-1 ${SMALL}`}>
        {holders.length > 0
          ? t(
              "Before version 0.92.0, linking a messenger gave this right. It no longer does, but these people still have it.",
              "Vor Version 0.92.0 gab das Verknüpfen eines Messengers dieses Recht. Das ist vorbei, doch diese Personen haben es noch.",
            )
          : t(
              "Before version 0.92.0, linking a messenger gave this right. It no longer does, but whoever got it still has it.",
              "Vor Version 0.92.0 gab das Verknüpfen eines Messengers dieses Recht. Das ist vorbei, doch wer es bekam, hat es noch.",
            )}
        {cut &&
          ` ${t(
            `Only the first ${ASSIGNEE_LIMIT} users were looked at.`,
            `Nur die ersten ${ASSIGNEE_LIMIT} Benutzer wurden durchgesehen.`,
          )}`}
        {cut &&
          holders.length === 0 &&
          ` ${t("None of them has it.", "Von ihnen hat es niemand.")}`}
      </p>
      {isError && (
        <NotLoaded>
          {t("The users could not be loaded.", "Die Benutzer konnten nicht geladen werden.")}
        </NotLoaded>
      )}
      {holders.length > 0 && (
        <ul className="mt-2 divide-y divide-border">
          {holders.map((one) => {
            const name = one.displayName || one.email || one.subject;
            return (
              <li key={one.id} className="flex items-center justify-between gap-3 py-2">
                <span className="min-w-0 break-words text-sm">{name}</span>
                {may("member:manage") && (
                  <button
                    type="button"
                    disabled={save.isPending}
                    onClick={() => void takeBack(one.subject, name)}
                    aria-label={t(`Take back from ${name}`, `${name} entziehen`)}
                    className="shrink-0 rounded-md border border-border px-2 py-1 text-xs transition hover:bg-muted disabled:opacity-50"
                  >
                    {t("Take back", "Entziehen")}
                  </button>
                )}
              </li>
            );
          })}
        </ul>
      )}
      {ConfirmDialog}
    </Part>
  );
}

export function CopilotAdminSettings() {
  const may = useMay();
  if (!may("settings:manage")) return null;
  return (
    <>
      <BlockedSystems />
      {(may("channel:view") || may("copilot:use")) && <Messengers />}
      <DecideByLinking />
    </>
  );
}

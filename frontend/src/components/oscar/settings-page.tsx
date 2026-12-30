import { Link } from "@tanstack/react-router";
import { type ReactNode, useId } from "react";
import { Panel } from "@/components/app-shell";
import { CopilotPersonaHeader } from "@/components/copilot-persona";
import { MessengerChoice } from "@/components/oscar/channel-choice";
import { buttonVariants } from "@/components/ui/button";
import { hintOnlyText } from "@/lib/channel-text";
import { connectionStateOf, useIntegrations, useMyConnections } from "@/lib/connections";
import { useGovernance, useMay } from "@/lib/governance-hooks";
import { useAvailableChannels, useOwnChannelLinks } from "@/lib/hooks";
import { useCopilotNotes, useCopilotProfile } from "@/lib/hooks-copilot";
import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";

const LINK =
  "font-medium text-primary underline-offset-2 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring";
const SMALL = "text-xs text-muted-foreground";

/** What Oscar may do NOW. The one place that says it to a person: whoever changes his rights
 *  (`oc8.connections.direct_access`) changes it here. */
function whatHeMayDo(t: ReturnType<typeof useT>): string[] {
  return [
    t(
      "Oscar reads and prepares on his own. He sends and changes something only with your yes.",
      "Oscar liest und bereitet von sich aus vor. Er sendet und ändert nur mit deinem Ja.",
    ),
    t(
      "In a follow-up he only reads in your systems.",
      "In einer Wiedervorlage liest er in deinen Systemen nur.",
    ),
  ];
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  const id = useId();
  return (
    <Panel className="p-5">
      <section aria-labelledby={id}>
        <h2 id={id} className="text-sm font-semibold text-foreground">
          {title}
        </h2>
        <div className="mt-3 space-y-3 text-sm">{children}</div>
      </section>
    </Panel>
  );
}

function NotLoaded() {
  const t = useT();
  return (
    <p role="alert" className={SMALL}>
      {t(
        "This could not be loaded. Reload the page to try again.",
        "Das konnte nicht geladen werden. Lade die Seite neu, um es noch einmal zu versuchen.",
      )}
    </p>
  );
}

function Loading() {
  const t = useT();
  return <p className={SMALL}>{t("Loading…", "Wird geladen…")}</p>;
}

/** The systems he reaches with the person's own logins. */
function Systems() {
  const t = useT();
  const integrations = useIntegrations();
  const mine = useMyConnections();
  const connected = (integrations.data ?? [])
    .map((one) => ({ ...one, state: connectionStateOf(one, mine.data ?? []).state }))
    .filter((one) => one.state === "connected" || one.state === "needs_reauth");
  return (
    <Section title={t("Your systems", "Deine Systeme")}>
      {integrations.isError || mine.isError ? (
        <NotLoaded />
      ) : !integrations.data || !mine.data ? (
        <Loading />
      ) : connected.length === 0 ? (
        <p className={SMALL}>
          {t(
            "You have connected no login of your own yet. With one, Oscar can read there for you.",
            "Du hast noch keinen eigenen Login verbunden. Mit einem kann Oscar dort für dich lesen.",
          )}
        </p>
      ) : (
        <ul className="divide-y divide-border">
          {connected.map((one) => (
            <li
              key={one.name}
              className="flex flex-wrap items-center justify-between gap-x-4 gap-y-1 py-2"
            >
              <span className="min-w-0 break-words font-medium">{one.label}</span>
              {one.blocked ? (
                <span className={SMALL}>
                  {t(
                    "Blocked by your administrators: Oscar does not use it.",
                    "Von der Administration gesperrt: Oscar nutzt es nicht.",
                  )}
                </span>
              ) : one.state === "needs_reauth" ? (
                <Link
                  to="/connections"
                  search={{ connect: one.name }}
                  className={cn(LINK, "text-xs")}
                >
                  {t(`Connect ${one.label} again`, `${one.label} erneut verbinden`)}
                </Link>
              ) : (
                <span className={SMALL}>{t("Connected", "Verbunden")}</span>
              )}
            </li>
          ))}
        </ul>
      )}
      <Link
        to="/connections"
        className={cn(buttonVariants({ variant: "outline", size: "sm" }), "no-underline")}
      >
        {t("Connect", "Verbinden")}
      </Link>
    </Section>
  );
}

function ReportBy() {
  const t = useT();
  const links = useOwnChannelLinks();
  const { data: channels, isError: unknownChannels } = useAvailableChannels();
  const { data: profile } = useCopilotProfile();
  const to = links.data?.find((link) => link.receives);
  const hintOnly = channels?.find((one) => one.id === to?.channel)?.carriesContent === false;
  return (
    <Section title={t("Report by", "Melden über")}>
      {links.isError ? (
        <NotLoaded />
      ) : !links.data ? (
        <Loading />
      ) : (
        <>
          <MessengerChoice always />
          {links.data.length === 0 && (
            <p className={SMALL}>
              {t(
                "You have no messenger linked. What Oscar has for you waits in oc8.",
                "Du hast keinen Messenger verknüpft. Was Oscar für dich hat, wartet in oc8.",
              )}
            </p>
          )}
          {links.data.length > 0 && (
            <p className={SMALL}>
              {to
                ? t(
                    `Your notices and approvals arrive on ${to.label} now.`,
                    `Deine Benachrichtigungen und Freigaben kommen gerade über ${to.label} an.`,
                  )
                : t(
                    "Nothing arrives on a messenger at the moment: none of your links can be used.",
                    "Gerade kommt nichts über einen Messenger an: Keine deiner Verknüpfungen ist nutzbar.",
                  )}
            </p>
          )}
          {to && unknownChannels && (
            <p role="alert" className={SMALL}>
              {t(
                "Whether text or only a hint arrives there could not be loaded.",
                "Ob dort Text oder nur ein Hinweis ankommt, konnte nicht geladen werden.",
              )}
            </p>
          )}
          {to && hintOnly && (
            <p className={SMALL}>
              {hintOnlyText(t)}{" "}
              {t(
                "An administrator decides that in the messenger's setup.",
                "Das legt die Administration in der Einrichtung des Messengers fest.",
              )}
            </p>
          )}
        </>
      )}
      {profile && (
        <p>
          <Link to="/profile" className={cn(LINK, "text-xs")}>
            {t("Link or remove a messenger", "Messenger verknüpfen oder entfernen")}
          </Link>
        </p>
      )}
    </Section>
  );
}

function Notes() {
  const t = useT();
  const { data, isError } = useCopilotNotes();
  const over = (end?: string | null) => !!end && new Date(end).getTime() <= Date.now();
  // Those that hold now. One from a blocked system is kept and counts, though its text is not
  // shown and Oscar is not given it until the block ends.
  const used =
    data?.filter((one) => one.status !== "pending" && !one.archived && !over(one.expiresAt))
      .length ?? 0;
  const waiting = data?.filter((one) => one.status === "pending").length ?? 0;
  return (
    <Section title={t("What Oscar remembers", "Was Oscar sich merkt")}>
      {isError ? (
        <NotLoaded />
      ) : !data ? (
        <Loading />
      ) : (
        <>
          <p>
            <Link to="/oscar" search={{ work: "notes" }} className={LINK}>
              {used === 0
                ? t("Open your notes", "Deine Notizen öffnen")
                : used === 1
                  ? t("See 1 note", "1 Notiz ansehen")
                  : t(`See ${used} notes`, `${used} Notizen ansehen`)}
            </Link>
          </p>
          {waiting > 0 && (
            <p className={SMALL}>
              {waiting === 1
                ? t("1 proposal waits for you.", "1 Vorschlag wartet auf dich.")
                : t(`${waiting} proposals wait for you.`, `${waiting} Vorschläge warten auf dich.`)}
            </p>
          )}
        </>
      )}
    </Section>
  );
}

/** Oscar's own page: what an agent's settings are for an agent. Only what works today is on
 *  it, and only what is the caller's own. */
export function OscarSettingsPage() {
  const t = useT();
  const may = useMay();
  const { data: governance, isError } = useGovernance();
  if (!governance) return isError ? <NotLoaded /> : null;
  if (!may("copilot:use")) {
    return (
      <Panel className="p-6 text-sm text-muted-foreground">
        {t(
          "Your role does not include talking to Oscar. Ask your administrator for access.",
          "Deine Rolle enthält Oscar nicht. Bitte deine Administration um Zugriff.",
        )}
      </Panel>
    );
  }
  return <Page mayConnect={may("connection:own")} />;
}

function Page({ mayConnect }: { mayConnect: boolean }) {
  const t = useT();
  const { data: profile, isError } = useCopilotProfile();
  return (
    <div className="mx-auto w-full max-w-3xl space-y-4">
      <Panel className="space-y-4 p-5">
        <CopilotPersonaHeader variant="page" />
        <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
          <Link
            to="/oscar"
            search={{}}
            className={cn(buttonVariants({ size: "sm" }), "no-underline")}
          >
            {t("Open the conversation", "Gespräch öffnen")}
          </Link>
          <p className={cn(SMALL, "min-w-0 flex-1 basis-60")}>
            {t(
              "Your one lasting conversation with Oscar, here and on your messenger. A pause stops what he is doing and his follow-ups; you can still write to him.",
              "Dein dauerhaftes Gespräch mit Oscar, hier und auf deinem Messenger. Eine Pause stoppt, woran er gerade arbeitet, und seine Wiedervorlagen; schreiben kannst du ihm weiter.",
            )}
          </p>
        </div>
      </Panel>
      {mayConnect && <Systems />}
      <ReportBy />
      <Section title={t("What Oscar may do", "Was Oscar darf")}>
        {whatHeMayDo(t).map((line) => (
          <p key={line}>{line}</p>
        ))}
      </Section>
      <Notes />
      <Section title={t("Time zone", "Zeitzone")}>
        {isError ? (
          <NotLoaded />
        ) : !profile ? (
          <Loading />
        ) : (
          <>
            <p>
              {profile.timezone ??
                t("As yet your organisation's", "Bisher die deiner Organisation")}
            </p>
            <p className={SMALL}>
              {t(
                "Taken from the browser you opened oc8 in last. Oscar goes by it for times and days.",
                "Vom Browser übernommen, in dem du oc8 zuletzt geöffnet hast. Danach richtet sich Oscar bei Uhrzeiten und Tagen.",
              )}
            </p>
          </>
        )}
      </Section>
    </div>
  );
}

// The Copilot's template suggestion (agents as templates, design "Copilot"):
// up to three catalog items that fit what the person described, the first
// one shown. "Yes" opens the hire dialog with it picked, so department,
// logins, triggers and the copy run through the one wizard with the clicking
// person's own access; a capa template not installed yet is installed first
// (or an admin asked); "No" lets the Copilot carry on from scratch.
import { Link } from "@tanstack/react-router";
import { LayoutTemplate } from "lucide-react";
import { useState } from "react";

import { AgentAvatar } from "@/components/agent-avatar";
import { NewAgentDialog, type InitialTemplate } from "@/components/new-agent-dialog";
import { Button } from "@/components/ui/button";
import {
  droppedNote,
  useInstallTemplateCapa,
  type TemplateCandidate,
} from "@/lib/hooks-agent-templates";
import { useT } from "@/lib/i18n";
import type { Translate } from "@/lib/tool-labels";
import { cn } from "@/lib/utils";

function sourceText(c: TemplateCandidate, t: Translate): string {
  if (c.kind === "capa_installed" || c.kind === "capa_available") return t("Capa", "Capa");
  if (c.kind === "agent_shared")
    return c.sharedBy
      ? t(`Shared by ${c.sharedBy}`, `Geteilt von ${c.sharedBy}`)
      : t("Shared", "Geteilt");
  return t("Agent", "Agent");
}

export function TemplateSuggestionCard({
  candidates,
  readOnly = false,
  onSend,
}: {
  candidates: TemplateCandidate[];
  readOnly?: boolean;
  /** Sends a message to the Copilot (the conversation's `sendText`). */
  onSend: (text: string) => void;
}) {
  const t = useT();
  const install = useInstallTemplateCapa();
  const [index, setIndex] = useState(0);
  const [dialogFor, setDialogFor] = useState<InitialTemplate | null>(null);
  const [hired, setHired] = useState<{ id: string; name: string } | null>(null);
  const [installFailed, setInstallFailed] = useState(false);
  const shown = candidates[Math.min(index, candidates.length - 1)];
  if (!shown) return null;

  const notInstalled = shown.kind === "capa_available";
  const systems = Array.isArray(shown.systems) ? shown.systems : [];
  const dropped = droppedNote(
    { knowledge: shown.knowledgeDropped ?? 0, skills: shown.skillsDropped ?? 0 },
    t,
  );
  const actions = !readOnly && !hired;

  async function installAndUse() {
    setInstallFailed(false);
    try {
      const { capaId } = await install.mutateAsync(shown.id);
      setDialogFor({ kind: "capa_installed", id: capaId });
    } catch {
      setInstallFailed(true);
    }
  }

  return (
    <section
      className="space-y-3 rounded-lg border border-border bg-card p-4"
      aria-label={t("Suggested template", "Vorgeschlagene Vorlage")}
    >
      <div className="flex items-center justify-between gap-2">
        <span className="inline-flex items-center gap-2 text-micro">
          <LayoutTemplate className="size-4 text-primary" aria-hidden />
          {t("A template that fits", "Eine passende Vorlage")}
        </span>
        <span className="rounded-full border border-border px-2 py-0.5 text-micro">
          {sourceText(shown, t)}
        </span>
      </div>
      <div className="flex items-start gap-3">
        <AgentAvatar
          seed={shown.avatarSeed || shown.label}
          size={40}
          background="squircle"
          ariaHidden
        />
        <div className="min-w-0">
          <h3 className="text-base font-semibold">{shown.label}</h3>
          {shown.roleTitle && <p className="text-xs text-muted-foreground">{shown.roleTitle}</p>}
        </div>
      </div>
      {shown.summary && <p className="line-clamp-3 text-sm">{shown.summary}</p>}
      {(systems.length > 0 || shown.hasTriggers) && (
        <dl className="grid grid-cols-1 gap-x-3 gap-y-1 text-sm sm:grid-cols-[minmax(0,10rem)_1fr]">
          {systems.length > 0 && (
            <div className="contents">
              <dt className="text-micro sm:pt-0.5">{t("Connected systems", "Systeme")}</dt>
              <dd className="min-w-0">{systems.join(", ")}</dd>
            </div>
          )}
          {shown.hasTriggers && (
            <div className="contents">
              <dt className="text-micro sm:pt-0.5">{t("When it works", "Wann er arbeitet")}</dt>
              <dd className="min-w-0">{t("With triggers", "Mit Auslösern")}</dd>
            </div>
          )}
        </dl>
      )}
      {dropped && <p className="text-xs text-muted-foreground">{dropped}</p>}
      {notInstalled && !shown.canInstall && (
        <p className="text-xs text-muted-foreground">
          {t(
            "An admin has to install this template.",
            "Diese Vorlage muss ein Admin installieren.",
          )}
        </p>
      )}
      {candidates.length > 1 && !hired && (
        <div className="flex flex-wrap items-center gap-2 text-xs">
          <span className="text-micro">{t("Also fits", "Passt auch")}</span>
          {candidates.map((c, i) =>
            i === index ? null : (
              <button
                key={`${c.kind}:${c.id}`}
                type="button"
                onClick={() => {
                  setIndex(i);
                  setInstallFailed(false);
                }}
                className={cn(
                  "rounded-md border border-border px-2 py-1 font-medium",
                  "text-muted-foreground transition hover:text-foreground",
                )}
              >
                {c.label}
              </button>
            ),
          )}
        </div>
      )}
      {hired && (
        <Link
          to="/agents/$id"
          params={{ id: hired.id }}
          className="text-sm text-primary underline-offset-2 hover:underline"
        >
          {t(`Created: ${hired.name}`, `Angelegt: ${hired.name}`)}
        </Link>
      )}
      {installFailed && (
        <p role="alert" className="text-xs text-status-error">
          {t("Could not install the template", "Die Vorlage konnte nicht installiert werden")}
        </p>
      )}
      {actions && (
        <div className="flex flex-wrap gap-2">
          {!notInstalled ? (
            <Button onClick={() => setDialogFor({ kind: shown.kind, id: shown.id })}>
              {t("Yes, use as template", "Ja, als Vorlage nutzen")}
            </Button>
          ) : shown.canInstall ? (
            <Button disabled={install.isPending} onClick={() => void installAndUse()}>
              {t("Install and use as template", "Installieren und als Vorlage nutzen")}
            </Button>
          ) : (
            <Button
              onClick={() =>
                onSend(
                  t(
                    `I'd like to use the template ${shown.label}, but an admin has to install it.`,
                    `Ich möchte die Vorlage ${shown.label} nutzen, sie muss aber ein Admin installieren.`,
                  ),
                )
              }
            >
              {t("Ask an admin", "Admin fragen")}
            </Button>
          )}
          <Button
            variant="outline"
            onClick={() =>
              onSend(t("No, let's start from scratch.", "Nein, lass uns von vorn anfangen."))
            }
          >
            {t("No, start from scratch", "Nein, von vorn anfangen")}
          </Button>
        </div>
      )}
      <NewAgentDialog
        open={!!dialogFor}
        onOpenChange={(open) => !open && setDialogFor(null)}
        initialTemplate={dialogFor ?? undefined}
        onHired={(agent) => {
          setDialogFor(null);
          setHired(agent);
          onSend(
            t(
              `I created ${agent.name} from the template.`,
              `Ich habe ${agent.name} aus der Vorlage angelegt.`,
            ),
          );
        }}
      />
    </section>
  );
}

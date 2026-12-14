// When a setting on the agent page takes effect (agent control design §4).
//
// The agent page mixes two kinds of settings and used to give no hint which
// is which: some apply at once (the name, triggers, skills, ...), others are
// part of the working copy and only reach a run once a version is published
// (instructions, model, tools, rules, ...). Each panel says so with one of
// these badges. Skills and knowledge apply at once but are also recorded in
// the next published version, so a rollback brings them back.
import { CircleDot, Rocket } from "lucide-react";
import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";

export type ApplyWhen = "now" | "publish" | "recorded";

export function ApplyBadge({ when, className }: { when: ApplyWhen; className?: string }) {
  const t = useT();
  const text =
    when === "publish"
      ? t("Takes effect when published", "Wird beim Veröffentlichen aktiv")
      : when === "recorded"
        ? t(
            "Takes effect now · recorded with the next version",
            "Wirkt sofort · wird mit der nächsten Version festgehalten",
          )
        : t("Takes effect now", "Wirkt sofort");
  const Icon = when === "publish" ? Rocket : CircleDot;
  return (
    <span
      data-testid="apply-badge"
      className={cn(
        "inline-flex w-fit items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] font-medium",
        when === "publish"
          ? "border-[color:var(--status-warning)]/40 bg-[color:var(--status-warning)]/10 text-[color:var(--status-warning)]"
          : "border-border bg-background/40 text-muted-foreground",
        className,
      )}
    >
      <Icon className="h-3 w-3 shrink-0" aria-hidden />
      {text}
    </span>
  );
}

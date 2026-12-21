// Where one tool call's time went, on one quiet line inside its Details. The
// phases add up to the call's duration; nothing of the call's arguments,
// environment or result is in them.
import { formatMs } from "@/lib/format";
import { useT } from "@/lib/i18n";
import type { ToolPhases } from "@/lib/run-steps";

export function ToolPhaseLine({ phases }: { phases: ToolPhases | null }) {
  const t = useT();
  if (!phases) return null;
  const use =
    phases.sessionUse === "reused"
      ? t("reused", "wiederverwendet")
      : phases.sessionUse === "opened"
        ? t("newly opened", "neu geöffnet")
        : phases.sessionUse === "waited"
          ? t("waited", "gewartet")
          : null;
  const parts = [
    t(`Prepare ${formatMs(phases.prepare)}`, `Vorbereiten ${formatMs(phases.prepare)}`),
    t(`Checks ${formatMs(phases.guards)}`, `Prüfungen ${formatMs(phases.guards)}`),
    t(`Access ${formatMs(phases.access)}`, `Zugang ${formatMs(phases.access)}`),
    t(`Session ${formatMs(phases.session)}`, `Sitzung ${formatMs(phases.session)}`) +
      (use ? ` (${use})` : ""),
    t(`Call ${formatMs(phases.call)}`, `Aufruf ${formatMs(phases.call)}`),
    t(`After ${formatMs(phases.after)}`, `Nachbereitung ${formatMs(phases.after)}`),
  ];
  const retries = phases.retries ?? 0;
  if (retries === 1) parts.push(t("1 retry", "1 Wiederholung"));
  else if (retries > 1) parts.push(t(`${retries} retries`, `${retries} Wiederholungen`));
  if (phases.throttled) parts.push(t("throttled", "gedrosselt"));
  return <p className="text-muted-foreground">{parts.join(" · ")}</p>;
}

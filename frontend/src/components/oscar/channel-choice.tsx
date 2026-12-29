import { toast } from "sonner";
import { useCan } from "@/lib/governance-hooks";
import { useOwnChannelLinks } from "@/lib/hooks";
import { useCopilotProfile, useUpdateCopilotProfile } from "@/lib/hooks-copilot";
import { useT } from "@/lib/i18n";

/** Of a messenger that is not cleared for content (`carriesContent`). */
export function hintOnlyText(t: ReturnType<typeof useT>): string {
  return t(
    "Only a hint is sent there that something waits; the content stays in oc8.",
    "Dorthin geht nur der Hinweis, dass etwas wartet; der Inhalt bleibt in oc8.",
  );
}

/** Which of several linked messengers gets a person's notices and approvals. Not there while
 *  there is nothing to choose, unless `always`. */
export function MessengerChoice({ label, always = false }: { label?: string; always?: boolean }) {
  const t = useT();
  const mayLink = useCan()("copilot:use");
  const { data: links } = useOwnChannelLinks(mayLink);
  const { data: profile } = useCopilotProfile(mayLink);
  const save = useUpdateCopilotProfile();
  if (!mayLink || !profile || !Array.isArray(links)) return null;
  const chosen = profile.channel ?? "";
  const linked = new Map(links.map((link) => [link.channel, link.label]));
  if (linked.size < 2 && !chosen && !(always && linked.size > 0)) return null;
  const gone = profile.channelLabel || chosen;
  return (
    <label className="flex flex-wrap items-center justify-between gap-x-4 gap-y-1 text-sm text-foreground">
      {label ??
        t("Messenger for notices and approvals", "Messenger für Benachrichtigungen und Freigaben")}
      <select
        value={chosen}
        disabled={save.isPending}
        onChange={(e) =>
          save.mutate(
            { channel: e.target.value || null },
            {
              onError: () =>
                toast.error(
                  t(
                    "Could not save your notification settings",
                    "Deine Benachrichtigungseinstellungen konnten nicht gespeichert werden",
                  ),
                ),
            },
          )
        }
        className="max-w-full rounded-md border border-border bg-panel px-2 py-1 text-xs"
      >
        <option value="">{t("The one I used last", "Der zuletzt benutzte")}</option>
        {[...linked].map(([channel, name]) => (
          <option key={channel} value={channel}>
            {name}
          </option>
        ))}
        {chosen && !linked.has(chosen) && (
          <option value={chosen}>
            {t(`${gone} (no longer linked)`, `${gone} (nicht mehr verknüpft)`)}
          </option>
        )}
      </select>
    </label>
  );
}

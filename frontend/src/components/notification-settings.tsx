import { toast } from "sonner";

import { MessengerChoice } from "@/components/oscar/channel-choice";
import { Switch } from "@/components/ui/switch";
import { useT } from "@/lib/i18n";
import {
  NOTIFICATION_KINDS,
  type NotificationKind,
  type NotificationSetting,
  useNotificationSettings,
  useSaveNotificationSettings,
} from "@/lib/notifications-api";

export function NotificationSettings() {
  const t = useT();
  const { data } = useNotificationSettings();
  const save = useSaveNotificationSettings();

  const labels: Record<NotificationKind, string> = {
    "approval.created": t("New approvals", "Neue Freigaben"),
    "clarification.created": t("Questions for you", "Rückfragen an dich"),
    "board.available": t("New dashboards", "Neue Dashboards"),
    "run.failed": t("Failed agents", "Fehlgeschlagene Agents"),
    "approval.decided": t("Decided approvals", "Entschiedene Freigaben"),
    "agent.message": t("Messages from your agents", "Nachrichten deiner Agents"),
    "batch.finished": t("Finished batches", "Beendete Batches"),
    "flow.finished": t("Finished flows", "Beendete Flows"),
    agent_learned: t("Agents that learned something", "Agents, die etwas gelernt haben"),
    agent_lesson_proposed: t(
      "Agents that want to learn something",
      "Agents, die etwas dazulernen möchten",
    ),
    agent_rule_suggested: t("A rule suggestion from approvals", "Ein Regelvorschlag aus Freigaben"),
    "trigger.paused": t("Paused flow triggers", "Pausierte Flow-Auslöser"),
    "data_rights.review": t("Data access of agents", "Datenzugriff von Agents"),
    "world.source_stopped": t(
      "Systems that are no longer read",
      "Systeme, die nicht mehr gelesen werden",
    ),
    "world.own_stopped": t(
      "Your own accounts that are no longer read",
      "Eigene Konten, die nicht mehr gelesen werden",
    ),
    "directory.changed_over": t(
      "Changes of the list in “Who's who”",
      "Wechsel der Liste in „Wer ist wer“",
    ),
    "world.watch": t("News at your watches", "Neues bei deinen Beobachtungen"),
    "messenger.link_ended": t(
      "Your messenger is no longer linked",
      "Dein Messenger ist nicht mehr verknüpft",
    ),
  };

  const current = (kind: NotificationKind): NotificationSetting =>
    (Array.isArray(data) ? data : []).find((s) => s.kind === kind) ?? {
      kind,
      pushEnabled: true,
      messengerEnabled: true,
    };

  const change = (
    kind: NotificationKind,
    field: "pushEnabled" | "messengerEnabled",
    value: boolean,
  ) => {
    save.mutate(
      NOTIFICATION_KINDS.map((k) => (k === kind ? { ...current(k), [field]: value } : current(k))),
      {
        onError: () =>
          toast.error(
            t(
              "Could not save your notification settings",
              "Deine Benachrichtigungseinstellungen konnten nicht gespeichert werden",
            ),
          ),
      },
    );
  };

  return (
    <div className="space-y-2">
      <MessengerChoice />
      {NOTIFICATION_KINDS.map((kind) => {
        const s = current(kind);
        return (
          <div key={kind} className="flex flex-wrap items-center justify-between gap-x-4 gap-y-1">
            <div className="text-sm text-foreground">
              {labels[kind]}
              {kind === "world.watch" && (
                // Who may no longer see the overview has it in no menu, and may still end them,
                // and take back what they shared.
                <a
                  href="/overview"
                  className="ml-2 text-xs text-muted-foreground underline underline-offset-2 transition hover:text-foreground"
                >
                  {t(
                    "To my watches and what I have shared",
                    "Zu meinen Beobachtungen und dem, was ich geteilt habe",
                  )}
                </a>
              )}
            </div>
            <div className="flex items-center gap-4 text-xs text-muted-foreground">
              <label className="flex items-center gap-1.5">
                {t("Push", "Push")}
                <Switch
                  aria-label={`${labels[kind]}: Push`}
                  checked={s.pushEnabled}
                  disabled={!data || save.isPending}
                  onCheckedChange={(v) => change(kind, "pushEnabled", v)}
                />
              </label>
              <label className="flex items-center gap-1.5">
                {t("Messenger", "Messenger")}
                <Switch
                  aria-label={`${labels[kind]}: Messenger`}
                  checked={s.messengerEnabled}
                  disabled={!data || save.isPending}
                  onCheckedChange={(v) => change(kind, "messengerEnabled", v)}
                />
              </label>
            </div>
          </div>
        );
      })}
    </div>
  );
}

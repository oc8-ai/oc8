// Whether people write through a webhook (`Trigger.carries_messages`). Off,
// its runs count as automatic work, which data rights do not limit.
import { fill } from "@/components/connections/texts";
import { Warning } from "@/components/data-rights/states";
import { Switch } from "@/components/ui/switch";
import { useAuth } from "@/lib/hooks";
import { useT } from "@/lib/i18n";

export function WebhookMessagesSwitch({
  checked,
  disabled,
  trigger,
  onChange,
}: {
  checked: boolean;
  disabled?: boolean;
  /** The webhook, once there is one: whoever changes the switch takes it over. */
  trigger?: {
    createdByMemberId: string | null;
    createdByName: string | null;
    actsForCreator: boolean;
  };
  onChange: (on: boolean) => void;
}) {
  const t = useT();
  const { data: me } = useAuth();
  const label = t(
    "Messages from people arrive through this webhook",
    "Über diesen Webhook kommen Nachrichten von Personen",
  );
  const without = t(
    "Without this, whoever writes there is not recognised as a person from outside, and the agent answers with everything it can reach.",
    "Ohne diesen Schalter wird, wer dort schreibt, nicht als Person von außen erkannt, und der Agent antwortet mit allem, was er erreicht.",
  );
  const changesHands = !!trigger && !!me?.memberId && me.memberId !== trigger.createdByMemberId;
  return (
    <div className="space-y-1">
      <label className="inline-flex items-center gap-2 text-[11px] text-muted-foreground">
        <Switch
          checked={checked}
          disabled={disabled}
          aria-label={label}
          onCheckedChange={onChange}
        />
        {label}
      </label>
      {/* Always there: switching it off is what widens the answers. */}
      {checked ? (
        <>
          <p className="text-[11px] text-muted-foreground">
            {t(
              "Whoever writes there only gets what is released to people from outside. While a decision about the agent is still open, that applies only afterwards.",
              "Wer dort schreibt, bekommt nur, was für Personen von außen freigegeben ist. Steht für den Agenten noch eine Entscheidung aus, gilt das erst danach.",
            )}
          </p>
          <p className="text-[11px] text-muted-foreground">{without}</p>
        </>
      ) : (
        <Warning>{without}</Warning>
      )}
      {changesHands && !disabled && (
        <p className="text-[11px] text-muted-foreground">
          {t(
            "If you change this switch, the webhook is yours afterwards.",
            "Änderst du diesen Schalter, gehört der Webhook danach dir.",
          )}
          {trigger.actsForCreator &&
            " " +
              fill(
                t(
                  "It then no longer uses the personal accounts of {name}.",
                  "Er nutzt dann nicht mehr die persönlichen Konten von {name}.",
                ),
                { name: trigger.createdByName || t("a former member", "ein ehemaliges Mitglied") },
              )}
        </p>
      )}
    </div>
  );
}

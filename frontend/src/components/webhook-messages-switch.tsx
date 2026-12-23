// Whether people write through a webhook (`Trigger.carries_messages`). Off,
// its runs count as automatic work, which data rights do not limit.
import { Warning } from "@/components/data-rights/states";
import { Switch } from "@/components/ui/switch";
import { useT } from "@/lib/i18n";

export function WebhookMessagesSwitch({
  checked,
  disabled,
  onChange,
}: {
  checked: boolean;
  disabled?: boolean;
  onChange: (on: boolean) => void;
}) {
  const t = useT();
  const label = t(
    "Messages from people arrive through this webhook",
    "Über diesen Webhook kommen Nachrichten von Personen",
  );
  const without = t(
    "Without this, whoever writes there is not recognised as a person from outside, and the agent answers with everything it can reach.",
    "Ohne diesen Schalter wird, wer dort schreibt, nicht als Person von außen erkannt, und der Agent antwortet mit allem, was er erreicht.",
  );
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
        <p className="text-[11px] text-muted-foreground">{without}</p>
      ) : (
        <Warning>{without}</Warning>
      )}
    </div>
  );
}

import { useT } from "@/lib/i18n";
import { useConnectionToolNames, type McpConnection } from "@/lib/hooks";
import { GuardrailPresetPicker, type GuardrailValue } from "@/components/guardrail-preset-picker";
import { GuardrailUsageLimits } from "@/components/guardrail-usage-limits";

// Renders inline, inside the table row `ToolGuardrailTable` expands into --
// no backdrop, no fixed positioning, no close button of its own. Editing a
// tool's limits this way keeps every other row in view. Used for the
// admin's personal-department frame; an agent's own limits are its rules.
export function ToolGuardrailEditorPanel({
  connection,
  value,
  onChange,
  onCancel,
  onSave,
  saving,
}: {
  connection: McpConnection | undefined;
  value: GuardrailValue;
  onChange: (next: GuardrailValue) => void;
  onCancel: () => void;
  onSave: () => void;
  saving: boolean;
}) {
  const t = useT();
  const toolNames = useConnectionToolNames(connection?.name ?? "");
  // `only` is a tool-name allowlist (same vocabulary as approval-action tags
  // -- see GuardrailPreset's own doc comment in guardrail-preset-picker.tsx),
  // so the same connection tool-name fetch doubles as suggestions for both.
  const toolCatalog = toolNames.data?.names ?? [];

  return (
    <div className="rounded-md border border-border/70 bg-background/20 p-4">
      <GuardrailPresetPicker
        presets={connection?.guardrailPresets ?? []}
        guardrailLibrary={connection?.guardrailLibrary ?? null}
        hasValueSpec={connection?.hasValueSpec ?? false}
        value={value}
        onChange={onChange}
        approvalSuggestions={toolCatalog}
        onlyOptions={toolCatalog}
      />

      <GuardrailUsageLimits value={value} onChange={onChange} toolCatalog={toolCatalog} />

      <div className="mt-5 flex gap-2">
        <button
          type="button"
          onClick={onSave}
          disabled={saving}
          className="flex-1 rounded-md bg-primary px-4 py-2 text-sm font-medium text-primary-foreground transition hover:brightness-110 disabled:opacity-60"
        >
          {saving ? t("Saving…", "Wird gespeichert…") : t("Save", "Speichern")}
        </button>
        <button
          type="button"
          onClick={onCancel}
          className="rounded-md border border-border px-4 py-2 text-sm font-medium text-muted-foreground transition hover:bg-accent hover:text-foreground"
        >
          {t("Cancel", "Abbrechen")}
        </button>
      </div>
    </div>
  );
}

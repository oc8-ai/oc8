// "Eigene Aktion anlegen": the person describes one specific action in their
// words ("Angebote bestätigen"), oc8 reads it as an own action (`own-action`:
// a draft, never saved) and shows what it understood, the one exact call it
// recognises -- the tool and every `argument = value` -- and its check.
// "Übernehmen" hands the own action and the state its row gets to the
// section, which saves both with the rules.
import { useState } from "react";
import { Loader2 } from "lucide-react";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { StateWord } from "@/components/guardrails/state-meta";
import { STATES } from "@/components/guardrails/state-words";
import { useLang, useT } from "@/lib/i18n";
import { codeWords, reasonWords } from "@/lib/guardrail-words";
import { setupError, useResolveOwnAction, type OwnActionDraft } from "@/lib/guardrails-api";
import type { ConnectionActions, OwnAction, State } from "@/lib/guardrail-rules";

const INPUT =
  "rounded-md border border-input bg-transparent px-2 py-1.5 text-sm shadow-sm outline-none focus:ring-1 focus:ring-ring";

export function OwnActionDialog({
  agentId,
  connections,
  open,
  onOpenChange,
  onAdd,
}: {
  agentId: string;
  connections: readonly ConnectionActions[];
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onAdd: (action: OwnAction, state: State) => void;
}) {
  const t = useT();
  const { lang } = useLang();
  const resolve = useResolveOwnAction(agentId);
  const [text, setText] = useState("");
  const [connection, setConnection] = useState(
    connections.length === 1 ? connections[0].connection : "",
  );
  const [state, setState] = useState<State>("approval");
  // undefined: nothing asked yet; null: not understood.
  const [draft, setDraft] = useState<OwnActionDraft | null | undefined>(undefined);
  const [error, setError] = useState<string | null>(null);

  const reset = () => {
    setText("");
    setDraft(undefined);
    setError(null);
    setState("approval");
    resolve.reset();
  };

  const ask = () => {
    if (!text.trim()) return;
    setError(null);
    setDraft(undefined);
    resolve.mutate(
      { text: text.trim(), connection: connection || undefined },
      {
        onSuccess: setDraft,
        onError: (e) => {
          const code = setupError(e)?.code;
          setError(
            (code ? codeWords(code, t) : null) ??
              t(
                "That did not work. Please try again.",
                "Das hat nicht geklappt. Bitte noch einmal.",
              ),
          );
        },
      },
    );
  };

  const conn = draft ? connections.find((c) => c.connection === draft.action.connection) : null;
  const toolLabel = draft
    ? (conn?.actions.find((a) => a.tool === draft.action.tool && !a.ownActionId)?.label ??
      draft.action.tool)
    : "";
  const check = draft?.check;
  const checkText = !check
    ? ""
    : check.check === "checkable"
      ? t("oc8 recognises this call", "oc8 erkennt diesen Aufruf")
      : (reasonWords(check.detail, t) ??
        (check.check === "pending"
          ? t("Still being checked", "Wird noch geprüft")
          : t("oc8 cannot check this", "oc8 kann das nicht prüfen")));
  const how =
    check?.check === "checkable"
      ? String((lang === "de" ? check.detail.how : check.detail.how_en) ?? check.detail.how ?? "")
      : "";

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (!next) reset();
        onOpenChange(next);
      }}
    >
      <DialogContent className="max-w-lg">
        <DialogHeader>
          <DialogTitle>{t("Create an own action", "Eigene Aktion anlegen")}</DialogTitle>
          <DialogDescription>
            {t(
              "Describe one specific action, e.g. “confirm quotations”. It gets its own row and state.",
              "Beschreibe eine bestimmte Aktion, z. B. „Angebote bestätigen“. Sie bekommt eine eigene Zeile und einen eigenen Zustand.",
            )}
          </DialogDescription>
        </DialogHeader>
        <form
          className="space-y-2"
          onSubmit={(e) => {
            e.preventDefault();
            ask();
          }}
        >
          {connections.length > 1 && (
            <select
              aria-label={t("Connection", "Verbindung")}
              value={connection}
              onChange={(e) => setConnection(e.target.value)}
              className={`${INPUT} w-full`}
            >
              <option value="">{t("Any connection", "Alle Verbindungen")}</option>
              {connections.map((c) => (
                <option key={c.connection} value={c.connection}>
                  {c.label}
                </option>
              ))}
            </select>
          )}
          <textarea
            aria-label={t("Which action?", "Welche Aktion?")}
            placeholder={t("e.g. Confirm quotations", "z. B. Angebote bestätigen")}
            value={text}
            onChange={(e) => setText(e.target.value)}
            rows={2}
            className={`${INPUT} w-full`}
          />
          <button
            type="submit"
            disabled={!text.trim() || resolve.isPending}
            className="inline-flex items-center gap-1 rounded-md border border-border px-3 py-1.5 text-xs hover:bg-accent disabled:opacity-50"
          >
            {resolve.isPending && <Loader2 className="h-3 w-3 animate-spin" aria-hidden />}
            {t("Read it", "Verstehen")}
          </button>
          {resolve.isPending && (
            <span role="status" className="sr-only">
              {t("Being read …", "Wird gelesen …")}
            </span>
          )}
        </form>
        {error && (
          <p role="status" aria-live="polite" className="text-xs text-status-warning">
            {error}
          </p>
        )}
        {draft === null && (
          <p role="status" aria-live="polite" className="text-xs text-status-warning">
            {t(
              "oc8 did not understand this. Please describe it differently, e.g. with the system and what it changes.",
              "oc8 hat das nicht verstanden. Bitte anders beschreiben, z. B. mit dem System und was sich ändert.",
            )}
          </p>
        )}
        {draft && (
          <div className="space-y-2 rounded-md border border-primary/40 bg-primary/5 p-3 text-xs">
            <div className="text-muted-foreground">{t("Understood as …", "Verstanden als …")}</div>
            <div>
              {(lang === "de" ? draft.understoodAs.de : draft.understoodAs.en) ??
                draft.action.label}
            </div>
            <div
              role="group"
              className="flex flex-wrap items-center gap-1.5"
              aria-label={t("The call", "Der Aufruf")}
            >
              <span className="font-medium">{toolLabel}</span>
              <span className="font-mono text-[11px] text-muted-foreground">
                {draft.action.tool}
              </span>
              {Object.keys(draft.action.match)
                .sort()
                .map((path) => (
                  <span
                    key={path}
                    className="rounded-full border border-border bg-background px-2 py-0.5 font-mono text-[11px]"
                  >
                    {`${path} = ${JSON.stringify(draft.action.match[path])}`}
                  </span>
                ))}
            </div>
            <div role="status" aria-live="polite" className="text-muted-foreground">
              {checkText}
              {how && ` · ${how}`}
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <ToggleGroup
                type="single"
                variant="outline"
                size="sm"
                aria-label={t("State", "Zustand")}
                value={state}
                onValueChange={(v) => v && setState(v as State)}
              >
                {STATES.map((s) => (
                  <ToggleGroupItem key={s} value={s} className="h-7 gap-1 px-2 text-xs">
                    <StateWord state={s} />
                  </ToggleGroupItem>
                ))}
              </ToggleGroup>
              <button
                type="button"
                disabled={check?.check === "uncheckable"}
                onClick={() => {
                  onAdd(draft.action, state);
                  reset();
                  onOpenChange(false);
                }}
                className="ml-auto rounded-md bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground hover:brightness-110 disabled:opacity-50"
              >
                {t("Accept", "Übernehmen")}
              </button>
            </div>
          </div>
        )}
      </DialogContent>
    </Dialog>
  );
}

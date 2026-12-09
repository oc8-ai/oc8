import { useEffect, useMemo, useRef, useState } from "react";
import { Plus, Sparkles } from "lucide-react";
import { useLang, useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import { parseInstant } from "@/lib/guardrail-instant-parse";
import {
  EXACT_ADDRESS_DENY,
  type ConnectionActions,
  type RuleDraft,
  type RuleScope,
} from "@/lib/guardrail-rules";
import { ScopeSelect } from "@/components/guardrails/state-meta";
import { freeTextChoices, scopeKey, scopeLabel } from "@/components/guardrails/state-words";

/** How long typing rests before the instant parser reads the text. */
export const PARSE_DEBOUNCE_MS = 150;

/** Asks the field to focus, on `scope` ("In eigenen Worten beschreiben"). */
export interface FocusRequest {
  scope: RuleScope;
  /** Words to put back into the field ("ändern" on a rule not understood). */
  text?: string;
  nonce: number;
}

/** The one free-text field: what the person types is read at once in the
 *  browser ("Verstanden als …", `parseInstant`). Text it cannot read goes to
 *  the interpreter on Enter or blur, as a text-only rule. */
export function RuleFreeText({
  catalog,
  internalDomains,
  focusRequest,
  onAddDraft,
  onAddText,
}: {
  catalog: readonly ConnectionActions[];
  internalDomains: readonly string[];
  focusRequest?: FocusRequest | null;
  /** An instant draft: `accepted` when the person clicked "Übernehmen". */
  onAddDraft: (draft: RuleDraft, accepted: boolean) => void;
  /** Text the instant parser does not read: a text-only rule. */
  onAddText: (text: string, scopeHint?: RuleScope) => void;
}) {
  const t = useT();
  const { lang } = useLang();
  const box = useRef<HTMLTextAreaElement>(null);
  const field = useRef<HTMLDivElement>(null);
  const [text, setText] = useState("");
  const [scope, setScope] = useState<RuleScope>({});
  const [parsed, setParsed] = useState<{ text: string; draft: RuleDraft | null } | null>(null);
  const choices = useMemo(() => {
    const base = freeTextChoices(catalog, t);
    if (!base.some((c) => c.key === scopeKey(scope))) {
      return [...base, { key: scopeKey(scope), label: scopeLabel(scope, catalog, t), scope }];
    }
    return base;
  }, [catalog, t, scope]);
  const hint: RuleScope | undefined = scopeKey(scope) === scopeKey({}) ? undefined : scope;

  useEffect(() => {
    const trimmed = text.trim();
    if (!trimmed) {
      setParsed(null);
      return;
    }
    const timer = setTimeout(() => {
      setParsed({
        text,
        draft: parseInstant(text, {
          catalog: [...catalog],
          scopeHint: hint,
          internalDomains: [...internalDomains],
        }),
      });
    }, PARSE_DEBOUNCE_MS);
    return () => clearTimeout(timer);
    // `hint` is derived from `scope`.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [text, scope, catalog, internalDomains]);

  useEffect(() => {
    if (!focusRequest) return;
    setScope(focusRequest.scope);
    if (focusRequest.text) setText(focusRequest.text);
    box.current?.focus();
  }, [focusRequest]);

  const current = parsed && parsed.text === text ? parsed.draft : null;

  const reset = () => {
    setText("");
    setParsed(null);
  };

  const submit = () => {
    const trimmed = text.trim();
    if (!trimmed) return;
    const draft = parseInstant(text, {
      catalog: [...catalog],
      scopeHint: hint,
      internalDomains: [...internalDomains],
    });
    if (draft) onAddDraft(draft, false);
    else onAddText(trimmed, hint);
    reset();
  };

  const chips = [
    { label: t("up to … €", "bis … €") },
    { label: t("only internal recipients", "nur interne Empfänger") },
    { label: t("at most … per day", "höchstens … pro Tag") },
  ];

  const insert = (chip: string) => {
    const gap = chip.indexOf("…");
    const before = text && !text.endsWith(" ") ? `${text} ` : text;
    const filled = gap >= 0 ? `${chip.slice(0, gap)}${chip.slice(gap + 1)}` : chip;
    const next = `${before}${filled}`;
    setText(next);
    requestAnimationFrame(() => {
      const el = box.current;
      if (!el) return;
      el.focus();
      const at = gap >= 0 ? before.length + gap : next.length;
      el.setSelectionRange(at, at);
    });
  };

  return (
    <div ref={field}>
      <div className="mb-1.5 text-xs uppercase tracking-wider text-muted-foreground">
        {t("Rules in your own words", "Regeln in eigenen Worten")}
      </div>
      <div className="rounded-md border border-input bg-transparent shadow-sm focus-within:border-ring/60 focus-within:ring-1 focus-within:ring-ring/40">
        <div className="flex items-start gap-2.5 px-3 pt-3">
          <Sparkles className="mt-0.5 h-4 w-4 shrink-0 text-primary" aria-hidden />
          <textarea
            ref={box}
            rows={2}
            value={text}
            onChange={(e) => setText(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey) {
                e.preventDefault();
                submit();
              }
            }}
            onBlur={(e) => {
              // Text the browser cannot read goes to the interpreter; a
              // reading stays in the field until the person adds it. Moving
              // to the field's own controls ("Gilt für") is no blur.
              if (e.relatedTarget instanceof Node && field.current?.contains(e.relatedTarget)) {
                return;
              }
              const trimmed = text.trim();
              if (!trimmed) return;
              const draft = parseInstant(text, {
                catalog: [...catalog],
                scopeHint: hint,
                internalDomains: [...internalDomains],
              });
              if (!draft) {
                onAddText(trimmed, hint);
                reset();
              }
            }}
            aria-label={t(
              "What may it do – or not? In your own words …",
              "Was soll er dürfen – oder nicht? In eigenen Worten …",
            )}
            placeholder={t(
              "What may it do – or not? In your own words …",
              "Was soll er dürfen – oder nicht? In eigenen Worten …",
            )}
            className="min-h-[52px] w-full resize-none bg-transparent text-base outline-none placeholder:text-muted-foreground md:text-sm"
          />
        </div>
        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border/70 px-3 py-2">
          <div className="flex flex-wrap items-center gap-1.5">
            {chips.map((chip) => (
              <button
                key={chip.label}
                type="button"
                aria-label={chip.label}
                onMouseDown={(e) => e.preventDefault()}
                onClick={() => insert(chip.label)}
                className="inline-flex items-center gap-1 rounded-full border border-border px-2.5 py-0.5 text-xs text-muted-foreground transition hover:bg-accent"
              >
                <Plus className="h-3 w-3" aria-hidden />
                {chip.label}
              </button>
            ))}
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-[11px] uppercase tracking-wider text-muted-foreground">
              {t("Applies to", "Gilt für")}
            </span>
            <ScopeSelect value={scope} choices={choices} onChange={setScope} />
            <span className="text-[11px] text-muted-foreground">
              {t("Enter ↵ adds the rule", "Enter ↵ fügt die Regel hinzu")}
            </span>
          </div>
        </div>
      </div>
      {current && (
        <div className="mt-2 rounded-md border border-primary/40 bg-primary/5 p-3 text-xs">
          <div className="text-muted-foreground">{t("Understood as …", "Verstanden als …")}</div>
          <div className="mt-0.5 text-sm">
            {lang === "de" ? current.understoodAsDe : current.understoodAsEn}
          </div>
          {current.hints.includes(EXACT_ADDRESS_DENY) && (
            <div className="mt-1.5 text-[11px] text-muted-foreground">
              {t(
                "This blocks only this exact address. More robust: block the whole domain, or allow only certain recipients.",
                "Das sperrt nur genau diese Adresse. Robuster ist es, eine ganze Domain zu sperren oder nur bestimmte Empfänger zu erlauben.",
              )}
            </div>
          )}
          <button
            type="button"
            onMouseDown={(e) => e.preventDefault()}
            onClick={() => {
              onAddDraft(current, true);
              reset();
            }}
            className={cn(
              "mt-2 inline-flex items-center gap-1 rounded-md bg-primary px-2.5 py-1 text-xs font-medium text-primary-foreground hover:brightness-110",
            )}
          >
            {t("Accept", "Übernehmen")}
          </button>
        </div>
      )}
      {!current && parsed && parsed.text === text && text.trim() && (
        <div className="mt-1.5 text-[11px] text-muted-foreground">
          {t(
            "Enter ↵ – oc8 reads this in the background.",
            "Enter ↵ – oc8 übersetzt das im Hintergrund.",
          )}
        </div>
      )}
    </div>
  );
}

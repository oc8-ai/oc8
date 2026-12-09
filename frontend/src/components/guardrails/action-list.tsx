import { useMemo, useState } from "react";
import { Info, Lock, Plug, Plus, Search, Sparkles } from "lucide-react";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import {
  rowState,
  type ActionEntry,
  type ConnectionActions,
  type GuardrailSet,
  type RuleScope,
  type State,
} from "@/lib/guardrail-rules";
import { StatePill, StateWord } from "@/components/guardrails/state-meta";
import { STATES } from "@/components/guardrails/state-words";

/** At most this many changing actions of a system show without being
 *  added; a larger system shows only the rows a rule names. */
const DEFAULT_ROWS = 12;

function rowKey(connection: string, tool: string): string {
  return `${connection}\u0000${tool}`;
}

/** Which actions show: every changing one (of a system that is not too
 *  large), every one a rule names, and every one the person added. */
function shownActions(
  set: GuardrailSet,
  conn: ConnectionActions,
  added: ReadonlySet<string>,
): ActionEntry[] {
  const changing = conn.actions.filter((a) => a.kind !== "read");
  const small = changing.length <= DEFAULT_ROWS;
  return conn.actions.filter((a) => {
    if (added.has(rowKey(conn.connection, a.tool))) return true;
    const row = rowState(set, conn.connection, a);
    if (row.source === "row" || a.locked) return true;
    if (set.rules.some((r) => r.scope.connection === conn.connection && r.scope.tool === a.tool)) {
      return true;
    }
    return small && a.kind !== "read";
  });
}

/** The actions of the agent's systems, grouped by system: each row's state
 *  as three pills (a read row offers only "Nie"), muted with "aus
 *  Grundeinstellung" while it follows the basic setting. "+ Aktion" adds a
 *  function not shown yet, or hands over to the free text. */
export function ActionList({
  set,
  catalog,
  readonly,
  onSetRow,
  onDescribe,
}: {
  set: GuardrailSet;
  catalog: readonly ConnectionActions[];
  readonly: boolean;
  /** `null` resets the row to the basic setting. */
  onSetRow: (connection: string, action: ActionEntry, state: State | null) => void;
  onDescribe: (scope: RuleScope) => void;
}) {
  const t = useT();
  const [added, setAdded] = useState<Set<string>>(new Set());
  const groups = useMemo(
    () => catalog.map((conn) => ({ conn, rows: shownActions(set, conn, added) })),
    [catalog, set, added],
  );
  const hidden = useMemo(
    () =>
      catalog.map((conn) => {
        const shown = new Set(groups.find((g) => g.conn === conn)?.rows.map((a) => a.tool));
        return { conn, actions: conn.actions.filter((a) => !shown.has(a.tool)) };
      }),
    [catalog, groups],
  );

  return (
    <div>
      <div className="mb-1.5 flex items-baseline justify-between gap-2">
        <span className="text-xs uppercase tracking-wider text-muted-foreground">
          {t("Actions", "Aktionen")}
        </span>
        {!readonly && (
          <span className="text-[11px] text-muted-foreground">
            {t("Click a state to change it", "Klick auf den Zustand ändert ihn")}
          </span>
        )}
      </div>
      <div className="overflow-hidden rounded-md border border-border/70">
        {groups.map(({ conn, rows }) => (
          <div key={conn.connection} data-testid={`action-group-${conn.connection}`}>
            <div className="flex items-center gap-2 border-b border-border/70 bg-background/30 px-3 py-2 text-[11px] uppercase tracking-wider text-muted-foreground">
              <span className="grid h-5 w-5 place-items-center rounded-md bg-primary/15 text-primary">
                <Plug className="h-3 w-3" aria-hidden />
              </span>
              <span className="text-xs font-medium normal-case tracking-normal text-foreground">
                {conn.label}
              </span>
              <span className="ml-auto normal-case tracking-normal">
                {rows.length === 1
                  ? t("1 action", "1 Aktion")
                  : t("{n} actions", "{n} Aktionen").replace("{n}", String(rows.length))}
              </span>
            </div>
            {rows.map((action) => (
              <ActionRow
                key={action.tool}
                set={set}
                connection={conn.connection}
                action={action}
                readonly={readonly}
                onSetRow={onSetRow}
              />
            ))}
          </div>
        ))}
      </div>
      <div className="mt-2 flex flex-wrap items-center justify-between gap-2">
        <p className="inline-flex items-center gap-1.5 text-xs text-muted-foreground">
          <Info className="h-3.5 w-3.5" aria-hidden />
          {t("Reading is always allowed", "Lesen ist immer erlaubt")}
        </p>
        {!readonly && (
          <AddAction
            hidden={hidden}
            onAdd={(connection, tool) =>
              setAdded((prev) => new Set(prev).add(rowKey(connection, tool)))
            }
            onDescribe={onDescribe}
          />
        )}
      </div>
    </div>
  );
}

function ActionRow({
  set,
  connection,
  action,
  readonly,
  onSetRow,
}: {
  set: GuardrailSet;
  connection: string;
  action: ActionEntry;
  readonly: boolean;
  onSetRow: (connection: string, action: ActionEntry, state: State | null) => void;
}) {
  const t = useT();
  const row = rowState(set, connection, action);
  const locked = Boolean(action.locked);
  const state: State = locked ? "never" : row.state;
  const followsBasic = !locked && row.source === "basic";
  const isRead = action.kind === "read";
  const offered: readonly State[] = isRead ? ["never"] : STATES;

  return (
    <div
      data-testid={`action-row-${connection}-${action.tool}`}
      data-row-state={state}
      data-row-source={locked ? "admin" : row.source}
      className="flex flex-wrap items-center justify-between gap-3 border-b border-border/60 px-3 py-2.5 last:border-b-0"
    >
      <div className="min-w-0">
        <div className="flex flex-wrap items-center gap-2">
          <span className="truncate text-sm font-medium">{action.label}</span>
          {row.ruleCount > 0 && (
            <span className="text-[11px] text-muted-foreground">
              {row.ruleCount === 1
                ? t("· 1 rule", "· 1 Regel")
                : t("· {n} rules", "· {n} Regeln").replace("{n}", String(row.ruleCount))}
            </span>
          )}
        </div>
        {followsBasic && (
          <div className="mt-0.5 text-[11px] text-muted-foreground">
            {t("from the starting point", "aus Grundeinstellung")}
          </div>
        )}
        {locked && (
          <div className="mt-0.5 inline-flex items-center gap-1 text-[11px] text-muted-foreground">
            <Lock className="h-3 w-3" aria-hidden />
            {t("Set by the admin", "Vom Admin festgelegt")}
          </div>
        )}
      </div>
      <div className="flex flex-wrap items-center gap-2">
        {(readonly || locked || isRead) && <StatePill state={state} muted={followsBasic} />}
        {!readonly && !locked && (
          <ToggleGroup
            type="single"
            variant="outline"
            size="sm"
            aria-label={action.label}
            value={offered.includes(state) ? state : ""}
            onValueChange={(next) => {
              if (next) {
                onSetRow(connection, action, next as State);
              } else if (followsBasic) {
                // Clicking the state the row follows fixes it there.
                onSetRow(connection, action, state);
              } else if (isRead) {
                onSetRow(connection, action, null);
              }
            }}
            className={cn("justify-end", followsBasic && "opacity-60")}
          >
            {offered.map((s) => (
              <ToggleGroupItem
                key={s}
                value={s}
                className="h-7 gap-1 px-2 text-xs data-[state=on]:bg-accent"
              >
                <StateWord state={s} />
              </ToggleGroupItem>
            ))}
          </ToggleGroup>
        )}
        {!readonly && !locked && !followsBasic && (
          <button
            type="button"
            onClick={() => onSetRow(connection, action, null)}
            className="text-[11px] text-primary hover:underline"
          >
            {t("as the starting point", "wie Grundeinstellung")}
          </button>
        )}
      </div>
    </div>
  );
}

function AddAction({
  hidden,
  onAdd,
  onDescribe,
}: {
  hidden: { conn: ConnectionActions; actions: ActionEntry[] }[];
  onAdd: (connection: string, tool: string) => void;
  onDescribe: (scope: RuleScope) => void;
}) {
  const t = useT();
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const q = query.trim().toLowerCase();
  const match = (a: ActionEntry) =>
    !q || a.label.toLowerCase().includes(q) || a.tool.toLowerCase().includes(q);
  const describeScope: RuleScope =
    hidden.length === 1 ? { connection: hidden[0].conn.connection } : {};

  return (
    <Popover
      open={open}
      onOpenChange={(next) => {
        setOpen(next);
        if (!next) setQuery("");
      }}
    >
      <PopoverTrigger asChild>
        <button
          type="button"
          className="inline-flex items-center gap-1 rounded-md border border-border px-2 py-1 text-xs text-muted-foreground transition hover:bg-accent hover:text-foreground"
        >
          <Plus className="h-3.5 w-3.5" aria-hidden />
          {t("Action", "Aktion")}
        </button>
      </PopoverTrigger>
      <PopoverContent align="end" className="w-80 p-1">
        <div className="flex items-center gap-2 border-b border-border px-2">
          <Search className="h-4 w-4 shrink-0 text-muted-foreground" aria-hidden />
          <input
            autoFocus
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder={t("Search functions …", "Funktion suchen …")}
            aria-label={t("Search functions …", "Funktion suchen …")}
            className="flex h-9 w-full bg-transparent py-2 text-sm outline-none placeholder:text-muted-foreground"
          />
        </div>
        <div role="listbox" className="max-h-56 overflow-y-auto py-1">
          {hidden.map(({ conn, actions }) => {
            const found = actions.filter(match);
            return (
              <div key={conn.connection}>
                <div className="px-2 pb-1 pt-2 text-[11px] uppercase tracking-wider text-muted-foreground">
                  {t(
                    "Choose from the functions of {system}",
                    "Aus den Funktionen von {system} wählen",
                  ).replace("{system}", conn.label)}
                </div>
                {found.length === 0 && (
                  <div className="px-2 py-1.5 text-xs text-muted-foreground">
                    {t("Nothing found", "Nichts gefunden")}
                  </div>
                )}
                {found.map((a) => (
                  <button
                    key={a.tool}
                    type="button"
                    role="option"
                    aria-selected={false}
                    onClick={() => {
                      onAdd(conn.connection, a.tool);
                      setOpen(false);
                      setQuery("");
                    }}
                    className="flex w-full items-center gap-2 rounded-sm px-2 py-1.5 text-left text-sm hover:bg-accent"
                  >
                    <span className="flex-1">{a.label}</span>
                    <span className="font-mono text-[11px] text-muted-foreground">{a.tool}</span>
                  </button>
                ))}
              </div>
            );
          })}
        </div>
        <div className="-mx-1 h-px bg-border" />
        <div className="p-1">
          <button
            type="button"
            role="option"
            aria-selected={false}
            onClick={() => {
              setOpen(false);
              onDescribe(describeScope);
            }}
            className="flex w-full items-start gap-2 rounded-sm px-2 py-1.5 text-left text-sm hover:bg-accent"
          >
            <Sparkles className="mt-0.5 h-4 w-4 text-primary" aria-hidden />
            <span>
              <span className="block">
                {t("Describe it in your own words", "In eigenen Worten beschreiben")}
              </span>
              <span className="block text-[11px] text-muted-foreground">
                {t(
                  "oc8 reads it as a rule in the background.",
                  "oc8 übersetzt es im Hintergrund in eine Regel.",
                )}
              </span>
            </span>
          </button>
        </div>
      </PopoverContent>
    </Popover>
  );
}

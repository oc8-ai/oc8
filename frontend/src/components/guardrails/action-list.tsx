import { useMemo, useState } from "react";
import { Info, Lock, Plug, Plus, Search, Sparkles, Wand2 } from "lucide-react";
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

/** A large system shows this many changing actions until "Alle N
 *  anzeigen"; rows a rule names show anyway. */
const FIRST_ROWS = 12;

/** Whether a rule names the action, or the admin holds it: such a row is
 *  always shown. */
function pinned(set: GuardrailSet, connection: string, action: ActionEntry): boolean {
  return (
    Boolean(action.locked) ||
    set.rules.some((r) => r.scope.connection === connection && r.scope.tool === action.tool)
  );
}

interface Group {
  conn: ConnectionActions;
  /** Its own actions' rows ("Eigene Aktion"), always shown. */
  own: ActionEntry[];
  changing: ActionEntry[];
  reads: ActionEntry[];
  /** The rows shown now. */
  rows: ActionEntry[];
  /** The rows "+ Aktion" can reveal. */
  hidden: ActionEntry[];
  /** How many changing actions only "Alle N anzeigen" shows. */
  beyond: number;
}

function group(
  set: GuardrailSet,
  conn: ConnectionActions,
  showAll: boolean,
  showReads: boolean,
): Group {
  const actions = conn.actions.filter((a) => !a.ownActionId);
  const own = conn.actions.filter((a) => a.ownActionId);
  const changing = actions.filter((a) => a.kind !== "read");
  const reads = actions.filter((a) => a.kind === "read");
  const first = new Set(changing.slice(0, FIRST_ROWS));
  const rows = actions.filter((a) => {
    if (pinned(set, conn.connection, a)) return true;
    if (a.kind === "read") return showReads;
    return showAll || first.has(a);
  });
  const shown = new Set(rows);
  const beyond = changing.filter((a) => !first.has(a) && !pinned(set, conn.connection, a)).length;
  return {
    conn,
    own,
    changing,
    reads,
    rows,
    hidden: actions.filter((a) => !shown.has(a)),
    beyond,
  };
}

function toggled(prev: ReadonlySet<string>, key: string, on: boolean): Set<string> {
  const next = new Set(prev);
  if (on) next.add(key);
  else next.delete(key);
  return next;
}

/** The actions of the agent's systems, grouped by system: each row's state
 *  as three pills (a read row offers only "Nie"), muted with "aus
 *  Grundeinstellung" while it follows the basic setting. A large system
 *  shows its first rows and "Alle N anzeigen"; the reading actions are
 *  collapsed until opened. Which rows are open is only the view: every
 *  setting lives in `set`. An own action has a row of its own under its
 *  system, badged "Eigene Aktion". "+ Aktion" reveals a function not shown
 *  yet, hands over to the free text, or creates an own action
 *  (`onCreateOwnAction`; without it -- before hire -- it says where). */
export function ActionList({
  set,
  catalog,
  readonly,
  onSetRow,
  onDescribe,
  onCreateOwnAction,
}: {
  set: GuardrailSet;
  catalog: readonly ConnectionActions[];
  readonly: boolean;
  /** `null` resets the row to the basic setting. */
  onSetRow: (connection: string, action: ActionEntry, state: State | null) => void;
  onDescribe: (scope: RuleScope) => void;
  /** Opens "Eigene Aktion anlegen"; none before hire. */
  onCreateOwnAction?: () => void;
}) {
  const t = useT();
  const [showAll, setShowAll] = useState<ReadonlySet<string>>(new Set());
  const [showReads, setShowReads] = useState<ReadonlySet<string>>(new Set());
  const groups = useMemo(
    () =>
      catalog.map((conn) =>
        group(
          set,
          conn,
          readonly || showAll.has(conn.connection),
          readonly || showReads.has(conn.connection),
        ),
      ),
    [catalog, set, readonly, showAll, showReads],
  );

  const reveal = (connection: string, action: ActionEntry) => {
    if (action.kind === "read") setShowReads((prev) => toggled(prev, connection, true));
    else setShowAll((prev) => toggled(prev, connection, true));
    requestAnimationFrame(() =>
      document
        .querySelector(`[data-testid="action-row-${connection}-${action.tool}"]`)
        ?.scrollIntoView?.({ block: "nearest" }),
    );
  };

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
        {groups.map(({ conn, own, changing, reads, rows, beyond }) => {
          const all = showAll.has(conn.connection);
          const readsOpen = showReads.has(conn.connection);
          return (
            <div key={conn.connection} data-testid={`action-group-${conn.connection}`}>
              <div className="flex items-center gap-2 border-b border-border/70 bg-background/30 px-3 py-2 text-[11px] uppercase tracking-wider text-muted-foreground">
                <span className="grid h-5 w-5 place-items-center rounded-md bg-primary/15 text-primary">
                  <Plug className="h-3 w-3" aria-hidden />
                </span>
                <span className="text-xs font-medium normal-case tracking-normal text-foreground">
                  {conn.label}
                </span>
                <span className="ml-auto normal-case tracking-normal">
                  {changing.length + reads.length === 1
                    ? t("1 action", "1 Aktion")
                    : t("{n} actions", "{n} Aktionen").replace(
                        "{n}",
                        String(changing.length + reads.length),
                      )}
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
              {own.map((action) => (
                <ActionRow
                  key={`own:${action.ownActionId}`}
                  set={set}
                  connection={conn.connection}
                  action={action}
                  readonly={readonly}
                  onSetRow={onSetRow}
                />
              ))}
              {!readonly && (beyond > 0 || reads.length > 0) && (
                <div className="flex flex-wrap gap-3 border-b border-border/60 px-3 py-2 text-xs">
                  {beyond > 0 && (
                    <button
                      type="button"
                      onClick={() => setShowAll((prev) => toggled(prev, conn.connection, !all))}
                      className="text-primary hover:underline"
                    >
                      {all
                        ? t("Show fewer", "Weniger anzeigen")
                        : t("Show all {n}", "Alle {n} anzeigen").replace(
                            "{n}",
                            String(changing.length),
                          )}
                    </button>
                  )}
                  {reads.length > 0 && (
                    <button
                      type="button"
                      aria-expanded={readsOpen}
                      onClick={() =>
                        setShowReads((prev) => toggled(prev, conn.connection, !readsOpen))
                      }
                      className="text-primary hover:underline"
                    >
                      {readsOpen
                        ? t("Hide reading actions", "Lesende Aktionen ausblenden")
                        : t(
                            "Show reading actions ({n})",
                            "Lesende Aktionen anzeigen ({n})",
                          ).replace("{n}", String(reads.length))}
                    </button>
                  )}
                </div>
              )}
            </div>
          );
        })}
      </div>
      <div className="mt-2 flex flex-wrap items-center justify-between gap-2">
        <p className="inline-flex items-center gap-1.5 text-xs text-muted-foreground">
          <Info className="h-3.5 w-3.5" aria-hidden />
          {t("Reading is always allowed", "Lesen ist immer erlaubt")}
        </p>
        {!readonly && (
          <AddAction
            hidden={groups.map((g) => ({ conn: g.conn, actions: g.hidden }))}
            onAdd={reveal}
            onDescribe={onDescribe}
            onCreateOwnAction={onCreateOwnAction}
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
  // A rule allows it, and the run asks all the same: the page has to say so.
  const nameShared = !locked && state !== "never" && action.stateSource === "shared_name";
  const isRead = action.kind === "read";
  const offered: readonly State[] = isRead ? ["never"] : STATES;

  const own = action.ownActionId;
  return (
    <div
      data-testid={
        own ? `action-row-${connection}-own-${own}` : `action-row-${connection}-${action.tool}`
      }
      data-row-state={state}
      data-row-source={locked ? "admin" : row.source}
      className="flex flex-wrap items-center justify-between gap-3 border-b border-border/60 px-3 py-2.5 last:border-b-0"
    >
      <div className="min-w-0">
        <div className="flex flex-wrap items-center gap-2">
          <span className="truncate text-sm font-medium">{action.label}</span>
          {own && (
            <span className="rounded-full border border-primary/40 bg-primary/10 px-1.5 py-0.5 text-[10px] text-primary">
              {t("Own action", "Eigene Aktion")}
            </span>
          )}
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
        {nameShared && (
          <div className="mt-0.5 text-[11px] text-muted-foreground">
            {t(
              "Asks for approval: another system is called “{name}” too. The rule applies once one of them has another name.",
              "Fragt nach Freigabe: Ein anderes System heißt ebenfalls „{name}“. Die Regel gilt, sobald eines der beiden anders heißt.",
            ).replace("{name}", connection)}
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
        {(readonly || locked || isRead) && (
          <StatePill state={nameShared ? "approval" : state} muted={followsBasic} />
        )}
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
  onCreateOwnAction,
}: {
  hidden: { conn: ConnectionActions; actions: ActionEntry[] }[];
  onAdd: (connection: string, action: ActionEntry) => void;
  onDescribe: (scope: RuleScope) => void;
  onCreateOwnAction?: () => void;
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
        <div className="max-h-56 overflow-y-auto py-1">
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
                    onClick={() => {
                      onAdd(conn.connection, a);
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
          {onCreateOwnAction ? (
            <button
              type="button"
              onClick={() => {
                setOpen(false);
                onCreateOwnAction();
              }}
              className="flex w-full items-start gap-2 rounded-sm px-2 py-1.5 text-left text-sm hover:bg-accent"
            >
              <Wand2 className="mt-0.5 h-4 w-4 text-primary" aria-hidden />
              <span>
                <span className="block">{t("Create an own action", "Eigene Aktion anlegen")}</span>
                <span className="block text-[11px] text-muted-foreground">
                  {t(
                    "One specific action with its own state, e.g. confirming quotations.",
                    "Eine bestimmte Aktion mit eigenem Zustand, z. B. Angebote bestätigen.",
                  )}
                </span>
              </span>
            </button>
          ) : (
            <p className="flex items-start gap-2 px-2 py-1.5 text-[11px] text-muted-foreground">
              <Wand2 className="mt-0.5 h-4 w-4 shrink-0" aria-hidden />
              {t(
                "Set up on the agent's page after hiring",
                "Nach dem Einstellen auf der Agent-Seite einrichten",
              )}
            </p>
          )}
        </div>
      </PopoverContent>
    </Popover>
  );
}

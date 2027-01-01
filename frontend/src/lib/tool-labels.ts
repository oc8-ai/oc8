// What a tool call says to an end user. `search_records` is what the model
// called; "Looked up deals" is what a salesperson reads.
//
// Three tiers, in this order, and the order is the whole design:
//   1. the tool pack's own declared label (capas/*/tool_pack.toml's
//      [connections.tool_labels], served by GET /mcp/connections/{name}/tool-labels),
//   2. a core control tool's own sentence -- memory_write and ask_user are
//      oc8's tools, not a vendor's, so naming them here breaks no boundary,
//   3. the tool's RIGHT: "Read from odoo" / "Changed something in odoo".
// Only when even the connection is unknown does the raw name appear. A user
// who reads "Changed something in odoo" learns more than one who reads
// `write`, and the fallback costs nothing.
//
// No vendor string appears in this file. `{model_label}` is resolved by
// looking up a call's argument VALUES in the pack's own model_labels map --
// never by reaching for an argument called `model`, which would put an Odoo
// assumption in the frontend.

import { useQuery } from "@tanstack/react-query";

import { api } from "@/lib/api";
import { resolveTranslation, type Lang } from "@/lib/i18n";

export interface ToolLabelDTO {
  tool: string;
  verb: string;
  object: string;
  running: string;
  verbTranslations: Record<string, string>;
  objectTranslations: Record<string, string>;
  runningTranslations: Record<string, string>;
}

export interface ModelLabelDTO {
  key: string;
  label: string;
  labelTranslations: Record<string, string>;
}

export interface ToolLabelCatalogueDTO {
  connection: string;
  labels: ToolLabelDTO[];
  modelLabels: ModelLabelDTO[];
  read: string[];
  modify: string[];
}

/** `useT()`'s return type, passed in rather than called here: this module is
 *  a plain function so the resolution order can be unit-tested without a
 *  React tree. Same arrangement `formatReasonContext` in approvals-widget.tsx
 *  already uses. */
export type Translate = (en: string, de?: string) => string;

export interface LabelledCall {
  tool: string;
  arguments?: Record<string, unknown>;
  /** The connection NAME the call went to, as recorded on each entry of a
   *  run's tool-call list (its `.connection` field). `null` for a core
   *  control tool and for any record written before that field existed. */
  connection?: string | null;
  /** Ask for the present-participle form ("Looking up deals"). */
  running?: boolean;
  /** Held for a person's approval: nothing has happened yet. */
  awaitingApproval?: boolean;
}

/** Plugin data changes only when a plugin folder changes on disk, so this is
 *  cached hard -- the same reasoning `useMcpConnections` documents for the
 *  guardrail payload it fetches from the same manifests. */
export function useToolLabels(connection: string | null) {
  return useQuery({
    queryKey: ["toolLabels", connection ?? ""],
    queryFn: () =>
      api.get<ToolLabelCatalogueDTO>(
        `/mcp/connections/${encodeURIComponent(connection ?? "")}/tool-labels`,
      ),
    enabled: !!connection,
    staleTime: 10 * 60 * 1000,
  });
}

const PLACEHOLDER = /\{([a-zA-Z_][a-zA-Z0-9_]*)\}/g;

/** Fills `{name}` holes, or returns null if ANY hole has no value -- a label
 *  that would render a literal `{count}` at somebody must fall back to a
 *  duller sentence that is at least true. */
function fill(template: string, values: Record<string, string>): string | null {
  let failed = false;
  const out = template.replace(PLACEHOLDER, (_match, name: string) => {
    const value = values[name];
    if (value === undefined || value === "") {
      failed = true;
      return "";
    }
    return value;
  });
  if (failed) return null;
  const tidy = out.replace(/\s+/g, " ").trim();
  return tidy === "" ? null : tidy;
}

function placeholderValues(
  call: LabelledCall,
  catalogue: ToolLabelCatalogueDTO | undefined,
  lang: Lang,
): Record<string, string> {
  const values: Record<string, string> = {};
  for (const [key, raw] of Object.entries(call.arguments ?? {})) {
    if (typeof raw === "string" || typeof raw === "number" || typeof raw === "boolean") {
      values[key] = String(raw);
    }
  }
  if (call.connection) values.connection = call.connection;
  // `{model_label}`: whichever argument value the pack itself has a label
  // for. Core never learns which argument name carries an entity.
  for (const entry of catalogue?.modelLabels ?? []) {
    if (Object.values(values).includes(entry.key)) {
      values.model_label = resolveTranslation(entry.label, entry.labelTranslations, lang);
      break;
    }
  }
  return values;
}

/** Tier two: oc8's own control tools (agent/control_tools.py's
 *  CONTROL_TOOL_SCHEMAS). Core tools, so a core sentence is correct here --
 *  this is not a vendor translation table. Returns null for anything else. */
function controlToolLabel(tool: string, running: boolean, t: Translate): string | null {
  switch (tool) {
    case "memory_write":
      return running ? t("Making a note", "Notiert etwas") : t("Made a note", "Notiz gemacht");
    case "search_memory":
      return running
        ? t("Looking through its notes", "Sieht seine Notizen durch")
        : t("Looked through its notes", "Notizen durchgesehen");
    case "todo_write":
      return running
        ? t("Updating its plan", "Aktualisiert seinen Plan")
        : t("Updated its plan", "Plan aktualisiert");
    case "ask_user":
      return running ? t("Asking a question", "Stellt eine Frage") : t("Asked you", "Hat gefragt");
    case "delegate_task":
      return running
        ? t("Handing work to a colleague", "Gibt Arbeit an einen Kollegen")
        : t("Handed work to a colleague", "Arbeit an einen Kollegen gegeben");
    case "request_decision":
      return running
        ? t("Asking for a decision", "Bittet um eine Entscheidung")
        : t("Asked for a decision", "Um eine Entscheidung gebeten");
    case "search_knowledge":
      return running
        ? t("Searching the knowledge base", "Durchsucht die Wissensdatenbank")
        : t("Searched the knowledge base", "Wissensdatenbank durchsucht");
    case "world_find":
      return running
        ? t("Searching the company overview", "Durchsucht die Firmenübersicht")
        : t("Searched the company overview", "Firmenübersicht durchsucht");
    case "world_look":
      return running
        ? t("Opening an entry in the company overview", "Öffnet einen Eintrag der Firmenübersicht")
        : t("Read an entry in the company overview", "Eintrag der Firmenübersicht gelesen");
    case "world_connect":
      return running
        ? t("Checking how two things are connected", "Prüft, wie zwei Dinge zusammenhängen")
        : t("Checked how two things are connected", "Geprüft, wie zwei Dinge zusammenhängen");
    case "world_ask":
      return running
        ? t("Asking a connected system", "Fragt ein verbundenes System")
        : t("Asked a connected system", "Verbundenes System gefragt");
    case "world_note":
      return running
        ? t("Writing a note in the company overview", "Schreibt eine Notiz in die Firmenübersicht")
        : t("Wrote a note in the company overview", "Notiz in die Firmenübersicht geschrieben");
    case "world_watch":
      return running
        ? t("Looking at what you watch", "Sieht nach, was du beobachtest")
        : t("Looked at what you watch", "Nachgesehen, was du beobachtest");
    case "own_find":
      return running
        ? t(
            "Looking in your appointments, mails and chats",
            "Sieht in deinen Terminen, Mails und Chats nach",
          )
        : t(
            "Looked in your appointments, mails and chats",
            "In deinen Terminen, Mails und Chats nachgesehen",
          );
    case "own_chats":
      return running
        ? t("Looking in your earlier conversations", "Sieht in euren früheren Gesprächen nach")
        : t("Looked in your earlier conversations", "In euren früheren Gesprächen nachgesehen");
    case "colleague_find":
      return running
        ? t("Looking up a colleague", "Sucht einen Kollegen")
        : t("Looked up a colleague", "Einen Kollegen gesucht");
    case "fetch_url":
      return running
        ? t("Opening a web page", "Öffnet eine Webseite")
        : t("Read a web page", "Webseite gelesen");
    case "render_component":
      return running
        ? t("Preparing a summary", "Bereitet eine Auswertung vor")
        : t("Showed a summary", "Auswertung gezeigt");
    case "propose_change":
      return running
        ? t("Preparing a proposal", "Bereitet einen Vorschlag vor")
        : t("Proposed a change", "Änderung vorgeschlagen");
    case "decide_approval":
      return running
        ? t("Deciding a request", "Entscheidet eine Anfrage")
        : t("Decided a request", "Anfrage entschieden");
    case "list_pending_approvals":
      return running
        ? t("Checking what needs a decision", "Prüft, was zu entscheiden ist")
        : t("Checked what needs a decision", "Geprüft, was zu entscheiden ist");
    case "read_reference_file":
    case "read_instruction_file":
      return running
        ? t("Reading its instructions", "Liest seine Anweisungen")
        : t("Read its instructions", "Anweisungen gelesen");
    case "read_run_file":
      return running ? t("Opening a file", "Öffnet eine Datei") : t("Read a file", "Datei gelesen");
    case "write_output_file":
      return running
        ? t("Writing a file", "Schreibt eine Datei")
        : t("Wrote a file", "Datei geschrieben");
    case "department_status":
      return running
        ? t("Checking the department", "Prüft die Abteilung")
        : t("Checked the department", "Abteilung geprüft");
    case "agent_status":
      return running
        ? t("Checking a colleague", "Prüft einen Kollegen")
        : t("Checked a colleague", "Kollegen geprüft");
    case "budget_overview":
      return running
        ? t("Checking the budget", "Prüft das Budget")
        : t("Checked the budget", "Budget geprüft");
    case "platform_info":
      return running
        ? t("Checking oc8 and the plan", "Prüft oc8 und den Tarif")
        : t("Checked oc8 and the plan", "oc8 und Tarif geprüft");
    case "kpi_overview":
      return running
        ? t("Checking the numbers", "Prüft die Zahlen")
        : t("Checked the numbers", "Zahlen geprüft");
    case "find_tools":
      return running
        ? t("Looking for a tool", "Sucht nach einem Werkzeug")
        : t("Looked for a tool", "Nach einem Werkzeug gesucht");
    case "read_resource":
      return running
        ? t("Reading a resource", "Liest eine Ressource")
        : t("Read a resource", "Ressource gelesen");
    case "procedure_step_done":
      return running
        ? t("Recording a completed step", "Erfasst einen erledigten Schritt")
        : t("Recorded a completed step", "Erledigten Schritt erfasst");
    case "run_shell":
      return running
        ? t("Running a command", "Führt einen Befehl aus")
        : t("Ran a command", "Befehl ausgeführt");
    case "run_program":
      return running
        ? t("Running a program", "Führt ein Programm aus")
        : t("Ran a program", "Programm ausgeführt");
    default:
      return null;
  }
}

export function resolveToolLabel(
  call: LabelledCall,
  catalogue: ToolLabelCatalogueDTO | undefined,
  t: Translate,
  lang: Lang,
): string {
  const declared = catalogue?.labels.find((entry) => entry.tool === call.tool);
  if (declared) {
    const values = placeholderValues(call, catalogue, lang);
    const template = call.running
      ? resolveTranslation(declared.running, declared.runningTranslations, lang)
      : [
          resolveTranslation(declared.verb, declared.verbTranslations, lang),
          declared.object
            ? resolveTranslation(declared.object, declared.objectTranslations, lang)
            : "",
        ]
          .filter(Boolean)
          .join(" ");
    const filled = template ? fill(template, values) : null;
    if (filled) return filled;
  }

  const control = controlToolLabel(call.tool, !!call.running, t);
  if (control) return control;

  const where = call.connection ?? "";
  if (where && catalogue) {
    // A `{connection}` placeholder, filled after translation: a catalog
    // holds the template, never one string per connection name.
    const at = (text: string) => text.replaceAll("{connection}", where);
    if (catalogue.read.includes(call.tool)) {
      return at(
        call.running
          ? t("Reading from {connection}", "Liest aus {connection}")
          : t("Read from {connection}", "In {connection} nachgesehen"),
      );
    }
    if (catalogue.modify.includes(call.tool)) {
      if (call.awaitingApproval) {
        // Held for approval: saying it "changed" something would be untrue.
        return at(
          t("Wants to change something in {connection}", "Will etwas in {connection} ändern"),
        );
      }
      return at(
        call.running
          ? t("Changing something in {connection}", "Ändert etwas in {connection}")
          : t("Changed something in {connection}", "Etwas in {connection} geändert"),
      );
    }
  }

  // Last resort, and only when even the connection's rights are unknown --
  // a run older than the `connection` field, or a sandbox toolset that has
  // no connection row to ask about.
  return call.tool || t("Did something", "Hat etwas getan");
}

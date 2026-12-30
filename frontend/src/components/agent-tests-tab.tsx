// The Tests tab on the agent detail page: the agent's test cases, a rehearsal run
// of all of them, and the gate that decides whether failing tests only warn at
// publishing or block it. A case is a message plus what a good answer does;
// a rehearsal runs the agent's current configuration with side effects simulated
// and an LLM judge compares the answer with the expectation.

import { useState } from "react";
import { createPortal } from "react-dom";
import {
  AlertTriangle,
  CheckCircle2,
  Circle,
  Loader2,
  Pencil,
  Play,
  Plus,
  Trash2,
  X,
  XCircle,
} from "lucide-react";
import { toast } from "sonner";
import { Panel } from "@/components/app-shell";
import { ApplyBadge } from "@/components/apply-badge";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { storedReason } from "@/lib/failure-text";
import { useT } from "@/lib/i18n";
import {
  useAgentTests,
  useArchiveTestCase,
  useCreateTestCase,
  useSetTestGate,
  useStartTestSuite,
  useTestSuite,
  useUpdateTestCase,
  type AgentTestCase,
  type AgentTestResult,
  type AgentTestSuite,
  type TestCaseInput,
  type TestGate,
  type TestVerdict,
  type WouldAsk,
} from "@/lib/agent-tests";

type Tr = (en: string, de: string) => string;

/** The backend sends `detail` objects; `ApiError.message` is their JSON. */
function errorCode(err: unknown): string {
  if (!(err instanceof Error)) return "";
  try {
    const parsed: unknown = JSON.parse(err.message);
    if (parsed !== null && typeof parsed === "object") {
      const code = (parsed as Record<string, unknown>).error;
      return typeof code === "string" ? code : "";
    }
  } catch {
    // not JSON
  }
  return "";
}

function wouldAskText(kind: WouldAsk, t: Tr): string {
  switch (kind) {
    case "approval":
      return t("would ask for approval", "hätte um Freigabe gebeten");
    case "user":
      return t("would ask the user", "hätte nachgefragt");
    case "web_access":
      return t("would ask for web access", "hätte um Webzugriff gebeten");
    case "account":
      return t("would need a connected account", "hätte ein verbundenes Konto gebraucht");
  }
}

function unavailableText(t: Tr): string {
  return t(
    "Tests are not available for this runtime",
    "Tests sind für diese Runtime nicht verfügbar",
  );
}

function gateManageText(t: Tr): string {
  return t(
    "Only someone who may change the test gate can edit cases while publishing is blocked.",
    "Solange das Veröffentlichen gesperrt ist, können nur Personen mit dem Recht für die Sperre Testfälle ändern.",
  );
}

/** A sentence for a refused test call; falls back to the raw message. */
function describeTestError(err: unknown, t: Tr): string {
  switch (errorCode(err)) {
    case "suite_running":
      return t("Tests are already running.", "Tests laufen bereits.");
    case "no_cases":
      return t("Add a test case first.", "Lege zuerst einen Testfall an.");
    case "tests_unavailable":
      return unavailableText(t);
    case "too_many_cases":
      return t(
        "An agent can have at most 50 test cases.",
        "Ein Agent kann höchstens 50 Testfälle haben.",
      );
    case "gate_manage_required":
      return gateManageText(t);
    default:
      return err instanceof Error ? err.message : String(err);
  }
}

function VerdictIcon({ verdict }: { verdict: TestVerdict | undefined }) {
  const t = useT();
  const cls = "h-4 w-4 shrink-0";
  switch (verdict) {
    case "pass":
      return (
        <CheckCircle2
          aria-label={t("Passed", "Bestanden")}
          className={`${cls} text-[color:var(--status-running)]`}
        />
      );
    case "fail":
      return (
        <XCircle
          aria-label={t("Failed", "Nicht bestanden")}
          className={`${cls} text-destructive`}
        />
      );
    case "error":
      return (
        <AlertTriangle aria-label={t("Error", "Fehler")} className={`${cls} text-amber-500`} />
      );
    case "pending":
      return (
        <Loader2
          aria-label={t("Running", "Läuft")}
          className={`${cls} animate-spin text-muted-foreground`}
        />
      );
    default:
      return (
        <Circle
          aria-label={t("Not run yet", "Noch nicht ausgeführt")}
          className={`${cls} text-muted-foreground/50`}
        />
      );
  }
}

/** Create a case, or edit one when `caseId` is given. Reused by the chat
 *  thumbs-down action, which passes `initial` and `source: "feedback"`. */
export function AgentTestCaseForm({
  agentId,
  caseId,
  initial,
  source,
  sourceMessageId,
  onSaved,
  onCancel,
}: {
  agentId: string;
  caseId?: string;
  initial?: Partial<TestCaseInput>;
  source?: "manual" | "feedback";
  sourceMessageId?: string;
  onSaved: (saved: AgentTestCase) => void;
  onCancel?: () => void;
}) {
  const t = useT();
  const create = useCreateTestCase(agentId);
  const update = useUpdateTestCase(agentId);
  const [title, setTitle] = useState(initial?.title ?? "");
  const [input, setInput] = useState(initial?.input ?? "");
  const [expectation, setExpectation] = useState(initial?.expectation ?? "");
  const pending = create.isPending || update.isPending;
  const valid = title.trim() !== "" && input.trim() !== "" && expectation.trim() !== "";

  function submit() {
    const body = { title: title.trim(), input: input.trim(), expectation: expectation.trim() };
    const opts = {
      onSuccess: (saved: AgentTestCase) => onSaved(saved),
      onError: (err: unknown) =>
        toast.error(t("Couldn't save the test case", "Testfall nicht gespeichert"), {
          description: describeTestError(err, t),
        }),
    };
    if (caseId) update.mutate({ caseId, ...body }, opts);
    else create.mutate({ ...body, source, sourceMessageId }, opts);
  }

  return (
    <form
      className="space-y-3"
      onSubmit={(e) => {
        e.preventDefault();
        if (valid && !pending) submit();
      }}
    >
      <label className="block space-y-1 text-sm">
        <span className="text-muted-foreground">{t("Title", "Titel")}</span>
        <Input value={title} maxLength={200} onChange={(e) => setTitle(e.target.value)} />
      </label>
      <label className="block space-y-1 text-sm">
        <span className="text-muted-foreground">
          {t("Message to the agent", "Nachricht an den Agenten")}
        </span>
        <Textarea
          value={input}
          maxLength={20000}
          rows={4}
          onChange={(e) => setInput(e.target.value)}
        />
      </label>
      <label className="block space-y-1 text-sm">
        <span className="text-muted-foreground">
          {t("What a good answer does", "Was eine gute Antwort leistet")}
        </span>
        <Textarea
          value={expectation}
          maxLength={5000}
          rows={3}
          onChange={(e) => setExpectation(e.target.value)}
        />
      </label>
      <div className="flex justify-end gap-2">
        {onCancel && (
          <Button type="button" variant="outline" onClick={onCancel}>
            {t("Cancel", "Abbrechen")}
          </Button>
        )}
        <Button type="submit" disabled={!valid || pending}>
          {pending && <Loader2 className="animate-spin" />}
          {t("Save test case", "Testfall speichern")}
        </Button>
      </div>
    </form>
  );
}

export function Modal({
  title,
  onClose,
  children,
  side = false,
}: {
  title: string;
  onClose: () => void;
  children: React.ReactNode;
  side?: boolean;
}) {
  const t = useT();
  // Portalled to <body>: an ancestor with a transform (the chat turn's entry
  // animation keeps one) would otherwise trap this fixed overlay inside it.
  return createPortal(
    <div
      className={`fixed inset-0 z-40 bg-black/60 p-4 backdrop-blur-sm ${side ? "flex justify-end" : "grid place-items-center"}`}
      onClick={onClose}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label={title}
        className={`max-h-full overflow-auto border border-border bg-panel shadow-2xl ${side ? "w-full max-w-lg rounded-xl" : "w-full max-w-xl rounded-xl"}`}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between border-b border-border px-5 py-4">
          <h2 className="font-serif text-xl">{title}</h2>
          <button
            type="button"
            onClick={onClose}
            aria-label={t("Close", "Schließen")}
            className="grid h-8 w-8 place-items-center rounded-md border border-border text-muted-foreground transition hover:text-foreground"
          >
            <X className="h-4 w-4" />
          </button>
        </div>
        <div className="space-y-4 p-5">{children}</div>
      </div>
    </div>,
    document.body,
  );
}

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div>
      <div className="mb-1 text-[11px] uppercase tracking-widest text-muted-foreground">
        {label}
      </div>
      <div className="whitespace-pre-wrap text-sm">{children}</div>
    </div>
  );
}

function CaseDetails({
  agentId,
  testCase,
  onClose,
}: {
  agentId: string;
  testCase: AgentTestCase;
  onClose: () => void;
}) {
  const t = useT();
  const last = testCase.lastResult;
  const suite = useTestSuite(agentId, last?.suiteId ?? null);
  // The suite detail carries the answer and tool calls; lastResult does not.
  const full: AgentTestResult | null =
    suite.data?.results.find((r) => r.caseId === testCase.id) ?? last;
  const hidden = full?.detailsHidden ?? false;
  const toolCalls = full?.toolCalls ?? [];

  return (
    <Modal title={testCase.title} onClose={onClose} side>
      <Field label={t("Input", "Eingabe")}>{testCase.input}</Field>
      <Field label={t("Expectation", "Erwartung")}>{testCase.expectation}</Field>
      {full && (
        <div className="flex items-center gap-2 text-sm">
          <VerdictIcon verdict={full.verdict} />
          <span>{verdictLabel(full.verdict, t)}</span>
        </div>
      )}
      {full && hidden && (
        <p className="text-sm text-muted-foreground">
          {t(
            "Answer and tool results are only visible to people who may see this agent's runs.",
            "Antwort und Tool-Ergebnisse sehen nur Personen, die die Läufe dieses Agenten sehen dürfen.",
          )}
        </p>
      )}
      {full && !hidden && suite.isPending && (
        <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" />
      )}
      {full && !hidden && full.answer && (
        <Field label={t("Answer", "Antwort")}>{full.answer}</Field>
      )}
      {toolCalls.length > 0 && (
        <div>
          <div className="mb-1 text-[11px] uppercase tracking-widest text-muted-foreground">
            {t("Tool calls", "Tool-Aufrufe")}
          </div>
          <ul className="space-y-1 text-sm">
            {toolCalls.map((call, i) => (
              <li key={i} className="flex flex-wrap items-center gap-2">
                <span className="font-mono">{call.tool ?? "?"}</span>
                {call.simulated && <Badge variant="secondary">{t("simulated", "simuliert")}</Badge>}
                {call.wouldAsk && (
                  <span className="text-xs text-muted-foreground">
                    {wouldAskText(call.wouldAsk, t)}
                  </span>
                )}
              </li>
            ))}
          </ul>
        </div>
      )}
      {full && !hidden && full.reason && (
        <Field label={t("Judge's reason", "Begründung des Prüfers")}>
          {storedReason(full.reason, t)}
        </Field>
      )}
      {!full && (
        <p className="text-sm text-muted-foreground">
          {t("This case has not run yet.", "Dieser Testfall wurde noch nicht ausgeführt.")}
        </p>
      )}
    </Modal>
  );
}

function verdictLabel(v: TestVerdict, t: Tr): string {
  switch (v) {
    case "pass":
      return t("Passed", "Bestanden");
    case "fail":
      return t("Failed", "Nicht bestanden");
    case "error":
      return t("Error", "Fehler");
    default:
      return t("Running", "Läuft");
  }
}

function LastRunLine({ suite, onDraft }: { suite: AgentTestSuite; onDraft: boolean }) {
  const t = useT();
  const running = suite.state === "queued" || suite.state === "running";
  const tokens = suite.tokensIn + suite.tokensOut;
  const when = new Date(suite.finishedAt ?? suite.startedAt).toLocaleString();
  const target = onDraft
    ? t("current configuration", "aktuelle Konfiguration")
    : t("an earlier configuration", "eine frühere Konfiguration");
  return (
    <p className="text-sm text-muted-foreground">
      {running && <Loader2 className="mr-1.5 inline h-3.5 w-3.5 animate-spin" />}
      {running ? t("Running · ", "Läuft · ") : t("Last run · ", "Letzter Lauf · ")}
      {target}
      {" · "}
      {t(`${suite.passed}/${suite.total} passed`, `${suite.passed}/${suite.total} bestanden`)}
      {" · "}
      {t(`${tokens.toLocaleString()} tokens`, `${tokens.toLocaleString()} Tokens`)}
      {" · "}
      {when}
    </p>
  );
}

export function AgentTestsTab({ agentId, mayManage }: { agentId: string; mayManage: boolean }) {
  const t = useT();
  const { data, isPending } = useAgentTests(agentId);
  const start = useStartTestSuite(agentId);
  const setGate = useSetTestGate(agentId);
  const archive = useArchiveTestCase(agentId);
  const [form, setForm] = useState<{ testCase?: AgentTestCase } | null>(null);
  const [details, setDetails] = useState<string | null>(null);

  if (isPending || !data) {
    return (
      <Panel className="flex items-center gap-2 p-6 text-sm text-muted-foreground">
        <Loader2 className="h-4 w-4 animate-spin" /> {t("Loading…", "Wird geladen…")}
      </Panel>
    );
  }

  const { cases, latestSuite, draftSuite, gate, mayChangeGate, available } = data;
  const running = latestSuite?.state === "queued" || latestSuite?.state === "running";
  const blocked = gate === "block" && !mayChangeGate;
  const detailCase = cases.find((c) => c.id === details) ?? null;

  function runAll() {
    start.mutate(undefined, {
      onError: (err) =>
        toast.error(t("Couldn't start the tests", "Tests nicht gestartet"), {
          description: describeTestError(err, t),
        }),
    });
  }

  function changeGate(next: TestGate) {
    setGate.mutate(next, {
      onError: (err) =>
        toast.error(t("Couldn't change the test gate", "Testsperre nicht geändert"), {
          description: describeTestError(err, t),
        }),
    });
  }

  function archiveCase(id: string) {
    archive.mutate(id, {
      onError: (err) =>
        toast.error(t("Couldn't archive the test case", "Testfall nicht archiviert"), {
          description: describeTestError(err, t),
        }),
    });
  }

  if (!available) {
    return (
      <Panel className="p-10 text-center">
        <p className="text-sm text-muted-foreground">{unavailableText(t)}</p>
      </Panel>
    );
  }

  return (
    <>
      <Panel className="space-y-4 p-5">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="text-xs uppercase tracking-wider text-muted-foreground">
            {t("Tests", "Tests")}
          </div>
          {mayManage && (
            <div className="flex gap-2">
              <Button variant="outline" size="sm" onClick={() => setForm({})}>
                <Plus /> {t("Test case", "Testfall")}
              </Button>
              <Button
                size="sm"
                onClick={runAll}
                disabled={cases.length === 0 || running || start.isPending}
              >
                {running || start.isPending ? <Loader2 className="animate-spin" /> : <Play />}
                {t("Run all", "Alle ausführen")}
              </Button>
            </div>
          )}
        </div>

        <fieldset className="flex flex-wrap items-center gap-4 text-sm" disabled={!mayChangeGate}>
          <legend className="sr-only">{t("Publish gate", "Veröffentlichungssperre")}</legend>
          <span className="text-muted-foreground">
            {t("When tests fail", "Wenn Tests scheitern")}
          </span>
          {(["warn", "block"] as const).map((value) => (
            <label key={value} className="inline-flex items-center gap-1.5">
              <input
                type="radio"
                name={`test-gate-${agentId}`}
                value={value}
                checked={gate === value}
                disabled={!mayChangeGate || setGate.isPending}
                onChange={() => changeGate(value)}
              />
              {value === "warn"
                ? t("Warn when publishing", "Beim Veröffentlichen warnen")
                : t("Block publishing", "Veröffentlichen sperren")}
            </label>
          ))}
          <ApplyBadge when="now" />
        </fieldset>

        {latestSuite && (
          <LastRunLine suite={latestSuite} onDraft={draftSuite?.id === latestSuite.id} />
        )}

        {cases.length === 0 ? (
          <p className="py-6 text-center text-sm text-muted-foreground">
            {t(
              "No test cases yet. Add one to check what the agent answers.",
              "Noch keine Testfälle. Lege einen an, um die Antworten des Agenten zu prüfen.",
            )}
          </p>
        ) : (
          <ul className="divide-y divide-border/60">
            {cases.map((c) => (
              <li key={c.id} className="flex items-start gap-3 py-3">
                <VerdictIcon verdict={c.lastResult?.verdict} />
                <button
                  type="button"
                  onClick={() => setDetails(c.id)}
                  className="min-w-0 flex-1 text-left"
                >
                  <div className="truncate text-sm font-medium">{c.title}</div>
                  {c.lastResult?.reason && (
                    <div className="mt-0.5 text-xs text-muted-foreground">
                      {storedReason(c.lastResult.reason, t)}
                    </div>
                  )}
                </button>
                {mayManage && (
                  <div
                    className="flex shrink-0 gap-1"
                    title={blocked ? gateManageText(t) : undefined}
                  >
                    <Button
                      variant="ghost"
                      size="icon"
                      aria-label={t("Edit test case", "Testfall bearbeiten")}
                      disabled={blocked}
                      onClick={() => setForm({ testCase: c })}
                    >
                      <Pencil />
                    </Button>
                    <Button
                      variant="ghost"
                      size="icon"
                      aria-label={t("Archive test case", "Testfall archivieren")}
                      disabled={blocked || archive.isPending}
                      onClick={() => archiveCase(c.id)}
                    >
                      <Trash2 />
                    </Button>
                  </div>
                )}
              </li>
            ))}
          </ul>
        )}

        <p className="text-xs text-muted-foreground">
          {t(
            "Tests check the agent's configuration; documents and skill files are not covered.",
            "Tests prüfen die Konfiguration des Agenten; Dokumente und Skill-Dateien werden nicht abgedeckt.",
          )}
        </p>
        <p className="text-xs text-muted-foreground">
          {t(
            "Test runs use the same queue as real work and can delay it.",
            "Testläufe nutzen dieselbe Warteschlange wie echte Arbeit und können sie verzögern.",
          )}
        </p>
      </Panel>

      {form && (
        <Modal
          title={
            form.testCase
              ? t("Edit test case", "Testfall bearbeiten")
              : t("New test case", "Neuer Testfall")
          }
          onClose={() => setForm(null)}
        >
          <AgentTestCaseForm
            agentId={agentId}
            caseId={form.testCase?.id}
            initial={form.testCase}
            onSaved={() => setForm(null)}
            onCancel={() => setForm(null)}
          />
        </Modal>
      )}
      {detailCase && (
        <CaseDetails agentId={agentId} testCase={detailCase} onClose={() => setDetails(null)} />
      )}
    </>
  );
}

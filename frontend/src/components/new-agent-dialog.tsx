import { fill } from "@/components/connections/texts";
import { loginFieldLabelOf } from "@/components/connections/login-fields";
import { type ReactNode, useEffect, useMemo, useRef, useState } from "react";
import { useNavigate } from "@tanstack/react-router";
import { useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";
import {
  Check,
  ChevronLeft,
  LayoutGrid,
  ChevronRight,
  Clock,
  Plug,
  Shield,
  ShieldCheck,
  Sparkles,
  Trash2,
  User,
  Webhook,
  Wrench,
  X,
  Zap,
} from "lucide-react";
import { toast } from "sonner";
import {
  AgentIdentityFields,
  AVATAR_COLORS,
  Field,
  type AgentIdentity,
} from "@/components/agent-identity-fields";
import { AgentAvatar, hueFromOklch } from "@/components/agent-avatar";
import { SystemConnectDialog } from "@/components/systems/system-connect-dialog";
import { type GallerySystem, SystemGallery } from "@/components/systems/system-gallery";
import { connectErrorText, refusalText } from "@/components/systems/system-texts";
import { ModelPicker } from "@/components/model-picker";
import { chatModels } from "@/lib/model-capability";
import { CronBuilder } from "@/components/cron-builder";
import { LoginSelect } from "@/components/login-select";
import { CredentialPicker } from "@/components/credential-picker";
import { type LoginOwner, useHasLogin } from "@/lib/login-options";
import { AgentTemplateGallery, type GalleryView } from "@/components/agent-template-gallery";
import {
  CapaTriggerChoices,
  capaTriggerDraft,
  capaTriggerEvent,
} from "@/components/capa-trigger-choices";
import { eventSourceName } from "@/components/polled-event-trigger";
import { type TriggerSettings, settingProblems } from "@/components/trigger-settings";
import {
  TemplateTriggerList,
  templateTriggerBody,
  templateTriggerProblems,
  templateTriggerRows,
} from "@/components/template-trigger-settings";
import {
  type PersonalTemplateDTO,
  type TemplateAgentPreview,
  type TriggerOffDTO,
  useAgentTemplates,
  useCreateAgent,
  useCreateAgentTrigger,
  useDepartments,
  useDepartmentTools,
  useHirePersonalTemplate,
  useInstantiateAgentTemplate,
  useMcpConnections,
  useTriggerEvents,
  useModelProviders,
  useModels,
  useMyPersonalDepartment,
  useOpenMyPersonalDepartment,
  usePersonalTemplates,
} from "@/lib/hooks";
import { useMay } from "@/lib/governance-hooks";
import {
  TemplateLoginFields,
  type TemplateLoginSource,
  useTemplateLogins,
} from "@/components/personal-template-logins";
import { hireErrorText } from "@/lib/personal-hire";
import { ApiError } from "@/lib/api";
import { errorCode } from "@/lib/hire-error";
import {
  type CatalogItemDTO,
  type CatalogKind,
  droppedNote,
  useAgentCopyPreview,
  useHireCopy,
  useTemplateCatalog,
} from "@/lib/hooks-agent-templates";
import { useSetAgentNarrowing } from "@/lib/hooks-agent-detail";
import { usePublishHireFollowUps } from "@/lib/agent-versions";
import { resolveTranslation, useLang, useT } from "@/lib/i18n";
import { connectionKeys, loginForAnotherAgent } from "@/lib/connections";
import {
  type PendingSystemConnect,
  type SystemEntry,
  connectTestFailure,
  systemKeys,
  useSystems,
} from "@/lib/systems";
import { WasDarfErSection } from "@/components/guardrails/was-darf-er-section";
import {
  ruleForSave,
  understoodAs,
  type AgentGuardrails,
  type GuardrailRule,
  type GuardrailSet,
  type RuleStatus,
} from "@/lib/guardrail-rules";
import {
  setForSave,
  useCheckRules,
  useGuardrailCatalog,
  useInterpretRule,
} from "@/lib/guardrails-api";
import { mcpToolsFromConnections, type McpTool } from "@/lib/permissions";
import { thresholdField, valueSpecByName } from "@/lib/value-spec";
import { useOrgTimezone } from "@/lib/timezones";
import { cn } from "@/lib/utils";

// A tool's real guardrail is its per-tool approval threshold in `narrowing`,
// not a free-text field -- see new-agent-dialog's "Guardrail" label below.
const DEFAULT_CRON = "0 9 * * 1-5";

/** A template the wizard offers for the chosen department. */
interface TemplateOption {
  capaId: string;
  label: string;
  summary: string;
  agent: TemplateAgentPreview;
  /** Set for a personal template: its hire token and the logins it needs. */
  personal?: PersonalTemplateDTO;
  /** Set for a department template that connects to capas: the organisation
   *  logins it needs. */
  connections?: TemplateLoginSource;
  /** Set for an existing agent: a copy of it is hired (`/hire-copy`). */
  copy?: CatalogItemDTO;
}

/** The gallery key of an agent to copy: never mistaken for a capa id. */
const copyKey = (agentId: string) => `agent:${agentId}`;

/** The member's personal department as a copy's target before it exists:
 *  opened when the copy is hired into it. */
const MINE_TARGET = "personal:new";

/** A department the wizard offers. */
type DepartmentChoice = { id: string; name: string; kind?: string };

/** Where the start step's switch was left, per browser. */
const VIEW_KEY = "oc8-hire-template-view";

function storedView(): GalleryView {
  try {
    return window.localStorage.getItem(VIEW_KEY) === "agents" ? "agents" : "capas";
  } catch {
    return "capas";
  }
}

/** The template a dialog opens with, past the start step: an installed capa
 *  template (`capa_installed`) or an agent to copy. */
export interface InitialTemplate {
  kind: CatalogKind;
  id: string;
}

/** A new agent's rules before the person sets any: the Ausgewogen tile. */
const NO_RULES: GuardrailSet = { schemaVersion: 1, basic: "ausgewogen", rules: [] };

/** No template picked: `useTemplateLogins` needs one to hold state for. */
const NO_TEMPLATE: PersonalTemplateDTO = {
  capaId: "",
  name: "",
  label: "",
  summary: "",
  hireToken: "",
  grants: { tools: [], skills: [] },
  agent: { name: "", roleTitle: "", mission: "", triggers: [] },
  connectionsAny: [],
  connectionsOptional: [],
};

function wizardSteps(t: (en: string, de?: string) => string) {
  return [
    {
      key: "start",
      title: t("Start", "Start"),
      subtitle: t("From scratch or from a template?", "Von Grund auf oder aus einer Vorlage?"),
      icon: LayoutGrid,
    },
    {
      key: "identity",
      title: t("Name & Role", "Name & Rolle"),
      subtitle: t("Who is this agent?", "Wer ist dieser Agent?"),
      icon: User,
    },
    {
      key: "model",
      title: t("Choose LLM", "LLM wählen"),
      subtitle: t("Which model should think?", "Welches Modell soll denken?"),
      icon: Sparkles,
    },
    {
      key: "tools",
      title: t("Tools (MCP)", "Tools (MCP)"),
      subtitle: t("What should it work with?", "Womit soll er arbeiten?"),
      icon: Wrench,
    },
    {
      key: "rules",
      title: t("What may it do?", "Was darf er?"),
      subtitle: t("On its own, with approval or never.", "Selbstständig, mit Freigabe oder nie."),
      icon: ShieldCheck,
    },
    {
      key: "launch",
      title: t("Trigger & review", "Auslöser & Prüfen"),
      subtitle: t("When it works, then go live.", "Wann er arbeitet, dann live."),
      icon: Shield,
    },
  ];
}

export function NewAgentDialog({
  open,
  onOpenChange,
  defaultDepartmentId,
  initialTemplate,
  onHired,
}: {
  open: boolean;
  onOpenChange: (v: boolean) => void;
  // Pre-selects the department step when opened from a department's own
  // page (the "Hire" button there) instead of falling back to whichever
  // department happens to load first -- still just a default, the picker
  // itself stays open to change.
  defaultDepartmentId?: string;
  /** Opens with this template picked, past the start step (the Copilot's
   *  suggestion). A capa template not installed yet is installed first. */
  initialTemplate?: InitialTemplate;
  /** Called once an agent is hired, instead of going to its page: the
   *  caller (the Copilot's template card) stays where it is and links it. */
  onHired?: (agent: { id: string; name: string }) => void;
}) {
  const { data: allModels = [] } = useModels();
  // A speech model never runs an agent (spec 2026-11-27 §9), nor is it the
  // preselected first one.
  const models = useMemo(() => chatModels(allModels), [allModels]);
  const { data: providers = [] } = useModelProviders();
  // The tools a new agent CAN be handed are the tenant's real MCP
  // connections -- never a static vendor catalog (see permissions-panel.tsx,
  // which sources the same way). Selecting a tool here grants it through the
  // agent's narrowing (see `frameState`) and also lists it on
  // `presentation.tools` for the profile card / summary.
  const { data: connections = [] } = useMcpConnections();
  const mcpTools = useMemo(() => mcpToolsFromConnections(connections), [connections]);
  const valueSpecs = useMemo(() => valueSpecByName(connections), [connections]);
  const connectedNames = useMemo(
    () => new Set(connections.filter((c) => c.connected).map((c) => c.name)),
    [connections],
  );
  // Department picker for the new agent, not a paginated list view.
  const { data: departmentsPage } = useDepartments({ pageSize: 200 });
  const may = useMay();
  // The member's own personal department is hired into like any other; the
  // department list never returns it, so it is added here.
  const { data: mine } = useMyPersonalDepartment(may("department:own"));
  const departments = useMemo(() => {
    const listed = departmentsPage?.items ?? [];
    const own = mine?.department;
    return own && !own.deletedAt ? [own, ...listed.filter((d) => d.id !== own.id)] : listed;
  }, [departmentsPage, mine]);
  const createAgent = useCreateAgent();
  const createTrigger = useCreateAgentTrigger();
  const setNarrowing = useSetAgentNarrowing();
  const publishHire = usePublishHireFollowUps();
  const navigate = useNavigate();
  const t = useT();

  const [step, setStep] = useState(0);
  const [identity, setIdentity] = useState<AgentIdentity>({
    name: "",
    role: "",
    description: "",
    departmentId: "",
    avatarIdx: 0,
  });
  // The template the wizard was filled from ("" = none): a personal
  // template in the member's personal department, a department template
  // elsewhere. Changing anything after picking it is the person's choice.
  const [templateId, setTemplateId] = useState("");
  const selectedDept = departments.find((d) => d.id === identity.departmentId);
  // A copy may go to the member's personal department before it is opened:
  // it is offered as a target (`MINE_TARGET`) and opened on hire, never on
  // picking the agent.
  const toMine = identity.departmentId === MINE_TARGET;
  const isPersonalDept = selectedDept?.kind === "personal" || toMine;
  // The department a request may name: none yet for an unopened personal one.
  const targetId = toMine ? "" : identity.departmentId;
  // Every template the person may start from, whatever department is
  // picked: personal ones (hired into their personal department) and, for
  // whoever manages capas, the department templates. A template is never
  // used up: it stays here for the next hire.
  const { data: personalTemplates } = usePersonalTemplates(open && !!mine?.enabled);
  const { data: deptTemplates } = useAgentTemplates(open && may("plugin:manage"));
  // The start step's switch: capa templates, or the agents the person sees
  // and those shared as templates (a copy of one is hired).
  const initialCopy = !!initialTemplate && initialTemplate.kind !== "capa_installed";
  const [view, setViewState] = useState<GalleryView>(() => (initialCopy ? "agents" : storedView()));
  function setView(next: GalleryView) {
    setViewState(next);
    try {
      window.localStorage.setItem(VIEW_KEY, next);
    } catch {
      /* noop */
    }
  }
  const agentCatalog = useTemplateCatalog("agents", open && (view === "agents" || initialCopy));
  const copyOptions: TemplateOption[] = useMemo(
    () =>
      (Array.isArray(agentCatalog.data) ? agentCatalog.data : [])
        .filter((item) => item.kind === "agent" || item.kind === "agent_shared")
        .map((item) => ({
          capaId: copyKey(item.id),
          label: item.label,
          summary: item.summary,
          // Filled from the preview once picked.
          agent: { name: item.label, roleTitle: item.roleTitle, mission: "", triggers: [] },
          copy: item,
        })),
    [agentCatalog.data],
  );
  const capaOptions: TemplateOption[] = useMemo(
    () => [
      ...(Array.isArray(personalTemplates) ? personalTemplates : []).map((tpl) => ({
        capaId: tpl.capaId,
        label: tpl.label,
        summary: tpl.summary,
        agent: tpl.agent,
        personal: tpl,
      })),
      ...(Array.isArray(deptTemplates) ? deptTemplates : []).map((tpl) => ({
        capaId: tpl.capaId,
        label: tpl.label,
        summary: tpl.summary,
        agent: tpl.agent,
        ...((tpl.connectionsAny?.length ?? 0) + (tpl.connectionsOptional?.length ?? 0) > 0
          ? {
              connections: {
                capaId: tpl.capaId,
                connectionsAny: tpl.connectionsAny ?? [],
                connectionsOptional: tpl.connectionsOptional ?? [],
                connectionsSeveral: tpl.connectionsSeveral,
              },
            }
          : {}),
      })),
    ],
    [personalTemplates, deptTemplates],
  );
  const templateOptions = useMemo(
    () => [...capaOptions, ...copyOptions],
    [capaOptions, copyOptions],
  );
  const picked = templateOptions.find((o) => o.capaId === templateId) ?? null;
  // A copy of an agent: what it fills the wizard with, for the department
  // picked (the logins it may bind there).
  const copyPreview = useAgentCopyPreview(picked?.copy?.id ?? null, targetId);
  const preview = picked?.copy ? copyPreview.data : undefined;
  const template: TemplateOption | null = useMemo(() => {
    if (!picked?.copy) return picked;
    return {
      ...picked,
      agent: preview
        ? {
            name: preview.name,
            roleTitle: preview.roleTitle,
            mission: preview.mission,
            triggers: preview.triggers,
          }
        : picked.agent,
      connections: {
        // Other department, other logins on offer: the choices start over.
        capaId: `${picked.capaId}@${identity.departmentId}`,
        connectionsAny: [],
        connectionsOptional: preview?.connectionsOptional ?? [],
      },
    };
  }, [picked, preview, identity.departmentId]);
  const copySource = template?.copy ?? null;
  // A template or a copy brings its own settings and its hire takes no
  // rules from the wizard: a template starts from its department's, a copy
  // also from the source's (as far as they fit); both are changed on the
  // agent's page once it is hired.
  const steps = wizardSteps(t).filter((s) => s.key !== "rules" || !template);
  const personalTemplate = template?.personal ?? null;
  // A personal template is hired into the personal department, a
  // department template into any other one; from scratch, anywhere.
  // A copy goes where the person hiring may hire, whatever department the
  // agent is in: a standard department, or their own personal one while
  // personal departments are on.
  // Their personal department is a target even before it is opened.
  const minePending = !!mine?.enabled && !mine.department;
  const mineLabel = t("My personal department", "Meine persönliche Abteilung");
  const copyTargets: DepartmentChoice[] = useMemo(
    () => [
      ...departments.filter((d) => d.kind !== "personal" || !!mine?.enabled),
      ...(minePending ? [{ id: MINE_TARGET, name: mineLabel, kind: "personal" }] : []),
    ],
    [departments, mine?.enabled, minePending, mineLabel],
  );
  const departmentChoices: DepartmentChoice[] = useMemo(
    () =>
      !template
        ? departments
        : template.copy
          ? copyTargets
          : departments.filter((d) => (d.kind === "personal") === !!template.personal),
    [departments, template, copyTargets],
  );
  const openMine = useOpenMyPersonalDepartment();
  // An administrator may hand their own personal assistant any tool: what
  // the personal frame lacks is added to it on hire (they may change that
  // frame anyway). Everyone else picks from what the frame offers.
  const isAdmin = may("department:manage");
  // The logins a template is bound to at hire: a member's own for a personal
  // one, the organisation's for a department one.
  const loginSource = personalTemplate ?? template?.connections ?? null;
  const logins = useTemplateLogins(loginSource ?? NO_TEMPLATE, isAdmin && !!personalTemplate);
  const qc = useQueryClient();
  const hireCopy = useHireCopy();
  // The copy's name, role and instructions come with its preview: filled in
  // once, when it first arrives for the agent picked.
  const [prefillFor, setPrefillFor] = useState("");
  // The personal department was opened on hire (R14/R17): the person now
  // confirms the copy with that department's preview.
  const [confirmMine, setConfirmMine] = useState(false);
  const [initialApplied, setInitialApplied] = useState(false);
  const hirePersonal = useHirePersonalTemplate();
  const instantiate = useInstantiateAgentTemplate();
  const [llm, setLlm] = useState<string>("");
  const [tools, setTools] = useState<string[]>([]);
  // "Was darf er?": the new agent's rules, sent with the hire. Starts at the
  // Ausgewogen tile; the server adds the department's own on top.
  const [rulesSet, setRulesSet] = useState<GuardrailSet>(NO_RULES);
  // Systems checked in "System verbinden" during this hire, by tool key:
  // the hire call connects them (`connect`). Nothing is saved before it.
  const [pendingConnects, setPendingConnects] = useState<Record<string, PendingSystemConnect>>({});
  // The system "System verbinden" is open for.
  const [connecting, setConnecting] = useState<SystemEntry | null>(null);
  const { lang } = useLang();
  const [trigger, setTrigger] = useState("on-demand");
  // A trigger a capa brings (`capaTriggerId`): its settings and task.
  const { data: triggerEvents } = useTriggerEvents();
  const [eventSettings, setEventSettings] = useState<TriggerSettings>({});
  const [eventTask, setEventTask] = useState("");
  const [showEventProblems, setShowEventProblems] = useState(false);
  // What the person changed in the settings of the template's triggers, by
  // the trigger's position in the template.
  const [templateSettings, setTemplateSettings] = useState<Record<number, TriggerSettings>>({});
  const [showTemplateProblems, setShowTemplateProblems] = useState(false);
  const templateRows = useMemo(
    () =>
      template ? templateTriggerRows(template.agent.triggers, logins.chosen, triggerEvents) : [],
    // `logins.chosen` is a new array each render: compare what it holds.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [template, logins.chosen.join(","), triggerEvents],
  );
  const [cronExpression, setCronExpression] = useState(DEFAULT_CRON);
  // The zone the schedule is read in: the organisation's unless picked.
  const orgTimezone = useOrgTimezone();
  const [pickedZone, setPickedZone] = useState<string | null>(null);
  const timezone = pickedZone ?? orgTimezone;
  // Per-tool login choice + approval cap, keyed like `tools` -- the same
  // by-name convention NarrowingEditor uses (agents.$id.tsx): the tool key IS
  // the tool's connection name. Tool selection here GRANTS access via
  // `narrowing` at creation time; a picked login becomes the agent's fixed
  // access for the tool (POST /mcp/logins with the new agent's id) once the
  // agent exists. Without a pick the agent uses the login enabled for its
  // department.
  const { data: deptTools } = useDepartmentTools(targetId);
  const frameTools = (deptTools?.tools ?? {}) as Record<string, Record<string, unknown>>;
  // Every system oc8 offers, as the department hired into sees it: what is
  // connected for it already and who may connect the rest.
  const systemsQuery = useSystems({ departmentId: targetId || undefined }, open && !template);
  // Whether the hire has a login to reuse for a system: the same ones the
  // card's login dropdown offers (the person's own, the organisation's).
  const hasLogin = useHasLogin({
    departmentId: identity.departmentId,
    personal: isPersonalDept,
    enabled: open && !template,
  });
  const [credentialId, setCredentialId] = useState<Record<string, string>>({});
  // Whose login was picked per tool: the person's own is bound with their
  // consent to share it, an organisation one through the login endpoint.
  const [credentialOwner, setCredentialOwner] = useState<Record<string, LoginOwner>>({});
  // The tool whose new organisation login is being created inline.
  const [creatingLoginFor, setCreatingLoginFor] = useState<string | null>(null);
  // Picking (or creating) a login happens inline via CredentialPicker --
  // the same "select or create new" control the Capa setup form uses, not
  // a stacked modal, and no free-text scopes field (live user feedback:
  // asking for raw tool-call names "das bekommt doch kein mitarbeiter hin").
  // That form saves an organisation login (`POST /credentials`, secret:manage)
  // which serves no department yet, so binding it needs integration:manage:
  // offered to who holds both. Anyone else connects in the connect dialog.
  const mayCreateOrgLogin = may("secret:manage") && may("integration:manage");

  // The rules step: before the agent exists, the department is the context
  // of every catalog, check and interpret call. Each check result is paired
  // with the rule that was sent, so a status only ever counts for that
  // content (`currentStatus`).
  const rulesIndex = steps.findIndex((s) => s.key === "rules");
  const onRules = open && rulesIndex >= 0 && step >= rulesIndex && !!identity.departmentId;
  const rulesTarget = useMemo(
    () => (onRules ? { departmentId: identity.departmentId } : null),
    [onRules, identity.departmentId],
  );
  // A tool the department switched off is not granted (`frameState`), so
  // no rule can name it.
  const grantable = useMemo(
    () => tools.filter((key) => frameTools[key]?.enabled !== false || (isPersonalDept && isAdmin)),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [tools, deptTools, isPersonalDept, isAdmin],
  );
  const catalog = useGuardrailCatalog(grantable, rulesTarget);
  const interpretRule = useInterpretRule();
  const checkRules = useCheckRules();
  const checkRulesRef = useRef(checkRules);
  checkRulesRef.current = checkRules;
  const checkSeq = useRef(0);
  const [checked, setChecked] = useState<Record<string, RuleStatus>>({});
  useEffect(() => {
    if (!rulesTarget || rulesSet.rules.length === 0) return;
    const seq = ++checkSeq.current;
    const sent = rulesSet.rules.map(ruleForSave);
    const timer = setTimeout(() => {
      checkRulesRef.current
        .mutateAsync({
          rules: sent,
          connections: grantable,
          target: rulesTarget,
          ownActions: rulesSet.ownActions ?? [],
        })
        .then((results) => {
          if (seq !== checkSeq.current) return;
          const byId = new Map(sent.map((rule) => [rule.id, rule] as const));
          const next: Record<string, RuleStatus> = {};
          for (const result of results) {
            const rule = byId.get(result.id);
            if (rule) next[result.id] = { check: result.check, detail: result.detail, rule };
          }
          setChecked(next);
        })
        .catch(() => {
          /* no answer: the rules stay "being checked"; the server checks on hire */
        });
    }, 300);
    return () => clearTimeout(timer);
  }, [rulesSet.rules, rulesSet.ownActions, grantable, rulesTarget]);

  // Default the model / department selection once the lists load.
  useEffect(() => {
    // A copy runs on its source's model, or the organisation's default
    // when that is none ("" picks nothing): see the preview.
    if (!llm && models.length > 0 && !copySource) setLlm(models[0].id);
  }, [models, llm, copySource]);
  useEffect(() => {
    if (identity.departmentId || departments.length === 0) return;
    const preselected =
      defaultDepartmentId && departments.some((d) => d.id === defaultDepartmentId)
        ? defaultDepartmentId
        : departments[0].id;
    setIdentity((prev) => ({ ...prev, departmentId: preselected }));
  }, [departments, identity.departmentId, defaultDepartmentId]);

  useEffect(() => {
    if (!preview || !picked?.copy || prefillFor !== picked.capaId || confirmMine) return;
    setPrefillFor("");
    setIdentity((prev) => ({
      ...prev,
      name: preview.name,
      role: preview.roleTitle,
      description: preview.mission,
    }));
    // The model the copy runs on unless the person picks another.
    setLlm(preview.modelConfigId ?? "");
  }, [preview, picked, prefillFor, confirmMine]);

  // Once the personal department is opened, its preview fills what the
  // person could not see before: the instructions (unless they wrote their
  // own) and the model (unless they picked one).
  const [filledMine, setFilledMine] = useState(false);
  // Whether the person picked a model themselves (the list preselects one).
  const [modelPicked, setModelPicked] = useState(false);
  useEffect(() => {
    if (!confirmMine || filledMine || !preview) return;
    setFilledMine(true);
    setIdentity((prev) =>
      prev.description.trim() ? prev : { ...prev, description: preview.mission },
    );
    if (!modelPicked) setLlm(preview.modelConfigId ?? "");
  }, [confirmMine, filledMine, preview, modelPicked]);

  // Opened with a template picked: straight to its first wizard step, once
  // the template is listed.
  useEffect(() => {
    if (!open) {
      setInitialApplied(false);
      return;
    }
    if (!initialTemplate || initialApplied) return;
    const key =
      initialTemplate.kind === "capa_installed" ? initialTemplate.id : copyKey(initialTemplate.id);
    if (!templateOptions.some((o) => o.capaId === key)) return;
    setInitialApplied(true);
    pickTemplate(key);
    setStep(1);
    // `pickTemplate` is a new function each render; the options say when to run.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, initialTemplate, initialApplied, templateOptions]);

  // Closed without hiring: the values checked for the hire are dropped with
  // the systems they were picked for. Cancel leaves nothing behind.
  useEffect(() => {
    if (open) return;
    setConnecting(null);
    // A finished or abandoned hire's request (passwords included) is let go.
    createAgent.reset();
    instantiate.reset();
    const keys = Object.keys(pendingConnects);
    if (keys.length === 0) return;
    setTools((prev) => prev.filter((key) => !keys.includes(key)));
    setPendingConnects({});
    // Only closing drops them.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  // Deterministic-ish avatar color based on name
  useEffect(() => {
    if (!identity.name) return;
    const sum = [...identity.name].reduce((s, c) => s + c.charCodeAt(0), 0);
    const nextIdx = sum % AVATAR_COLORS.length;
    setIdentity((prev) => (prev.avatarIdx === nextIdx ? prev : { ...prev, avatarIdx: nextIdx }));
  }, [identity.name]);

  if (!open) return null;

  /** Drops the rules on a tool no longer picked: the hire would refuse them. */
  function dropRulesOn(id: string) {
    setRulesSet((prev) => ({
      ...prev,
      rules: prev.rules.filter((r) => r.scope.connection !== id),
    }));
  }

  /** Forgets the values checked for a system this hire was to connect. */
  function dropPending(id: string) {
    setPendingConnects((prev) => {
      if (!(id in prev)) return prev;
      const next = { ...prev };
      delete next[id];
      return next;
    });
  }

  function toggleTool(id: string) {
    if (tools.includes(id)) {
      dropRulesOn(id);
      dropPending(id);
    }
    setTools((t) => (t.includes(id) ? t.filter((x) => x !== id) : [...t, id]));
  }

  function removeTool(id: string) {
    setTools((t) => t.filter((x) => x !== id));
    dropRulesOn(id);
    dropPending(id);
    setCredentialId((s) => {
      const next = { ...s };
      delete next[id];
      return next;
    });
  }

  function reset() {
    setStep(0);
    setTemplateId("");
    setPrefillFor("");
    setConfirmMine(false);
    setFilledMine(false);
    setModelPicked(false);
    setIdentity((prev) => ({ ...prev, name: "", role: "", description: "" }));
    setTools([]);
    setRulesSet(NO_RULES);
    setChecked({});
    setLlm(models[0]?.id ?? "");
    setTrigger("on-demand");
    setEventSettings({});
    setEventTask("");
    setShowEventProblems(false);
    setTemplateSettings({});
    setShowTemplateProblems(false);
    setCronExpression(DEFAULT_CRON);
    setCredentialId({});
    setCredentialOwner({});
    setPendingConnects({});
    setConnecting(null);
  }

  function pickCredential(toolKey: string, picked: string, owner: LoginOwner = "organisation") {
    setCredentialId((s) => {
      const next = { ...s };
      if (picked) next[toolKey] = picked;
      else delete next[toolKey];
      return next;
    });
    setCredentialOwner((s) => ({ ...s, [toolKey]: owner }));
  }

  // The picked logins become the new agent's fixed access, one per tool.
  async function fixLogins(agentId: string) {
    for (const [toolKey, picked] of Object.entries(credentialId)) {
      if (!tools.includes(toolKey)) continue;
      // The hire call connected it and bound its new login already.
      if (toolKey in pendingConnects) continue;
      const credentialType = connections.find((c) => c.name === toolKey)?.credentialType;
      if (!credentialType) continue;
      const own = credentialOwner[toolKey] === "me";
      try {
        // The agent's own access route for either owner: it asks for the
        // right to change this agent (what hiring it needs), and for an
        // organisation login that the department offers it or that an
        // administrator binds it. `POST /mcp/logins` writes the same row
        // but wants integration:manage from every hirer.
        await api.put(
          `/agents/${encodeURIComponent(agentId)}/tool-access/${encodeURIComponent(toolKey)}`,
          own
            ? { mode: "fixed", credentialId: picked, confirmShare: true }
            : { mode: "fixed", credentialId: picked },
        );
      } catch (err) {
        const refused = err instanceof ApiError && err.status === 403;
        toast.error(
          t(
            "Agent hired, but its login could not be set",
            "Agent eingestellt, aber sein Zugang konnte nicht gesetzt werden",
          ),
          {
            description: `${toolKey}: ${
              loginForAnotherAgent(err)
                ? t(
                    "This login belongs to another agent alone. Connect a new one for this agent.",
                    "Dieser Zugang gehört allein einem anderen Agenten. Verbinde einen neuen für diesen Agenten.",
                  )
                : refused && !own
                  ? t(
                      "This organisation login is not enabled for this department. An administrator can enable it under Connections; until then the agent uses the department's login.",
                      "Dieser Organisationszugang ist für diese Abteilung nicht freigegeben. Eine Administratorin oder ein Administrator kann ihn unter Verbindungen freigeben; bis dahin nutzt der Agent den Zugang der Abteilung.",
                    )
                  : err instanceof Error
                    ? err.message
                    : String(err)
            }`,
          },
        );
      }
    }
  }

  // A tool the department's frame enables is inherited as the frame sets it.
  // One the frame doesn't name at all is granted to this agent alone (an
  // agent-exclusive grant, `narrowing_within_frame`), with the guardrails
  // picked when adding it. One the frame names but turned off can't be
  // granted: a narrowing never widens the frame.
  function frameState(key: string): "enabled" | "absent" | "disabled" {
    const frame = frameTools[key];
    if (!frame) return "absent";
    return frame.enabled ? "enabled" : "disabled";
  }

  // A personal department's frame is closed: a member picks from what it
  // offers, an administrator from everything (added to the frame on hire).
  function mayPick(key: string): boolean {
    return !isPersonalDept || isAdmin || frameState(key) === "enabled";
  }

  // "Womit soll er arbeiten?": every system oc8 offers, then the custom MCP
  // servers that are no catalogue system (R14), which toggle only.
  const catalogue = Array.isArray(systemsQuery.data) ? systemsQuery.data : [];
  const catalogueKeys = new Set(catalogue.map((entry) => entry.toolKey));
  const connectionNames = new Set(connections.map((c) => c.name));
  const notOffered = t(
    "Your personal department does not offer this system.",
    "Deine persönliche Abteilung bietet dieses System nicht an.",
  );

  /** Signed in to elsewhere (OAuth) and already there: it toggles. */
  function signedInAlready(entry: SystemEntry): boolean {
    return entry.connectVia === "oauth" && connectionNames.has(entry.toolKey);
  }

  /** Installed, and the hire has a login for it to reuse: picked like a
   *  connected one, its login chosen on its card. */
  function reusable(entry: SystemEntry): boolean {
    return (
      entry.connectVia === "window" &&
      connectionNames.has(entry.toolKey) &&
      hasLogin(entry.credentialType)
    );
  }

  /** The catalogue system behind a tool key, when "System verbinden"
   *  connects it. */
  function windowSystem(key: string): SystemEntry | undefined {
    const entry = catalogue.find((e) => e.toolKey === key);
    return entry?.connectVia === "window" ? entry : undefined;
  }

  /** Why a catalogue system can't be picked here, or undefined. */
  function systemMuted(entry: SystemEntry): string | undefined {
    if (!mayPick(entry.toolKey)) return notOffered;
    if (entry.connectedScope !== null || entry.connectVia === "window") return undefined;
    if (signedInAlready(entry)) return undefined;
    return entry.connectVia === "oauth"
      ? t(
          "A person signs in to connect it, under Connections.",
          "Zum Verbinden meldet sich eine Person an, unter Verbindungen.",
        )
      : refusalText("not_allowed", t);
  }

  const gallerySystems: GallerySystem[] = [
    ...catalogue.map((entry) => {
      const pending = entry.toolKey in pendingConnects && tools.includes(entry.toolKey);
      return {
        entry,
        key: entry.toolKey,
        label: entry.label,
        summary: resolveTranslation(entry.summary, entry.summaryTranslations, lang),
        category: entry.category,
        inUse: tools.includes(entry.toolKey) && !pending,
        pending,
        muted: systemMuted(entry),
        ...(signedInAlready(entry) || reusable(entry) ? { connected: true } : {}),
      };
    }),
    ...mcpTools
      .filter((tool) => !catalogueKeys.has(tool.id))
      .map((tool) => ({
        entry: null,
        key: tool.id,
        label: tool.name,
        summary: tool.desc,
        category: null,
        inUse: tools.includes(tool.id),
        pending: false,
        muted: mayPick(tool.id) ? undefined : notOffered,
      })),
  ];

  // The picked systems as cards below the gallery: a login to choose, or
  // "Connecting on hire" for one the hire connects.
  const selectedCards = [
    ...mcpTools.filter((i) => tools.includes(i.id)),
    ...tools
      .filter((key) => !mcpTools.some((i) => i.id === key))
      .map((key) => ({
        id: key,
        name:
          pendingConnects[key]?.label ??
          catalogue.find((entry) => entry.toolKey === key)?.label ??
          key,
        icon: Plug,
      })),
  ];

  function pickSystem(system: GallerySystem) {
    const { entry, key } = system;
    if (system.inUse || system.pending) {
      removeTool(key);
      return;
    }
    if (!entry || entry.connectedScope !== null || signedInAlready(entry) || reusable(entry)) {
      toggleTool(key);
      if (entry?.connectedCredentialId) pickCredential(key, entry.connectedCredentialId);
      return;
    }
    if (entry.connectVia === "window") setConnecting(entry);
  }

  // Adds tools to the personal department's frame (an administrator hiring
  // into their own one), so the hire stays within it. The owner's own write
  // applies at once. The entry is written open (read and modify on, no
  // threshold, no lists): this frame is the admin floor for the owner's own
  // agents only, the admin is choosing to hand the tool over here, and what
  // the new agent may do on it is its rules -- the "Was darf er?" step,
  // Ausgewogen unless changed. A capa's recommended preset is no longer
  // copied in: it would only be a second, hidden place deciding.
  async function widenPersonalFrame(keys: string[]) {
    if (keys.length === 0) return;
    const path = `/departments/${encodeURIComponent(identity.departmentId)}/tools`;
    const current = (await api.get<{ tools: Record<string, Record<string, unknown>> }>(path)).tools;
    const next = { ...current };
    for (const key of keys) {
      next[key] = {
        ...(next[key] ?? {}),
        enabled: true,
        read: true,
        modify: true,
        approval_eur: null,
        approval_actions: [],
        only: [],
        conditions: [],
        limits: [],
      };
    }
    await api.put(path, { tools: next });
    await qc.invalidateQueries({ queryKey: ["departments", identity.departmentId, "tools"] });
  }

  function inheritedNarrowing(): Record<string, unknown> {
    const toolsPayload: Record<string, unknown> = {};
    for (const key of tools) {
      if (frameState(key) !== "enabled") continue;
      const frame = frameTools[key];
      toolsPayload[key] = {
        enabled: true,
        read: !!frame.read,
        modify: !!frame.modify,
        ...thresholdField(
          key,
          (frame.approval_eur as number | null | undefined) ?? null,
          valueSpecs,
        ),
        connection_id: null,
      };
    }
    return toolsPayload;
  }

  // The tools granted to this agent alone, after the hire: assignment only
  // (`PUT /agents/{id}/narrowing` refuses guardrail fields) -- what the agent
  // may do on them is its rules.
  function agentOnlyNarrowing(widened: string[] = []): Record<string, unknown> {
    const toolsPayload: Record<string, unknown> = {};
    for (const key of tools) {
      if (frameState(key) !== "absent" && !widened.includes(key)) continue;
      toolsPayload[key] = { enabled: true, connection_id: null };
    }
    return toolsPayload;
  }

  function pickTemplate(capaId: string) {
    setTemplateId(capaId);
    setModelPicked(false);
    setTemplateSettings({});
    setShowTemplateProblems(false);
    setTools([]);
    setPendingConnects({});
    setRulesSet(NO_RULES);
    setChecked({});
    setCredentialId({});
    setCredentialOwner({});
    const option = templateOptions.find((o) => o.capaId === capaId);
    if (!option) return;
    setPrefillFor(option.copy ? capaId : "");
    setIdentity((prev) => ({
      ...prev,
      name: option.agent.name,
      role: option.agent.roleTitle,
      description: option.agent.mission,
      departmentId: departmentFor(option, prev.departmentId),
    }));
    // Hiring from a personal template needs the personal department listed.
    // A copy goes where the person hiring chooses, whatever the source's
    // department: its scope never opens one.
    if (option.personal && !mine?.department) openMine.mutate();
  }

  function pickStart(capaId: string) {
    if (capaId) {
      pickTemplate(capaId);
      return;
    }
    setPrefillFor("");
    if (templateId) {
      setTemplateId("");
      setIdentity((prev) => ({ ...prev, name: "", role: "", description: "" }));
    }
  }

  // The department a template is hired into: the personal one for a
  // personal template, else the current one if it fits, the one the wizard
  // was opened from, or the first standard department.
  function departmentFor(picked: TemplateOption, current: string): string {
    if (picked.personal) return mine?.department?.id ?? current;
    if (picked.copy) {
      if (copyTargets.some((d) => d.id === current)) return current;
      if (defaultDepartmentId && copyTargets.some((d) => d.id === defaultDepartmentId)) {
        return defaultDepartmentId;
      }
      return copyTargets[0]?.id ?? "";
    }
    const standard = departments.filter((d) => d.kind !== "personal");
    if (standard.some((d) => d.id === current)) return current;
    if (defaultDepartmentId && standard.some((d) => d.id === defaultDepartmentId)) {
      return defaultDepartmentId;
    }
    return standard[0]?.id ?? "";
  }

  // The login chosen for a capa the template connects to, when it is a stored
  // login: a trigger setting's choices (channels) are read through it.
  function templateTriggerLogin(source: string) {
    const conn = [
      ...(loginSource?.connectionsAny ?? []),
      ...(loginSource?.connectionsOptional ?? []),
    ].find((c) => c.integration === source);
    const credentialId = logins.loginFor[source];
    if (!conn || conn.kind !== "credential" || !credentialId) return undefined;
    return { credentialId, departmentId: targetId || undefined };
  }

  // A hire from a template: the template's tools, skills and triggers, with
  // what the person changed in the wizard on top. A personal template binds
  // the member's own login they chose in the tools step.
  async function finishFromTemplate(picked: TemplateOption) {
    if (Object.keys(templateTriggerProblems(templateRows, templateSettings, t)).length > 0) {
      setShowTemplateProblems(true);
      return;
    }
    const triggerSettings = templateTriggerBody(templateRows, templateSettings);
    const changed = triggerSettings.length > 0 ? { triggerSettings } : {};
    const overrides = {
      name: identity.name.trim(),
      roleTitle: identity.role,
      mission: identity.description,
      modelConfigId: llm || null,
      avatarColor: AVATAR_COLORS[identity.avatarIdx],
    };
    let agentId: string;
    let triggersOff: TriggerOffDTO[] = [];
    try {
      if (picked.copy) {
        if (toMine) {
          // A personal department not opened yet: the first click opens it
          // and moves the target there. Its preview -- triggers, logins,
          // what is left out -- is shown for the person to confirm; the copy
          // is hired only with the second click.
          const opened = await openMine.mutateAsync();
          if (!opened.department) throw new Error("personal department not opened");
          const openedId = opened.department.id;
          setIdentity((prev) => ({ ...prev, departmentId: openedId }));
          // The preview arriving now fills only what the person left
          // empty (`filledMine`), never over their own edits.
          setPrefillFor("");
          setConfirmMine(true);
          return;
        }
        // Never without a preview for the department hired into: its trigger
        // list is what the person confirmed, and its token pins it.
        if (!preview) return;
        // The model shown: the source's as the preview named it, or the
        // one the person picked; null is the organisation's default.
        const hired = await hireCopy.mutateAsync({
          sourceId: picked.copy.id,
          departmentId: identity.departmentId,
          ...overrides,
          ...logins.body(),
          // Choosing one's own login for a personal agent is the consent.
          ...(isPersonalDept ? { confirmShare: true } : {}),
          ...changed,
          ...(preview.triggerToken ? { triggerToken: preview.triggerToken } : {}),
        });
        agentId = hired.agentId;
        triggersOff = hired.triggersOff ?? [];
      } else if (picked.personal) {
        let hireToken = picked.personal.hireToken;
        const missing = logins.frameToolKeys();
        if (missing.length > 0) {
          await widenPersonalFrame(missing);
          // The offer names the frame's tools: take the fresh one.
          const fresh = await api.get<PersonalTemplateDTO[]>("/personal-department/templates");
          hireToken = fresh.find((tpl) => tpl.capaId === picked.capaId)?.hireToken ?? hireToken;
        }
        const hired = await hirePersonal.mutateAsync({
          capaId: picked.capaId,
          hireToken,
          ...overrides,
          ...logins.body(),
          confirmShare: true,
          ...changed,
        });
        agentId = hired.agentId;
        triggersOff = hired.triggersOff ?? [];
      } else {
        const hired = await instantiate.mutateAsync({
          capaId: picked.capaId,
          departmentId: identity.departmentId,
          ...overrides,
          ...(picked.connections ? logins.body() : {}),
          ...changed,
        });
        instantiate.reset();
        agentId = hired.agentId;
        triggersOff = hired.triggersOff ?? [];
      }
    } catch (err) {
      instantiate.reset();
      toast.error(t("Could not hire agent", "Agent konnte nicht eingestellt werden"), {
        description: picked.copy
          ? copyErrorText(err)
          : picked.personal
            ? hireErrorText(err, t)
            : String(err),
      });
      // What the wizard showed of the agent is stale: back to the start.
      if (picked.copy && copyGone(err)) {
        setTemplateId("");
        setPrefillFor("");
        setConfirmMine(false);
        setFilledMine(false);
        setModelPicked(false);
        setIdentity((prev) => ({ ...prev, name: "", role: "", description: "" }));
        setLlm("");
        setStep(0);
      }
      return;
    }
    if (trigger === "schedule" && cronExpression.trim()) {
      try {
        await createTrigger.mutateAsync({
          agentId,
          cronExpression,
          timezone,
          taskText: fill(t("Scheduled run for {name}", "Geplanter Lauf für {name}"), {
            name: identity.name,
          }),
        });
      } catch (err) {
        toast.error(
          t(
            "Agent hired, but the schedule could not be saved",
            "Agent eingestellt, aber der Zeitplan konnte nicht gespeichert werden",
          ),
          { description: String(err) },
        );
      }
    }
    toast.success(t("Agent hired", "Agent eingestellt"), { description: identity.name });
    if (triggersOff.length > 0) {
      toast.warning(
        triggersOff.length === 1
          ? t(
              "A trigger is switched off until its settings are complete",
              "Ein Auslöser ist ausgeschaltet, bis seine Einstellungen vollständig sind",
            )
          : t(
              "Some triggers are switched off until their settings are complete",
              "Einige Auslöser sind ausgeschaltet, bis ihre Einstellungen vollständig sind",
            ),
        {
          description: [
            ...triggersOff.map((off) => `${off.source}: ${off.reason}`),
            t(
              "Complete them on the agent's page under Trigger, then switch them on.",
              "Vervollständige sie auf der Seite des Agenten unter Auslöser und schalte sie dann ein.",
            ),
          ].join(" "),
          duration: 15000,
        },
      );
    }
    const hiredName = identity.name;
    reset();
    onOpenChange(false);
    if (onHired) onHired({ id: agentId, name: hiredName });
    else navigate({ to: "/agents/$id", params: { id: agentId } });
  }

  /** A rule as the person set it: their words, else what it does. */
  function ruleWords(rule: GuardrailRule): string {
    if (rule.text) return rule.text;
    const [de, en] = understoodAs(rule, catalog.data?.actions ?? []);
    return lang === "de" ? de : en;
  }

  // The rules on tools granted after the hire, added to the new agent's
  // rules (its department's and the hire's) before the hire is published.
  async function addRules(agentId: string, rules: GuardrailRule[]) {
    const path = `/agents/${encodeURIComponent(agentId)}/guardrails`;
    try {
      const current = await api.get<AgentGuardrails>(path);
      await api.put(
        path,
        setForSave({
          basic: current.basic,
          rules: [...current.rules, ...rules],
          ownActions: current.ownActions ?? [],
        }),
      );
    } catch {
      unsavedRules(rules);
    }
  }

  /** An error that names each rule left unsaved and stays until dismissed. */
  function unsavedRules(rules: GuardrailRule[]) {
    toast.error(
      rules.length === 1
        ? t("1 rule was not saved", "1 Regel wurde nicht gespeichert")
        : t("{n} rules were not saved", "{n} Regeln wurden nicht gespeichert").replace(
            "{n}",
            String(rules.length),
          ),
      {
        description: (
          <div className="space-y-1">
            <ul className="list-disc pl-4">
              {rules.map((r) => (
                <li key={r.id}>{ruleWords(r)}</li>
              ))}
            </ul>
            <p>
              {t(
                'Add them on the agent\'s page under "What may it do?".',
                "Lege sie auf der Seite des Agenten unter „Was darf er?“ an.",
              )}
            </p>
          </div>
        ),
        duration: Infinity,
        closeButton: true,
      },
    );
  }

  /** Why a copy could not be hired, readably. */
  function copyErrorText(err: unknown): string {
    const code = errorCode(err);
    if (code === "source_changed")
      return t(
        "This agent changed while you were looking at it. Please review it again.",
        "Dieser Agent hat sich geändert, während du ihn angesehen hast. Bitte prüfe ihn erneut.",
      );
    if (code === "source_not_copyable" || (err instanceof ApiError && err.status === 404))
      return t(
        "This agent is no longer available as a template.",
        "Dieser Agent ist nicht mehr als Vorlage verfügbar.",
      );
    return hireErrorText(err, t);
  }

  /** The hire refused the copy because the agent changed or is gone. */
  function copyGone(err: unknown): boolean {
    const code = errorCode(err);
    return (
      code === "source_changed" ||
      code === "source_not_copyable" ||
      (err instanceof ApiError && err.status === 404)
    );
  }

  async function finish() {
    if (template) {
      await finishFromTemplate(template);
      return;
    }
    const model = models.find((m) => m.id === llm);
    const selectedTools = mcpTools.filter((i) => tools.includes(i.id));
    // A capa's trigger is only kept while its tools and login still are.
    const offered = capaTriggerEvent(triggerEvents, trigger);
    const capaEvent =
      offered?.toolKey && tools.includes(offered.toolKey) && credentialId[offered.toolKey]
        ? offered
        : undefined;
    if (capaEvent) {
      if (
        Object.keys(settingProblems(capaEvent, eventSettings, t)).length > 0 ||
        !eventTask.trim()
      ) {
        setShowEventProblems(true);
        return;
      }
    }

    // A tool the department turned off is left out of the grant (see
    // `frameState`). Silent would be the bug: a login was still picked and
    // pinned for it, so without the warning below the agent looks fully
    // configured and simply can't reach the tool the first time it tries.
    // An administrator hiring into their own personal department: the
    // tools its (closed) frame lacks are added to it first.
    // The systems checked in "System verbinden" for this hire: the hire
    // call connects them, without the window's own `label` and `toolKey`
    // (the server takes no other keys).
    const pendingKeys = tools.filter((key) => key in pendingConnects);
    const connect = pendingKeys.map((key) => {
      const { capa, fieldValues, scope, name } = pendingConnects[key];
      return { capa, fieldValues, scope, ...(name ? { name } : {}) };
    });
    const widened =
      isPersonalDept && isAdmin ? tools.filter((key) => frameState(key) !== "enabled") : [];
    // A system the hire connects may not be installed yet: the frame names
    // it only once the hire has.
    const widenNow = widened.filter((key) => !pendingKeys.includes(key));
    const widenAfter = widened.filter((key) => pendingKeys.includes(key));
    if (widenNow.length > 0) {
      try {
        await widenPersonalFrame(widenNow);
      } catch (err) {
        toast.error(t("Could not hire agent", "Agent konnte nicht eingestellt werden"), {
          description: err instanceof Error ? err.message : String(err),
        });
        return;
      }
    }
    const notInDeptFrame = tools.filter(
      (key) => frameState(key) === "disabled" && !widened.includes(key),
    );
    const inherited = inheritedNarrowing();
    const agentOnly = agentOnlyNarrowing(widened);
    // A rule on a tool granted only after the hire is saved once it is
    // granted (the hire would refuse it as `unknown_connection`); one on a
    // tool that is not granted at all is dropped.
    const granted = new Set([...Object.keys(inherited), ...Object.keys(agentOnly)]);
    const later = new Set(Object.keys(agentOnly));
    const onGranted = rulesSet.rules.filter(
      (r) => !r.scope.connection || granted.has(r.scope.connection),
    );
    const laterRules = onGranted.filter((r) => later.has(r.scope.connection ?? ""));
    const hireRules = onGranted.filter((r) => !later.has(r.scope.connection ?? ""));

    try {
      const agent = await createAgent.mutateAsync({
        name: identity.name,
        departmentId: identity.departmentId,
        roleTitle: identity.role,
        mission: identity.description,
        modelConfigId: llm || null,
        narrowing: Object.keys(inherited).length > 0 ? { tools: inherited } : undefined,
        guardrails: setForSave({ ...rulesSet, rules: hireRules }),
        ...(connect.length > 0 ? { connect } : {}),
        presentation: {
          provider: model?.provider ?? "Ollama",
          llm: model?.name ?? "",
          tools: [
            ...selectedTools.map((i) => i.name),
            ...pendingKeys
              .filter((key) => !selectedTools.some((i) => i.id === key))
              .map((key) => pendingConnects[key].label),
          ],
          schedule: trigger,
          avatar_color: AVATAR_COLORS[identity.avatarIdx],
        },
      });
      // The request may carry a system's password: the mutation lets go of it.
      createAgent.reset();
      if (connect.length > 0) {
        // The hire installed, connected and bound them: every list showing
        // systems, logins or capas is stale.
        void Promise.all([
          qc.invalidateQueries({ queryKey: systemKeys.all }),
          qc.invalidateQueries({ queryKey: connectionKeys.all }),
          qc.invalidateQueries({ queryKey: ["mcp", "connections"] }),
          qc.invalidateQueries({ queryKey: ["plugins", "available"] }),
        ]);
      }
      if (widenAfter.length > 0) {
        try {
          await widenPersonalFrame(widenAfter);
        } catch (err) {
          toast.error(
            t(
              "Agent hired, but its tools could not be granted",
              "Agent eingestellt, aber seine Tools konnten nicht freigegeben werden",
            ),
            {
              description: `${widenAfter.join(", ")}: ${err instanceof Error ? err.message : String(err)}`,
            },
          );
        }
      }
      await fixLogins(agent.id);
      // After the logins: a tool that takes one is granted only once the
      // agent's login for it is fixed.
      if (Object.keys(agentOnly).length > 0) {
        try {
          // Assignment only, the inherited tools included.
          const assigned = Object.fromEntries(
            Object.keys(inherited).map((key) => [key, { enabled: true, connection_id: null }]),
          );
          await setNarrowing.mutateAsync({
            agentId: agent.id,
            narrowing: { tools: { ...assigned, ...agentOnly } },
          });
          if (laterRules.length > 0) await addRules(agent.id, laterRules);
        } catch (err) {
          toast.error(
            t(
              "Agent hired, but its tools could not be granted",
              "Agent eingestellt, aber seine Tools konnten nicht freigegeben werden",
            ),
            {
              description: `${Object.keys(agentOnly).join(", ")}: ${err instanceof Error ? err.message : String(err)}`,
            },
          );
          // Their rules could not be saved either: say which, until the
          // person has read it.
          if (laterRules.length > 0) unsavedRules(laterRules);
        }
      }

      // The login pins and grants above are part of the hire: publish them
      // with it, so the new agent starts with no unpublished changes (E2E N9).
      // Not while the hire awaits its approval: the approver approves what
      // was requested (the server refuses it as well).
      try {
        if (!agent.awaitingHireApproval)
          await publishHire.mutateAsync({
            agentId: agent.id,
            expectedCurrentVersionNo: agent.currentVersionNo ?? null,
          });
      } catch {
        // Not fatal: the changes stay as a draft the agent page offers to publish.
      }

      // A real cron trigger needs a real agent id, so it can't ride in the
      // creation request -- fire it right after, same endpoint the agent
      // page's own ScheduleEditor uses (agents.$id.tsx).
      let webhookCreated = false;
      if (trigger === "schedule" && cronExpression.trim()) {
        try {
          await createTrigger.mutateAsync({
            agentId: agent.id,
            cronExpression,
            timezone,
            taskText: fill(t("Scheduled run for {name}", "Geplanter Lauf für {name}"), {
              name: identity.name,
            }),
          });
        } catch (err) {
          toast.error(
            t(
              "Agent hired, but the schedule could not be saved",
              "Agent eingestellt, aber der Zeitplan konnte nicht gespeichert werden",
            ),
            {
              description: String(err),
            },
          );
        }
      } else if (capaEvent) {
        // After the logins: the trigger listens on the login just fixed.
        try {
          await createTrigger.mutateAsync({
            agentId: agent.id,
            kind: "event",
            eventSource: capaEvent.source,
            eventType: capaEvent.type,
            eventConfig: eventSettings,
            taskText: eventTask.trim(),
          });
        } catch (err) {
          toast.error(
            t(
              "Agent hired, but its {app} trigger could not be saved",
              "Agent eingestellt, aber sein {app}-Auslöser konnte nicht gespeichert werden",
            ).replace("{app}", eventSourceName(capaEvent, lang)),
            {
              description: err instanceof Error ? err.message : String(err),
            },
          );
        }
      } else if (trigger === "webhook") {
        try {
          await createTrigger.mutateAsync({
            agentId: agent.id,
            kind: "webhook",
            taskText: fill(
              t(
                "React to whatever this webhook sends, on {name}'s behalf.",
                "Reagiere im Namen von {name} auf das, was dieser Webhook sendet.",
              ),
              { name: identity.name },
            ),
          });
          webhookCreated = true;
        } catch (err) {
          toast.error(
            t(
              "Agent hired, but the webhook could not be created",
              "Agent eingestellt, aber der Webhook konnte nicht angelegt werden",
            ),
            {
              description: String(err),
            },
          );
        }
      }

      toast.success(t("Agent hired", "Agent eingestellt"), {
        description: fill(
          t(
            "{name} is ready — {count} tools, {model}.",
            "{name} ist bereit — {count} Tools, {model}.",
          ),
          {
            name: identity.name || t("New hire", "Neuer Agent"),
            count: String(tools.length),
            model: model?.name ?? "",
          },
        ),
      });
      if (notInDeptFrame.length > 0) {
        toast.warning(
          t(
            "Some tools are turned off for this department",
            "Einige Tools sind für diese Abteilung abgeschaltet",
          ),
          {
            description: fill(
              notInDeptFrame.length === 1
                ? t(
                    "{tools}: {name} can use it once the department turns it on in its tool settings.",
                    "{tools}: {name} kann es nutzen, sobald die Abteilung es in ihren Tool-Einstellungen einschaltet.",
                  )
                : t(
                    "{tools}: {name} can use them once the department turns them on in its tool settings.",
                    "{tools}: {name} kann sie nutzen, sobald die Abteilung sie in ihren Tool-Einstellungen einschaltet.",
                  ),
              {
                tools: notInDeptFrame.join(", "),
                name: identity.name || t("the agent", "der Agent"),
              },
            ),
            duration: 10000,
          },
        );
      }
      const hiredName = identity.name;
      reset();
      onOpenChange(false);
      // The webhook URL only exists on the agent's own page (TriggerEditor)
      // -- send the operator straight there to copy it, instead of also
      // rendering it inside this dialog. A caller that links the agent
      // itself (`onHired`) gets it instead.
      if (onHired) onHired({ id: agent.id, name: hiredName });
      else if (webhookCreated) navigate({ to: "/agents/$id", params: { id: agent.id } });
    } catch (err) {
      createAgent.reset();
      // A system's own test failed on the server: nobody was hired. Its
      // tile still waits on the tools step: the person removes it and
      // connects it again with the right values.
      if (connectTestFailure(err)) {
        const capa = ((err as ApiError).body as { detail?: { capa?: unknown } } | undefined)?.detail
          ?.capa;
        const system =
          Object.values(pendingConnects).find((p) => p.capa === capa)?.label ??
          (typeof capa === "string" ? capa : "");
        toast.error(
          fill(t("Could not connect {system}", "{system} konnte nicht verbunden werden"), {
            system,
          }),
          { description: connectErrorText(err, t) },
        );
        const toolsStep = steps.findIndex((s) => s.key === "tools");
        if (toolsStep >= 0) setStep(toolsStep);
        return;
      }
      toast.error(t("Could not hire agent", "Agent konnte nicht eingestellt werden"), {
        description:
          connect.length > 0 && err instanceof ApiError
            ? connectErrorText(
                err,
                t,
                loginFieldLabelOf(
                  catalogue
                    .filter((entry) => connect.some((c) => c.capa === entry.name))
                    .flatMap((entry) => entry.credentialFields),
                  lang,
                ),
              )
            : String(err),
      });
    }
  }

  const stepKey = steps[step].key;
  // A copy waits for its preview: what it fills in and the logins it offers.
  // Into a personal department not opened yet there is none before the hire:
  // the copy keeps the source's instructions and starts without logins.
  const copyReady = !copySource || !!preview || toMine;
  const canProceed =
    stepKey === "identity"
      ? copyReady &&
        identity.name.trim().length > 0 &&
        identity.role.trim().length > 0 &&
        departmentChoices.some((d) => d.id === identity.departmentId)
      : stepKey === "tools" && loginSource
        ? copyReady && logins.ready
        : true;

  // A copy is hired only with its preview for the department hired into;
  // an unopened personal department is opened first (no hire yet).
  const hireReady = !copySource || toMine || (!!preview && (!loginSource || logins.ready));
  const progress = ((step + 1) / steps.length) * 100;

  const selectedModel = models.find((m) => m.id === llm);
  // A copy on its source's model that is not listed here, or on the
  // organisation's default: named as the preview names it.
  const copyModelName =
    copySource && preview && llm === (preview.modelConfigId ?? "")
      ? (preview.modelName ?? t("Organisation default", "Standardmodell der Organisation"))
      : "";
  const activeStep = steps[step];
  const StepIcon = activeStep.icon;

  return (
    <div
      className="fixed inset-0 z-50 grid place-items-center bg-black/70 p-4 backdrop-blur-md animate-in fade-in duration-200"
      onClick={(e) => e.target === e.currentTarget && onOpenChange(false)}
    >
      <div className="w-full max-w-3xl overflow-hidden rounded-2xl border border-border bg-panel shadow-2xl animate-in fade-in zoom-in-95 duration-200">
        {/* Header */}
        <header className="relative border-b border-border px-6 pb-5 pt-6">
          <div className="flex items-start justify-between gap-4">
            <div className="flex items-center gap-3">
              <div className="grid h-11 w-11 place-items-center rounded-xl bg-primary/15 text-primary glow-teal">
                <StepIcon className="h-5 w-5" />
              </div>
              <div>
                <h3 className="font-serif text-2xl leading-none">
                  {t("Hire a new agent", "Neuen Agenten einstellen")}
                </h3>
                <p className="mt-1.5 text-xs text-muted-foreground">
                  {fill(t("Step {step} of {total}", "Schritt {step} von {total}"), {
                    step: String(step + 1),
                    total: String(steps.length),
                  })}{" "}
                  · {activeStep.subtitle}
                </p>
              </div>
            </div>
            <button
              onClick={() => onOpenChange(false)}
              className="grid h-8 w-8 shrink-0 place-items-center rounded-md text-muted-foreground transition hover:bg-background/40 hover:text-foreground"
              aria-label={t("Close", "Schließen")}
            >
              <X className="h-4 w-4" />
            </button>
          </div>

          {/* Progress bar */}
          <div className="mt-5">
            <div className="relative h-1.5 w-full overflow-hidden rounded-full bg-background/60">
              <div
                className="absolute inset-y-0 left-0 rounded-full bg-primary transition-[width] duration-500 ease-out"
                style={{
                  width: `${progress}%`,
                  boxShadow: "0 0 12px color-mix(in oklab, var(--primary) 60%, transparent)",
                }}
              />
            </div>
            <ol
              className={cn("mt-3 grid gap-2", steps.length === 6 ? "grid-cols-6" : "grid-cols-5")}
            >
              {steps.map((s, i) => (
                <li key={s.key} className="flex min-w-0 items-center gap-2">
                  <span
                    className={cn(
                      "grid h-5 w-5 shrink-0 place-items-center rounded-full text-[10px] font-semibold transition",
                      i < step
                        ? "bg-primary text-primary-foreground"
                        : i === step
                          ? "bg-primary/20 text-primary ring-1 ring-primary"
                          : "bg-background/60 text-muted-foreground",
                    )}
                  >
                    {i < step ? <Check className="h-3 w-3" /> : i + 1}
                  </span>
                  <span
                    className={cn(
                      "truncate text-[11px]",
                      i === step
                        ? "text-foreground"
                        : i < step
                          ? "text-muted-foreground"
                          : "text-muted-foreground/60",
                    )}
                  >
                    {s.title}
                  </span>
                </li>
              ))}
            </ol>
          </div>
        </header>

        {/* Body */}
        <div
          key={step}
          className="max-h-[62vh] space-y-4 overflow-y-auto px-6 py-6 animate-in fade-in slide-in-from-right-2 duration-300"
        >
          {stepKey === "start" && (
            <AgentTemplateGallery
              templates={(view === "agents" ? copyOptions : capaOptions).map((o) => ({
                capaId: o.capaId,
                label: o.label,
                summary: o.summary,
                personal: !!o.personal || (o.copy?.kind === "agent" && o.copy.scope === "personal"),
                shared: o.copy?.kind === "agent_shared",
                avatarSeed: o.copy?.avatarSeed,
              }))}
              selected={templateId}
              onSelect={pickStart}
              view={view}
              onViewChange={setView}
              loading={view === "agents" && agentCatalog.isLoading}
            />
          )}

          {stepKey === "identity" && (
            <>
              <AgentIdentityFields
                value={identity}
                onChange={setIdentity}
                departments={departmentChoices}
              />
              {copySource && copyPreview.isError && (
                <p className="text-[11px] text-destructive">{copyErrorText(copyPreview.error)}</p>
              )}
              {copySource && !copyPreview.isError && (
                <p className="text-[11px] text-muted-foreground">
                  {fill(
                    t(
                      "A copy of “{agent}”: name, role and instructions come from its published version — change them as you like. Its logins, memory and history stay with it.",
                      "Eine Kopie von „{agent}“: Name, Rolle und Anweisungen kommen aus seiner veröffentlichten Version — ändere sie nach Belieben. Seine Logins, sein Gedächtnis und seine Verläufe bleiben bei ihm.",
                    ),
                    { agent: copySource.label },
                  )}
                </p>
              )}
              {copySource && toMine && !preview && (
                <p className="text-[11px] text-muted-foreground">
                  {fill(
                    t(
                      "Your personal department is opened at the last step. Then you see what the copy of “{agent}” brings there — its triggers, logins and instructions — and confirm the hire.",
                      "Deine persönliche Abteilung wird im letzten Schritt geöffnet. Dann siehst du, was die Kopie von „{agent}“ dort mitbringt — Auslöser, Zugänge und Anweisungen — und bestätigst das Einstellen.",
                    ),
                    { agent: copySource.label },
                  )}
                </p>
              )}
              {template && !copySource && (
                <p className="text-[11px] text-muted-foreground">
                  {fill(
                    t(
                      "From the template “{template}”: name, role and instructions are filled in — change them as you like.",
                      "Aus der Vorlage „{template}“: Name, Rolle und Anweisungen sind vorausgefüllt — ändere sie nach Belieben.",
                    ),
                    { template: template.label },
                  )}
                </p>
              )}
            </>
          )}

          {stepKey === "model" && (
            <ModelPicker
              models={models}
              providers={providers}
              selectedId={llm}
              onSelect={(id) => {
                setModelPicked(true);
                setLlm(id);
              }}
            />
          )}
          {stepKey === "model" && copySource && preview && (
            <p className="text-[11px] text-muted-foreground">
              {preview.modelConfigId
                ? fill(
                    t(
                      "Preselected: {model}, the model “{agent}” runs on.",
                      "Vorgewählt: {model}, das Modell, mit dem „{agent}“ arbeitet.",
                    ),
                    { model: preview.modelName ?? "", agent: copySource.label },
                  )
                : t(
                    "Unless you pick one, the copy runs on the organisation's default model.",
                    "Wenn du keines wählst, arbeitet die Kopie mit dem Standardmodell der Organisation.",
                  )}
            </p>
          )}

          {stepKey === "tools" && template && (
            <TemplateToolsStep
              template={template}
              dropped={
                copySource
                  ? droppedNote(
                      preview?.dropped ?? {
                        knowledge: copySource.knowledgeDropped,
                        skills: copySource.skillsDropped,
                      },
                      t,
                    )
                  : ""
              }
              loginsSection={
                loginSource ? (
                  <TemplateLoginFields
                    logins={logins}
                    departmentId={targetId}
                    organisationOnly={copySource ? !isPersonalDept : !personalTemplate}
                  />
                ) : null
              }
            />
          )}

          {stepKey === "tools" && !template && (
            <div className="space-y-4">
              <SystemGallery
                systems={gallerySystems}
                onPick={pickSystem}
                heading={fill(
                  tools.length === 1
                    ? t("{count} tool selected", "{count} Tool ausgewählt")
                    : t("{count} tools selected", "{count} Tools ausgewählt"),
                  { count: String(tools.length) },
                )}
              />
              <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-3">
                {selectedCards.map((i) => {
                  const Icon = i.icon;
                  const inFrame = frameState(i.id);
                  const pendingHere = i.id in pendingConnects;
                  const conn = connections.find((c) => c.name === i.id);
                  const credentialType = pendingHere ? undefined : conn?.credentialType;
                  const pickedCredentialId = credentialId[i.id] ?? "";
                  return (
                    <div
                      key={i.id}
                      className="group relative flex flex-col items-start gap-2 rounded-xl border border-primary bg-primary/10 glow-teal p-3 text-left"
                    >
                      <div className="flex w-full items-center justify-between">
                        <div className="grid h-9 w-9 place-items-center rounded-lg bg-primary/15 text-primary">
                          <Icon className="h-4 w-4" />
                        </div>
                        <button
                          type="button"
                          onClick={() => removeTool(i.id)}
                          title={t("Remove tool", "Tool entfernen")}
                          className="grid h-6 w-6 place-items-center rounded-md text-muted-foreground transition hover:text-destructive"
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                      </div>
                      <div className="w-full min-w-0">
                        <div className="truncate text-sm font-medium">{i.name}</div>
                        <div className="truncate text-[10px] text-muted-foreground">
                          {pendingHere
                            ? t("Connecting on hire", "Wird verbunden")
                            : connectedNames.has(i.id)
                              ? t("via MCP", "über MCP")
                              : t("not connected", "nicht verbunden")}
                        </div>
                      </div>
                      {credentialType && (
                        <div className="w-full min-w-0 border-t border-border/60 pt-2">
                          {creatingLoginFor === i.id ? (
                            <CredentialPicker
                              credentialType={credentialType}
                              value={pickedCredentialId}
                              createOnly
                              onCancelCreate={() => setCreatingLoginFor(null)}
                              onChange={(picked) => {
                                pickCredential(i.id, picked, "organisation");
                                setCreatingLoginFor(null);
                              }}
                            />
                          ) : (
                            <LoginSelect
                              onConnectNew={
                                // A catalogue system: a new login is
                                // checked in "System verbinden", and the
                                // hire connects it.
                                windowSystem(i.id)
                                  ? () => setConnecting(windowSystem(i.id) ?? null)
                                  : isPersonalDept || !mayCreateOrgLogin
                                    ? undefined
                                    : () => setCreatingLoginFor(i.id)
                              }
                              service={{
                                integration: conn?.pluginName ?? null,
                                kind: "credential",
                                credentialType,
                                provider: null,
                              }}
                              departmentId={identity.departmentId}
                              personal={isPersonalDept}
                              value={pickedCredentialId}
                              onChange={(picked, owner) => pickCredential(i.id, picked, owner)}
                              ariaLabel={fill(t("Login for {tool}", "Zugang für {tool}"), {
                                tool: i.name,
                              })}
                            />
                          )}
                        </div>
                      )}
                      {inFrame !== "enabled" && (
                        <p className="text-[10px] text-muted-foreground">
                          {inFrame === "absent"
                            ? t(
                                "Only for this agent: the department doesn't offer this tool, so it is granted to this agent alone.",
                                "Nur für diesen Agenten: Die Abteilung bietet dieses Tool nicht an, darum bekommt es nur dieser Agent.",
                              )
                            : t(
                                "Turned off for this department: the agent can use it once the department turns it on.",
                                "Für diese Abteilung abgeschaltet: Der Agent kann es nutzen, sobald die Abteilung es einschaltet.",
                              )}
                        </p>
                      )}
                    </div>
                  );
                })}
              </div>
              {connecting && (
                <SystemConnectDialog
                  open
                  onOpenChange={(next) => {
                    if (!next) setConnecting(null);
                  }}
                  system={connecting}
                  context={{ departmentId: targetId || undefined }}
                  defaultScope="agent"
                  pending
                  onPending={(item) => {
                    setPendingConnects((prev) => ({ ...prev, [item.toolKey]: item }));
                    // The hire connects a new login: none is chosen for it.
                    pickCredential(item.toolKey, "");
                    setTools((prev) =>
                      prev.includes(item.toolKey) ? prev : [...prev, item.toolKey],
                    );
                  }}
                />
              )}
            </div>
          )}

          {stepKey === "rules" && !rulesTarget && (
            <p className="rounded-md border border-dashed border-border/70 p-4 text-center text-sm text-muted-foreground">
              {t(
                "Pick a department first: what the agent may do starts from its department.",
                "Wähle zuerst eine Abteilung: Was der Agent darf, beginnt bei seiner Abteilung.",
              )}
            </p>
          )}
          {stepKey === "rules" && rulesTarget && (
            <WasDarfErSection
              value={rulesSet}
              onChange={setRulesSet}
              catalog={catalog.data?.actions ?? []}
              statuses={checked}
              adminRows={[]}
              mode="edit"
              mayEdit
              onInterpret={(text, scopeHint) =>
                interpretRule.mutateAsync({
                  text,
                  scopeHint,
                  connections: grantable,
                  target: rulesTarget,
                })
              }
              internalDomains={catalog.data?.internalDomains ?? []}
            />
          )}

          {stepKey === "launch" && (
            <div className="grid gap-4 md:grid-cols-[minmax(0,1fr)_minmax(0,320px)]">
              <div className="space-y-4">
                {copySource && confirmMine && (
                  <section
                    aria-label={t("Confirm the copy", "Kopie bestätigen")}
                    className="space-y-3 rounded-md border border-primary/40 bg-primary/5 p-3 text-sm"
                  >
                    {!preview ? (
                      <p className="text-xs text-muted-foreground">
                        {t(
                          "Your personal department is open. Loading what the copy brings there …",
                          "Deine persönliche Abteilung ist geöffnet. Was die Kopie dort mitbringt, wird geladen …",
                        )}
                      </p>
                    ) : (
                      <>
                        <p className="text-xs">
                          {t(
                            "Your personal department is open. Check the triggers, logins and model below, then hire the agent.",
                            "Deine persönliche Abteilung ist geöffnet. Prüfe Auslöser, Zugänge und Modell unten, dann stelle den Agenten ein.",
                          )}
                        </p>
                        {templateRows.length === 0 && (
                          <p className="text-xs text-muted-foreground">
                            {t(
                              "The copy brings no triggers.",
                              "Die Kopie bringt keine Auslöser mit.",
                            )}
                          </p>
                        )}
                        <p className="text-xs text-muted-foreground">
                          {fill(t("Model: {model}", "Modell: {model}"), {
                            model:
                              copyModelName ||
                              (selectedModel?.name ??
                                t("Organisation default", "Standardmodell der Organisation")),
                          })}
                        </p>
                        {droppedNote(preview.dropped, t) && (
                          <p className="text-xs text-amber-600">
                            {droppedNote(preview.dropped, t)}
                          </p>
                        )}
                        {loginSource && (
                          <TemplateLoginFields
                            logins={logins}
                            departmentId={targetId}
                            organisationOnly={false}
                          />
                        )}
                      </>
                    )}
                  </section>
                )}
                {template && templateRows.length > 0 && (
                  <Field label={t("From the template", "Aus der Vorlage")}>
                    <TemplateTriggerList
                      rows={templateRows}
                      edited={templateSettings}
                      onEdit={(index, next) =>
                        setTemplateSettings((prev) => ({ ...prev, [index]: next }))
                      }
                      problems={
                        showTemplateProblems
                          ? templateTriggerProblems(templateRows, templateSettings, t)
                          : {}
                      }
                      loginFor={templateTriggerLogin}
                    />
                  </Field>
                )}
                <Field
                  label={
                    template
                      ? t("Additional trigger", "Zusätzlicher Auslöser")
                      : t("Trigger", "Auslöser")
                  }
                >
                  <div className="grid gap-2 sm:grid-cols-3">
                    {[
                      {
                        id: "on-demand",
                        label: t("On-Demand", "Bei Bedarf"),
                        icon: Zap,
                        disabled: false,
                      },
                      {
                        id: "schedule",
                        label: t("Schedule", "Zeitplan"),
                        icon: Clock,
                        disabled: false,
                      },
                      {
                        id: "webhook",
                        label: t("Webhook", "Webhook"),
                        icon: Webhook,
                        disabled: !!template,
                      },
                    ].map((option) => {
                      const Icon = option.icon;
                      const on = trigger === option.id;
                      return (
                        <button
                          key={option.id}
                          type="button"
                          onClick={() => !option.disabled && setTrigger(option.id)}
                          disabled={option.disabled}
                          className={cn(
                            "inline-flex flex-col items-center gap-1.5 rounded-md border px-3 py-3 text-xs transition",
                            on
                              ? "border-primary bg-primary/10 text-primary"
                              : "border-border bg-background/30 text-muted-foreground hover:border-primary/40 hover:text-foreground",
                            option.disabled && "cursor-not-allowed opacity-50 hover:border-border",
                          )}
                        >
                          <Icon className="h-4 w-4" />
                          {option.label}
                        </button>
                      );
                    })}
                  </div>
                  {!template && (
                    <CapaTriggerChoices
                      events={triggerEvents ?? []}
                      tools={tools}
                      logins={credentialId}
                      pickable={connections.filter((c) => !!c.credentialType).map((c) => c.name)}
                      selected={trigger}
                      onSelect={(id, event) => {
                        const draft = capaTriggerDraft(event, t, lang);
                        setTrigger(id);
                        setEventSettings(draft.settings);
                        setEventTask(draft.taskText);
                        setShowEventProblems(false);
                      }}
                      settings={eventSettings}
                      onSettings={setEventSettings}
                      taskText={eventTask}
                      onTaskText={setEventTask}
                      problems={
                        showEventProblems && capaTriggerEvent(triggerEvents, trigger)
                          ? settingProblems(
                              capaTriggerEvent(triggerEvents, trigger)!,
                              eventSettings,
                              t,
                            )
                          : {}
                      }
                    />
                  )}
                  {trigger === "schedule" && (
                    <div className="mt-3">
                      <CronBuilder
                        initial={cronExpression}
                        onChange={setCronExpression}
                        onSave={() =>
                          toast.success(t("Schedule set", "Zeitplan gesetzt"), {
                            description: t(
                              "Saved once you hire the agent.",
                              "Wird gespeichert, sobald du den Agenten einstellst.",
                            ),
                          })
                        }
                        saveLabel={t("Looks good", "Passt so")}
                        timezone={timezone}
                        onTimezoneChange={setPickedZone}
                      />
                    </div>
                  )}
                  {trigger === "webhook" && (
                    <p className="mt-3 rounded-md border border-dashed border-border px-3 py-2 text-[11px] text-muted-foreground">
                      {t(
                        "A unique webhook URL is generated once the agent is hired. You'll land on the agent's page to copy it — Odoo's Automation Rules or any other tool that can send a POST request works.",
                        "Sobald der Agent eingestellt ist, wird eine eigene Webhook-URL erzeugt. Du landest auf der Seite des Agenten, um sie zu kopieren — Odoos Automatisierungsregeln oder jedes andere Tool, das einen POST-Request senden kann, funktioniert.",
                      )}{" "}
                      {t(
                        "With a switch there you decide how messages from people outside are treated.",
                        "Mit einem Schalter dort legst du fest, wie Nachrichten fremder Personen behandelt werden.",
                      )}
                    </p>
                  )}
                </Field>
              </div>

              {/* Profile card summary */}
              <ProfileCard
                name={identity.name}
                role={identity.role}
                description={identity.description}
                avatarColor={AVATAR_COLORS[identity.avatarIdx]}
                llm={selectedModel?.name ?? copyModelName}
                provider={selectedModel?.provider ?? ""}
                trigger={trigger}
                triggerName={(() => {
                  const event = capaTriggerEvent(triggerEvents, trigger);
                  return event ? `${eventSourceName(event, lang)}: ${event.label}` : undefined;
                })()}
                toolIds={tools}
                mcpTools={mcpTools}
              />
            </div>
          )}
        </div>

        <footer className="flex items-center justify-between gap-3 border-t border-border bg-background/30 px-6 py-4">
          <button
            onClick={() => (step === 0 ? onOpenChange(false) : setStep(step - 1))}
            className="inline-flex items-center gap-1 rounded-md px-3 py-1.5 text-sm text-muted-foreground transition hover:text-foreground"
          >
            {step === 0 ? (
              t("Cancel", "Abbrechen")
            ) : (
              <>
                <ChevronLeft className="h-4 w-4" /> {t("Back", "Zurück")}
              </>
            )}
          </button>
          {step < steps.length - 1 ? (
            <button
              onClick={() => canProceed && setStep(step + 1)}
              disabled={!canProceed}
              className={cn(
                "inline-flex items-center gap-1.5 rounded-md px-4 py-2 text-sm font-medium transition",
                canProceed
                  ? "bg-primary text-primary-foreground hover:brightness-110 glow-teal"
                  : "cursor-not-allowed bg-background/40 text-muted-foreground",
              )}
            >
              {t("Next", "Weiter")} <ChevronRight className="h-4 w-4" />
            </button>
          ) : (
            <button
              onClick={finish}
              disabled={!hireReady}
              className={cn(
                "inline-flex items-center gap-1.5 rounded-md px-4 py-2 text-sm font-medium transition",
                hireReady
                  ? "bg-primary text-primary-foreground hover:brightness-110 glow-teal"
                  : "cursor-not-allowed bg-background/40 text-muted-foreground",
              )}
            >
              <Check className="h-4 w-4" />{" "}
              {toMine
                ? t("Open my personal department", "Meine persönliche Abteilung öffnen")
                : t("Hire agent", "Agent einstellen")}
            </button>
          )}
        </footer>
      </div>
    </div>
  );
}

function ProfileCard({
  name,
  role,
  description,
  avatarColor,
  llm,
  provider,
  trigger,
  triggerName,
  toolIds,
  mcpTools,
}: {
  name: string;
  role: string;
  description: string;
  avatarColor: string;
  llm: string;
  provider: string;
  trigger: string;
  triggerName?: string;
  toolIds: string[];
  mcpTools: McpTool[];
}) {
  const t = useT();
  const selected = useMemo(
    () => mcpTools.filter((i) => toolIds.includes(i.id)),
    [mcpTools, toolIds],
  );
  const triggerLabel = triggerName
    ? triggerName
    : trigger === "on-demand"
      ? t("On-Demand", "Bei Bedarf")
      : trigger === "schedule"
        ? t("Schedule", "Zeitplan")
        : t("Webhook", "Webhook");

  return (
    <div className="relative overflow-hidden rounded-2xl border border-primary/40 bg-gradient-to-b from-primary/10 via-panel to-panel p-5 shadow-[0_0_0_1px_var(--primary)]/10">
      <div className="pointer-events-none absolute -right-10 -top-10 h-40 w-40 rounded-full bg-primary/15 blur-3xl" />
      <div className="mb-4 flex items-center justify-between text-[10px] uppercase tracking-widest text-muted-foreground">
        <span className="inline-flex items-center gap-1.5">
          <Sparkles className="h-3 w-3 text-primary" />
          {t("Agent profile", "Agentenprofil")}
        </span>
        <span className="rounded-full border border-primary/40 bg-primary/10 px-2 py-0.5 text-[9px] text-primary">
          {t("ready to launch", "startklar")}
        </span>
      </div>

      <div className="flex items-center gap-3">
        <AgentAvatar
          seed={name.trim() || "agent"}
          size={56}
          background="squircle"
          hue={hueFromOklch(avatarColor)}
        />
        <div className="min-w-0">
          <div className="truncate font-serif text-2xl leading-none">
            {name || t("New agent", "Neuer Agent")}
          </div>
          <div className="mt-1 truncate text-xs text-muted-foreground">
            {role || t("Role …", "Rolle …")}
          </div>
        </div>
      </div>

      {description && (
        <p className="mt-3 line-clamp-3 border-l-2 border-primary/40 pl-3 text-xs italic text-muted-foreground">
          "{description}"
        </p>
      )}

      <dl className="mt-4 space-y-2.5 text-xs">
        <Row icon={<Sparkles className="h-3 w-3" />} label="LLM">
          <span className="font-medium text-foreground">{llm}</span>
          <span className="text-muted-foreground"> · {provider}</span>
        </Row>
        <Row icon={<Zap className="h-3 w-3" />} label={t("Trigger", "Auslöser")}>
          <span className="font-medium text-foreground">{triggerLabel}</span>
        </Row>
      </dl>

      <div className="mt-4">
        <div className="mb-1.5 text-[10px] uppercase tracking-widest text-muted-foreground">
          {fill(t("Tools ({count})", "Tools ({count})"), { count: String(selected.length) })}
        </div>
        {selected.length === 0 ? (
          <div className="rounded-md border border-dashed border-border px-2 py-1.5 text-[11px] text-muted-foreground">
            {t("No tools selected yet.", "Noch keine Tools ausgewählt.")}
          </div>
        ) : (
          <div className="flex flex-wrap gap-1.5">
            {selected.map((i) => {
              const Icon = i.icon;
              return (
                <span
                  key={i.id}
                  className="inline-flex items-center gap-1 rounded-full border border-border bg-background/40 px-2 py-0.5 text-[10px]"
                >
                  <Icon className="h-3 w-3 text-primary" />
                  {i.name}
                </span>
              );
            })}
          </div>
        )}
      </div>
    </div>
  );
}

function Row({
  icon,
  label,
  children,
}: {
  icon: React.ReactNode;
  label: string;
  children: React.ReactNode;
}) {
  return (
    <div className="grid grid-cols-[auto_60px_minmax(0,1fr)] items-center gap-2">
      <span className="grid h-5 w-5 place-items-center rounded-md bg-background/40 text-muted-foreground">
        {icon}
      </span>
      <span className="text-[10px] uppercase tracking-widest text-muted-foreground">{label}</span>
      <span className="truncate">{children}</span>
    </div>
  );
}

/** The tools step for a hire from a template: what the template gives the
 *  agent and, for a personal template, which of the member's own logins it
 *  uses. Further tools are added on the agent's page once it is hired. */
function TemplateToolsStep({
  template,
  dropped,
  loginsSection,
}: {
  template: TemplateOption;
  /** For a copy: what it leaves out, "" for nothing. */
  dropped: string;
  loginsSection: ReactNode;
}) {
  const t = useT();
  const grants = template.personal?.grants;
  return (
    <div className="space-y-4">
      <section className="rounded-md border border-border bg-background/30 p-3 text-sm">
        <h3 className="text-xs font-medium uppercase tracking-wide text-muted-foreground">
          {t("What the template gives this agent", "Was die Vorlage diesem Agenten gibt")}
        </h3>
        {template.copy ? (
          <>
            <p className="mt-1 text-xs text-muted-foreground">
              {t(
                "Its instructions, persona, tools and triggers, its rules as far as they fit this department, the skills you may use and the knowledge you may read. Every login is optional: without one, the tools of that system stay unbound.",
                "Seine Anweisungen, Persona, Tools und Auslöser, seine Regeln, soweit sie zu dieser Abteilung passen, die Skills, die du nutzen darfst, und das Wissen, das du lesen darfst. Jeder Zugang ist optional: Ohne einen bleiben die Tools dieses Systems ungebunden.",
              )}
            </p>
            {dropped && <p className="mt-2 text-xs text-amber-600">{dropped}</p>}
          </>
        ) : grants ? (
          <>
            <p className="mt-2 text-xs text-muted-foreground">{t("Tools", "Tools")}</p>
            {grants.tools.length === 0 ? (
              <p className="text-xs">{t("None", "Keine")}</p>
            ) : (
              <ul className="list-disc pl-5">
                {grants.tools.map((k) => (
                  <li key={k}>{k}</li>
                ))}
              </ul>
            )}
            <p className="mt-2 text-xs text-muted-foreground">{t("Skills", "Skills")}</p>
            {grants.skills.length === 0 ? (
              <p className="text-xs">{t("None", "Keine")}</p>
            ) : (
              <ul className="list-disc pl-5">
                {grants.skills.map((k) => (
                  <li key={k}>{k}</li>
                ))}
              </ul>
            )}
          </>
        ) : (
          <p className="mt-1 text-xs text-muted-foreground">
            {t(
              "Its skills and the tools the department offers.",
              "Seine Skills und die Tools, die die Abteilung anbietet.",
            )}
          </p>
        )}
        <p className="mt-2 text-[11px] text-muted-foreground">
          {t(
            'More tools can be added on the agent\'s page under "Tools & Access" once it is hired.',
            'Weitere Tools kannst du nach dem Einstellen auf der Seite des Agenten unter "Tools & Zugriff" hinzufügen.',
          )}
        </p>
      </section>
      {loginsSection}
    </div>
  );
}

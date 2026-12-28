"""ORM models. Importing this package registers every table on Base.metadata."""

from oc8.copilot.models import CopilotOperation, CopilotProposal
from oc8.models.account import AccountVerificationToken
from oc8.models.agent_batches import AgentBatch, AgentBatchRow
from oc8.models.agent_tests import AgentTestCase, AgentTestResult, AgentTestSuiteRun
from oc8.models.api_keys import ApiKey
from oc8.models.approvals_rules import ToolAllowRule
from oc8.models.attachments import FileAttachment
from oc8.models.boards import (
    DataBoard,
    DataBoardBatch,
    DataBoardRecord,
    DataBoardShare,
    DataBoardSpecVersion,
)
from oc8.models.capas import Capa, CapaInstallation, CapaVersion
from oc8.models.channels import ApprovalChannelBinding, ChannelPollCursor
from oc8.models.chat import ChatCheckpoint, ChatMessage, ChatProject, ChatSession
from oc8.models.collab import ContractBinding, Handoff, HandoffType
from oc8.models.components import ComponentGrant
from oc8.models.connections import AgentToolAccess
from oc8.models.conversations import ConversationMessage
from oc8.models.copilot import (
    CopilotMemberSkill,
    CopilotMemberSkillChoice,
    CopilotProfile,
    Responsibility,
)
from oc8.models.core import (
    Agent,
    AgentVersion,
    Department,
    ModelConfig,
    Organization,
    Permission,
    Role,
    RolePermission,
)
from oc8.models.credentials import Credential, CredentialAgent, CredentialDepartment
from oc8.models.data_rights import AgentDataRelease, DataAreaRelease, LostSystemName
from oc8.models.direct_access import DirectAccessGrant
from oc8.models.directory import (
    DirectoryChangedOver,
    DirectoryHidden,
    DirectoryPerson,
    DirectorySource,
)
from oc8.models.flow import Flow, FlowRun, FlowVersion
from oc8.models.guardrails import (
    AgentGuardrailLegacy,
    AgentGuardrailRuleStatus,
    GuardrailModifyLegacy,
)
from oc8.models.identity import (
    DashboardPreset,
    EmailOtpChallenge,
    MemberDashboardLayout,
    MemberSession,
    OrgMember,
    OrgMemberDepartment,
    PasskeyChallenge,
    SecondFactor,
    TotpCredential,
)
from oc8.models.knowledge import (
    DataSource,
    IngestionJob,
    KbChunk,
    KbDocumentAccess,
    KnowledgeBase,
    KnowledgeGrant,
    McpConnection,
    MemoryRecord,
    MemoryStore,
)
from oc8.models.kpi import RunStateTransition
from oc8.models.learning import (
    RULE_DECISIONS,
    RULE_HOLDS,
    RULE_TIERS,
    SUGGESTION_PATTERNS,
    SUGGESTION_STATES,
    RuleSignal,
    RuleSuggestion,
    RunOutcome,
)
from oc8.models.notifications import (
    MemberNotification,
    MemberNotificationSetting,
    PushSubscription,
)
from oc8.models.oauth import OAuthConnection
from oc8.models.ops import (
    ActivityEvent,
    ApprovalRequest,
    AuditChainCheckpoint,
    AuditEvent,
    Budget,
    Integration,
    ProviderBudget,
    Task,
    TokenUsageRecord,
)
from oc8.models.pricing import ModelCostReconciliation, ModelPrice
from oc8.models.records import RecordLink
from oc8.models.run import (
    AgentRun,
    Clarification,
    RecordClaim,
    RunCancellation,
    RunMessage,
    ToolInvocation,
    ToolUsageCounter,
)
from oc8.models.run_input import RunInput
from oc8.models.secrets import Secret, TenantDek
from oc8.models.skills import ImportedSkillFile, Skill, SkillAssignment, SkillVersion
from oc8.models.triggers import EventSourceCursor, Trigger
from oc8.models.world import (
    WorldCorrection,
    WorldCursor,
    WorldEvent,
    WorldJoin,
    WorldKey,
    WorldLink,
    WorldNote,
    WorldRef,
    WorldSource,
    WorldTouch,
)
from oc8.models.world_own import WorldOwnEntry, WorldOwnPerson, WorldOwnSource
from oc8.models.world_watch import WorldWatch, WorldWatchCursor, WorldWatchHit

__all__ = [
    "RULE_DECISIONS",
    "RULE_HOLDS",
    "RULE_TIERS",
    "SUGGESTION_PATTERNS",
    "SUGGESTION_STATES",
    "AccountVerificationToken",
    "ActivityEvent",
    "Agent",
    "AgentBatch",
    "AgentBatchRow",
    "AgentDataRelease",
    "AgentGuardrailLegacy",
    "AgentGuardrailRuleStatus",
    "AgentRun",
    "AgentTestCase",
    "AgentTestResult",
    "AgentTestSuiteRun",
    "AgentToolAccess",
    "AgentVersion",
    "ApiKey",
    "ApprovalChannelBinding",
    "ApprovalRequest",
    "AuditChainCheckpoint",
    "AuditEvent",
    "Budget",
    "Capa",
    "CapaInstallation",
    "CapaVersion",
    "ChannelPollCursor",
    "ChatCheckpoint",
    "ChatMessage",
    "ChatProject",
    "ChatSession",
    "Clarification",
    "ComponentGrant",
    "ContractBinding",
    "ConversationMessage",
    "CopilotMemberSkill",
    "CopilotMemberSkillChoice",
    "CopilotOperation",
    "CopilotProfile",
    "CopilotProposal",
    "Credential",
    "CredentialAgent",
    "CredentialDepartment",
    "DashboardPreset",
    "DataAreaRelease",
    "DataBoard",
    "DataBoardBatch",
    "DataBoardRecord",
    "DataBoardShare",
    "DataBoardSpecVersion",
    "DataSource",
    "Department",
    "DirectAccessGrant",
    "DirectoryChangedOver",
    "DirectoryHidden",
    "DirectoryPerson",
    "DirectorySource",
    "EmailOtpChallenge",
    "EventSourceCursor",
    "FileAttachment",
    "Flow",
    "FlowRun",
    "FlowVersion",
    "GuardrailModifyLegacy",
    "Handoff",
    "HandoffType",
    "ImportedSkillFile",
    "IngestionJob",
    "Integration",
    "KbChunk",
    "KbDocumentAccess",
    "KnowledgeBase",
    "KnowledgeGrant",
    "LostSystemName",
    "McpConnection",
    "MemberDashboardLayout",
    "MemberNotification",
    "MemberNotificationSetting",
    "MemberSession",
    "MemoryRecord",
    "MemoryStore",
    "ModelConfig",
    "ModelCostReconciliation",
    "ModelPrice",
    "OAuthConnection",
    "OrgMember",
    "OrgMemberDepartment",
    "Organization",
    "PasskeyChallenge",
    "Permission",
    "ProviderBudget",
    "PushSubscription",
    "RecordClaim",
    "RecordLink",
    "Responsibility",
    "Role",
    "RolePermission",
    "RuleSignal",
    "RuleSuggestion",
    "RunCancellation",
    "RunInput",
    "RunMessage",
    "RunOutcome",
    "RunStateTransition",
    "SecondFactor",
    "Secret",
    "Skill",
    "SkillAssignment",
    "SkillVersion",
    "Task",
    "TenantDek",
    "TokenUsageRecord",
    "ToolAllowRule",
    "ToolInvocation",
    "ToolUsageCounter",
    "TotpCredential",
    "Trigger",
    "WorldCorrection",
    "WorldCursor",
    "WorldEvent",
    "WorldJoin",
    "WorldKey",
    "WorldLink",
    "WorldNote",
    "WorldOwnEntry",
    "WorldOwnPerson",
    "WorldOwnSource",
    "WorldRef",
    "WorldSource",
    "WorldTouch",
    "WorldWatch",
    "WorldWatchCursor",
    "WorldWatchHit",
]

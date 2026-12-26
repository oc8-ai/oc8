"""CI gate: every Text/JSONB/ARRAY(Text) column in the schema is either an
encrypted type or explicitly, individually exempted with a stated reason
(design spec §6, §9 step 1: docs/superpowers/specs/2026-08-10-application-level-encryption-design.md).

This is the point of doing step 1 first: from the moment this test lands,
nothing new can reach the schema unclassified. EXEMPT starts out holding
every column that exists today; later rollout steps (spec §9 steps 3-6)
remove entries from it as columns migrate to an encrypted type, and the
removal itself is the record that the migration happened.
"""

from __future__ import annotations

from sqlalchemy import ARRAY, String
from sqlalchemy.dialects.postgresql import JSONB

import oc8.models  # noqa: F401 -- import registers every table on Base.metadata
from oc8.crypto.types import DeterministicText, EncryptedJSON, EncryptedText
from oc8.db.base import Base

EXEMPT: dict[str, str] = {
    "account_verification_token.purpose": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained to 'password_reset'/'email_change' (ck_account_verification_token_purpose), not content",
    "account_verification_token.token_hash": "sha256(token), hex-encoded -- already a one-way hash, not raw content, same rationale as org_member.password_hash/totp_credential.backup_codes, design spec §6c",
    "account_verification_token.new_email": "content column to encrypt as-is, not yet migrated -- the address an email-change token, once confirmed, rewrites org_member.subject to, design spec §6a",
    "activity_event.status": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "activity_event.message": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "activity_event.detail": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "agent.name": "displayed/ordered pervasively (agent.name also feeds container naming), design spec §6c",
    "agent.role_title": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "agent.mission": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "agent.definition": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "agent.narrowing": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "agent.narrowing_overridden_keys": "a list of tool-key names tracking operator-write provenance (agent tool login selection design) -- structural/identifier, not customer free text, same rationale as agent.narrowing",
    "agent.status": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "agent.pause_reason": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "agent.runtime_ref": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "agent.trust_level": "authorization/policy input read directly by the permission decision point, design spec §6c",
    "agent.presentation": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "agent_run.state": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "agent_run.phase": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "agent_run.cursor": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "agent_run.messages": "dead column: no readers or writers anywhere in the codebase; scheduled for removal, not migration, design spec §6c",
    "agent_run.context": "carries the isolated-runtime transcript and the operator's task text; merged via raw SQL (context || :patch) so Postgres' row lock serializes the run executor and the approvals endpoint -- encryption is incompatible with an in-SQL JSON merge. Deferred to its own isolated task, see spec section 7.2 -- not scheduled in this plan, design spec §7.2",
    "agent_run.data_mark": "names of systems and areas, and member and agent ids, copied from agent_run.context by a trigger and matched in SQL (migration 0189); no transcript, no task text",
    "agent_run.source": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "agent_run.idempotency_key": "encryptable with a defined workaround, not yet migrated (equality-queried, caller-supplied opaque key -- becomes DeterministicText), design spec §6b",
    "agent_run.coalesce_key": "encryptable with a defined workaround, not yet migrated (equality-queried, caller-supplied opaque key -- becomes DeterministicText), design spec §6b",
    "agent_run.evidence_state": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "agent_batch.name": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "agent_batch.instruction": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "agent_batch.error": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "agent_batch.columns": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "agent_batch.result_columns": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "agent_batch.source_filename": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "agent_batch.status": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "agent_batch.pause_reason": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "agent_batch.source_key": "structural/identifier column, not customer free text, design spec §6c",
    "agent_batch.source_content_type": "structural/identifier column, not customer free text, design spec §6c",
    "agent_batch.flow_stage_id": "structural/identifier column (a flow spec's stage id), not customer free text, design spec §6c",
    "agent_batch_row.input": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "agent_batch_row.result": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "agent_batch_row.error": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "agent_batch_row.status": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "agent_version.payload": "an immutable snapshot of an agent's versioned configuration, agent.mission included -- classified like agent.mission, the most sensitive field it copies: content column to encrypt as-is, not yet migrated, design spec §6a",
    "agent_version.note": "a short publish label written by the system or the publishing operator ('Rollback to v3', 'created by Oscar') -- structural/identifier column, not customer free text, same rationale as agent.pause_reason, see design spec §6",
    "api_key.name": "operator-chosen display name for a self-issued key, same rationale as credential.name/mcp_connection.name, not customer free text, design spec §6c",
    "api_key.token_hash": "sha256(token), hex-encoded -- already a one-way hash, not raw content, same rationale as account_verification_token.token_hash, design spec §6c",
    "api_key.token_prefix": "first characters after the oc8_ak_ prefix, kept only so the full (never-stored) token can be recognized on a list screen -- structural/identifier column, not customer free text, design spec §6c",
    "api_key.allowed_origins": "a structural allowlist of origin URLs the key may be called from, not customer free text, same rationale as agent.narrowing, design spec §6c",
    "approval_channel_binding.channel": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "approval_channel_binding.external_id": "encryptable with a defined workaround, not yet migrated (equality-looked-up on the inbound webhook path -- becomes DeterministicText), design spec §6b",
    "approval_channel_binding.code": "encryptable with a defined workaround, not yet migrated (equality-looked-up on the inbound webhook path -- becomes DeterministicText), design spec §6b",
    "approval_request.action_type": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "approval_request.payload": "encryptable with a defined workaround, not yet migrated (one query filters payload['department_id'].astext; needs the scope_key column split before this can encrypt), design spec §6b",
    "approval_request.status": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "approval_request.reason": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "approval_request.reason_context": "a structured decision trace ({'code': Decision.reason_code, **context}: attribute/operator/threshold/actual values) written by authz/pdp.py's own Decision, not customer-authored free text -- same rationale as capa_version.manifest/capa_installation.granted_permissions, design spec §6c",
    "approval_request.title": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "approval_request.detail": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "approval_request.amount_text": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "approval_request.decision_option": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "approval_request.related_links": "the existing records a held CREATE references ([{label, url}]) -- URL-shaped like approval_request.record_url: content column to encrypt as-is, not yet migrated, design spec §6a",
    "approval_request.result_url": "the record URL the approved call produced -- classified like approval_request.record_url: content column to encrypt as-is, not yet migrated, design spec §6a",
    "record_link.url": "a record URL oc8 issued into a tool result; the registry answers exact-match membership checks, so it must stay queryable -- URL-shaped like approval_request.record_url, design spec §6a",
    "record_link.host": "lowercased host of record_link.url, used for host-level lookups -- structural/identifier column, not customer free text, design spec §6c",
    "record_link.canon": "record_link.url decoded to where it leads (records.registry.canonical), answering the same exact-match membership checks -- classified like record_link.url, design spec §6a",
    "record_link.scope": "the conversation a link was issued in ('chat:<session uuid>' / 'task:<task uuid>'), an identifier the registry filters by -- structural/identifier column, not customer free text, design spec §6c",
    "direct_access_grant.tool_key": "the connection's tool key (the same identifier as mcp_connection.name / a frame's tools key) a conversation may use -- structural/identifier column, not customer free text, design spec §6c",
    "data_area_release.tool_key": "the connection's tool key (the same identifier as mcp_connection.name) an area is released for -- structural/identifier column, not customer free text, design spec §6c",
    "data_area_release.area": "one word of the closed area vocabulary (data_rights.areas.Area) -- structural enum-like column, not content, design spec §6c",
    "agent_data_release.tool_key": "the connection's tool key an agent is released for, same rationale as data_area_release.tool_key, design spec §6c",
    "agent_data_release.area": "one word of the closed area vocabulary, same rationale as data_area_release.area, design spec §6c",
    "agent_data_release.audience": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "lost_system_name.name": "the name a connection had (the same identifier as mcp_connection.name) -- structural/identifier column, not customer free text, design spec §6c",
    "lost_system_name.capa": "the capa that made the connection -- structural/identifier column, design spec §6c",
    "lost_system_name.connection_key": "the connection's key in its capa's manifest -- structural/identifier column, design spec §6c",
    "lost_system_name.target": "SHA-256 digests of where the connection led, compared for equality only -- not content, design spec §6c",
    "lost_system_name.declared": "SHA-256 digests of what the capa's manifest declared, same rationale as lost_system_name.target, design spec §6c",
    "lost_system_name.confirmed_for": "a capa's name and a SHA-256 digest of what its manifest declared -- structural/identifier column, design spec §6c",
    # The map of the records in connected systems (0190).
    "world_source.system_key": "which system the connection is of (data_rights.touched.system_key) -- structural/identifier column, not customer free text, design spec §6c",
    "world_source.target": "a SHA-256 digest of the server and database the records come from, compared for equality only -- not content, design spec §6c",
    "world_source.state": "structural enum-like column, CHECK-constrained, not content, design spec §6c",
    "world_source.problem": "a problem code of oc8's own, never a text of the system -- structural enum-like column, not content, design spec §6c",
    "world_source.stopped_from": "the state it had before it stopped, same rationale as world_source.state, design spec §6c",
    "world_source.without_optional": "for a kind of record (world_cursor.entity) the time until which its optional fields are not asked for -- structural, no text of the system, design spec §6c",
    "world_cursor.entity": "the system's own name for a kind of record -- structural/identifier column, not customer free text, design spec §6c",
    "world_cursor.phase": "structural enum-like column, CHECK-constrained, not content, design spec §6c",
    "world_cursor.token": "where fetching left off: change times and record ids -- structural/runtime state, not content, design spec §6c",
    "world_ref.entity": "the system's own name for a kind of record, same rationale as world_cursor.entity, design spec §6c",
    "world_ref.record_id": "the record's id in its system -- structural/identifier column, not customer free text, design spec §6c",
    "world_ref.kind": "one word for what the record is (company, person, order, ...) -- structural enum-like column, not content, design spec §6c",
    "world_ref.entry": "'<system_key>:<area>', what the visibility filter compares -- structural/identifier column, design spec §6c",
    "world_ref.name": "a record's name, searched by prefix on lower(name) in the database, so it must stay queryable, design spec §6a",
    "world_ref.status": "the record's state as its system names it, filtered and compared in queries -- structural enum-like column, not content, design spec §6c",
    "world_ref.facts": "content column to encrypt as-is, not yet migrated -- the few facts a manifest lists (amounts, dates), design spec §6a",
    "world_ref.roles": "closed role words (customer, supplier, ...) -- structural enum-like column, not content, design spec §6c",
    "world_key.rule": "structural enum-like column, CHECK-constrained, not content, design spec §6c",
    "world_key.value": "a normalised VAT id, mail address or domain, matched for equality across systems, so it must stay queryable, design spec §6a",
    "world_link.kind": "one word for how two records hang together -- structural enum-like column, not content, design spec §6c",
    "world_link.to_entity": "the system's own name for a kind of record, same rationale as world_cursor.entity, design spec §6c",
    "world_link.to_record_id": "a record's id in its system, same rationale as world_ref.record_id, design spec §6c",
    "world_join.rule": "the code of the rule that joined two references -- structural enum-like column, not content, design spec §6c",
    "world_join.certainty": "structural enum-like column, CHECK-constrained, not content, design spec §6c",
    "world_correction.verdict": "structural enum-like column, CHECK-constrained, not content, design spec §6c",
    "world_event.what": "the code of what happened -- structural enum-like column, not content, design spec §6c",
    "world_event.params": "content column to encrypt as-is, not yet migrated -- the values that fill an event's text (old and new state, a decision's reason), design spec §6a",
    "world_event.data_rights": "which areas of which systems a run had read (data_rights.touched.stored_mark), same rationale as file_attachment.data_rights, design spec §6c",
    "world_event.origin": "the natural key of what an event comes from, unique so a repeat writes nothing -- structural/identifier column, design spec §6c",
    "world_touch.entity": "the system's own name for a kind of record, same rationale as world_cursor.entity, design spec §6c",
    "world_touch.record_id": "a record's id in its system, same rationale as world_ref.record_id, design spec §6c",
    "world_touch.target": "same rationale as world_source.target, design spec §6c",
    "world_touch.action": "structural enum-like column, CHECK-constrained, not content, design spec §6c",
    "world_correction.a_system_key": "same rationale as world_source.system_key, design spec §6c",
    "world_correction.a_target": "same rationale as world_source.target, design spec §6c",
    "world_correction.a_entity": "same rationale as world_cursor.entity, design spec §6c",
    "world_correction.a_record_id": "same rationale as world_ref.record_id, design spec §6c",
    "world_correction.b_system_key": "same rationale as world_source.system_key, design spec §6c",
    "world_correction.b_target": "same rationale as world_source.target, design spec §6c",
    "world_correction.b_entity": "same rationale as world_cursor.entity, design spec §6c",
    "world_correction.b_record_id": "same rationale as world_ref.record_id, design spec §6c",
    "tool_allow_rule.tool_key": "the tool name an always-allow rule matches (the tool_send payload's tool key) -- structural/identifier column, not customer free text, design spec §6c",
    "approval_request.record_url": "a deep link to the record an approval is about (the customer system's own URL plus a record id) -- classified like the other URL-shaped column, mcp_connection.server_url: content column to encrypt as-is, not yet migrated, design spec §6a",
    "audit_chain_checkpoint.status": "audit ledger structural field; must stay diffable and independently verifiable, design spec §6c",
    "audit_chain_checkpoint.break_kind": "audit ledger structural field; must stay diffable and independently verifiable, design spec §6c",
    "audit_event.actor_type": "audit ledger structural field; must stay diffable and independently verifiable, design spec §6c",
    "audit_event.category": "audit ledger structural field; must stay diffable and independently verifiable, design spec §6c",
    "audit_event.action": "audit ledger structural field; must stay diffable and independently verifiable, design spec §6c",
    "audit_event.resource": "audit ledger structural field; must stay diffable and independently verifiable, design spec §6c",
    "audit_event.decision": "audit ledger structural field; must stay diffable and independently verifiable, design spec §6c",
    "audit_event.reason": "audit ledger structural field; must stay diffable and independently verifiable, design spec §6c",
    "audit_event.responsible_type": "audit ledger structural field; must stay diffable and independently verifiable, design spec §6c",
    "audit_event.responsible_id": "audit ledger structural field; must stay diffable and independently verifiable, design spec §6c",
    "capa.name": "dispatch-matched identifier, not customer content, design spec §6c",
    "capa.type": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "capa.category": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "capa.author": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "capa.origin": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "capa.trust_level": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "capa.core_compat": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "channel_poll_cursor.channel": "same free-form channel id as approval_channel_binding.channel -- structural/config/identifier column, not customer free text, design spec §6",
    "chat_session.kind": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained to 'chat'/'live' (ck_chat_session_kind), not content, design spec §6c",
    "chat_session.pinned_refs": "context pinned to a chat ({kind, id, label} per reference) -- structural/identifier-shaped JSON, not customer free text, same rationale as chat_message.context_refs",
    "chat_project.name": "content column to encrypt as-is, not yet migrated, design spec §6a -- same class as chat_session.title",
    "chat_project.instructions": "content column to encrypt as-is, not yet migrated, design spec §6a -- customer-written free text, same class as chat_message.content",
    "chat_project.pinned_refs": "context pinned to a project ({kind, id, label} per reference) -- structural/identifier-shaped JSON, not customer free text, same rationale as chat_message.context_refs",
    "chat_project.shared_with": "member ids a project is shared with (reserved for the later sharing work, never read in core) -- structural/identifier-shaped JSON, not customer free text",
    "chat_session.title": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "chat_message.role": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "chat_message.content": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "chat_message.rendered_components": "durable copy of a run's render_component calls (charts/tables/record cards) -- structural/config-shaped JSON, not customer free text, same rationale as agent_run.cursor",
    "chat_message.mode": "the slash-command mode a turn was sent in (ask/plan/do/summarise, oc8.chat.modes) -- structural enum-like column, application-level vocabulary with no CHECK on purpose, not content, design spec §6c",
    "chat_message.context_refs": "the operator's # references for a turn ({kind, id, label} per knowledge base) -- structural/identifier-shaped JSON, not customer free text, same rationale as chat_message.rendered_components",
    "chat_message.work_digest": "content column to encrypt as-is, not yet migrated, design spec §6a -- one line per tool call with its arguments and a result preview, same class as chat_message.content",
    "chat_checkpoint.summary": "content column to encrypt as-is, not yet migrated, design spec §6a -- a model-written summary of the conversation, same class as chat_message.content",
    "chat_checkpoint.model": "the model that wrote a checkpoint's summary (a model identifier) -- structural/identifier column, not customer free text, design spec §6c",
    "chat_message.parts": "content column to encrypt as-is, not yet migrated, design spec §6a -- typed message parts that carry free text of their own (a member's written answers, model-written suggestions, edition parts), same class as chat_message.content",
    "capa_installation.status": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "capa_installation.granted_permissions": "authorization/policy input read directly by the permission decision point, design spec §6c",
    "capa_installation.disabled_reason": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "capa_installation.config": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "capa_version.semver": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "capa_version.manifest": "authorization/policy input read directly by the permission decision point, design spec §6c",
    "capa_version.permissions": "authorization/policy input read directly by the permission decision point, design spec §6c",
    "capa_version.capabilities": "authorization/policy input read directly by the permission decision point, design spec §6c",
    "capa_version.entry_points": "authorization/policy input read directly by the permission decision point, design spec §6c",
    "clarification.question": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "copilot_member_skill.name": "content column to encrypt as-is, not yet migrated, design spec §6a -- a person's own skill name, same class as chat_project.name",
    "copilot_member_skill.description": "content column to encrypt as-is, not yet migrated, design spec §6a -- a person's own free text, same class as chat_project.instructions",
    "copilot_member_skill.instructions": "content column to encrypt as-is, not yet migrated, design spec §6a -- a person's own free text, same class as chat_project.instructions",
    "copilot_profile.avatar": "a {shape, color} pair from a closed set -- structural, not customer free text, design spec §6c",
    "copilot_profile.display_name": "always 'Oscar' since migration 0182, no longer member-editable, not customer free text, design spec §6c",
    "clarification.answer": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "clarification.status": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "component_grant.component_key": "dispatch-matched identifier (a COMPONENT_CATALOG key), not customer content, design spec §6c",
    "component_grant.grantee_type": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "contract_binding.event_type": "dispatch-matched identifier, not customer content, design spec §6c",
    "contract_binding.payload_map": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "contract_binding.gate": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "copilot_operation.operation_type": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "copilot_operation.configuration": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "copilot_operation.target_revision": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "copilot_proposal.status": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "copilot_proposal.created_by": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "copilot_proposal.applied_by": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "credential.name": "operator-chosen display name, unique per tenant (uq_credential_tenant_name) -- structural/identifier column, same rationale as mcp_connection.name, not customer free text -- see design spec §6",
    "credential.credential_type": "dispatch-matched identifier naming a credential_types/*.toml entry (core-owned or capa-contributed), not customer content, design spec §6c",
    "credential.field_values": "content column to encrypt as-is, not yet migrated -- per-credential-type non-secret config (e.g. an S3 region/endpoint); the secret material itself lives only via secret_refs below, design spec §6a",
    "credential.secret_refs": "not the secret material itself -- reference strings into the existing tenant-DEK-encrypted secret vault (oc8.secrets.service), which already carries the sensitive material; structural/identifier column, same rationale as totp_credential.secret_ref",
    "credential.consolidated_from": "not individually named in spec section 6; a list of former mcp_connection ids folded into this login (one-time migration bookkeeping), structural/identifier column like knowledge_base.source_ids, not customer free text -- see design spec §6",
    "data_source.connector_type": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "data_source.name": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "data_source.config": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "data_source.cursor": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "data_source.classification": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "data_source.schedule_cron": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "data_source.last_sync_at": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "data_source.last_sync_status": "structural enum-like column, CHECK-constrained to 'ok'/'failed' (ck_data_source_last_sync_status), not content",
    "data_source.last_sync_error": "content column to encrypt as-is, not yet migrated -- a connector's error message, same shape as data_source.reconcile_note, design spec §6a",
    "data_source.reconcile_state": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "data_source.reconcile_note": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "department.name": "displayed/ordered pervasively (agent.name also feeds container naming), design spec §6c",
    "department.goal": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "department.frame": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "department.frame_capa_defaults": "a snapshot of department.frame exactly as the capa template declared it, same shape/rationale as department.frame itself -- structural/config, not customer free text, design spec §6",
    "department.presentation": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "file_attachment.owner_type": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained to 'chat_message'/'agent_instructions' (ck_file_attachment_owner_type), not content",
    "file_attachment.bucket_key": "internal object-store key (oc8.storage.s3), not user content -- the bytes themselves never touch this row, design spec §6c",
    "file_attachment.content_type": "MIME type string (e.g. 'application/pdf'), structural/identifier, not customer free text, design spec §6c",
    "file_attachment.filename": "content column to encrypt as-is, not yet migrated -- the user-supplied original filename, design spec §6a",
    "file_attachment.extracted_text": "content column to encrypt as-is, not yet migrated -- text extracted from an uploaded document, design spec §6a",
    "file_attachment.data_rights": "names of data areas and member ids, compared in SQL (oc8.data_rights.results), not content",
    "data_board_batch.data_rights": "names of data areas and member ids, compared in SQL (oc8.data_rights.results), not content",
    "file_attachment.index_status": "structural enum-like column, CHECK-constrained to 'queued'/'indexed'/'failed'/'inline'/'transcribing'/'done' (ck_file_attachment_index_status), not content",
    "flow.name": "dispatch-matched identifier, not customer content, design spec §6c",
    "flow_run.status": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "flow_run.current_stages": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "flow_run.context": "named in design spec §6(a) as an encrypt-now column; not yet migrated to an encrypted type -- tracked for the future column-encryption rollout, not this scaffolding branch",
    "flow_run.trigger_event": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "flow_version.semver": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "flow_version.spec": "content to encrypt (spec 6a), not yet migrated; an adjacent artifact_hash must keep hashing the plaintext, not the ciphertext, design spec §6a",
    "handoff.payload": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "handoff.attachments": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "handoff.status": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "handoff.gate": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "handoff_type.name": "dispatch-matched identifier, not customer content, design spec §6c",
    "handoff_type.payload_schema": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "handoff_type.classification": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "imported_skill_file.rel_path": "a relative path under references/assets/scripts (e.g. 'references/checklist.md'), derived from the source archive's own directory structure and validated at read time against a fixed subdirectory allowlist -- structural/identifier column, not customer free text -- see design spec §6",
    "ingestion_job.status": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "ingestion_job.stats": "counter/catalog/config field with no free-text content, design spec §6c",
    "integration.key": "counter/catalog/config field with no free-text content, design spec §6c",
    "integration.name": "counter/catalog/config field with no free-text content, design spec §6c",
    "integration.category": "counter/catalog/config field with no free-text content, design spec §6c",
    "integration.description": "counter/catalog/config field with no free-text content, design spec §6c",
    "integration.used_by": "counter/catalog/config field with no free-text content, design spec §6c",
    "kb_chunk.content": "encryptable with a defined workaround, not yet migrated (encryptable content, but a CHECK constraint does literal content = '' equality to prove erasure -- needs the nullable-content rewrite first), design spec §6b",
    "kb_chunk.source_uri": "encryptable with a defined workaround, not yet migrated (used in GROUP BY / pagination ORDER BY and displayed as a filename -- becomes DeterministicText), design spec §6b",
    "kb_chunk.metadata": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "kb_document_access.principals": "opaque access-list principals (connector-scoped ids such as user/group/tenant object ids), structural identifiers used in an array-overlap filter, not customer free text, design spec §6c",
    "kb_document_access.source_uri": "encryptable with a defined workaround, not yet migrated (join key against kb_chunk.source_uri -- becomes DeterministicText together with it), design spec §6b",
    "data_source.access_schedule_cron": "not individually named in spec section 6; structural/config/identifier column (a cron expression), not customer free text -- see design spec §6",
    "kb_chunk.classification": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "kb_chunk.raw_object_key": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "kb_chunk.deleted_reason": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "knowledge_base.name": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "knowledge_base.description": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "knowledge_base.embedding_model": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "knowledge_base.chunking_config": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "knowledge_base.kind": "structural enum-like column, CHECK-constrained to 'shared'/'chat' (ck_knowledge_base_kind), not content",
    "knowledge_base.classification": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "knowledge_base.freshness": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "knowledge_base.source_ids": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "knowledge_base.status": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "knowledge_grant.grantee_type": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "knowledge_grant.scope": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "mcp_connection.server_url": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "mcp_connection.transport": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "mcp_connection.name": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "mcp_connection.scopes": "authorization/policy input read directly by the permission decision point, design spec §6c",
    "mcp_connection.config": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "mcp_connection.health": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "member_dashboard_layout.widgets": "structural/config-shaped JSON describing a member's own widget grid arrangement (ids/types/positions/sizes), not customer free text, same rationale as chat_message.rendered_components",
    "member_dashboard_layout.template_id": "dispatch-matched identifier (a fixed template key), not customer content, design spec §6c",
    "dashboard_preset.widgets": "structural/config-shaped JSON describing a saved widget grid arrangement (ids/types/positions/sizes), not customer free text, same rationale as member_dashboard_layout.widgets",
    "dashboard_preset.scope": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained to 'personal'/'tenant' (ck_dashboard_preset_scope), not content",
    "dashboard_preset.name": "a member-chosen label for their own saved layout, not customer business content -- same rationale as knowledge_base.name",
    "data_board.title": "a label chosen for the board, same rationale as dashboard_preset.name",
    "data_board_spec_version.title": "a label chosen for the board, same rationale as dashboard_preset.name",
    "data_board.description": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "data_board_batch.note": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "data_board.spec": "structural definition of datasets/fields/blocks, not customer free text, same rationale as agent.definition",
    "data_board_spec_version.spec": "structural definition of datasets/fields/blocks, not customer free text, same rationale as agent.definition",
    "data_board_batch.dataset": "dispatch-matched identifier key, not content, design spec §6c",
    "data_board_record.dataset": "dispatch-matched identifier key, not content, design spec §6c",
    "data_board_record.values": "aggregated in SQL (values->>field casts and GROUP BY), which encryption cannot support, same class as agent_run.context",
    "memory_record.content": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "memory_record.metadata": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "memory_record.status": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "memory_record.origin": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained to 'agent'/'learned'/'manual' (ck_memory_record_origin), not content, design spec §6c",
    "memory_record.reason": "content column to encrypt as-is, not yet migrated -- why a learned lesson was drawn, written beside memory_record.content and to be encrypted with it, design spec §6a",
    "memory_store.tier": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "model_config.provider": "counter/catalog/config field with no free-text content, design spec §6c",
    "model_config.model": "counter/catalog/config field with no free-text content, design spec §6c",
    "model_config.locality": "counter/catalog/config field with no free-text content, design spec §6c",
    "model_config.params": "counter/catalog/config field with no free-text content, design spec §6c",
    "model_config.fallbacks": "counter/catalog/config field with no free-text content, design spec §6c",
    "model_config.cost_meta": "counter/catalog/config field with no free-text content, design spec §6c",
    "model_config.display_name": "counter/catalog/config field with no free-text content, design spec §6c",
    "model_config.health": "counter/catalog/config field with no free-text content, design spec §6c",
    "model_price.provider": "counter/catalog/config field with no free-text content, versioned pricing table",
    "model_price.model_pattern": "counter/catalog/config field with no free-text content, versioned pricing table",
    "budget.dollar_reference_provider": "counter/catalog/config field with no free-text content, informational $ -> tokens conversion field, design spec 2026-08-19 Part B",
    "budget.dollar_reference_model": "counter/catalog/config field with no free-text content, informational $ -> tokens conversion field, design spec 2026-08-19 Part B",
    "model_cost_reconciliation.provider": "counter/catalog/config field with no free-text content, Anthropic/OpenAI provider identifier, design spec 2026-08-19 Part C",
    "oauth_connection.provider": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "oauth_connection.account_label": "encryptable with a defined workaround, not yet migrated (part of a UNIQUE(tenant_id, provider, account_label) constraint -- becomes DeterministicText), design spec §6b",
    "oauth_connection.scopes": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "oauth_connection.access_secret_ref": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "oauth_connection.refresh_secret_ref": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "oauth_connection.status": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "oauth_connection.client_source": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "oauth_connection.grant_type": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "oauth_connection.azure_tenant_id": "not individually named in spec section 6; structural/config/identifier column (an Azure AD tenant GUID), not customer free text -- see design spec §6",
    "agent_tool_access.binding_fingerprint": "a SHA-256 digest (connections.access.binding_fingerprint), not content -- see design spec §6",
    "agent_tool_access.binding_split": "a policy snapshot (what the confirming person saw), not content -- same shape/rationale as department.frame, design spec §6",
    "trigger.access_split": "a policy snapshot (what the creator confirmed), not content -- same shape/rationale as department.frame, design spec §6",
    "agent.confirmed_skills": "the skill assignments (ids, versions, overrides, the skill's name/description as confirmed) the department owner last confirmed, a policy snapshot like trigger.access_split -- structural, not customer free text, design spec §6",
    "department.pending_frame_tools": "tool policies held for the owner to confirm, same shape/rationale as department.frame -- structural/config, not customer free text, design spec §6",
    "trigger.access_fingerprint": "a SHA-256 digest (connections.access.trigger_fingerprint), not content -- see design spec §6",
    "oauth_connection.provider_metadata": "content column to encrypt as-is, not yet migrated -- generic non-secret per-connection facts a provider's own flow needs (e.g. chatgpt_account_id), same shape/rationale as credential.field_values above, design spec §6a",
    "org_member.subject": "encryptable with a defined workaround, not yet migrated (unique IdP identifier; explicitly deferred, left plaintext in v1 per spec section 6b), design spec §6b",
    "org_member.display_name": "encryptable with a defined workaround, not yet migrated (one ORDER BY display_name query -- sort in application code, then treat as (a)), design spec §6b",
    "org_member.onboarding_status": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "org_member.last_token_role": "structural role-name identifier copied from the token's role claim (e.g. 'operator'), read to resolve the member's authority for a run with no token behind it; not customer free text, design spec §6c",
    "org_member.password_hash": "already a one-way hash or part of a uniqueness constraint, not raw content, design spec §6c",
    "org_member_department.seat_role": "authorization/policy input read directly by the permission decision point, design spec §6c",
    "organization.slug": "organization has no tenant scoping and must be readable by an unbound session, design spec §6c",
    "organization.name": "organization has no tenant scoping and must be readable by an unbound session, design spec §6c",
    "organization.tier": "organization has no tenant scoping and must be readable by an unbound session, design spec §6c",
    "organization.region": "organization has no tenant scoping and must be readable by an unbound session, design spec §6c",
    "organization.settings": "organization has no tenant scoping and must be readable by an unbound session, design spec §6c",
    "organization.onboarding_status": "organization has no tenant scoping and must be readable by an unbound session, design spec §6c",
    "permission.resource_type": "authorization/policy input read directly by the permission decision point, design spec §6c",
    "permission.action": "authorization/policy input read directly by the permission decision point, design spec §6c",
    "permission.constraint_expr": "authorization/policy input read directly by the permission decision point, design spec §6c",
    "provider_budget.provider": "structural identifier: a canonical model-provider name from the router registry, not customer free text, design spec §6c",
    "push_subscription.endpoint": "Web Push protocol delivery URL assigned by the browser's push service; structural/config/identifier column, not customer free text -- see design spec §6",
    "push_subscription.p256dh": "Web Push public key material the browser publishes so payloads can be encrypted TO it; structural/config/identifier column, not customer free text -- see design spec §6",
    "push_subscription.auth": "Web Push per-subscription auth secret used only as ECDH/HKDF input by the push encryption; structural/config/identifier column, not customer free text -- see design spec §6",
    "push_subscription.user_agent": "browser capability/identification string the device reports; structural/config/identifier column, not customer free text -- see design spec §6",
    "record_claim.entity": "encryptable with a defined workaround, not yet migrated (the unique constraint on (entity, record_ref) IS the race-resolution mechanism -- becomes DeterministicText), design spec §6b",
    "record_claim.record_ref": "encryptable with a defined workaround, not yet migrated (the unique constraint on (entity, record_ref) IS the race-resolution mechanism -- becomes DeterministicText), design spec §6b",
    "responsibility.close_reason": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "responsibility.goal": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "responsibility.next_step": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "responsibility.notify_rule": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "responsibility.origin_channel": "a channel plugin id, same rationale as approval_channel_binding.channel, not customer free text -- see design spec §6",
    "responsibility.state": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "responsibility.title": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "role.name": "authorization/policy input read directly by the permission decision point, design spec §6c",
    "role.kind": "authorization/policy input read directly by the permission decision point, design spec §6c",
    "role.description": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "role_permission.permission": "authorization/policy input read directly by the permission decision point, design spec §6c",
    "run_cancellation.cancellation_kind": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "run_outcome.kind": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained (ck_run_outcome_kind), not content, design spec §6c",
    "run_outcome.verdict": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained to 'bad'/'good'/'neutral' (ck_run_outcome_verdict), not content, design spec §6c",
    "run_outcome.detail": "content column to encrypt as-is, not yet migrated -- a person's note or correction, an approval reason, a run's error or the judge's reason, design spec §6a",
    "agent_rule_signal.connection": "structural/identifier column, not customer free text, design spec §6c",
    "agent_rule_signal.tool": "structural/identifier column, not customer free text, design spec §6c",
    "agent_rule_signal.own_action": "structural/identifier column, not customer free text, design spec §6c",
    "agent_rule_signal.tier": "structural enum-like column, CHECK-constrained, not content, design spec §6c",
    "agent_rule_signal.decision": "structural enum-like column, CHECK-constrained, not content, design spec §6c",
    "agent_rule_signal.hold": "structural enum-like column, CHECK-constrained, not content, design spec §6c",
    "agent_rule_signal.rule_id": "structural/identifier column, not customer free text, design spec §6c",
    "agent_rule_signal.value_field": "a structured trace (a field locator, counts, the one compared value, member ids) written by oc8's own code, not customer-authored free text -- same rationale as approval_request.reason_context, design spec §6c",
    "agent_rule_signal.recipient_domains": "lowercased recipient domains only, never an address or a name (owner decision D1), written by oc8's own code -- same rationale as agent_rule_signal.value_field, design spec §6c",
    "agent_rule_signal.marker": "structural/identifier column, not customer free text, design spec §6c",
    "agent_rule_suggestion.connection": "structural/identifier column, not customer free text, design spec §6c",
    "agent_rule_suggestion.tool": "structural/identifier column, not customer free text, design spec §6c",
    "agent_rule_suggestion.own_action": "structural/identifier column, not customer free text, design spec §6c",
    "agent_rule_suggestion.tier": "structural enum-like column, CHECK-constrained, not content, design spec §6c",
    "agent_rule_suggestion.pattern": "structural enum-like column, CHECK-constrained, not content, design spec §6c",
    "agent_rule_suggestion.state": "structural enum-like column, CHECK-constrained, not content, design spec §6c",
    "agent_rule_suggestion.proposal": "a structured trace (a field locator, counts, the one compared value, member ids) written by oc8's own code, not customer-authored free text -- same rationale as approval_request.reason_context, design spec §6c",
    "agent_rule_suggestion.evidence": "a structured trace (a field locator, counts, the one compared value, member ids) written by oc8's own code, not customer-authored free text -- same rationale as approval_request.reason_context, design spec §6c",
    "agent_rule_suggestion.marker": "structural/identifier column, not customer free text, design spec §6c",
    "agent_rule_suggestion.rule_id": "structural/identifier column, not customer free text, design spec §6c",
    "agent_rule_suggestion.rule_hash": "structural/identifier column, not customer free text, design spec §6c",
    "run_input.delivery": "how a run input is delivered ('steer' or 'next_turn') -- structural enum column, not customer free text, design spec §6c",
    "run_input.text": "content column to encrypt as-is, not yet migrated, design spec §6a -- same class as chat_message.content and run_message.body",
    "run_message.author": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "run_message.body": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "run_state_transition.from_state": "structural enum-like column (status/state/kind/classification/...), same value domain as agent_run.state, not content, design spec §6c",
    "run_state_transition.to_state": "structural enum-like column (status/state/kind/classification/...), same value domain as agent_run.state, not content, design spec §6c",
    "secret.name": "pre-existing Secret Store envelope encryption (design spec §2); out of this design's scope",
    "secret.key_version": "pre-existing Secret Store envelope encryption (design spec §2); out of this design's scope",
    "secret.kind": "pre-existing Secret Store envelope encryption (design spec §2); out of this design's scope",
    "skill.name": "dispatch-matched identifier, not customer content, design spec §6c",
    "skill.category": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "skill.description": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "skill.author": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "skill.origin": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "skill.trust_level": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "skill_assignment.overrides": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "skill_version.semver": "not individually named in spec section 6; structural/config/identifier column, not customer free text -- see design spec §6",
    "skill_version.definition": "content to encrypt (spec 6a), not yet migrated; an adjacent artifact_hash must keep hashing the plaintext, not the ciphertext, design spec §6a",
    "task.title": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "task.payload": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "task.state": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "task.meta_label": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "tenant_dek.key_version": "pre-existing Secret Store envelope encryption (design spec §2); out of this design's scope",
    "token_usage_record.model": "counter/catalog/config field with no free-text content, design spec §6c",
    "token_usage_record.provider": "counter/catalog/config field with no free-text content, design spec §6c",
    "token_usage_record.purpose": "counter/catalog/config field with no free-text content, design spec §6c",
    "totp_credential.secret_ref": "not the TOTP secret itself -- a reference string into the existing tenant-DEK-encrypted secret vault (oc8.secrets.service), which already carries the sensitive material; structural/identifier column, standalone 2FA design",
    "totp_credential.backup_codes": "already a one-way hash (Argon2id, one entry per backup code) or part of a uniqueness constraint, not raw content, design spec §6c",
    "tool_invocation.tool": "already a one-way hash or part of a uniqueness constraint, not raw content, design spec §6c",
    "tool_invocation.args_hash": "already a one-way hash or part of a uniqueness constraint, not raw content, design spec §6c",
    "tool_invocation.result": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "trigger.kind": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
    "trigger.last_skip_reason": "structural enum-like column (status/state/kind/classification/...), not content, design spec §6c",
    "trigger.task_text": "content column to encrypt as-is, not yet migrated, design spec §6a",
    "trigger.name": "a short label a person gives a trigger to tell several apart, written beside trigger.task_text and to be encrypted with it -- content column to encrypt as-is, not yet migrated, design spec §6a",
    "trigger.timezone": "an IANA zone name -- structural/config column, not customer free text -- see design spec §6",
    "trigger.cron_expression": "dispatch-matched identifier, not customer content, design spec §6c",
    "trigger.event_source": "dispatch-matched identifier, not customer content, design spec §6c",
    "trigger.event_type": "dispatch-matched identifier, not customer content, design spec §6c",
    "trigger.webhook_token": "encryptable with a defined workaround, not yet migrated (equality-queried, server-generated bearer token that is this trigger's entire auth boundary, unlike its dispatch-identifier siblings above -- becomes DeterministicText), design spec §6b",
    "agent_tool_access.tool_key": "the tool key (an McpConnection name such as 'microsoft365'), structural/identifier column, not customer free text -- see design spec §6",
    "agent_tool_access.mode": "structural enum-like column (status/state/kind/classification/...), CHECK-constrained, not content, design spec §6c",
}

_ENCRYPTED_TYPES = (EncryptedText, EncryptedJSON, DeterministicText)


def _is_free_text_shaped(column_type: object) -> bool:
    if isinstance(column_type, _ENCRYPTED_TYPES):
        return False
    if isinstance(column_type, JSONB):
        return True
    if isinstance(column_type, String):
        return True
    if isinstance(column_type, ARRAY) and isinstance(column_type.item_type, String):
        return True
    return False


def unclassified() -> list[str]:
    """Columns that are free-text shaped but neither encrypted nor in EXEMPT."""
    found: list[str] = []
    for table in Base.metadata.tables.values():
        for column in table.columns:
            if isinstance(column.type, _ENCRYPTED_TYPES):
                continue
            key = f"{table.name}.{column.name}"
            if _is_free_text_shaped(column.type) and key not in EXEMPT:
                found.append(key)
    return found


def test_every_content_column_is_classified() -> None:
    missing = unclassified()
    assert not missing, (
        "the following columns are Text/JSONB/ARRAY(Text) but neither an encrypted "
        "type nor listed in EXEMPT -- classify them (design spec §6) before merging: "
        f"{sorted(missing)}"
    )


def test_exempt_has_no_stale_entries() -> None:
    live_keys = {
        f"{table.name}.{column.name}"
        for table in Base.metadata.tables.values()
        for column in table.columns
    }
    stale = sorted(set(EXEMPT) - live_keys)
    assert not stale, f"EXEMPT names columns that no longer exist -- remove them: {stale}"


def test_encrypted_type_instances_are_not_shared() -> None:
    seen: dict[int, str] = {}
    duplicates: list[str] = []
    for table in Base.metadata.tables.values():
        for column in table.columns:
            if not isinstance(column.type, _ENCRYPTED_TYPES):
                continue
            key = f"{table.name}.{column.name}"
            instance_id = id(column.type)
            if instance_id in seen:
                duplicates.append(f"{key} shares its type instance with {seen[instance_id]}")
            else:
                seen[instance_id] = key
    assert not duplicates, (
        f"each encrypted column must declare its own type instance so its AAD "
        f"label is unique: {duplicates}"
    )


def test_encrypted_type_label_matches_its_column() -> None:
    mismatched: list[str] = []
    for table in Base.metadata.tables.values():
        for column in table.columns:
            if not isinstance(column.type, _ENCRYPTED_TYPES):
                continue
            key = f"{table.name}.{column.name}"
            if column.type.label != key:
                mismatched.append(f"{key} has label {column.type.label!r}")
    assert not mismatched, (
        f"an encrypted column's stamped label must equal its table.column name "
        f"(AAD binding depends on this): {mismatched}"
    )

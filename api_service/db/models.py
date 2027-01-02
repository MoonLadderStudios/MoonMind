"""Database models used by the MoonMind API service."""

from __future__ import annotations

import enum
from datetime import datetime
from typing import Any, Optional
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    and_,
    case,
    event,
    false,
    func,
    literal,
    literal_column,
    or_,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.mutable import MutableDict, MutableList
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    mapped_column,
    reconstructor,
    relationship,
    validates,
)
from sqlalchemy.sql.elements import Grouping
from sqlalchemy.types import TypeDecorator
from sqlalchemy_utils import StringEncryptedType

from api_service.core.encryption import (  # Added import for get_encryption_key
    get_encryption_key,
)
from api_service.db.artifact_recovery import artifact_recovery_owner_class
from moonmind.security.resource_owner import OPERATOR_OWNER_ID


class Base(DeclarativeBase):
    pass


class GitHubIssueClaim(Base):
    """Persist-once issue selection and side-effect receipt owned by a workflow."""

    __tablename__ = "github_issue_claims"
    __table_args__ = (Index(
        "uq_github_issue_active_claim", "repository", "issue_number", unique=True,
        postgresql_where=text("released = false and ownership_ended = false"),
        sqlite_where=text("released = 0 and ownership_ended = 0"),
    ),)
    owner: Mapped[str] = mapped_column(Text, primary_key=True)
    repository: Mapped[str] = mapped_column(Text, nullable=False)
    issue_number: Mapped[int] = mapped_column(Integer, nullable=False)
    attempt_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    actor_id: Mapped[str] = mapped_column(Text, nullable=False)
    comment_body: Mapped[str] = mapped_column(Text, nullable=False)
    pending_comment_body: Mapped[Optional[str]] = mapped_column(Text)
    finalization_json: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON)
    project_binding_json: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON)
    comment_id: Mapped[Optional[str]] = mapped_column(Text)
    announcement_started: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    released: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # "Cleanup remains unfinished" and "this attempt still owns the issue" are
    # separate facts. ``released`` stays the completed-bookkeeping receipt;
    # ``ownership_ended`` retires the reservation so a successor can proceed.
    ownership_ended: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    ownership_ended_reason: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


def _enum_values(enum_cls: type[enum.Enum]) -> list[str]:
    """Return enum members as stored DB labels, not Python enum names."""

    return [member.value for member in enum_cls]


def _runtime_default_model_tier() -> dict[str, Any]:
    return {
        "label": "Runtime default",
        "model": None,
        "effort": None,
        "parameters": {},
        "annotations": {},
    }


def _provider_profile_model_tiers_default_for_values(
    default_model: str | None,
    default_effort: str | None,
) -> list[dict[str, Any]]:
    if default_model is not None or default_effort is not None:
        return [
            {
                "label": "Legacy default",
                "model": default_model,
                "effort": default_effort,
                "parameters": {},
                "annotations": {},
            }
        ]
    return [_runtime_default_model_tier()]


def _provider_profile_model_tiers_default(context: Any = None) -> list[dict[str, Any]]:
    params = context.get_current_parameters() if context is not None else {}
    return _provider_profile_model_tiers_default_for_values(
        params.get("default_model"),
        params.get("default_effort"),
    )


def _json_variant() -> JSON:
    return JSON().with_variant(JSONB(astext_type=Text()), "postgresql")


def _owner_id_column(**kwargs: Any) -> Any:
    """The one owner of a row; rows written without one are the operator's."""

    return mapped_column(
        String(64),
        nullable=False,
        default=OPERATOR_OWNER_ID,
        server_default=OPERATOR_OWNER_ID,
        **kwargs,
    )


def mutable_json_list() -> JSON:
    return MutableList.as_mutable(_json_variant())


def mutable_json_dict() -> JSON:
    return MutableDict.as_mutable(_json_variant())


class RecurringWorkflowScheduleType(str, enum.Enum):
    """Supported recurring definition schedule kinds."""

    CRON = "cron"


class RecurringWorkflowScopeType(str, enum.Enum):
    """Scope ownership for recurring definitions."""

    PERSONAL = "personal"
    GLOBAL = "global"


class RecurringWorkflowRunOutcome(str, enum.Enum):
    """Dispatch result state for one recurring run decision."""

    PENDING_DISPATCH = "pending_dispatch"
    ENQUEUED = "enqueued"
    SKIPPED = "skipped"
    DISPATCH_ERROR = "dispatch_error"


class RecurringWorkflowRunTrigger(str, enum.Enum):
    """How one recurring run row was created."""

    SCHEDULE = "schedule"
    MANUAL = "manual"


class RecurringWorkflowDefinition(Base):
    """Persistent recurring schedule definition.

    ``owner_id`` decides who may see, edit or trigger the schedule and owns
    each run. ``owner_user_id`` is retained account-era provenance.
    """

    # legacy_run contract: table/index/enum-type names rename in WP7
    __tablename__ = "recurring_workflow_definitions"
    __table_args__ = (
        Index(
            "ix_recurring_workflow_definitions_enabled_next_run_at",
            "enabled",
            "next_run_at",
        ),
        Index(
            "ix_recurring_workflow_definitions_owner_enabled",
            "owner_user_id",
            "enabled",
        ),
        Index(
            "uq_recurring_workflow_definitions_create_idempotency_key",
            "owner_id",
            "create_idempotency_key",
            unique=True,
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    input_artifact_root_id: Mapped[str | None] = mapped_column(
        String(64),
        ForeignKey("temporal_artifacts.artifact_id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    # A Create retry with the same request key resumes this definition instead
    # of saving another; the digest rejects that key on a changed request.
    create_idempotency_key: Mapped[Optional[str]] = mapped_column(
        String(512), nullable=True
    )
    create_request_digest: Mapped[Optional[str]] = mapped_column(
        String(71), nullable=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    schedule_type: Mapped[RecurringWorkflowScheduleType] = mapped_column(
        Enum(
            RecurringWorkflowScheduleType,
            name="recurringworkflowscheduletype",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
        default=RecurringWorkflowScheduleType.CRON,
    )
    cron: Mapped[str] = mapped_column(String(128), nullable=False)
    timezone: Mapped[str] = mapped_column(String(128), nullable=False)
    next_run_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_scheduled_for: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_dispatch_status: Mapped[Optional[str]] = mapped_column(
        String(32), nullable=True
    )
    last_dispatch_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    provider_readiness_wait: Mapped[dict[str, Any] | None] = mapped_column(
        mutable_json_dict(), nullable=True
    )
    temporal_schedule_id: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    owner_id: Mapped[str] = _owner_id_column()
    owner_user_id: Mapped[Optional[UUID]] = mapped_column(Uuid, nullable=True)
    scope_type: Mapped[RecurringWorkflowScopeType] = mapped_column(
        Enum(
            RecurringWorkflowScopeType,
            name="recurringworkflowscopetype",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
        default=RecurringWorkflowScopeType.PERSONAL,
    )
    scope_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    target: Mapped[dict[str, Any]] = mapped_column(
        mutable_json_dict(), nullable=False, default=dict
    )
    policy: Mapped[dict[str, Any]] = mapped_column(
        mutable_json_dict(), nullable=False, default=dict
    )
    version: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    runs: Mapped[list["RecurringWorkflowRun"]] = relationship(
        "RecurringWorkflowRun",
        back_populates="definition",
        cascade="all, delete-orphan",
    )


class RecurringWorkflowInputCopy(Base):
    """Database copy of one saved input of a schedule's current revision.

    Artifact storage would otherwise hold the only copy of what a schedule
    runs, including its authored instructions, and it can be emptied while the
    database is kept. The artifact service writes these rows and puts a lost
    object back from them.
    """

    __tablename__ = "recurring_workflow_input_copies"

    definition_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("recurring_workflow_definitions.id", ondelete="CASCADE"),
        primary_key=True,
    )
    # No artifact foreign key: the lifecycle already retains a saved revision's
    # inputs, and a row for an input that left the revision is dropped when the
    # next revision is saved.
    artifact_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    body: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)


class RecurringWorkflowRun(Base):
    """Persistent recurring run dispatch decision row."""

    # legacy_run contract: table/index/enum-type names rename in WP7
    __tablename__ = "recurring_workflow_runs"
    __table_args__ = (
        UniqueConstraint(
            "definition_id",
            "scheduled_for",
            name="uq_recurring_workflow_runs_definition_scheduled_for",
        ),
        Index(
            "ix_recurring_workflow_runs_definition_created_at",
            "definition_id",
            "created_at",
        ),
        Index(
            "ix_recurring_workflow_runs_outcome_dispatch_after",
            "outcome",
            "dispatch_after",
        ),
        Index(
            "ix_recurring_runs_definition_terminal",
            "definition_id",
            "terminal_observed_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    definition_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("recurring_workflow_definitions.id", ondelete="CASCADE"),
        nullable=False,
    )
    scheduled_for: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    trigger: Mapped[RecurringWorkflowRunTrigger] = mapped_column(
        Enum(
            RecurringWorkflowRunTrigger,
            name="recurringworkflowruntrigger",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
        default=RecurringWorkflowRunTrigger.SCHEDULE,
    )
    outcome: Mapped[RecurringWorkflowRunOutcome] = mapped_column(
        Enum(
            RecurringWorkflowRunOutcome,
            name="recurringworkflowrunoutcome",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
        default=RecurringWorkflowRunOutcome.PENDING_DISPATCH,
    )
    dispatch_attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    dispatch_after: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    temporal_workflow_id: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )
    temporal_run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # Preserve the dispatch outcome when a direct terminal observation retires
    # a known owner from bounded implementation admission.
    terminal_observed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    implementation_admitted_at: Mapped[Optional[datetime]] = mapped_column(
        # This occurrence keeps its admission across run/worker replacement;
        # a registered waiter has no admission yet.
        DateTime(timezone=True), nullable=True,
    )
    # Exclusive dispatch intent and any accepted provider run belong to this
    # occurrence, not the worker, Activity attempt, or model session.
    github_dispatch_effects: Mapped[Optional[dict[str, Any]]] = mapped_column(
        mutable_json_dict(), nullable=True,
    )
    message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
    definition: Mapped[RecurringWorkflowDefinition] = relationship(
        "RecurringWorkflowDefinition",
        back_populates="runs",
    )


class AssessmentOccurrenceRecord(Base):
    """Assessment admission only; Temporal remains the workflow-state owner."""

    __tablename__ = "assessment_occurrences"

    workflow_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    assessment_ref: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    authority_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)


class OmnigentBridgeSession(Base):
    """Canonical Omnigent bridge session, idempotency, and evidence-ref store.

    Source design: docs/Omnigent/OmnigentBridge.md §7.1 (MM-1152, source MM-1140).
    Supersedes the ``omnigent_external_runs`` mapping formerly owned by
    ``OmnigentRunStore``; there is no parallel table, alias, or wrapper.
    """

    __tablename__ = "omnigent_bridge_sessions"
    __table_args__ = (
        UniqueConstraint(
            "idempotency_key", name="uq_omnigent_bridge_sessions_idempotency_key"
        ),
        Index("ix_omnigent_bridge_sessions_session", "omnigent_session_id"),
        Index("ix_omnigent_bridge_sessions_workflow", "moonmind_workflow_id"),
        Index("ix_omnigent_bridge_sessions_status", "status"),
        # Create readiness reads the newest sessions for the deployment's
        # attested build manifest without walking session history.
        Index("ix_omnigent_bridge_sessions_updated", "updated_at"),
        # MoonLadderStudios/MoonMind#3633: opaque, unguessable browser-safe
        # Workflow Chat binding handle. Unique so one logical binding maps to one
        # id; nullable so historical rows and not-yet-bound sessions carry NULL
        # until allocation (NULLs are distinct under both SQLite and Postgres
        # unique indexes, so they never collide).
        Index(
            "uq_omnigent_bridge_sessions_chat_binding",
            "chat_binding_id",
            unique=True,
        ),
    )

    bridge_session_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    chat_binding_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    compatibility_profile: Mapped[str] = mapped_column(String(128), nullable=False)
    moonmind_workflow_id: Mapped[str] = mapped_column(String(255), nullable=False)
    moonmind_run_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    moonmind_agent_run_id: Mapped[str] = mapped_column(String(255), nullable=False)
    step_execution_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(512), nullable=False)

    provider_profile_id: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )
    provider_lease_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    credential_generation: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    host_binding_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    host_lease_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    effective_launch_snapshot_json: Mapped[Optional[dict[str, Any]]] = mapped_column(
        JSON, nullable=True
    )

    omnigent_endpoint_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    omnigent_session_id: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    omnigent_host_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    omnigent_runner_id: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    omnigent_agent_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    omnigent_agent_name: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )

    host_type: Mapped[str] = mapped_column(String(32), nullable=False)
    workspace: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        String(64), nullable=False, default="declared", server_default="declared"
    )

    first_message_state: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="not_prepared",
        server_default="not_prepared",
    )
    first_message_digest: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )
    first_message_marker: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    first_message_post_attempted_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    first_message_posted_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    first_message_pending_id: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    first_message_item_id: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )

    raw_events_ref: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    normalized_events_ref: Mapped[Optional[str]] = mapped_column(
        String(1024), nullable=True
    )
    initial_snapshot_ref: Mapped[Optional[str]] = mapped_column(
        String(1024), nullable=True
    )
    final_snapshot_ref: Mapped[Optional[str]] = mapped_column(
        String(1024), nullable=True
    )
    capture_manifest_ref: Mapped[Optional[str]] = mapped_column(
        String(1024), nullable=True
    )
    diagnostics_ref: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    external_state_ref: Mapped[Optional[str]] = mapped_column(
        String(1024), nullable=True
    )

    terminal_refs: Mapped[dict[str, Any]] = mapped_column(
        mutable_json_dict(), nullable=False, default=dict
    )
    metadata_: Mapped[dict[str, Any]] = mapped_column(
        "metadata", mutable_json_dict(), nullable=False, default=dict
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class OmnigentPolicy(Base):
    """Stable operator-owned policy identity."""

    __tablename__ = "omnigent_policies"

    policy_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    owner_user_id: Mapped[Optional[UUID]] = mapped_column(Uuid, nullable=True)
    visibility: Mapped[str] = mapped_column(
        String(32), nullable=False, default="private"
    )
    default_version: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class OmnigentPolicyVersion(Base):
    """Immutable normalized authority and complete lifecycle audit lineage."""

    __tablename__ = "omnigent_policy_versions"
    __table_args__ = (
        UniqueConstraint("policy_id", "version", name="uq_omnigent_policy_version"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    policy_id: Mapped[str] = mapped_column(
        ForeignKey("omnigent_policies.policy_id"), nullable=False, index=True
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="draft")
    # Deliberately not MutableDict: document authority is append-only. Lifecycle
    # changes are recorded separately and never dirty this JSON value in place.
    document_json: Mapped[dict[str, Any]] = mapped_column(
        _json_variant(), nullable=False
    )
    digest: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    parent_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    clone_source_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    supersedes_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_by: Mapped[str] = mapped_column(String(255), nullable=False)
    activated_by: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    disabled_by: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    activated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    disabled_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    validation_json: Mapped[dict[str, Any]] = mapped_column(
        mutable_json_dict(), nullable=False, default=dict
    )
    compatibility_json: Mapped[dict[str, Any]] = mapped_column(
        mutable_json_dict(), nullable=False, default=dict
    )
    rollout_json: Mapped[dict[str, Any]] = mapped_column(
        mutable_json_dict(), nullable=False, default=dict
    )
    env_fallback_used: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )


class OmnigentPolicyEvent(Base):
    """Append-only audit event for lifecycle and default-selection changes."""

    __tablename__ = "omnigent_policy_events"
    __table_args__ = (
        Index("ix_omnigent_policy_events_policy_created", "policy_id", "created_at"),
    )

    event_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    policy_id: Mapped[str] = mapped_column(
        ForeignKey("omnigent_policies.policy_id"), nullable=False
    )
    version: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    actor: Mapped[str] = mapped_column(String(255), nullable=False)
    detail_json: Mapped[dict[str, Any]] = mapped_column(_json_variant(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class OmnigentJournalBatch(Base):
    """Redacted JSONL awaiting publication as an immutable journal chunk."""

    __tablename__ = "omnigent_journal_batches"

    bridge_session_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("omnigent_bridge_sessions.bridge_session_id"),
        primary_key=True,
    )
    start_offset: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    raw_jsonl: Mapped[str] = mapped_column(Text, nullable=False)
    normalized_jsonl: Mapped[str] = mapped_column(Text, nullable=False)


class OmnigentBridgeSessionEvent(Base):
    """Durable index over the Omnigent bridge session event stream.

    Source design: docs/Omnigent/OmnigentBridge.md §7.2 (MM-1152, source MM-1140).
    Full bodies live in journal batches until sealed into MoonMind artifacts.
    ``normalized_status`` preserves the full, non-lossy normalized
    status stream (contrasted with the coarse, coalesced session ``status``).
    """

    __tablename__ = "omnigent_bridge_session_events"
    __table_args__ = (
        Index("ix_omnigent_bridge_session_events_session", "bridge_session_id"),
        Index("ix_omnigent_bridge_session_events_artifact_ref", "artifact_ref"),
        Index(
            "ix_omnigent_bridge_session_events_sequence",
            "bridge_session_id",
            "sequence",
            unique=True,
        ),
        Index(
            "ix_omnigent_bridge_session_events_dedup",
            "bridge_session_id",
            "deduplication_key",
            unique=True,
        ),
    )

    event_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    bridge_session_id: Mapped[str] = mapped_column(String(255), nullable=False)
    sequence: Mapped[int] = mapped_column(BigInteger, nullable=False)
    deduplication_key: Mapped[str] = mapped_column(String(128), nullable=False)
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    direction: Mapped[str] = mapped_column(String(32), nullable=False)
    event_type: Mapped[str] = mapped_column(String(255), nullable=False)
    normalized_status: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    text_preview: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    artifact_ref: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    metadata_: Mapped[dict[str, Any]] = mapped_column(
        "metadata", mutable_json_dict(), nullable=False, default=dict
    )


# ---------------------------------------------------------------------------
# Omnigent control-plane durable aggregates
#
# Source: MoonLadderStudios/MoonMind#3703 ([Omnigent control plane 2/11]).
# The overloaded ``omnigent_bridge_sessions`` row conflates logical
# provider-session state with request/turn/continuation/cleanup attempts. These
# aggregates separate the durable concepts so illegal lifecycle ownership is
# hard or impossible to represent:
#   * OmnigentSession               - one canonical provider-session authority
#   * OmnigentTurnAttempt           - one logical turn/continuation/remediation
#   * OmnigentObservation           - append-only bounded observation index
#   * OmnigentCommand               - durable logical-side-effect journal
#   * OmnigentReconciliationDecision- append-only reconciliation record
#   * OmnigentChatBindingAlias      - safe resolution of prior binding handles
# The legacy bridge tables are intentionally left in place; this issue is
# additive (migration/rollout retirement is owned by a later issue).
# ---------------------------------------------------------------------------


class OmnigentSession(Base):
    """One canonical row per logical provider-session authority.

    Source: MoonLadderStudios/MoonMind#3703. Database invariants prevent more
    than one canonical session authority for a Workflow/provider-session scope
    and prevent two canonical rows from owning the same opaque chat binding.
    Conflicting immutable authority fails closed at the repository boundary
    rather than selecting the newest row.
    """

    __tablename__ = "omnigent_sessions"
    __table_args__ = (
        # At most one canonical authority per (workflow, provider session).
        # provider_session_ref is nullable so a not-yet-attached session carries
        # NULL; NULLs are distinct under both SQLite and Postgres unique indexes.
        Index(
            "uq_omnigent_sessions_scope",
            "moonmind_workflow_id",
            "provider_session_ref",
            unique=True,
        ),
        # One opaque chat-binding identity maps to exactly one canonical session.
        Index(
            "uq_omnigent_sessions_chat_binding",
            "chat_binding_id",
            unique=True,
        ),
        Index("ix_omnigent_sessions_workflow", "moonmind_workflow_id"),
        Index("ix_omnigent_sessions_deadline", "next_reconciliation_deadline"),
        Index("ix_omnigent_sessions_execution_plan", "execution_plan_ref"),
        Index("ix_omnigent_sessions_runtime_binding", "runtime_binding_ref"),
        # Create readiness checks the newest persisted schema with one seek.
        Index("ix_omnigent_sessions_schema_version", "schema_version"),
    )

    session_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    schema_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )

    # Workflow / run / step / agent-run scope.
    moonmind_workflow_id: Mapped[str] = mapped_column(String(255), nullable=False)
    moonmind_run_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    step_execution_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    moonmind_agent_run_id: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )

    # Provider and compatibility profile.
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    compatibility_profile: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )

    # Provider session attachment + one opaque chat-binding identity.
    provider_session_ref: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    chat_binding_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    # Immutable intent ref and digest.
    intent_ref: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    intent_digest: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)

    # Immutable admitted execution authority plus one stable, CAS-fenced
    # runtime-binding identity. Mutable lifecycle evidence advances inside the
    # binding aggregate without changing this reference.
    execution_plan_ref: Mapped[Optional[str]] = mapped_column(
        String(255),
        ForeignKey("omnigent_execution_plans.plan_ref", ondelete="RESTRICT"),
        nullable=True,
    )
    runtime_binding_ref: Mapped[Optional[str]] = mapped_column(
        String(255),
        ForeignKey(
            "omnigent_runtime_bindings.binding_id", ondelete="RESTRICT"
        ),
        nullable=True,
    )

    # Desired / observed / reconciled lifecycle state.
    desired_state: Mapped[str] = mapped_column(
        String(64), nullable=False, default="pending", server_default="pending"
    )
    observed_state: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    reconciled_state: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    # Active turn attempt + provider cursors / frontier.
    active_turn_attempt_id: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    provider_event_cursor: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    snapshot_frontier: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    # Provider Profile / host binding / host lease / credential generations.
    provider_profile_id: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )
    host_binding_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    host_lease_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    provider_profile_generation: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True
    )
    host_lease_generation: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    credential_generation: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    # Compatibility and image-manifest refs.
    compatibility_ref: Mapped[Optional[str]] = mapped_column(
        String(1024), nullable=True
    )
    image_manifest_ref: Mapped[Optional[str]] = mapped_column(
        String(1024), nullable=True
    )

    # Terminal / cleanup / historical-read state. Session terminality is stored
    # separately from turn-attempt terminality (a terminal attempt does not
    # terminalize the session).
    terminal_state: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    terminal_evidence_ref: Mapped[Optional[str]] = mapped_column(
        String(1024), nullable=True
    )
    cleanup_state: Mapped[str] = mapped_column(
        String(64), nullable=False, default="pending", server_default="pending"
    )
    historical_read_state: Mapped[str] = mapped_column(
        String(64), nullable=False, default="live", server_default="live"
    )

    # Optimistic revision and fencing generation.
    revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    fencing_generation: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )

    # Next reconciliation deadline and last decision reference.
    next_reconciliation_deadline: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_decision_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    metadata_: Mapped[dict[str, Any]] = mapped_column(
        "metadata", mutable_json_dict(), nullable=False, default=dict
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class OmnigentTurnAttempt(Base):
    """One row per logical instruction / continuation / steering / remediation
    turn.

    Source: MoonLadderStudios/MoonMind#3703. Only a turn attempt owns request
    idempotency. It deliberately has **no** ``chat_binding_id`` column, so an
    attempt can never carry chat-binding authority, and it cannot independently
    terminalize the canonical session (attempt terminality is stored here;
    session terminality lives on :class:`OmnigentSession`).
    """

    __tablename__ = "omnigent_turn_attempts"
    __table_args__ = (
        UniqueConstraint(
            "idempotency_key", name="uq_omnigent_turn_attempts_idempotency_key"
        ),
        Index("ix_omnigent_turn_attempts_session", "session_id"),
        Index("ix_omnigent_turn_attempts_state", "state"),
        # The canonical turn-source vocabulary is closed and versioned (#3707);
        # the durable boundary refuses any value outside it.
        CheckConstraint(
            "lineage_kind IN ("
            "'initial', 'repository_continuation', 'terminal_contract_continuation', "
            "'remediation', "
            "'workflow_chat', 'steering', 'approval_response', "
            "'checkpoint_resume', 'linked_branch')",
            name="ck_omnigent_turn_attempts_lineage_kind",
        ),
    )

    turn_attempt_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("omnigent_sessions.session_id"),
        nullable=False,
    )
    schema_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )

    # Step Execution and remediation / continuation lineage.
    step_execution_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    lineage_kind: Mapped[str] = mapped_column(
        String(32), nullable=False, default="initial", server_default="initial"
    )
    parent_turn_attempt_id: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    remediation_of_turn_attempt_id: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )

    # Request idempotency + instruction digest (attempt-owned).
    idempotency_key: Mapped[str] = mapped_column(String(512), nullable=False)
    instruction_digest: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )

    # Provider marker + provider turn / item identity.
    provider_marker: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    provider_turn_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    provider_item_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    # Delivery lifecycle: prepared, dispatching, delivery_unknown, accepted,
    # running, terminal.
    state: Mapped[str] = mapped_column(
        String(32), nullable=False, default="prepared", server_default="prepared"
    )
    terminal_state: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    attempt_outcome: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    terminal_evidence_ref: Mapped[Optional[str]] = mapped_column(
        String(1024), nullable=True
    )

    revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    fencing_generation: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class OmnigentObservation(Base):
    """Append-only, bounded index over authoritative observations.

    Source: MoonLadderStudios/MoonMind#3703. Bounded searchable fields live in
    PostgreSQL; full redacted payloads live in artifacts referenced by
    ``payload_ref``. Deduplication identity and source sequence are enforced by
    unique constraints so replayed batches are idempotent.
    """

    __tablename__ = "omnigent_observations"
    __table_args__ = (
        Index(
            "uq_omnigent_observations_dedup",
            "session_id",
            "deduplication_key",
            unique=True,
        ),
        Index("ix_omnigent_observations_session_observed", "session_id", "observed_at"),
        Index("ix_omnigent_observations_type", "session_id", "observation_type"),
        # Create readiness seeks the newest observation of each type and the
        # newest persisted schema; without these it scans the whole ledger.
        Index(
            "ix_omnigent_observations_type_observed", "observation_type", "observed_at"
        ),
        Index("ix_omnigent_observations_schema_version", "schema_version"),
    )

    observation_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("omnigent_sessions.session_id"),
        nullable=False,
    )
    schema_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    observation_type: Mapped[str] = mapped_column(String(64), nullable=False)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    source_sequence: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    source_digest: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    deduplication_key: Mapped[str] = mapped_column(String(128), nullable=False)
    payload_ref: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    bounded_index_: Mapped[dict[str, Any]] = mapped_column(
        "bounded_index", mutable_json_dict(), nullable=False, default=dict
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class OmnigentCommand(Base):
    """Durable command and idempotency journal for logical side effects.

    Source: MoonLadderStudios/MoonMind#3703. This journal supports idempotency
    and audit; Temporal remains the orchestration authority. A logical command
    identity is unique so retries and delivery-ambiguous dispatches collapse to
    one journal row.
    """

    __tablename__ = "omnigent_commands"
    __table_args__ = (
        UniqueConstraint(
            "idempotency_key", name="uq_omnigent_commands_idempotency_key"
        ),
        Index("ix_omnigent_commands_session", "session_id"),
        Index("ix_omnigent_commands_status", "status"),
    )

    command_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("omnigent_sessions.session_id"),
        nullable=False,
    )
    schema_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    command_type: Mapped[str] = mapped_column(String(64), nullable=False)
    turn_attempt_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    idempotency_key: Mapped[str] = mapped_column(String(512), nullable=False)
    expected_session_revision: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True
    )
    fencing_generation: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    payload_digest: Mapped[str] = mapped_column(String(128), nullable=False)

    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="pending", server_default="pending"
    )
    # Owner identity class (e.g. "session_supervisor", "janitor"): a low
    # cardinality class, never a high-cardinality identity, so it is safe for
    # metric labels (#3704).
    owner_class: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # Per-claim fencing token identifying the exact claimant that won execution
    # authority. Unlike the low-cardinality ``owner_class`` (a safe metric label),
    # this uniquely binds delivery/result settlement to the winning claimant so a
    # racing loser that shares an ``owner_class`` cannot settle the command (#3704).
    claim_token: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    provider_receipt_id: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    delivery_ambiguous: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    result_ref: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    # Own monotonic state_version so a claim/delivery/result transition is a
    # revision-fenced compare-and-swap, not a blind field overwrite (#3704).
    revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    retry_policy_: Mapped[dict[str, Any]] = mapped_column(
        "retry_policy", mutable_json_dict(), nullable=False, default=dict
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class OmnigentReconciliationDecision(Base):
    """Append-only record of a reconciliation decision.

    Source: MoonLadderStudios/MoonMind#3703.
    """

    __tablename__ = "omnigent_reconciliation_decisions"
    __table_args__ = (
        Index(
            "ix_omnigent_reconciliation_decisions_session_created",
            "session_id",
            "created_at",
        ),
    )

    decision_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("omnigent_sessions.session_id"),
        nullable=False,
    )
    schema_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    input_state_digest: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )
    observation_frontier_digest: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )
    expected_revision: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    fencing_generation: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    decision_code: Mapped[str] = mapped_column(String(64), nullable=False)
    reason_code: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    resulting_command_id: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    next_deadline: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    product_visible_transition: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )
    trace_ref: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    diagnostics_ref: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class OmnigentChatBindingAlias(Base):
    """Safe resolution of previously issued chat-binding handles.

    Source: MoonLadderStudios/MoonMind#3703. Duplicate chat-binding URLs from
    the legacy bridge rows resolve to the canonical session (``active``) or fail
    closed as a stable diagnostic (``quarantined``). Aliases never expose
    provider session IDs; they map only to the canonical ``session_id``.
    """

    __tablename__ = "omnigent_chat_binding_aliases"
    __table_args__ = (Index("ix_omnigent_chat_binding_aliases_session", "session_id"),)

    chat_binding_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    session_id: Mapped[Optional[str]] = mapped_column(
        String(255),
        ForeignKey("omnigent_sessions.session_id"),
        nullable=True,
    )
    alias_state: Mapped[str] = mapped_column(
        String(32), nullable=False, default="active", server_default="active"
    )
    diagnostic_reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class OmnigentCleanupAuthority(Base):
    """Durable cleanup / janitor authority for one canonical session.

    Source: MoonLadderStudios/MoonMind#3704 ([Omnigent control plane 3/11]).
    Cleanup must be fenced against the host, Provider Profile lease, and
    provider-session generations it was claimed against, so a janitor cannot
    stop or release resources that now belong to a replacement generation. The
    ``generation`` is a strictly increasing token; each claim bumps it. Exactly
    one owner may hold ``claimed`` (a claim compare-and-swaps against the current
    ``revision``), and a former owner cannot complete cleanup after a newer
    generation is claimed.
    """

    __tablename__ = "omnigent_cleanup_authority"
    __table_args__ = (Index("ix_omnigent_cleanup_authority_state", "state"),)

    session_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("omnigent_sessions.session_id"),
        primary_key=True,
    )
    schema_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    generation: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    state: Mapped[str] = mapped_column(
        String(32), nullable=False, default="unclaimed", server_default="unclaimed"
    )
    owner_class: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # Per-claim fencing token identifying the exact janitor that won cleanup
    # authority. ``owner_class`` stays a low-cardinality metric label; this token
    # binds completion to the winning claimant so a racing janitor sharing an
    # ``owner_class`` cannot complete a cleanup it never won (#3704).
    claim_token: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    fenced_host_generation: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True
    )
    fenced_profile_generation: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True
    )
    fenced_provider_epoch: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class WorkflowCheckpointBranch(Base):
    """Product-level checkpoint branch persisted separately from git refs."""

    __tablename__ = "workflow_checkpoint_branches"
    __table_args__ = (
        Index("ix_checkpoint_branches_workflow", "workflow_id"),
        Index("ix_checkpoint_branches_checkpoint", "source_checkpoint_ref"),
        Index("ix_checkpoint_branches_state", "state"),
    )

    branch_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    workflow_id: Mapped[str] = mapped_column(String(255), nullable=False)
    root_workflow_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    source_run_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    logical_step_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    source_execution_ordinal: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True
    )
    source_checkpoint_boundary: Mapped[str] = mapped_column(String(64), nullable=False)
    source_checkpoint_ref: Mapped[str] = mapped_column(String(1024), nullable=False)
    source_checkpoint_digest: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )
    source_state_kind: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    source_state_ref: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    source_state_digest: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )
    parent_branch_id: Mapped[Optional[str]] = mapped_column(
        String(255),
        ForeignKey("workflow_checkpoint_branches.branch_id", ondelete="SET NULL"),
        nullable=True,
    )
    parent_turn_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    label: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    state: Mapped[str] = mapped_column(
        String(64), nullable=False, default="created", server_default="created"
    )
    branch_kind: Mapped[str] = mapped_column(
        String(64), nullable=False, default="root", server_default="root"
    )
    workspace_policy: Mapped[str] = mapped_column(String(64), nullable=False)
    runtime_context_policy: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True
    )
    git_repository: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    git_base_branch: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    git_base_commit: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    git_work_branch: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    current_head_step_execution_id: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    current_head_checkpoint_ref: Mapped[Optional[str]] = mapped_column(
        String(1024), nullable=True
    )
    current_head_checkpoint_digest: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )
    current_head_version: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    current_head_attempt_ordinal: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True
    )
    remediation_loop_id: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    remediation_head_status: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True
    )
    latest_verification_ref: Mapped[Optional[str]] = mapped_column(
        String(1024), nullable=True
    )
    latest_verification_verdict: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True
    )
    current_head_commit: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )
    pull_request_url: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    publish_status: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    promotion_evidence: Mapped[Optional[dict[str, Any]]] = mapped_column(
        mutable_json_dict(), nullable=True
    )
    archive_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    idempotency_key: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    artifact_refs: Mapped[dict[str, Any]] = mapped_column(
        mutable_json_dict(), nullable=False, default=dict
    )
    diagnostics: Mapped[dict[str, Any]] = mapped_column(
        mutable_json_dict(), nullable=False, default=dict
    )
    promoted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    archived_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    turns: Mapped[list["WorkflowCheckpointBranchTurn"]] = relationship(
        "WorkflowCheckpointBranchTurn",
        back_populates="branch",
        cascade="all, delete-orphan",
        foreign_keys=lambda: [WorkflowCheckpointBranchTurn.branch_id],
        order_by="WorkflowCheckpointBranchTurn.created_at",
    )
    git_binding: Mapped[Optional["WorkflowCheckpointBranchGitBinding"]] = relationship(
        "WorkflowCheckpointBranchGitBinding",
        back_populates="branch",
        cascade="all, delete-orphan",
        uselist=False,
    )
    artifacts: Mapped[list["WorkflowCheckpointBranchArtifact"]] = relationship(
        "WorkflowCheckpointBranchArtifact",
        back_populates="branch",
        cascade="all, delete-orphan",
        order_by="WorkflowCheckpointBranchArtifact.created_at",
    )


class WorkflowCheckpointBranchTurn(Base):
    """Immutable instruction-bearing turn for a checkpoint branch."""

    __tablename__ = "workflow_checkpoint_branch_turns"
    __table_args__ = (
        UniqueConstraint(
            "idempotency_key", name="uq_checkpoint_branch_turn_idempotency_key"
        ),
        Index("ix_checkpoint_branch_turns_branch", "branch_id"),
        Index("ix_checkpoint_branch_turns_status", "status"),
    )

    branch_turn_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    branch_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("workflow_checkpoint_branches.branch_id", ondelete="CASCADE"),
        nullable=False,
    )
    parent_turn_id: Mapped[Optional[str]] = mapped_column(
        String(255),
        ForeignKey(
            "workflow_checkpoint_branch_turns.branch_turn_id",
            ondelete="SET NULL",
        ),
        nullable=True,
    )
    source_checkpoint_ref: Mapped[str] = mapped_column(String(1024), nullable=False)
    source_checkpoint_digest: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )
    source_state_kind: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    source_state_ref: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    source_state_digest: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )
    instruction_ref: Mapped[str] = mapped_column(String(1024), nullable=False)
    instruction_digest: Mapped[str] = mapped_column(String(128), nullable=False)
    context_bundle_ref: Mapped[Optional[str]] = mapped_column(
        String(1024), nullable=True
    )
    workspace_policy: Mapped[str] = mapped_column(String(96), nullable=False)
    runtime_context_policy: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True
    )
    git_work_branch: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    workspace_restore_ref: Mapped[Optional[str]] = mapped_column(
        String(1024), nullable=True
    )
    git_binding_ref: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    step_execution_manifest_ref: Mapped[Optional[str]] = mapped_column(
        String(1024), nullable=True
    )
    created_step_execution_id: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    runtime_agent_run_id: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    provider_session_id: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    idempotency_key: Mapped[str] = mapped_column(String(512), nullable=False)
    status: Mapped[str] = mapped_column(
        String(64), nullable=False, default="preparing", server_default="preparing"
    )
    diagnostics: Mapped[dict[str, Any]] = mapped_column(
        mutable_json_dict(), nullable=False, default=dict
    )
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    branch: Mapped[WorkflowCheckpointBranch] = relationship(
        "WorkflowCheckpointBranch",
        back_populates="turns",
        foreign_keys=[branch_id],
    )


class WorkflowCheckpointBranchGitBinding(Base):
    """Git/worktree/provider workspace binding for one product checkpoint branch."""

    __tablename__ = "workflow_checkpoint_branch_git_bindings"
    __table_args__ = (
        UniqueConstraint(
            "repository",
            "work_branch",
            name="uq_checkpoint_branch_git_binding_work_branch",
        ),
        Index("ix_checkpoint_branch_git_bindings_repository", "repository"),
    )

    branch_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("workflow_checkpoint_branches.branch_id", ondelete="CASCADE"),
        primary_key=True,
    )
    repository: Mapped[str] = mapped_column(String(512), nullable=False)
    base_branch: Mapped[str] = mapped_column(String(255), nullable=False)
    base_commit: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    work_branch: Mapped[str] = mapped_column(String(255), nullable=False)
    worktree_ref: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    provider_workspace_ref: Mapped[Optional[str]] = mapped_column(
        String(1024), nullable=True
    )
    head_commit: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    patch_ref: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    pull_request_url: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    workspace_policy: Mapped[str] = mapped_column(String(64), nullable=False)
    creation_mode: Mapped[str] = mapped_column(String(64), nullable=False)
    publish_status: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default="unpublished",
        server_default="unpublished",
    )
    binding_metadata: Mapped[dict[str, Any]] = mapped_column(
        mutable_json_dict(), nullable=False, default=dict
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    branch: Mapped[WorkflowCheckpointBranch] = relationship(
        "WorkflowCheckpointBranch", back_populates="git_binding"
    )


class WorkflowCheckpointBranchArtifact(Base):
    """Artifact refs attached to checkpoint branch or branch-turn evidence."""

    __tablename__ = "workflow_checkpoint_branch_artifacts"
    __table_args__ = (
        UniqueConstraint(
            "branch_id",
            "branch_turn_id",
            "artifact_kind",
            name="uq_checkpoint_branch_artifact_kind",
        ),
        Index("ix_checkpoint_branch_artifacts_branch", "branch_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    branch_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("workflow_checkpoint_branches.branch_id", ondelete="CASCADE"),
        nullable=False,
    )
    branch_turn_id: Mapped[Optional[str]] = mapped_column(
        String(255),
        ForeignKey(
            "workflow_checkpoint_branch_turns.branch_turn_id", ondelete="CASCADE"
        ),
        nullable=True,
    )
    artifact_kind: Mapped[str] = mapped_column(String(128), nullable=False)
    artifact_ref: Mapped[str] = mapped_column(String(1024), nullable=False)
    content_type: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    digest: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    branch: Mapped[WorkflowCheckpointBranch] = relationship(
        "WorkflowCheckpointBranch", back_populates="artifacts"
    )


__all__ = [
    "Base",
    "RecurringWorkflowDefinition",
    "RecurringWorkflowRun",
    "RecurringWorkflowRunOutcome",
    "RecurringWorkflowRunTrigger",
    "RecurringWorkflowScheduleType",
    "RecurringWorkflowScopeType",
    "OmnigentBridgeSession",
    "OmnigentBridgeSessionEvent",
    "WorkflowCheckpointBranch",
    "WorkflowCheckpointBranchTurn",
    "WorkflowCheckpointBranchGitBinding",
    "WorkflowCheckpointBranchArtifact",
    "TemporalWorkflowType",
    "MoonMindWorkflowState",
    "TemporalExecutionCloseStatus",
    "TemporalExecutionOwnerType",
    "TemporalExecutionProjectionSyncState",
    "TemporalExecutionProjectionSourceMode",
    "TemporalExecutionCanonicalRecord",
    "TemporalExecutionRecord",
    "TemporalIntegrationCorrelationRecord",
    "WorkflowRun",
    "WorkflowRunStatus",
    "WorkflowRunPhase",
    "WorkflowTaskState",
    "WorkflowTaskStatus",
    "WorkflowTaskName",
    "WorkflowArtifact",
    "WorkflowArtifactType",
    "WorkflowCredentialAudit",
    "CodexCredentialStatus",
    "GitHubCredentialStatus",
    "CodexPreflightStatus",
    "PresetScopeType",
    "PresetReleaseStatus",
    "Preset",
    "PresetFavorite",
    "PresetRecent",
    "SecretStatus",
    "ManagedSecret",
    "SecretMutationReceipt",
    "SecretInvalidationOutbox",
    "AgentSkillSourceKind",
    "AgentSkillFormat",
    "AgentSkillDefinition",
    "RepositoryConnectionRecord",
    "RepositoryConnectionAssignment",
    "RepositoryRouteDefault",
    "RepositoryConnectionAuditEvent",
]


class SecretStatus(str, enum.Enum):
    """Lifecycle state for a MoonMind managed secret."""

    ACTIVE = "active"
    DISABLED = "disabled"
    ROTATED = "rotated"
    DELETED = "deleted"
    INVALID = "invalid"


class ManagedSecret(Base):
    """Encrypted durable storage for SecretRefs.

    Names are unique per owner and resolve only for that owner.
    ``credential_revision`` advances only when the credential value (or its
    owning actor/account identity) changes: create, value update, validated
    rotation, validated repair, or overwriting import. ``policy_revision``
    advances on metadata-only lifecycle transitions (status changes) that
    fence acquisition without changing the value. Both are monotonic integers;
    wall-clock timestamps are never generation authority.
    """

    __tablename__ = "managed_secrets"
    __table_args__ = (
        Index("ix_managed_secrets_slug", "owner_id", "slug", unique=True),
        Index("ix_managed_secrets_status", "status"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    owner_id: Mapped[str] = _owner_id_column()
    slug: Mapped[str] = mapped_column(String(255), nullable=False)
    ciphertext: Mapped[str] = mapped_column(
        StringEncryptedType(Text, get_encryption_key), nullable=False
    )
    status: Mapped[SecretStatus] = mapped_column(
        Enum(
            SecretStatus,
            name="secretstatus",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
        default=SecretStatus.ACTIVE,
    )
    credential_revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    policy_revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    details: Mapped[dict[str, Any]] = mapped_column(
        mutable_json_dict(), nullable=False, default=dict
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class GitHubEventDeliveryReceipt(Base):
    """Durable receipt for one GitHub webhook delivery (#3967).

    Single dedup owner for the opt-in event trigger path: the scoped
    delivery key is inserted before acknowledgment or dispatch, so a
    redelivery of the same body reuses the stored logical request and a
    changed-body duplicate under the same delivery id is recorded as a
    conflict instead of fresh work. Only metadata is stored (delivery key,
    digest, decision, execution reference) — never the secret-bearing raw
    payload.
    """

    __tablename__ = "github_event_delivery_receipts"
    __table_args__ = (
        Index("ix_github_event_delivery_receipts_repository", "repository"),
    )

    delivery_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    repository: Mapped[str] = mapped_column(String(255), nullable=False)
    event_name: Mapped[str] = mapped_column(String(64), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    payload_digest: Mapped[str] = mapped_column(String(128), nullable=False)
    decision: Mapped[str] = mapped_column(String(32), nullable=False)
    reason_code: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    preset_slug: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    execution_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class SecretMutationReceipt(Base):
    """Stable request-identity receipt for one secret mutation (#4006).

    A retry carrying the same ``request_id`` reconciles against this row and
    never advances revisions twice; reuse of the same ``request_id`` with a
    different operation/slug/candidate fingerprint is rejected as a conflict.
    Only metadata is stored: slug, operation, revisions, outcome, and an
    opaque key-bound candidate fingerprint — never plaintext, ciphertext, or
    a publicly comparable token digest.
    """

    __tablename__ = "secret_mutation_receipts"

    request_id: Mapped[str] = mapped_column(String(256), primary_key=True)
    owner_id: Mapped[str] = _owner_id_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(255), nullable=False)
    operation: Mapped[str] = mapped_column(String(32), nullable=False)
    credential_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    policy_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    outcome: Mapped[str] = mapped_column(String(32), nullable=False)
    candidate_fingerprint: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class SecretInvalidationOutbox(Base):
    """Restart-safe revision/invalidation evidence for secret changes (#4006).

    Rows are written in the same transaction as the secret activation, then
    cache notifications are delivered after commit. Acquisition always checks
    the authoritative revision, so a lost notification can never make stale
    authority valid.
    """

    __tablename__ = "secret_invalidation_outbox"
    __table_args__ = (
        Index("ix_secret_invalidation_outbox_slug", "slug"),
        Index("ix_secret_invalidation_outbox_delivered", "delivered"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    owner_id: Mapped[str] = _owner_id_column()
    slug: Mapped[str] = mapped_column(String(255), nullable=False)
    credential_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    policy_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    cause: Mapped[str] = mapped_column(String(32), nullable=False)
    delivered: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class SettingsOverride(Base):
    """Sparse persisted override for one settings key.

    Null ``scope``/``workspace_id``/``user_id`` is the instance configuration,
    which also holds the single operator's credential choices. Scope ``owner``
    with a ``user_id`` is another owner's choice for a setting that names a
    credential. ``user`` and ``workspace`` identify retained predecessor rows
    that only the guarded single-user conversion may reconcile.
    """

    __tablename__ = "settings_overrides"
    __table_args__ = (
        UniqueConstraint(
            "scope",
            "workspace_id",
            "user_id",
            "key",
            name="uq_settings_overrides_scope_subject_key",
        ),
        CheckConstraint(
            "scope in ('user', 'workspace', 'owner')",
            name="ck_settings_overrides_scope",
        ),
        CheckConstraint(
            "scope <> 'owner' OR user_id IS NOT NULL",
            name="ck_settings_overrides_owner_subject",
        ),
        Index(
            "uq_settings_overrides_instance_key",
            "key",
            unique=True,
            postgresql_where=text("scope IS NULL"),
            sqlite_where=text("scope IS NULL"),
        ),
        Index(
            "uq_settings_overrides_owner_key",
            "user_id",
            "key",
            unique=True,
            postgresql_where=text("scope = 'owner'"),
            sqlite_where=text("scope = 'owner'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    scope: Mapped[str | None] = mapped_column(String(32), nullable=True)
    workspace_id: Mapped[UUID | None] = mapped_column(Uuid, nullable=True)
    user_id: Mapped[UUID | None] = mapped_column(Uuid, nullable=True)
    key: Mapped[str] = mapped_column(String(255), nullable=False)
    value_json: Mapped[Any | None] = mapped_column(_json_variant(), nullable=True)
    schema_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    value_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    # A reset removes the value, not the optimistic-concurrency generation.
    is_reset: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    created_by: Mapped[UUID | None] = mapped_column(Uuid, nullable=True)
    updated_by: Mapped[UUID | None] = mapped_column(Uuid, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class SettingsAuditEvent(Base):
    """Durable non-secret settings change audit event.

    New events describe the instance configuration and carry no subject.
    Retained predecessor subject columns remain historical provenance.
    """

    __tablename__ = "settings_audit_events"
    __table_args__ = (Index("ix_settings_audit_events_key_scope", "key", "scope"),)

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    key: Mapped[str] = mapped_column(String(255), nullable=False)
    scope: Mapped[str | None] = mapped_column(String(32), nullable=True)
    workspace_id: Mapped[UUID | None] = mapped_column(Uuid, nullable=True)
    user_id: Mapped[UUID | None] = mapped_column(Uuid, nullable=True)
    actor_user_id: Mapped[UUID | None] = mapped_column(Uuid, nullable=True)
    old_value_json: Mapped[Any | None] = mapped_column(_json_variant(), nullable=True)
    new_value_json: Mapped[Any | None] = mapped_column(_json_variant(), nullable=True)
    redacted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    request_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ApproverRoleListType(TypeDecorator):
    """Persist approver roles as a PostgreSQL ARRAY or JSON elsewhere."""

    impl = ARRAY(String(128))
    cache_ok = True

    def load_dialect_impl(self, dialect):  # type: ignore[override]
        if dialect.name == "postgresql":
            return dialect.type_descriptor(ARRAY(String(128)))
        return dialect.type_descriptor(JSON())

    def process_bind_param(self, value, dialect):  # type: ignore[override]
        if value is None:
            return []
        return list(value)

    def process_result_value(self, value, dialect):  # type: ignore[override]
        if value is None:
            return []
        return list(value)


class PresetScopeType(str, enum.Enum):
    """Historical scope retained until the guarded instance conversion."""

    GLOBAL = "global"
    PERSONAL = "personal"


class PresetReleaseStatus(str, enum.Enum):
    """Lifecycle state for current preset definitions."""

    DRAFT = "draft"
    ACTIVE = "active"
    INACTIVE = "inactive"


class Preset(Base):
    """Top-level catalog entry for reusable presets."""

    # legacy_run contract: table/index/constraint names rename in WP7
    __tablename__ = "presets"
    __table_args__ = (
        UniqueConstraint(
            "slug", "scope_type", "scope_ref", name="uq_preset_slug_scope"
        ),
        Index("ix_presets_scope", "scope_type", "scope_ref"),
        Index("ix_presets_slug", "slug"),
        Index("ix_presets_active", "is_active"),
        Index(
            "uq_presets_instance_slug",
            "slug",
            unique=True,
            postgresql_where=text("scope_type IS NULL"),
            sqlite_where=text("scope_type IS NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    slug: Mapped[str] = mapped_column(String(128), nullable=False)
    scope_type: Mapped[Optional[PresetScopeType]] = mapped_column(
        Enum(
            PresetScopeType,
            name="presetscopetype",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=True,
    )
    scope_ref: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    tags: Mapped[list[str]] = mapped_column(mutable_json_list(), default=list)
    required_capabilities: Mapped[list[str]] = mapped_column(
        mutable_json_list(), default=list
    )
    inputs_schema: Mapped[list[dict[str, Any]]] = mapped_column(
        mutable_json_list(), nullable=False, default=list
    )
    steps: Mapped[list[dict[str, Any]]] = mapped_column(
        mutable_json_list(), nullable=False, default=list
    )
    annotations: Mapped[Optional[dict[str, Any]]] = mapped_column(
        mutable_json_dict(), nullable=True
    )
    max_step_count: Mapped[int] = mapped_column(Integer, nullable=False, default=25)
    release_status: Mapped[PresetReleaseStatus] = mapped_column(
        Enum(
            PresetReleaseStatus,
            name="presetreleasestatus",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
        default=PresetReleaseStatus.DRAFT,
    )
    # Reviewer and creator are provenance only. The account-free local
    # operator has no ``user`` row, so neither column references it (#4350).
    reviewed_by: Mapped[Optional[UUID]] = mapped_column(Uuid, nullable=True)
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    seed_source: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_by: Mapped[Optional[UUID]] = mapped_column(Uuid, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    favorites: Mapped[list["PresetFavorite"]] = relationship(
        "PresetFavorite",
        back_populates="template",
        cascade="all, delete-orphan",
    )


class PresetFavorite(Base):
    """Instance favorites; non-null legacy user keys await guarded conversion."""

    # legacy_run contract: table/index/constraint names rename in WP7
    __tablename__ = "preset_favorites"
    __table_args__ = (
        UniqueConstraint("user_id", "template_id", name="uq_preset_favorite"),
        Index("ix_preset_favorites_user", "user_id"),
        Index(
            "uq_preset_favorite_instance",
            "template_id",
            unique=True,
            postgresql_where=text("user_id IS NULL"),
            sqlite_where=text("user_id IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # Historical attribution only; new instance preferences have no person key.
    user_id: Mapped[Optional[UUID]] = mapped_column(Uuid, nullable=True)
    template_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("presets.id", ondelete="CASCADE"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    template: Mapped[Preset] = relationship("Preset", back_populates="favorites")


class PresetRecent(Base):
    """Instance recency; non-null legacy user keys await guarded conversion."""

    # legacy_run contract: table/index/constraint names rename in WP7
    __tablename__ = "preset_recents"
    __table_args__ = (
        Index("ix_preset_recents_user", "user_id"),
        Index(
            "uq_preset_recent_instance",
            "template_id",
            unique=True,
            postgresql_where=text("user_id IS NULL"),
            sqlite_where=text("user_id IS NULL"),
        ),
        UniqueConstraint(
            "user_id",
            "template_id",
            name="uq_preset_recent_user_template",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # Historical attribution only; new instance preferences have no person key.
    user_id: Mapped[Optional[UUID]] = mapped_column(Uuid, nullable=True)
    template_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("presets.id", ondelete="CASCADE"),
        nullable=False,
    )
    applied_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    template: Mapped[Preset] = relationship("Preset")


class WorkflowRunStatus(str, enum.Enum):
    """Lifecycle states tracked for Spec workflow runs."""

    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    NO_WORK = "no_work"
    CANCELLED = "cancelled"
    RETRYING = "retrying"


class WorkflowRunPhase(str, enum.Enum):
    """High-level phase executed by the Spec workflow chain."""

    DISCOVER = "discover"
    SUBMIT = "submit"
    APPLY = "apply"
    PUBLISH = "publish"
    COMPLETE = "complete"


class WorkflowTaskStatus(str, enum.Enum):
    """Execution state tracked for each workflow task."""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"


class WorkflowTaskName(str, enum.Enum):
    """Supported workflow task identifiers for the chain."""

    DISCOVER = "discover"
    SUBMIT = "submit"
    APPLY = "apply"
    PUBLISH = "publish"
    FINALIZE = "finalize"
    RETRY_HOOK = "retry-hook"


class CodexPreflightStatus(str, enum.Enum):
    """Codex login verification result stored on a run."""

    PENDING = "pending"
    PASSED = "passed"
    FAILED = "failed"
    SKIPPED = "skipped"


class CodexCredentialStatus(str, enum.Enum):
    """Result of Codex credential validation."""

    VALID = "valid"
    INVALID = "invalid"
    EXPIRES_SOON = "expires_soon"


class GitHubCredentialStatus(str, enum.Enum):
    """Result of GitHub credential validation."""

    VALID = "valid"
    INVALID = "invalid"
    SCOPE_MISSING = "scope_missing"


class WorkflowArtifactType(str, enum.Enum):
    """Artifacts captured while the Spec workflow executes."""

    CODEX_LOGS = "codex_logs"
    CODEX_PATCH = "codex_patch"
    GH_PUSH_LOG = "gh_push_log"
    GH_PR_RESPONSE = "gh_pr_response"
    APPLY_OUTPUT = "apply_output"
    PR_PAYLOAD = "pr_payload"
    RETRY_CONTEXT = "retry_context"


from moonmind.core.artifacts import (
    SAVED_WORK_DEPENDENCY_CONTENT_KINDS,
    SAVED_WORK_DEPENDENCY_KINDS,
    TemporalArtifactEncryption,
    TemporalArtifactRedactionLevel,
    TemporalArtifactRetentionClass,
    TemporalArtifactStatus,
    TemporalArtifactStorageBackend,
    TemporalArtifactUploadMode,
)
from moonmind.statuses.close_status import TemporalExecutionCloseStatus
from moonmind.statuses.workflow import MoonMindWorkflowState


class TemporalWorkflowType(str, enum.Enum):
    """Supported root workflow type catalog entries."""

    USER_WORKFLOW = "MoonMind.UserWorkflow"
    MANIFEST_INGEST = "MoonMind.ManifestIngest"
    PROVIDER_PROFILE_MANAGER = "MoonMind.ProviderProfileManager"


class TemporalExecutionOwnerType(str, enum.Enum):
    """Owner class mirrored into the execution projection and Visibility model."""

    USER = "user"
    SYSTEM = "system"
    SERVICE = "service"


class TemporalExecutionProjectionSyncState(str, enum.Enum):
    """Freshness marker for the execution projection row."""

    FRESH = "fresh"
    STALE = "stale"
    REPAIR_PENDING = "repair_pending"
    ORPHANED = "orphaned"


class TemporalExecutionProjectionSourceMode(str, enum.Enum):
    """How authoritative the current projection row is meant to be."""

    PROJECTION_ONLY = "projection_only"
    MIXED = "mixed"
    TEMPORAL_AUTHORITATIVE = "temporal_authoritative"


# Use the same literal predicate for discovery and its partial index. Bound
# JSON path/state parameters can make PostgreSQL's generic plans miss an index.
TEMPORAL_EXECUTION_PENDING_INTENTS_SQL = (
    "((close_status IS NULL "
    "AND state NOT IN ('no_commit', 'completed', 'failed', 'canceled') "
    "AND (memo -> 'temporalStart' ->> 'state') = 'pending') "
    "OR (memo -> 'temporalCancel' ->> 'state') = 'pending')"
)


class TemporalExecutionCanonicalRecord(Base):
    """Authoritative execution state mirrored from the Temporal control plane."""

    __tablename__ = "temporal_execution_sources"
    __table_args__ = (
        Index(
            "ix_temporal_execution_pending_intents",
            "namespace",
            "updated_at",
            "workflow_id",
            postgresql_where=text(TEMPORAL_EXECUTION_PENDING_INTENTS_SQL),
            sqlite_where=text(TEMPORAL_EXECUTION_PENDING_INTENTS_SQL),
        ),
        Index(
            "ix_temporal_execution_sources_state_updated_at",
            "state",
            "updated_at",
        ),
        Index(
            "ix_temporal_execution_sources_owner_state",
            "owner_id",
            "state",
        ),
        Index(
            "ix_temporal_execution_sources_type_updated_at",
            "workflow_type",
            "updated_at",
        ),
        UniqueConstraint(
            "create_idempotency_key",
            "owner_id",
            "owner_type",
            "workflow_type",
            name="uq_temporal_execution_sources_create_idempotency_owner_type",
        ),
    )

    workflow_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    namespace: Mapped[str] = mapped_column(
        String(128), nullable=False, default="moonmind"
    )
    workflow_type: Mapped[TemporalWorkflowType] = mapped_column(
        Enum(
            TemporalWorkflowType,
            name="temporalworkflowtype",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
    )
    owner_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    owner_type: Mapped[TemporalExecutionOwnerType] = mapped_column(
        Enum(
            TemporalExecutionOwnerType,
            name="temporalexecutionownertype",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
        default=TemporalExecutionOwnerType.USER,
        server_default=TemporalExecutionOwnerType.USER.value,
    )
    state: Mapped[MoonMindWorkflowState] = mapped_column(
        Enum(
            MoonMindWorkflowState,
            name="moonmindworkflowstate",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
        default=MoonMindWorkflowState.INITIALIZING,
        server_default=MoonMindWorkflowState.INITIALIZING.value,
    )
    close_status: Mapped[Optional[TemporalExecutionCloseStatus]] = mapped_column(
        Enum(
            TemporalExecutionCloseStatus,
            name="temporalexecutionclosestatus",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=True,
    )
    entry: Mapped[str] = mapped_column(String(16), nullable=False)
    search_attributes: Mapped[dict[str, Any]] = mapped_column(
        mutable_json_dict(), nullable=False, default=dict
    )
    memo: Mapped[dict[str, Any]] = mapped_column(
        mutable_json_dict(), nullable=False, default=dict
    )
    artifact_refs: Mapped[list[str]] = mapped_column(
        mutable_json_list(), nullable=False, default=list
    )
    finish_outcome_code: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, index=True
    )
    finish_summary_json: Mapped[Optional[dict[str, Any]]] = mapped_column(
        mutable_json_dict(), nullable=True
    )
    input_ref: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    plan_ref: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    manifest_ref: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    parameters: Mapped[dict[str, Any]] = mapped_column(
        mutable_json_dict(), nullable=False, default=dict
    )
    integration_state: Mapped[Optional[dict[str, Any]]] = mapped_column(
        mutable_json_dict(), nullable=True
    )
    pending_parameters_patch: Mapped[Optional[dict[str, Any]]] = mapped_column(
        mutable_json_dict(), nullable=True
    )
    paused: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    awaiting_external: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    waiting_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    attention_required: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    step_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    wait_cycle_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rerun_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    create_idempotency_key: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )
    last_update_idempotency_key: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )
    last_update_response: Mapped[Optional[dict[str, Any]]] = mapped_column(
        mutable_json_dict(), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    started_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
    closed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class CheckpointBranchKind(str, enum.Enum):
    """Product-level checkpoint branch type."""

    ROOT = "root"
    CHILD_FORK = "child_fork"


class CheckpointBranchWorkspacePolicy(str, enum.Enum):
    """Workspace preparation policy recorded for branch work."""

    CONTINUE_FROM_PREVIOUS_EXECUTION = "continue_from_previous_execution"
    RESTORE_PRE_EXECUTION = "restore_pre_execution"
    APPLY_PREVIOUS_EXECUTION_DIFF_TO_CLEAN_BASELINE = (
        "apply_previous_execution_diff_to_clean_baseline"
    )
    START_FROM_LAST_PASSED_COMMIT = "start_from_last_passed_commit"
    FRESH_BRANCH_FROM_SOURCE = "fresh_branch_from_source"


class CheckpointBranchRuntimeContextPolicy(str, enum.Enum):
    """Runtime/session context policy recorded for branch work."""

    FRESH_AGENT_RUN = "fresh_agent_run"
    REUSE_SESSION_NEW_EPOCH = "reuse_session_new_epoch"
    REUSE_SESSION_SAME_EPOCH = "reuse_session_same_epoch"
    EXTERNAL_PROVIDER_CONTINUATION = "external_provider_continuation"


class CheckpointBranchPublishStatus(str, enum.Enum):
    """Publication lifecycle for git bindings associated with a product branch."""

    UNPUBLISHED = "unpublished"
    PREPARING = "preparing"
    PUBLISHED = "published"
    FAILED = "failed"
    ARCHIVED = "archived"


class TemporalExecutionDependency(Base):
    """Durable direct dependency edge between top-level executions."""

    __tablename__ = "execution_dependencies"
    __table_args__ = (
        Index(
            "ix_execution_dependencies_dependent_workflow_id",
            "dependent_workflow_id",
        ),
        Index(
            "ix_execution_dependencies_prerequisite_workflow_id",
            "prerequisite_workflow_id",
        ),
    )

    dependent_workflow_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("temporal_execution_sources.workflow_id", ondelete="CASCADE"),
        primary_key=True,
    )
    prerequisite_workflow_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("temporal_execution_sources.workflow_id", ondelete="CASCADE"),
        primary_key=True,
    )
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class TemporalExecutionRemediationLink(Base):
    """Durable directed relationship from a remediation run to its target."""

    __tablename__ = "execution_remediation_links"
    __table_args__ = (
        Index(
            "ix_execution_remediation_links_target_workflow_id",
            "target_workflow_id",
        ),
    )

    remediation_workflow_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("temporal_execution_sources.workflow_id", ondelete="CASCADE"),
        primary_key=True,
    )
    remediation_run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # Schedule-started targets have only a projection row, so the target is
    # keyed to the projection rather than the API source table.
    target_workflow_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("temporal_executions.workflow_id", ondelete="CASCADE"),
        nullable=False,
    )
    target_run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    mode: Mapped[str] = mapped_column(String(32), nullable=False)
    authority_mode: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="created", server_default="created"
    )
    trigger_type: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    context_artifact_ref: Mapped[Optional[str]] = mapped_column(
        String(64),
        ForeignKey("temporal_artifacts.artifact_id", ondelete="SET NULL"),
        nullable=True,
    )
    active_lock_scope: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    active_lock_holder: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    latest_action_summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # ``outcome`` records the latest action *delivery* status.
    outcome: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # ``resolution`` records the terminal remediation *lifecycle* resolution
    # (issue #3622). It is stored separately from ``outcome`` so the final
    # lifecycle summary never overwrites the delivery projection, and the two
    # never change meaning across phases.
    resolution: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # ``verification_outcome`` records the trusted post-action *repair*
    # verification classification (issue #3622), kept distinct from delivery so
    # a delivered action never relabels the target as repaired.
    verification_outcome: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True
    )
    mutation_guard_lock_state: Mapped[Optional[dict[str, Any]]] = mapped_column(
        mutable_json_dict(), nullable=True
    )
    mutation_guard_ledger_state: Mapped[Optional[dict[str, Any]]] = mapped_column(
        mutable_json_dict(), nullable=True
    )
    # Canonical, bounded reviewer approval lifecycle for this remediation.
    # Credential bodies and raw infrastructure authority are forbidden here.
    approval_state: Mapped[Optional[dict[str, Any]]] = mapped_column(
        mutable_json_dict(), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class ControlStopContinuationRecord(Base):
    """Retained rows of the removed control-stop continuation (#5340).

    Nothing reads or writes this table any more. The model stays so an
    autogenerated migration does not drop the table and its retained rows.
    """

    __tablename__ = "control_stop_continuations"
    __table_args__ = (
        UniqueConstraint(
            "source_workflow_id",
            "source_run_id",
            "control_stop_id",
            name="uq_control_stop_continuations_source_stop",
        ),
        UniqueConstraint(
            "destination_workflow_id",
            name="uq_control_stop_continuations_destination",
        ),
        Index(
            "ix_control_stop_continuations_source_workflow",
            "source_workflow_id",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    source_workflow_id: Mapped[str] = mapped_column(String(255), nullable=False)
    source_run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    control_stop_id: Mapped[str] = mapped_column(String(255), nullable=False)
    contract_payload: Mapped[dict[str, Any]] = mapped_column(
        mutable_json_dict(), nullable=False
    )
    artifact_digests: Mapped[dict[str, Any]] = mapped_column(
        mutable_json_dict(), nullable=False
    )
    deployment_generation: Mapped[str] = mapped_column(String(255), nullable=False)
    deployment_promoted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    destination_workflow_id: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    workspace_head_ref: Mapped[Optional[str]] = mapped_column(
        String(1024), nullable=True
    )
    remaining_work_ref: Mapped[Optional[str]] = mapped_column(
        String(1024), nullable=True
    )
    reserved_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class WorkflowLinkedContinuationRecord(Base):
    """Durable, idempotent linked-continuation lineage (MoonLadderStudios/MoonMind#3641).

    Records the explicit **Continue in a new workflow** action taken from a
    *terminal* source Workflow Execution: it pins the exact source workflow/run
    (and Step lineage where relevant) plus the authorized MoonMind evidence refs
    the continuation carried, and binds one client idempotency key to exactly one
    destination Workflow Execution. Duplicate submissions of the same key resolve
    to the same destination rather than creating two linked workflows.

    This is distinct from remediation links and checkpoint branches: it is the terminal
    "linked continuation" relationship (``relationship_type='linked_continuation'``)
    presented bidirectionally on both source and continuation Workflows. The
    source Workflow, its run, Step ledger, provider session, artifacts, and
    publication result are never mutated by creating this record.
    """

    __tablename__ = "workflow_linked_continuations"
    __table_args__ = (
        UniqueConstraint(
            "source_workflow_id",
            "source_run_id",
            "idempotency_key",
            name="uq_workflow_linked_continuations_source_key",
        ),
        UniqueConstraint(
            "destination_workflow_id",
            name="uq_workflow_linked_continuations_destination",
        ),
        Index(
            "ix_workflow_linked_continuations_source_workflow",
            "source_workflow_id",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    source_workflow_id: Mapped[str] = mapped_column(String(255), nullable=False)
    source_run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(512), nullable=False)
    request_digest: Mapped[str] = mapped_column(String(128), nullable=False)
    relationship_type: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default="linked_continuation",
        server_default=text("'linked_continuation'"),
    )
    source_logical_step_id: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    source_step_execution_id: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    # Bounded, browser-safe pinned source identity/evidence refs (finish summary,
    # final snapshot, capture manifest, selected artifact refs). MoonMind artifact
    # refs only; never a provider-native path, host/runner id, or credential.
    pinned_source_refs: Mapped[dict[str, Any]] = mapped_column(
        mutable_json_dict(), nullable=False, default=dict
    )
    created_by: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    bounded_purpose: Mapped[Optional[str]] = mapped_column(String(2000), nullable=True)
    destination_workflow_id: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    destination_run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    reserved_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class WorkflowCheckpointBranchOperation(Base):
    """Idempotency ledger for branch side-effecting operations."""

    __tablename__ = "workflow_checkpoint_branch_operations"
    __table_args__ = (
        UniqueConstraint(
            "workflow_id",
            "idempotency_key",
            name="uq_workflow_checkpoint_branch_operations_workflow_idempotency",
        ),
        Index(
            "ix_workflow_checkpoint_branch_operations_branch",
            "branch_id",
            "operation",
        ),
    )

    operation_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    workflow_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("temporal_execution_sources.workflow_id", ondelete="CASCADE"),
        nullable=False,
    )
    branch_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    branch_turn_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    operation: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(512), nullable=False)
    request_digest: Mapped[str] = mapped_column(String(128), nullable=False)
    response_payload: Mapped[dict[str, Any]] = mapped_column(
        mutable_json_dict(), nullable=False, default=dict
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class TemporalExecutionRecord(Base):
    """Temporal execution projection used for lifecycle APIs and filtering."""

    __tablename__ = "temporal_executions"
    __table_args__ = (
        Index(
            "ix_temporal_executions_state_updated_at",
            "state",
            "updated_at",
        ),
        Index(
            "ix_temporal_executions_owner_state",
            "owner_id",
            "state",
        ),
        Index(
            "ix_temporal_executions_type_updated_at",
            "workflow_type",
            "updated_at",
        ),
        UniqueConstraint(
            "create_idempotency_key",
            "owner_id",
            "owner_type",
            "workflow_type",
            name="uq_temporal_executions_create_idempotency_owner_type",
        ),
    )

    workflow_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    namespace: Mapped[str] = mapped_column(
        String(128), nullable=False, default="moonmind"
    )
    workflow_type: Mapped[TemporalWorkflowType] = mapped_column(
        Enum(
            TemporalWorkflowType,
            name="temporalworkflowtype",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
    )
    owner_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    owner_type: Mapped[TemporalExecutionOwnerType] = mapped_column(
        Enum(
            TemporalExecutionOwnerType,
            name="temporalexecutionownertype",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
        default=TemporalExecutionOwnerType.USER,
        server_default=TemporalExecutionOwnerType.USER.value,
    )
    state: Mapped[MoonMindWorkflowState] = mapped_column(
        Enum(
            MoonMindWorkflowState,
            name="moonmindworkflowstate",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
        default=MoonMindWorkflowState.INITIALIZING,
        server_default=MoonMindWorkflowState.INITIALIZING.value,
    )
    close_status: Mapped[Optional[TemporalExecutionCloseStatus]] = mapped_column(
        Enum(
            TemporalExecutionCloseStatus,
            name="temporalexecutionclosestatus",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=True,
    )
    entry: Mapped[str] = mapped_column(String(16), nullable=False)
    search_attributes: Mapped[dict[str, Any]] = mapped_column(
        mutable_json_dict(), nullable=False, default=dict
    )
    memo: Mapped[dict[str, Any]] = mapped_column(
        mutable_json_dict(), nullable=False, default=dict
    )
    artifact_refs: Mapped[list[str]] = mapped_column(
        mutable_json_list(), nullable=False, default=list
    )
    finish_outcome_code: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, index=True
    )
    finish_summary_json: Mapped[Optional[dict[str, Any]]] = mapped_column(
        mutable_json_dict(), nullable=True
    )
    input_ref: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    plan_ref: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    manifest_ref: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    parameters: Mapped[dict[str, Any]] = mapped_column(
        mutable_json_dict(), nullable=False, default=dict
    )
    integration_state: Mapped[Optional[dict[str, Any]]] = mapped_column(
        mutable_json_dict(), nullable=True
    )
    pending_parameters_patch: Mapped[Optional[dict[str, Any]]] = mapped_column(
        mutable_json_dict(), nullable=True
    )
    paused: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    awaiting_external: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    waiting_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    attention_required: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    step_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    wait_cycle_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rerun_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    create_idempotency_key: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )
    last_update_idempotency_key: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )
    last_update_response: Mapped[Optional[dict[str, Any]]] = mapped_column(
        mutable_json_dict(), nullable=True
    )
    projection_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    last_synced_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    sync_state: Mapped[TemporalExecutionProjectionSyncState] = mapped_column(
        Enum(
            TemporalExecutionProjectionSyncState,
            name="temporalexecutionprojectionsyncstate",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
        default=TemporalExecutionProjectionSyncState.FRESH,
        server_default=TemporalExecutionProjectionSyncState.FRESH.value,
    )
    sync_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    source_mode: Mapped[TemporalExecutionProjectionSourceMode] = mapped_column(
        Enum(
            TemporalExecutionProjectionSourceMode,
            name="temporalexecutionprojectionsourcemode",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
        default=TemporalExecutionProjectionSourceMode.PROJECTION_ONLY,
        server_default=TemporalExecutionProjectionSourceMode.PROJECTION_ONLY.value,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    started_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
    closed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    scheduled_for: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    _IDENTIFIER_ALIASES = ("task:", "workflow:", "execution:")

    @classmethod
    def canonicalize_identifier(cls, raw_identifier: str) -> str:
        """Normalize temporary compatibility aliases back to workflowId."""

        candidate = str(raw_identifier or "").strip()
        for prefix in cls._IDENTIFIER_ALIASES:
            if candidate.startswith(prefix):
                candidate = candidate[len(prefix) :].strip()
                break
        return candidate


class TemporalIntegrationCorrelationRecord(Base):
    """Durable lookup record for resolving integration callbacks to workflows."""

    __tablename__ = "temporal_integration_correlations"
    __table_args__ = (
        UniqueConstraint(
            "integration_name",
            "callback_correlation_key",
            name="uq_temporal_integration_correlations_callback_key",
        ),
        UniqueConstraint(
            "integration_name",
            "external_operation_id",
            name="uq_temporal_integration_correlations_operation_id",
        ),
        Index(
            "ix_temporal_integration_correlations_workflow_status",
            "workflow_id",
            "lifecycle_status",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    integration_name: Mapped[str] = mapped_column(String(64), nullable=False)
    correlation_id: Mapped[str] = mapped_column(String(128), nullable=False)
    callback_correlation_key: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )
    external_operation_id: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    workflow_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("temporal_executions.workflow_id", ondelete="CASCADE"),
        nullable=False,
    )
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    lifecycle_status: Mapped[str] = mapped_column(String(32), nullable=False)
    expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class WorkflowExecutionSourceMapping(Base):
    """Persisted global workflow execution index for canonical source resolution."""

    __tablename__ = "workflow_execution_source_mappings"
    __table_args__ = (
        Index("ix_workflow_execution_source_mappings_source_entry", "source", "entry"),
        Index(
            "ix_workflow_execution_source_mappings_source_record_id",
            "source",
            "source_record_id",
        ),
    )

    workflow_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    entry: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    source_record_id: Mapped[str] = mapped_column(String(128), nullable=False)
    owner_type: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    owner_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    @validates("workflow_id")
    def _validate_workflow_id(self, _key: str, value: str) -> str:
        normalized = str(value or "").strip()
        if not normalized:
            raise ValueError("workflow_id is required")
        return normalized


class WorkflowCredentialAudit(Base):
    """Credential verification metadata recorded for each workflow run."""

    __tablename__ = "workflow_credential_audits"
    __table_args__ = (
        UniqueConstraint("workflow_run_id", name="uq_workflow_credential_audit_run"),
        Index("ix_workflow_credential_audits_run", "workflow_run_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    workflow_run_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("workflow_runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    codex_status: Mapped[CodexCredentialStatus] = mapped_column(
        Enum(
            CodexCredentialStatus,
            name="workflowcodexcredentialstatus",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
    )
    github_status: Mapped[GitHubCredentialStatus] = mapped_column(
        Enum(
            GitHubCredentialStatus,
            name="workflowgithubcredentialstatus",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
    )
    checked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    codex_checked_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    codex_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    github_checked_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    github_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    environment_snapshot: Mapped[Optional[dict[str, Any]]] = mapped_column(
        mutable_json_dict(), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    workflow_run: Mapped["WorkflowRun"] = relationship(
        "WorkflowRun",
        back_populates="credential_audit",
        foreign_keys=[workflow_run_id],
    )


class TemporalArtifact(Base):
    """Metadata index row for one Temporal artifact blob."""

    __tablename__ = "temporal_artifacts"
    __table_args__ = (
        Index("ix_temporal_artifacts_created_at", "created_at"),
        Index("ix_temporal_artifacts_status", "status"),
        Index("ix_temporal_artifacts_expires_at", "expires_at"),
        Index("ix_temporal_artifacts_hard_deleted_at", "hard_deleted_at"),
        Index("ix_temporal_artifacts_storage_key", "storage_key"),
    )

    artifact_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    created_by_principal: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
    )
    # Server-owned recovery disposition written only by guarded conversion.
    # Never accepted from artifact requests or metadata.
    operator_recovery_granted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false"),
    )
    # Set when a current owner other than the operator creates the artifact.
    # Account-era people are UUIDs too, but their work needs the conversion.
    created_by_owner: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false"),
    )
    dependency_request_sha256: Mapped[str | None] = mapped_column(
        String(64), nullable=True
    )
    dependency_closure_version: Mapped[int | None] = mapped_column(
        Integer, nullable=True
    )
    dependency_closure_sha256: Mapped[str | None] = mapped_column(
        String(64), nullable=True
    )
    content_type: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    size_bytes: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    sha256: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    storage_backend: Mapped[TemporalArtifactStorageBackend] = mapped_column(
        Enum(
            TemporalArtifactStorageBackend,
            name="temporalartifactstoragebackend",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
        default=TemporalArtifactStorageBackend.S3,
        server_default=TemporalArtifactStorageBackend.S3.value,
    )
    storage_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    encryption: Mapped[TemporalArtifactEncryption] = mapped_column(
        Enum(
            TemporalArtifactEncryption,
            name="temporalartifactencryption",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
        default=TemporalArtifactEncryption.NONE,
        server_default=TemporalArtifactEncryption.NONE.value,
    )
    status: Mapped[TemporalArtifactStatus] = mapped_column(
        Enum(
            TemporalArtifactStatus,
            name="temporalartifactstatus",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
        default=TemporalArtifactStatus.PENDING_UPLOAD,
        server_default=TemporalArtifactStatus.PENDING_UPLOAD.value,
    )
    retention_class: Mapped[TemporalArtifactRetentionClass] = mapped_column(
        Enum(
            TemporalArtifactRetentionClass,
            name="temporalartifactretentionclass",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
        default=TemporalArtifactRetentionClass.STANDARD,
        server_default=TemporalArtifactRetentionClass.STANDARD.value,
    )
    expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    redaction_level: Mapped[TemporalArtifactRedactionLevel] = mapped_column(
        Enum(
            TemporalArtifactRedactionLevel,
            name="temporalartifactredactionlevel",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
        default=TemporalArtifactRedactionLevel.NONE,
        server_default=TemporalArtifactRedactionLevel.NONE.value,
    )
    upload_mode: Mapped[TemporalArtifactUploadMode] = mapped_column(
        Enum(
            TemporalArtifactUploadMode,
            name="temporalartifactuploadmode",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
        default=TemporalArtifactUploadMode.SINGLE_PUT,
        server_default=TemporalArtifactUploadMode.SINGLE_PUT.value,
    )
    upload_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    upload_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    deleted_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    hard_deleted_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    tombstoned_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_lifecycle_run_id: Mapped[Optional[str]] = mapped_column(
        String(255),
        nullable=True,
    )
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        "metadata",
        mutable_json_dict(),
        nullable=False,
        default=dict,
    )

    links: Mapped[list["TemporalArtifactLink"]] = relationship(
        "TemporalArtifactLink",
        back_populates="artifact",
        cascade="all, delete-orphan",
        order_by="TemporalArtifactLink.created_at",
    )
    pins: Mapped[list["TemporalArtifactPin"]] = relationship(
        "TemporalArtifactPin",
        back_populates="artifact",
        cascade="all, delete-orphan",
        order_by="TemporalArtifactPin.pinned_at",
    )


Index(
    "ix_temporal_artifacts_recovery_owner",
    Grouping(artifact_recovery_owner_class(TemporalArtifact.created_by_principal)),
    postgresql_where=and_(
        TemporalArtifact.operator_recovery_granted.is_not(True),
        TemporalArtifact.created_by_owner.is_not(True),
    ),
    sqlite_where=and_(
        TemporalArtifact.operator_recovery_granted.is_not(True),
        TemporalArtifact.created_by_owner.is_not(True),
    ),
)


# The timestamp is NULL for both live rows and confirmed tombstones. Statistics
# on this expression capture that correlation for the planner before the costly
# per-artifact protection checks. Keep fixed labels literal for generic plans.
pending_delete_at = case(
    (
        and_(
            TemporalArtifact.status
            == literal(TemporalArtifactStatus.DELETED.value, literal_execute=True),
            TemporalArtifact.hard_deleted_at.is_(None),
        ),
        TemporalArtifact.deleted_at,
    )
)
Index("ix_temporal_artifacts_pending_delete", Grouping(pending_delete_at))


def saved_work_root(root):
    kind = literal("artifact_kind", type_=JSON.JSONStrIndexType, literal_execute=True)
    return or_(
        root.c.content_type.in_(
            [
                literal(key, literal_execute=True)
                for key in SAVED_WORK_DEPENDENCY_CONTENT_KINDS
            ]
        ),
        root.c.metadata[kind].as_string().in_(
            [
                literal(key, literal_execute=True)
                for key in sorted(SAVED_WORK_DEPENDENCY_KINDS)
            ]
        ),
    )


ASSESSMENT_PRODUCER = "security.assess"


def assessment_produced(root):
    key = literal("producer", type_=JSON.JSONStrIndexType, literal_execute=True)
    return root.c.metadata[key].as_string() == literal(
        ASSESSMENT_PRODUCER, literal_execute=True
    )


Index(
    "ix_temporal_artifacts_unsealed_roots",
    TemporalArtifact.artifact_id,
    postgresql_where=and_(
        TemporalArtifact.status == TemporalArtifactStatus.COMPLETE,
        TemporalArtifact.deleted_at.is_(None),
        TemporalArtifact.hard_deleted_at.is_(None),
        TemporalArtifact.dependency_closure_version.is_(None),
        TemporalArtifact.dependency_closure_sha256.is_(None),
        TemporalArtifact.dependency_request_sha256.is_(None),
        or_(
            saved_work_root(TemporalArtifact.__table__),
            assessment_produced(TemporalArtifact.__table__),
        ),
    ),
).ddl_if(dialect="postgresql")


class TemporalArtifactDependency(Base):
    """Immutable producer-verified closure, separate from read permission links."""

    __tablename__ = "temporal_artifact_dependencies"
    __table_args__ = (
        Index(
            "ix_artifact_dependencies_required_child",
            "dependency_artifact_id",
            "required",
        ),
    )
    root_artifact_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("temporal_artifacts.artifact_id", ondelete="CASCADE"),
        primary_key=True,
    )
    # Logical identity survives optional metadata cleanup. Required live roots
    # prevent deletion through the artifact lifecycle, not a child FK.
    dependency_artifact_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    role: Mapped[str] = mapped_column(String(64), primary_key=True)
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    required: Mapped[bool] = mapped_column(Boolean, nullable=False)


class TemporalArtifactLink(Base):
    """Execution linkage row giving an artifact semantic meaning."""

    __tablename__ = "temporal_artifact_links"
    __table_args__ = (
        Index(
            "ix_temporal_artifact_links_execution",
            "namespace",
            "workflow_id",
            "run_id",
            "link_type",
            "created_at",
        ),
        Index(
            "ix_temporal_artifact_links_artifact_id",
            "artifact_id",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    artifact_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("temporal_artifacts.artifact_id", ondelete="CASCADE"),
        nullable=False,
    )
    namespace: Mapped[str] = mapped_column(String(255), nullable=False)
    workflow_id: Mapped[str] = mapped_column(String(255), nullable=False)
    run_id: Mapped[str] = mapped_column(String(255), nullable=False)
    link_type: Mapped[str] = mapped_column(String(128), nullable=False)
    label: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    created_by_activity_type: Mapped[Optional[str]] = mapped_column(
        String(255),
        nullable=True,
    )
    created_by_worker: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    artifact: Mapped[TemporalArtifact] = relationship(
        "TemporalArtifact",
        back_populates="links",
    )


class TemporalArtifactPin(Base):
    """Optional explicit pin row for artifacts exempt from lifecycle cleanup."""

    __tablename__ = "temporal_artifact_pins"
    __table_args__ = (
        UniqueConstraint("artifact_id", name="uq_temporal_artifact_pins_artifact_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    artifact_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("temporal_artifacts.artifact_id", ondelete="CASCADE"),
        nullable=False,
    )
    pinned_by_principal: Mapped[str] = mapped_column(Text, nullable=False)
    pinned_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    artifact: Mapped[TemporalArtifact] = relationship(
        "TemporalArtifact",
        back_populates="pins",
    )


class TemporalArtifactUseClaim(Base):
    """Operation-scoped retention protection for one restore/publish/download.

    Unlike the single replace-one operator pin, many independent use claims
    may protect the same artifact at once. Releasing one claim never erases
    another claim or an operator pin. Each claim carries a bounded owner, a
    caller-supplied request identity (idempotency across retries), an
    operation kind, and an expiry so a background failure or stale cleanup
    cannot pin data forever.
    """

    __tablename__ = "temporal_artifact_use_claims"
    __table_args__ = (
        UniqueConstraint(
            "artifact_id",
            "owner_principal",
            "request_id",
            name="uq_temporal_artifact_use_claims_owner_request",
        ),
        Index(
            "ix_temporal_artifact_use_claims_artifact_id",
            "artifact_id",
        ),
        Index(
            "ix_temporal_artifact_use_claims_expires_at",
            "expires_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    artifact_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("temporal_artifacts.artifact_id", ondelete="CASCADE"),
        nullable=False,
    )
    owner_principal: Mapped[str] = mapped_column(Text, nullable=False)
    request_id: Mapped[str] = mapped_column(String(255), nullable=False)
    operation_kind: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    artifact: Mapped[TemporalArtifact] = relationship("TemporalArtifact")


class TemporalArtifactDeletionIntent(Base):
    """Bounded recoverable intent for one artifact's DB/object-store delete.

    Persisted before object-store deletion so absent objects, failed deletes,
    lost acknowledgments, failed DB commits, and sweeper restarts converge
    through reconciliation instead of reporting false available/deleted
    results. One row per artifact; cleared only after the tombstone commits.
    """

    __tablename__ = "temporal_artifact_deletion_intents"
    __table_args__ = (
        Index(
            "ix_temporal_artifact_deletion_intents_created_at",
            "created_at",
        ),
    )

    artifact_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("temporal_artifacts.artifact_id", ondelete="CASCADE"),
        primary_key=True,
    )
    initiated_by_principal: Mapped[str] = mapped_column(Text, nullable=False)
    attempts: Mapped[int] = mapped_column(nullable=False, default=0)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class WorkflowRun(Base):
    """Top-level record per Spec workflow execution."""

    __tablename__ = "workflow_runs"
    __table_args__ = (
        Index("ix_workflow_runs_feature_key", "feature_key"),
        Index("ix_workflow_runs_status", "status"),
        Index("ix_workflow_runs_requested_by", "requested_by_user_id"),
        Index("ix_workflow_runs_created_by", "created_by"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    feature_key: Mapped[str] = mapped_column(String(255), nullable=False)
    legacy_chain_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    status: Mapped[WorkflowRunStatus] = mapped_column(
        Enum(
            WorkflowRunStatus,
            name="specworkflowrunstatus",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
        default=WorkflowRunStatus.PENDING,
    )
    phase: Mapped[WorkflowRunPhase] = mapped_column(
        Enum(
            WorkflowRunPhase,
            name="specworkflowrunphase",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
        default=WorkflowRunPhase.DISCOVER,
    )
    branch_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    pr_url: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    repository: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    requested_by_user_id: Mapped[Optional[UUID]] = mapped_column(Uuid, nullable=True)
    created_by: Mapped[Optional[UUID]] = mapped_column(Uuid, nullable=True)
    codex_task_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    codex_queue: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    codex_volume: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    codex_preflight_status: Mapped[Optional[CodexPreflightStatus]] = mapped_column(
        Enum(
            CodexPreflightStatus,
            name="codexpreflightstatus",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=True,
    )
    codex_preflight_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    codex_logs_path: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    codex_patch_path: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    artifacts_path: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    current_task_name: Mapped[Optional[WorkflowTaskName]] = mapped_column(
        Enum(
            WorkflowTaskName,
            name="specworkflowtaskname",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=True,
    )
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    task_states: Mapped[list["WorkflowTaskState"]] = relationship(
        "WorkflowTaskState",
        back_populates="workflow_run",
        cascade="all, delete-orphan",
        order_by="WorkflowTaskState.created_at",
    )
    artifacts: Mapped[list["WorkflowArtifact"]] = relationship(
        "WorkflowArtifact",
        back_populates="workflow_run",
        cascade="all, delete-orphan",
        order_by="WorkflowArtifact.created_at",
    )
    credential_audit: Mapped[Optional[WorkflowCredentialAudit]] = relationship(
        "WorkflowCredentialAudit",
        back_populates="workflow_run",
        cascade="all, delete-orphan",
        primaryjoin=lambda: WorkflowRun.id == WorkflowCredentialAudit.workflow_run_id,
        foreign_keys=lambda: [WorkflowCredentialAudit.workflow_run_id],
        uselist=False,
    )


class WorkflowArtifact(Base):
    """Artifact metadata captured for a workflow run."""

    __tablename__ = "workflow_artifacts"
    __table_args__ = (
        UniqueConstraint(
            "workflow_run_id", "artifact_type", "path", name="uq_workflow_artifact_path"
        ),
        Index("ix_workflow_artifacts_run_id", "workflow_run_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    workflow_run_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("workflow_runs.id", ondelete="CASCADE"), nullable=False
    )
    artifact_type: Mapped[WorkflowArtifactType] = mapped_column(
        Enum(
            WorkflowArtifactType,
            name="workflowartifacttype",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
    )
    path: Mapped[str] = mapped_column(String(1024), nullable=False)
    content_type: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    size_bytes: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    digest: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    workflow_run: Mapped[WorkflowRun] = relationship(
        "WorkflowRun", back_populates="artifacts"
    )


class WorkflowTaskState(Base):
    """Per-task execution status persisted for monitoring."""

    __tablename__ = "workflow_task_states"
    __table_args__ = (
        CheckConstraint(
            "workflow_run_id IS NOT NULL",
            name="ck_workflow_task_state_workflow_run_required",
        ),
        UniqueConstraint(
            "workflow_run_id",
            "task_name",
            "attempt",
            name="uq_workflow_task_state_attempt",
        ),
        Index("ix_workflow_task_states_run_id", "workflow_run_id"),
        Index(
            "ix_workflow_task_states_failed",
            "workflow_run_id",
            postgresql_where=text("status = 'failed'"),
        ),
        CheckConstraint(
            "task_name IS NOT NULL",
            name="ck_workflow_task_state_task_name_required",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    workflow_run_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("workflow_runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    task_name: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[WorkflowTaskStatus] = mapped_column(
        Enum(
            WorkflowTaskStatus,
            name="specworkflowtaskstatus",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
    )
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    payload: Mapped[Optional[dict[str, Any]]] = mapped_column(
        mutable_json_dict(), nullable=True
    )
    worker_task_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    artifact_paths: Mapped[Optional[list[str]]] = mapped_column(
        "artifact_refs", mutable_json_list(), nullable=True
    )
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    workflow_run: Mapped[WorkflowRun] = relationship(
        "WorkflowRun",
        back_populates="task_states",
    )


class ProviderCredentialSource(str, enum.Enum):
    OAUTH_VOLUME = "oauth_volume"
    SECRET_REF = "secret_ref"
    NONE = "none"


class RuntimeMaterializationMode(str, enum.Enum):
    OAUTH_HOME = "oauth_home"
    API_KEY_ENV = "api_key_env"
    ENV_BUNDLE = "env_bundle"
    CONFIG_BUNDLE = "config_bundle"
    COMPOSITE = "composite"


class ManagedAgentRateLimitPolicy(str, enum.Enum):
    """Rate limit handling policy for a managed agent provider profile."""

    BACKOFF = "backoff"
    QUEUE = "queue"
    FAIL_FAST = "fail_fast"


class ProviderProfileAuthState(str, enum.Enum):
    """Persisted provider-profile credential activation state."""

    NOT_CONFIGURED = "not_configured"
    OAUTH_PENDING = "oauth_pending"
    API_KEY_PENDING = "api_key_pending"
    CONNECTED = "connected"
    VALIDATION_FAILED = "validation_failed"
    DISCONNECTED = "disconnected"


class ProviderProfileDisabledReason(str, enum.Enum):
    """Persisted reason a provider profile is disabled."""

    MISSING_CREDENTIALS = "missing_credentials"
    AUTH_INVALID = "auth_invalid"
    USER_DISABLED = "user_disabled"
    POLICY_DISABLED = "policy_disabled"
    DISCONNECTED = "disconnected"


class ProviderProfileAuthMethod(str, enum.Enum):
    """Last verified auth method for provider-profile activation."""

    OAUTH_VOLUME = "oauth_volume"
    SECRET_REF = "secret_ref"
    MANUAL = "manual"


class ManagedAgentProviderProfile(Base):
    """Named provider configuration and execution policy for a managed agent runtime.

    ``owner_id`` decides who may see, change or launch with the profile.
    ``owner_user_id`` is retained account-era provenance.
    """

    __tablename__ = "managed_agent_provider_profiles"
    __table_args__ = (
        Index("ix_provider_profile_capacity_scope", "capacity_scope_ref"),
        Index("ix_provider_profiles_runtime", "runtime_id"),
        Index("ix_provider_profiles_provider", "provider_id"),
        Index("ix_provider_profiles_runtime_provider", "runtime_id", "provider_id"),
        Index("ix_provider_profiles_enabled", "enabled"),
        Index("ix_provider_profiles_auth_state", "auth_state"),
        Index(
            "ix_provider_profiles_readiness",
            "runtime_id",
            "provider_id",
            "enabled",
            "auth_state",
        ),
        CheckConstraint(
            "auth_state IN ("
            "'not_configured', 'oauth_pending', 'api_key_pending', "
            "'connected', 'validation_failed', 'disconnected'"
            ")",
            name="ck_provider_profiles_auth_state",
        ),
        CheckConstraint(
            "disabled_reason IS NULL OR disabled_reason IN ("
            "'missing_credentials', 'auth_invalid', 'user_disabled', "
            "'policy_disabled', 'disconnected'"
            ")",
            name="ck_provider_profiles_disabled_reason",
        ),
        CheckConstraint(
            "last_auth_method IS NULL OR last_auth_method IN ("
            "'oauth_volume', 'secret_ref', 'manual'"
            ")",
            name="ck_provider_profiles_last_auth_method",
        ),
        # PostgreSQL-only: the JSON array/length rule is expressed with jsonb
        # functions, so it is emitted for the deployment backend that supports it.
        CheckConstraint(
            "jsonb_typeof(model_tiers) = 'array' "
            "AND jsonb_array_length(model_tiers) >= 1",
            name="ck_provider_profiles_model_tiers_array",
        ).ddl_if(dialect="postgresql"),
        CheckConstraint(
            "default_model_tier >= 1",
            name="ck_provider_profiles_default_model_tier_positive",
        ),
        CheckConstraint(
            "NOT (runtime_id IN ('codex_cli', 'claude_code') "
            "AND credential_source = 'oauth_volume' "
            "AND runtime_materialization_mode = 'oauth_home') OR max_parallel_runs = 1",
            name="ck_provider_profiles_oauth_home_exclusive_capacity",
        ),
        CheckConstraint(
            "credential_generation >= 1",
            name="ck_provider_profiles_credential_generation_positive",
        ),
        Index(
            "ux_provider_profiles_runtime_default",
            "owner_id",
            "runtime_id",
            unique=True,
            sqlite_where=text("is_default = 1"),
            postgresql_where=text("is_default = true"),
        ),
    )

    profile_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    owner_id: Mapped[str] = _owner_id_column()
    capacity_scope_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    credential_generation: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    runtime_id: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default="unknown", server_default=text("'unknown'")
    )
    provider_label: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    execution_configuration: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True
    )
    default_model: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    default_effort: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    model_tiers: Mapped[list[dict[str, Any]]] = mapped_column(
        # ck_provider_profiles_model_tiers_array calls jsonb-only functions, so
        # the mapped column must be jsonb on PostgreSQL for metadata-created
        # schemas to match the migrated deployment schema.
        _json_variant(),
        nullable=False,
        default=_provider_profile_model_tiers_default,
        server_default=literal_column(
            """'[{"label":"Runtime default","model":null,"effort":null,"parameters":{},"annotations":{}}]'"""
        ),
    )
    default_model_tier: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    model_overrides: Mapped[Optional[dict[str, Any]]] = mapped_column(
        JSON, nullable=True
    )
    model_catalog_evidence_json: Mapped[Optional[dict[str, Any]]] = mapped_column(
        JSON, nullable=True
    )
    runtime_validation_image_ref: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    runtime_validation_version: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )

    def __init__(self, **kwargs: Any) -> None:
        profile_id = str(kwargs.get("profile_id") or "").strip()
        if profile_id and not kwargs.get("capacity_scope_ref"):
            kwargs["capacity_scope_ref"] = f"provider-profile:{profile_id}"
        super().__init__(**kwargs)
        if kwargs.get("model_tiers") is None:
            from moonmind.provider_profiles.model_tiers import (
                initial_model_effort_tier_policy,
            )

            # Every creation path (seed, API, OAuth enrollment) shares one
            # initial policy, including the first-party family template.
            tiers, default_tier = initial_model_effort_tier_policy(
                runtime_id=self.runtime_id,
                provider_id=self.provider_id,
                legacy_default_model=self.default_model,
                legacy_default_effort=self.default_effort,
            )
            self.model_tiers = tiers
            if kwargs.get("default_model_tier") is None:
                self.default_model_tier = default_tier

    credential_source: Mapped[ProviderCredentialSource] = mapped_column(
        Enum(
            ProviderCredentialSource,
            name="providercredentialsource",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
        default=ProviderCredentialSource.NONE,
        server_default=ProviderCredentialSource.NONE.value,
    )
    runtime_materialization_mode: Mapped[RuntimeMaterializationMode] = mapped_column(
        Enum(
            RuntimeMaterializationMode,
            name="runtimematerializationmode",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
        default=RuntimeMaterializationMode.COMPOSITE,
        server_default=RuntimeMaterializationMode.COMPOSITE.value,
    )

    account_label: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    is_default: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    # MoonLadderStudios/MoonMind#3877: ``is_default`` records which profile
    # currently holds runtime-default authority; this flag records whether an
    # operator chose it explicitly. Automatic reconciliation (startup seeding,
    # deployment credential enrollment) may move an unclaimed default, but must
    # never move one an operator selected. It is the runtime-default counterpart
    # of ``disabled_reason == user_disabled`` for enablement.
    default_selected_by_operator: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )

    tags: Mapped[Optional[list[str]]] = mapped_column(JSON, nullable=True)
    priority: Mapped[int] = mapped_column(
        Integer, nullable=False, default=100, server_default=text("100")
    )

    auth_state: Mapped[ProviderProfileAuthState] = mapped_column(
        Enum(
            ProviderProfileAuthState,
            name="providerprofileauthstate",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
        default=ProviderProfileAuthState.NOT_CONFIGURED,
        server_default=ProviderProfileAuthState.NOT_CONFIGURED.value,
    )
    disabled_reason: Mapped[Optional[ProviderProfileDisabledReason]] = mapped_column(
        Enum(
            ProviderProfileDisabledReason,
            name="providerprofiledisabledreason",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=True,
    )
    first_authenticated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_validated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_auth_method: Mapped[Optional[ProviderProfileAuthMethod]] = mapped_column(
        Enum(
            ProviderProfileAuthMethod,
            name="providerprofileauthmethod",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=True,
    )

    volume_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    volume_mount_path: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)

    secret_refs: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    clear_env_keys: Mapped[Optional[list[str]]] = mapped_column(JSON, nullable=True)
    env_template: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    file_templates: Mapped[Optional[list[dict[str, Any]]]] = mapped_column(
        JSON, nullable=True
    )
    home_path_overrides: Mapped[Optional[dict[str, Any]]] = mapped_column(
        JSON, nullable=True
    )
    command_behavior: Mapped[Optional[dict[str, Any]]] = mapped_column(
        JSON, nullable=True
    )

    max_parallel_runs: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    cooldown_after_429_seconds: Mapped[int] = mapped_column(
        Integer, nullable=False, default=900, server_default=text("900")
    )
    rate_limit_policy: Mapped[ManagedAgentRateLimitPolicy] = mapped_column(
        Enum(
            ManagedAgentRateLimitPolicy,
            name="managedagentratelimitpolicy",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
        default=ManagedAgentRateLimitPolicy.BACKOFF,
        server_default=ManagedAgentRateLimitPolicy.BACKOFF.value,
    )
    max_lease_duration_seconds: Mapped[int] = mapped_column(
        Integer, nullable=False, default=7200, server_default=text("7200")
    )
    owner_user_id: Mapped[Optional[UUID]] = mapped_column(Uuid, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class ProviderAccountUsageObservation(Base):
    """Latest cached account identity and usage observation for one profile.

    Kept apart from the profile row so observation writes never change
    profile settings, ``updated_at``, readiness, scheduling, or manager
    payloads. ``credential_generation`` binds the cache to one credential
    binding; a newer profile generation invalidates it. ``row_version`` is the
    compare-and-set token every writer uses, so coordination holds across API
    workers and processes. Allowlisted fields only; no provider bodies,
    tokens, or headers.
    """

    __tablename__ = "provider_account_usage_observations"
    __table_args__ = (
        Index("ix_provider_account_usage_account_key", "account_key"),
        CheckConstraint(
            "refresh_state IN ('idle', 'queued', 'running', 'deferred')",
            name="ck_provider_account_usage_refresh_state",
        ),
        CheckConstraint(
            "credential_generation >= 1",
            name="ck_provider_account_usage_generation_positive",
        ),
    )

    profile_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("managed_agent_provider_profiles.profile_id", ondelete="CASCADE"),
        primary_key=True,
    )
    schema_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    credential_generation: Mapped[int] = mapped_column(Integer, nullable=False)
    row_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    snapshot_revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    provider_id: Mapped[str] = mapped_column(String(64), nullable=False)
    runtime_id: Mapped[str] = mapped_column(String(64), nullable=False)
    bound_account_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    bound_workspace_id: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )
    # Digest of a verified provider/account/workspace identity. Only rows
    # sharing it may coalesce collection or share usage; email never does.
    account_key: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    identity_json: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    usage_json: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    refresh_state: Mapped[str] = mapped_column(
        String(16), nullable=False, default="idle", server_default=text("'idle'")
    )
    refresh_trigger: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    refresh_attempt_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    refresh_requested_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    refresh_deadline_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_attempt_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_success_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_failure_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_failure_code: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    next_allowed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_manual_request_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    reset_requested_for: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class ProviderCapacityScope(Base):
    """Durable provider-capacity aggregate shared by compatible profiles.

    ``scope_ref`` identifies a real upstream allowance (route, account,
    deployment, model family, or provider/IP limit) that one or more
    Provider Profiles draw from. Admission grants only when both the
    profile effective limit and the scope effective limit have room.
    Configured and effective limits are persisted separately so adaptive
    backpressure can reduce future admission without rewriting operator
    intent or active lease authority. Contains no secret, token,
    session identity, repository identity, or unbounded provider output.
    """

    __tablename__ = "provider_capacity_scopes"
    __table_args__ = (
        Index("ix_capacity_scopes_runtime", "runtime_id"),
        CheckConstraint(
            "configured_limit >= 1",
            name="ck_capacity_scopes_configured_positive",
        ),
        CheckConstraint(
            "effective_limit >= 1",
            name="ck_capacity_scopes_effective_positive",
        ),
        CheckConstraint(
            "generation >= 1",
            name="ck_capacity_scopes_generation_positive",
        ),
        CheckConstraint(
            "backpressure_state IN ("
            "'healthy', 'reduced', 'cooldown', 'probing', 'disabled'"
            ")",
            name="ck_capacity_scopes_backpressure_state",
        ),
    )

    scope_ref: Mapped[str] = mapped_column(String(255), primary_key=True)
    runtime_id: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_class: Mapped[str] = mapped_column(
        String(64), nullable=False, default="unknown", server_default=text("'unknown'")
    )
    generation: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    configured_limit: Mapped[int] = mapped_column(Integer, nullable=False)
    effective_limit: Mapped[int] = mapped_column(Integer, nullable=False)
    cooldown_until: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    backpressure_state: Mapped[str] = mapped_column(
        String(32), nullable=False, default="healthy", server_default=text("'healthy'")
    )
    recovery_policy_ref: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
        default="additive-increase-multiplicative-decrease@1",
        server_default=text("'additive-increase-multiplicative-decrease@1'"),
    )
    healthy_since: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_decrease_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_increase_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class OmnigentAgentProfile(Base):
    """Stable MoonMind-owned identity for an Omnigent agent configuration."""

    __tablename__ = "omnigent_agent_profiles"
    __table_args__ = (
        Index("ix_omnigent_agent_profiles_state", "state"),
        Index("ix_omnigent_agent_profiles_owner", "owner_id"),
    )
    profile_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    display_name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    owner_id: Mapped[Optional[UUID]] = mapped_column(Uuid, nullable=True)
    visibility: Mapped[str] = mapped_column(
        String(32), nullable=False, default="private"
    )
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="draft")
    active_version: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    default_for_runtime: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class OmnigentAgentProfileVersion(Base):
    """Immutable normalized profile document and its audit evidence."""

    __tablename__ = "omnigent_agent_profile_versions"
    # Keep JSON keys literal in both the indexes and prepared pin probes.
    # TEXT affinity also lets SQLite use these indexes against catalog_ref.
    catalog_pins = {
        "ix_omnigent_profile_harness_catalog": literal_column(
            "(CAST(document -> 'harness' ->> 'catalogRef' AS TEXT))"
        ),
        "ix_omnigent_profile_catalog": literal_column(
            "(CAST(document ->> 'catalogRef' AS TEXT))"
        ),
        "ix_omnigent_profile_legacy_catalog": literal_column(
            "(CAST(document ->> 'harnessCatalogRef' AS TEXT))"
        ),
    }
    __table_args__ = (
        UniqueConstraint(
            "profile_id", "version", name="uq_omnigent_agent_profile_version"
        ),
        UniqueConstraint(
            "profile_id", "digest", name="uq_omnigent_agent_profile_digest"
        ),
        *(Index(name, expr) for name, expr in catalog_pins.items()),
    )
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    profile_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("omnigent_agent_profiles.profile_id", ondelete="RESTRICT"),
        nullable=False,
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    digest: Mapped[str] = mapped_column(String(71), nullable=False)
    document: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    parent_version: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    cloned_from_profile_id: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )
    cloned_from_version: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    upstream_snapshot: Mapped[Optional[dict[str, Any]]] = mapped_column(
        JSON, nullable=True
    )
    validation_result: Mapped[Optional[dict[str, Any]]] = mapped_column(
        JSON, nullable=True
    )
    rollout_metadata: Mapped[Optional[dict[str, Any]]] = mapped_column(
        JSON, nullable=True
    )
    created_by: Mapped[Optional[UUID]] = mapped_column(Uuid, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class OmnigentAgentProfileAuditEvent(Base):
    """Immutable lifecycle evidence for a MoonMind-owned agent profile."""

    __tablename__ = "omnigent_agent_profile_audit_events"
    __table_args__ = (
        Index("ix_omnigent_agent_profile_audit_profile", "profile_id", "created_at"),
    )
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    profile_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("omnigent_agent_profiles.profile_id", ondelete="RESTRICT"),
        nullable=False,
    )
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    version: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    actor_id: Mapped[Optional[UUID]] = mapped_column(Uuid, nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class OmnigentAgentProfileUsage(Base):
    """Exact immutable profile selection retained by an authoring surface."""

    __tablename__ = "omnigent_agent_profile_usage"
    __table_args__ = (
        UniqueConstraint(
            "consumer_type", "consumer_id", name="uq_omnigent_profile_consumer"
        ),
        Index("ix_omnigent_profile_usage_profile", "profile_id", "version"),
    )
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    consumer_type: Mapped[str] = mapped_column(String(32), nullable=False)
    consumer_id: Mapped[str] = mapped_column(String(255), nullable=False)
    profile_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("omnigent_agent_profiles.profile_id", ondelete="RESTRICT"),
        nullable=False,
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    digest: Mapped[str] = mapped_column(String(71), nullable=False)
    effective_snapshot: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class OmnigentUpstreamAgentProjection(Base):
    """Last-known bounded projection of one stable upstream identity."""

    __tablename__ = "omnigent_upstream_agent_projections"
    __table_args__ = (Index("ix_omnigent_upstream_agents_endpoint", "endpoint_ref"),)
    projection_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    endpoint_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    bridge_mode: Mapped[str] = mapped_column(String(64), nullable=False)
    upstream_id: Mapped[str] = mapped_column(String(255), nullable=False)
    upstream_version: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    metadata_snapshot: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    available: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    compatible: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    last_successful_sync_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class OAuthSessionStatus(str, enum.Enum):
    """Lifecycle status for a managed agent OAuth session."""

    PENDING = "pending"
    STARTING = "starting"
    BRIDGE_READY = "bridge_ready"
    AWAITING_USER = "awaiting_user"
    VERIFYING = "verifying"
    REGISTERING_PROFILE = "registering_profile"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


class ManagedAgentOAuthSession(Base):
    """OAuth session for managed agents (browser runner transport removed)."""

    __tablename__ = "managed_agent_oauth_sessions"
    __table_args__ = (
        Index("ix_oauth_sessions_profile", "profile_id"),
        Index("ix_oauth_sessions_status", "status"),
    )

    session_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    runtime_id: Mapped[str] = mapped_column(String(64), nullable=False)
    profile_id: Mapped[str] = mapped_column(String(128), nullable=False)
    auth_mode: Mapped[ProviderCredentialSource] = mapped_column(
        Enum(
            ProviderCredentialSource,
            name="providercredentialsource",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
        default=ProviderCredentialSource.OAUTH_VOLUME,
        server_default=ProviderCredentialSource.OAUTH_VOLUME.value,
    )
    session_transport: Mapped[str] = mapped_column(
        String(64), nullable=False, default="none", server_default=text("'none'")
    )
    volume_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    volume_mount_path: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    status: Mapped[OAuthSessionStatus] = mapped_column(
        Enum(
            OAuthSessionStatus,
            name="oauthsessionstatus",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
        default=OAuthSessionStatus.PENDING,
        server_default=OAuthSessionStatus.PENDING.value,
    )
    requested_by_user_id: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )
    account_label: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    terminal_session_id: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )
    terminal_bridge_id: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )
    connected_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    disconnected_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    container_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    worker_service: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    started_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    completed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    cancelled_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    failure_reason: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    metadata_json: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class ProviderProfileSlotLease(Base):
    """Persisted slot lease state for ProviderProfileManager crash recovery.

    This table stores the active slot leases in the DB so they survive
    manager restarts. When the ProviderProfileManager starts, it loads leases
    from this table and sends slot_assigned to any running workflows.
    """

    __tablename__ = "provider_profile_slot_leases"
    __table_args__ = (
        Index("ix_provider_slot_leases_runtime", "runtime_id"),
        Index("ix_provider_slot_leases_workflow", "workflow_id"),
        Index("ix_provider_slot_leases_lease", "lease_id"),
        Index("ix_provider_slot_leases_owner", "owner_id"),
        Index("ix_provider_slot_leases_profile", "profile_id"),
        Index("ix_provider_slot_leases_scope", "capacity_scope_ref"),
        # MoonLadderStudios/MoonMind#3883: the owning workflow is an identity
        # only for a workflow-owned lease. One Activity-owned step legitimately
        # binds several Provider Profiles from the same runtime, giving each
        # lease its own owner ID while recording the same owning workflow purely
        # so the manager can verify liveness, so uniqueness is partial.
        Index(
            "uq_provider_slot_lease_runtime_workflow",
            "runtime_id",
            "workflow_id",
            unique=True,
            postgresql_where=text("owner_is_workflow"),
            sqlite_where=text("owner_is_workflow"),
        ),
        # MoonLadderStudios/MoonMind#3883: a lease ID is unique *within* the
        # runtime that issued it. Pre-contract rows backfill ``lease_id`` from
        # ``workflow_id``, and one workflow can legitimately hold a lease on
        # two runtimes, so a global constraint would either fail the backfill
        # or force a rewrite that breaks the identity existing holders quote.
        UniqueConstraint(
            "runtime_id", "lease_id", name="uq_provider_slot_lease_lease_id"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    runtime_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # These are opaque identities from workflow/step/operation composition.
    # Preserve them exactly: a storage-only length cap must not strand a grant,
    # and hashing or truncating here would break retry and release authority.
    workflow_id: Mapped[str] = mapped_column(Text, nullable=False)
    profile_id: Mapped[str] = mapped_column(String(128), nullable=False)
    lease_id: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    owner_id: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    owner_kind: Mapped[str] = mapped_column(
        String(32), nullable=False, default="workflow", server_default=text("'workflow'")
    )
    purpose: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default="execution_direct",
        server_default=text("'execution_direct'"),
    )
    compatibility_class: Mapped[str] = mapped_column(
        String(128), nullable=False, default="execution_direct", server_default=text("'execution_direct'")
    )
    owner_is_workflow: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    step_execution_id: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    oauth_session_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    idempotency_key: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    execution_plan_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    capacity_scope_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    scope_generation: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    credential_generation: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    lease_state: Mapped[str] = mapped_column(
        String(32), nullable=False, default="held", server_default=text("'held'")
    )
    fencing_generation: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    safe_metadata_json: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    granted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    heartbeat_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    released_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class OmnigentOAuthHostBindingRecord(Base):
    """Durable, secret-free configuration for one profile-bound OAuth host."""

    __tablename__ = "omnigent_oauth_host_bindings"
    __table_args__ = (
        UniqueConstraint(
            "provider_profile_id", name="uq_omnigent_oauth_binding_profile"
        ),
        UniqueConstraint(
            "binding_ref",
            "provider_profile_id",
            name="uq_omnigent_oauth_binding_ref_profile",
        ),
    )

    binding_ref: Mapped[str] = mapped_column(String(255), primary_key=True)
    provider_profile_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("managed_agent_provider_profiles.profile_id", ondelete="CASCADE"),
        nullable=False,
    )
    endpoint_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    harness: Mapped[str] = mapped_column(String(64), nullable=False)
    credential_mount_template_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False
    )
    static_host_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    host_launch_profile_ref: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    execution_profile_ref: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    launch_policy_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    effective_launch_snapshot_json: Mapped[Optional[dict[str, Any]]] = mapped_column(
        JSON, nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.validate_credential_mount_ref()

    @reconstructor
    def _validate_loaded_credential_mount_ref(self) -> None:
        self.validate_credential_mount_ref()

    def validate_credential_mount_ref(self) -> None:
        """Validate the portable mount contract on construction and ORM load."""

        from moonmind.schemas.agent_runtime_models import CredentialMountRef

        mount_ref = CredentialMountRef.model_validate(
            self.credential_mount_template_json
        )
        if mount_ref.auth_volume_ref.provider_profile_id != self.provider_profile_id:
            raise ValueError(
                "credential_mount_template_json must belong to provider_profile_id"
            )


class OmnigentHostAuthProfileRecord(Base):
    """Singleton durable owner for safe embedded host-auth lifecycle metadata."""

    __tablename__ = "omnigent_host_auth_profiles"

    profile_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class OmnigentOAuthHostLeaseRecord(Base):
    """Durable lifecycle state for the single host consuming an OAuth profile."""

    __tablename__ = "omnigent_oauth_host_leases"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_omnigent_oauth_host_idempotency"),
        CheckConstraint(
            "status IN ('allocating','starting','ready','assigned','draining','stopped','failed')",
            name="ck_omnigent_oauth_host_lease_status",
        ),
        ForeignKeyConstraint(
            ["binding_ref", "provider_profile_id"],
            [
                "omnigent_oauth_host_bindings.binding_ref",
                "omnigent_oauth_host_bindings.provider_profile_id",
            ],
            name="fk_omnigent_oauth_host_lease_binding_profile",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "credential_generation >= 1",
            name="ck_omnigent_oauth_host_lease_generation",
        ),
        CheckConstraint(
            "host_auth_generation IS NULL OR host_auth_generation >= 1",
            name="ck_omnigent_oauth_host_lease_host_auth_generation",
        ),
        CheckConstraint(
            "expires_at > acquired_at",
            name="ck_omnigent_oauth_host_lease_expiry",
        ),
        Index(
            "ux_omnigent_oauth_host_lease_active_profile",
            "provider_profile_id",
            unique=True,
            sqlite_where=text(
                "status IN ('allocating','starting','ready','assigned','draining')"
            ),
            postgresql_where=text(
                "status IN ('allocating','starting','ready','assigned','draining')"
            ),
        ),
        Index("ix_omnigent_oauth_host_lease_profile", "provider_profile_id"),
        # Create readiness summarizes live hosts only; finished leases pile up.
        Index("ix_omnigent_oauth_host_lease_status", "status"),
        Index(
            "ux_omnigent_oauth_host_lease_static_scope",
            "static_scope_ref",
            unique=True,
            sqlite_where=text(
                "status IN ('allocating','starting','ready','assigned','draining') OR (status = 'failed' AND cleanup_completed_at IS NULL)"
            ),
            postgresql_where=text(
                "status IN ('allocating','starting','ready','assigned','draining') OR (status = 'failed' AND cleanup_completed_at IS NULL)"
            ),
        ),
        Index("ix_omnigent_oauth_host_lease_workflow", "holder_workflow_id"),
        Index("ix_omnigent_oauth_host_lease_expiry", "expires_at"),
    )

    lease_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    provider_profile_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("managed_agent_provider_profiles.profile_id", ondelete="CASCADE"),
        nullable=False,
    )
    provider_lease_id: Mapped[str] = mapped_column(String(255), nullable=False)
    static_scope_ref: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    binding_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    credential_generation: Mapped[int] = mapped_column(Integer, nullable=False)
    # Embedded host/server authentication is intentionally distinct from the
    # Provider Profile OAuth credential generation above.
    host_auth_profile_id: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )
    host_auth_generation: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    holder_workflow_id: Mapped[str] = mapped_column(String(255), nullable=False)
    agent_run_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)
    lease_purpose: Mapped[str] = mapped_column(String(64), nullable=False)
    container_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    container_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    omnigent_host_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    omnigent_session_id: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    bridge_session_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    effective_launch_snapshot_json: Mapped[Optional[dict[str, Any]]] = mapped_column(
        JSON, nullable=True
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    acquired_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    last_heartbeat_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    host_capabilities_json: Mapped[dict] = mapped_column(
        JSON, nullable=False, default=dict
    )
    host_readiness: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    disconnected_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    ready_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    assigned_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    draining_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    stopped_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    cleanup_completed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    error_code: Mapped[Optional[str]] = mapped_column(String(96), nullable=True)
    error_summary: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)

    def validate_binding_generation(
        self,
        *,
        binding: OmnigentOAuthHostBindingRecord,
        profile: ManagedAgentProviderProfile,
    ) -> None:
        """Reject a lease that does not match its binding and credential generation."""

        binding.validate_credential_mount_ref()
        from moonmind.schemas.agent_runtime_models import CredentialMountRef

        mount_ref = CredentialMountRef.model_validate(
            binding.credential_mount_template_json
        )
        mount_generation = mount_ref.auth_volume_ref.credential_generation
        if (
            binding.binding_ref != self.binding_ref
            or binding.provider_profile_id != self.provider_profile_id
            or profile.profile_id != self.provider_profile_id
        ):
            raise ValueError("host lease binding must belong to provider_profile_id")
        if (
            self.credential_generation != mount_generation
            or self.credential_generation != profile.credential_generation
        ):
            raise ValueError(
                "host lease credential_generation must match binding and profile"
            )


@event.listens_for(OmnigentOAuthHostLeaseRecord, "before_insert")
@event.listens_for(OmnigentOAuthHostLeaseRecord, "before_update")
def _validate_omnigent_oauth_host_lease_generation(
    _mapper: Any,
    connection: Any,
    target: OmnigentOAuthHostLeaseRecord,
) -> None:
    """Fail closed when a host lease carries stale credential identity."""

    binding_table = OmnigentOAuthHostBindingRecord.__table__
    profile_table = ManagedAgentProviderProfile.__table__
    binding_row = (
        connection.execute(
            select(
                binding_table.c.provider_profile_id,
                binding_table.c.credential_mount_template_json,
            ).where(binding_table.c.binding_ref == target.binding_ref)
        )
        .mappings()
        .one_or_none()
    )
    if binding_row is None:
        raise ValueError("host lease binding_ref does not exist")
    profile_generation = connection.execute(
        select(profile_table.c.credential_generation).where(
            profile_table.c.profile_id == target.provider_profile_id
        )
    ).scalar_one_or_none()
    if profile_generation is None:
        raise ValueError("host lease provider_profile_id does not exist")

    from moonmind.schemas.agent_runtime_models import CredentialMountRef

    mount_ref = CredentialMountRef.model_validate(
        binding_row["credential_mount_template_json"]
    )
    if (
        target.credential_generation != mount_ref.auth_volume_ref.credential_generation
        or target.credential_generation != profile_generation
    ):
        raise ValueError(
            "host lease credential_generation must match binding and profile"
        )


class AgentSkillSourceKind(str, enum.Enum):
    """Source provenance for a resolved skill."""

    BUILT_IN = "built_in"
    DEPLOYMENT = "deployment"
    REPO = "repo"
    LOCAL = "local"


class AgentSkillFormat(str, enum.Enum):
    """Supported payload formatting for skill content."""

    MARKDOWN = "markdown"
    BUNDLE = "bundle"


class AgentSkillDefinition(Base):
    """Current definition and content evidence for a reusable agent skill."""

    __tablename__ = "agent_skill_definitions"
    __table_args__ = (Index("ix_agent_skill_definitions_slug", "slug", unique=True),)

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    slug: Mapped[str] = mapped_column(String(255), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    author: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    format: Mapped[AgentSkillFormat] = mapped_column(
        Enum(
            AgentSkillFormat,
            name="agentskillformat",
            native_enum=True,
            validate_strings=True,
            values_callable=_enum_values,
        ),
        nullable=False,
        default=AgentSkillFormat.MARKDOWN,
    )
    artifact_ref: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    content_digest: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


def _default_container_job_auxiliary_outcome() -> dict[str, str]:
    from moonmind.schemas.container_job_models import AuxiliaryOutcomeState

    return {"state": AuxiliaryOutcomeState.NOT_ATTEMPTED.value}


class ContainerJobRecord(Base):
    """API-owned durable container-job identity and compact observations."""

    __tablename__ = "container_jobs"
    __table_args__ = (
        UniqueConstraint(
            "owner_type",
            "owner_id",
            "idempotency_key",
            name="uq_container_jobs_owner_idempotency",
        ),
        Index(
            "ix_container_jobs_owner_created", "owner_type", "owner_id", "created_at"
        ),
    )

    job_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    contract_version: Mapped[str] = mapped_column(
        String(16), nullable=False, default="v1"
    )
    owner_id: Mapped[str] = mapped_column(String(255), nullable=False)
    owner_type: Mapped[str] = mapped_column(String(32), nullable=False)
    # Granted only by the guarded converter for this retained job. Machine
    # callers still use the original owner and session/source restrictions.
    operator_access_granted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)
    source_json: Mapped[dict[str, Any]] = mapped_column(
        mutable_json_dict(), nullable=False
    )
    request_json: Mapped[dict[str, Any]] = mapped_column(
        mutable_json_dict(), nullable=False
    )
    # Trusted admission and original deadline, independent of session ownership.
    # NULL retained jobs require canonical-source recovery before new actions.
    assessment_scope_json: Mapped[dict[str, Any] | None] = mapped_column(
        mutable_json_dict(), nullable=True
    )
    # Readable review captured once with the reservation, never reconstructed
    # from a later edited canonical execution. Scope above remains authority.
    assessment_review_json: Mapped[dict[str, Any] | None] = mapped_column(
        mutable_json_dict(), nullable=True
    )
    assessment_deadline_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="queued")
    backend_kind: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    backend_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    image_observation_json: Mapped[Optional[dict[str, Any]]] = mapped_column(
        mutable_json_dict(), nullable=True
    )
    authorization_observation_json: Mapped[Optional[dict[str, Any]]] = mapped_column(
        mutable_json_dict(), nullable=True
    )
    # Compact generic GPU resource observation. NULL for every CPU-only job
    # (MoonLadderStudios/MoonMind#3779).
    gpu_observation_json: Mapped[Optional[dict[str, Any]]] = mapped_column(
        mutable_json_dict(), nullable=True
    )
    terminal_outcome_json: Mapped[Optional[dict[str, Any]]] = mapped_column(
        mutable_json_dict(), nullable=True
    )
    publication_outcome_json: Mapped[dict[str, Any]] = mapped_column(
        mutable_json_dict(),
        nullable=False,
        default=_default_container_job_auxiliary_outcome,
    )
    cleanup_outcome_json: Mapped[dict[str, Any]] = mapped_column(
        mutable_json_dict(),
        nullable=False,
        default=_default_container_job_auxiliary_outcome,
    )
    logs_ref: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    artifacts_ref: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    # Durable observability-event journal ref (terminal live-log fallback) and
    # compact non-sensitive execution observations (MoonLadderStudios/MoonMind#3258).
    events_ref: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    workspace_probe: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    started_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    completed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    duration_seconds: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    cancel_idempotency_key: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


# ---------------------------------------------------------------------------
# Generic Omnigent execution plan and runtime binding persistence
# Source: docs/Omnigent/OmnigentHarnessPlatformDesign.md §§16-17
# Plan is secret-free, digest-addressed, persisted before provider leases.
# Runtime binding is fenced, staged, acquired-generations + exact-host
# attestation, immutable core after commitment.
# ---------------------------------------------------------------------------


class OmnigentExecutionPlanRecord(Base):
    """Durable, immutable, secret-free execution plan envelope.

    The planRef is digest-addressed from canonical payload bytes; retries
    load the same plan via planRef. No workflow input may author
    executionRealizerRef – it is trusted planner selection only.
    """

    __tablename__ = "omnigent_execution_plans"
    catalog_pins = {
        "ix_omnigent_plan_catalog": literal_column(
            "(CAST(payload_json ->> 'harnessCatalogRef' AS TEXT))"
        )
    }
    __table_args__ = (
        Index("ix_omnigent_execution_plans_created", "created_at"),
        Index("ix_omnigent_execution_plans_harness", "harness_id"),
        *(Index(name, expr) for name, expr in catalog_pins.items()),
    )

    plan_ref: Mapped[str] = mapped_column(String(255), primary_key=True)
    schema_version: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    agent_profile_snapshot_ref: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    credential_binding_set_ref: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    harness_id: Mapped[str] = mapped_column(String(64), nullable=False)
    harness_implementation_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    host_class_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    launch_policy_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    execution_realizer_ref: Mapped[str] = mapped_column(String(64), nullable=False)
    support_combination_key: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    created_by: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)


class OmnigentRuntimeBindingRecord(Base):
    """Fenced runtime binding aggregate (staged).

    Immutable core: planRef, provider profile selections, acquired
    generations, materializer selections. Mutable lifecycle is stored via
    control-plane aggregates; this record snapshots the latest fenced state
    plus digests for terminal evidence.
    """

    __tablename__ = "omnigent_runtime_bindings"
    __table_args__ = (
        UniqueConstraint(
            "execution_plan_ref",
            "execution_scope_ref",
            name="uq_omnigent_runtime_binding_plan_scope",
        ),
        Index("ix_omnigent_runtime_bindings_plan", "execution_plan_ref"),
        Index("ix_omnigent_runtime_bindings_host", "omnigent_host_id"),
        Index("ix_omnigent_runtime_bindings_session", "omnigent_session_id"),
    )

    runtime_binding_ref: Mapped[str] = mapped_column(String(255), primary_key=True)
    binding_id: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    latest_snapshot_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    execution_plan_ref: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("omnigent_execution_plans.plan_ref", ondelete="CASCADE"),
        nullable=False,
    )
    execution_scope_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    fencing_generation: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    state: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="credentials_acquired",
        server_default=text("'credentials_acquired'"),
    )
    failure_code: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    terminal_result_json: Mapped[Optional[dict[str, Any]]] = mapped_column(
        JSON, nullable=True
    )
    phase_results_json: Mapped[Optional[dict[str, Any]]] = mapped_column(
        JSON, nullable=True
    )
    heartbeat_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    provider_leases_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    host_binding_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    host_lease_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    host_lease_generation: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    omnigent_host_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    runner_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    session_id: Mapped[Optional[str]] = mapped_column(
        "omnigent_session_id", String(255), nullable=True
    )
    chat_binding_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    credential_runtime_handles_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    # Acquired repository issuance evidence (compact refs/digests only, never
    # raw credential material). Persisted alongside provider leases so host
    # attestation, session binding, and lease reconciliation preserve it
    # atomically instead of dropping it from the recreated binding digest.
    repository_issuance_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    attestation_refs_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    cleanup_authority_refs_json: Mapped[list[Any]] = mapped_column(
        JSON, nullable=False, default=list
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class OmnigentHostBindingRecordV2(Base):
    """Generic host binding (post-OAuth): supports any HostClass + harness."""

    __tablename__ = "omnigent_host_bindings_v2"
    __table_args__ = (
        UniqueConstraint("binding_id", name="uq_omnigent_host_binding_v2_id"),
        Index("ix_omnigent_host_bindings_v2_class", "host_class_ref"),
        Index("ix_omnigent_host_bindings_v2_harness", "harness_id"),
    )

    binding_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    host_class_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    launch_policy_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    harness_id: Mapped[str] = mapped_column(String(64), nullable=False)
    harness_implementation_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    execution_plan_ref: Mapped[Optional[str]] = mapped_column(
        String(255),
        ForeignKey("omnigent_execution_plans.plan_ref", ondelete="SET NULL"),
        nullable=True,
    )
    provider_profile_refs_json: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class OmnigentHostLeaseRecordV2(Base):
    """Generic host lease (on-demand or static-connected) with fencing."""

    __tablename__ = "omnigent_host_leases_v2"
    __table_args__ = (
        Index("ix_omnigent_host_leases_v2_binding", "binding_id"),
        Index("ix_omnigent_host_leases_v2_host", "omnigent_host_id"),
        Index("ix_omnigent_host_leases_v2_status", "status"),
    )

    lease_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    binding_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("omnigent_host_bindings_v2.binding_id", ondelete="CASCADE"),
        nullable=False,
    )
    host_class_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    runtime_binding_id: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    generation: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="allocating"
    )
    omnigent_host_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    host_lease_generation: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1
    )
    cleanup_handle_json: Mapped[Optional[dict[str, Any]]] = mapped_column(
        JSON, nullable=True
    )
    heartbeat_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class OmnigentCredentialRuntimeRecord(Base):
    """Durable credential materialization evidence (secret-free)."""

    __tablename__ = "omnigent_credential_runtimes"
    __table_args__ = (
        Index("ix_omnigent_credential_runtimes_profile", "provider_profile_ref"),
        Index("ix_omnigent_credential_runtimes_materializer", "materializer_ref"),
    )

    credential_runtime_ref: Mapped[str] = mapped_column(String(255), primary_key=True)
    provider_profile_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    provider_lease_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    credential_generation: Mapped[int] = mapped_column(Integer, nullable=False)
    materializer_ref: Mapped[str] = mapped_column(String(64), nullable=False)
    target_path: Mapped[str] = mapped_column(String(512), nullable=False)
    access_mode: Mapped[str] = mapped_column(String(32), nullable=False)
    cleanup_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    attestation_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    attachments_json: Mapped[list[Any]] = mapped_column(
        JSON, nullable=False, default=list
    )
    cleanup_state: Mapped[str] = mapped_column(
        String(32), nullable=False, default="active"
    )
    cleanup_evidence_json: Mapped[Optional[dict[str, Any]]] = mapped_column(
        JSON, nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class OmnigentCredentialBindingSetRecord(Base):
    """Versioned credential-binding sets (immutable per version)."""

    __tablename__ = "omnigent_credential_binding_sets"
    __table_args__ = (
        UniqueConstraint(
            "binding_set_id", "version", name="uq_omnigent_binding_set_version"
        ),
        Index("ix_omnigent_binding_sets_id", "binding_set_id"),
    )

    binding_set_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    digest: Mapped[str] = mapped_column(String(80), nullable=False)
    canonical_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    ref: Mapped[str] = mapped_column(String(512), nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class OmnigentCatalogPruneCursor(Base):
    """Last observation examined in an unfinished endpoint sweep."""

    __tablename__ = "omnigent_catalog_prune_cursors"

    endpoint_ref: Mapped[str] = mapped_column(String(128), primary_key=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # The last examined observation may have been deleted in the same commit.
    catalog_ref: Mapped[str] = mapped_column(String(255))


class OmnigentHarnessCatalogSnapshotRecord(Base):
    """Immutable projection of one authenticated Omnigent inventory sync."""

    __tablename__ = "omnigent_harness_catalog_snapshots"
    __table_args__ = (
        Index(
            "ix_omnigent_catalog_endpoint_observed",
            "endpoint_ref",
            "observed_at",
            "catalog_ref",
        ),
    )

    catalog_ref: Mapped[str] = mapped_column(String(255), primary_key=True)
    endpoint_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    omnigent_version: Mapped[str] = mapped_column(String(64), nullable=False)
    omnigent_build_digest: Mapped[str] = mapped_column(String(71), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    source_digest: Mapped[str] = mapped_column(String(71), nullable=False)
    snapshot_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    diagnostics_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class OmnigentHarnessTrustRecord(Base):
    """Trust classification bound to an exact implementation reference."""

    __tablename__ = "omnigent_harness_trust_records"
    __table_args__ = (
        Index("ix_omnigent_trust_harness", "harness_id"),
        Index("ix_omnigent_trust_catalog", "catalog_ref"),
    )

    implementation_ref: Mapped[str] = mapped_column(String(255), primary_key=True)
    harness_id: Mapped[str] = mapped_column(String(128), nullable=False)
    catalog_ref: Mapped[str] = mapped_column(
        String(255),
        ForeignKey(
            "omnigent_harness_catalog_snapshots.catalog_ref", ondelete="RESTRICT"
        ),
        nullable=False,
    )
    trust_state: Mapped[str] = mapped_column(String(32), nullable=False)
    reason_code: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    plugin_load_error_json: Mapped[Optional[dict[str, Any]]] = mapped_column(
        JSON, nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class OmnigentExecutionPlanUsageRecord(Base):
    """Retry-stable binding from execution identity to its first plan."""

    __tablename__ = "omnigent_execution_plan_usages"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_omnigent_plan_usage_idempotency"),
        UniqueConstraint(
            "workflow_id",
            "step_execution_id",
            "idempotency_key",
            name="uq_omnigent_plan_usage_execution",
        ),
        Index("ix_omnigent_plan_usage_plan", "plan_ref"),
    )

    usage_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    workflow_id: Mapped[str] = mapped_column(String(255), nullable=False)
    step_execution_id: Mapped[str] = mapped_column(String(255), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)
    plan_ref: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("omnigent_execution_plans.plan_ref", ondelete="RESTRICT"),
        nullable=False,
    )
    request_digest: Mapped[str] = mapped_column(String(71), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class MergeAutomationReviewRequestRecord(Base):
    """Durable side-effect ledger for one automated-review request.

    GitHub comment creation carries no idempotency key of its own, so a lost
    response after a successful POST would otherwise look like "never posted".
    This ledger binds one logical request identity (parent workflow + repository
    + PR + head SHA + provider) to at most one posted comment, and records the
    instant the request attempt started so a retry can reconcile against
    comments created by the configured identity after that instant instead of
    posting a second request.
    """

    __tablename__ = "merge_automation_review_requests"
    # ``request_key`` is the primary key: the deterministic identity of one
    # automated review request. A separate unique constraint on it would only
    # add a duplicate index.
    __table_args__ = (
        Index(
            "ix_merge_automation_review_requests_pr",
            "repository",
            "pr_number",
        ),
        Index(
            "ix_merge_automation_review_requests_parent",
            "parent_workflow_id",
        ),
    )

    request_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    parent_workflow_id: Mapped[str] = mapped_column(String(255), nullable=False)
    repository: Mapped[str] = mapped_column(String(255), nullable=False)
    pr_number: Mapped[int] = mapped_column(Integer, nullable=False)
    head_sha: Mapped[str] = mapped_column(String(64), nullable=False)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    command: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="pending", server_default="pending"
    )
    request_comment_id: Mapped[Optional[int]] = mapped_column(
        BigInteger, nullable=True
    )
    request_comment_url: Mapped[Optional[str]] = mapped_column(
        String(1024), nullable=True
    )
    actor: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    reconciled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    failure_reason: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    attempt_started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    requested_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


# ---------------------------------------------------------------------------
# Repository connections and transactional routes (#4005).
#
# Single writable authority for scoped RepositoryConnections, many-to-many
# assignments, and per-scope route defaults.  Deployment JSON files are
# versioned read-only snapshots published from these rows (or classified
# legacy input); they are never an independently editable fallback policy.
# ---------------------------------------------------------------------------


class RepositoryConnectionRecord(Base):
    """Durable scoped connection (metadata only; no secret bodies).

    ``connection_id`` is the stable ``RepositoryConnection.id``.  Credential
    configuration is stored as metadata (SecretRef provider/key or App
    refs); raw PAT values live only in Managed Secrets / trusted delivery.
    ``tombstone`` marks a deleted identifier so ID reuse cannot adopt old
    bindings.  ``policy_revision`` is compared on edits (optimistic
    concurrency); ``credential_revision`` advances only on rotation.
    """

    __tablename__ = "repository_connection_records"
    __table_args__ = (
        Index("ix_repository_connections_owner", "owner_ref"),
        Index("ix_repository_connections_scope", "scope_type", "scope_ref"),
        Index("ix_repository_connections_lifecycle", "lifecycle"),
        Index(
            "uq_repository_connections_github_owner",
            "owner_ref", "endpoint_normalized", "github_owner", unique=True,
        ),
    )

    connection_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    display_name: Mapped[str] = mapped_column(String(255), nullable=False)
    provider: Mapped[str] = mapped_column(String(16), nullable=False)
    hosting_service: Mapped[str] = mapped_column(String(32), nullable=False)
    endpoint_normalized: Mapped[str] = mapped_column(String(1024), nullable=False)
    github_owner: Mapped[Optional[str]] = mapped_column(String(39), nullable=True)
    endpoint_ref: Mapped[str] = mapped_column(String(1024), nullable=False)
    trust_bundle_ref: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    allowed_operations: Mapped[list[str]] = mapped_column(
        mutable_json_list(), nullable=False, default=list
    )
    client_policy: Mapped[dict[str, Any]] = mapped_column(
        mutable_json_dict(), nullable=False, default=dict
    )
    credential_config: Mapped[dict[str, Any]] = mapped_column(
        mutable_json_dict(), nullable=False, default=dict
    )
    projection_policy: Mapped[Optional[dict[str, Any]]] = mapped_column(
        mutable_json_dict(), nullable=True, default=None
    )
    merge_coordinator_policy: Mapped[Optional[dict[str, Any]]] = mapped_column(
        mutable_json_dict(), nullable=True, default=None
    )
    lifecycle: Mapped[str] = mapped_column(
        String(16), nullable=False, default="active", server_default="active"
    )
    policy_revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    credential_revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    owner_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    scope_type: Mapped[str] = mapped_column(String(16), nullable=False)
    scope_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    allowed_principal_refs: Mapped[list[str]] = mapped_column(
        mutable_json_list(), nullable=False, default=list
    )
    tombstone: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class RepositoryConnectionAssignment(Base):
    """Many-to-many scoped grant: one row per (connection, repository)."""

    __tablename__ = "repository_connection_assignments"
    __table_args__ = (
        UniqueConstraint(
            "connection_id",
            "endpoint_normalized",
            "repo_key",
            name="uq_repo_assignment_connection_repo",
        ),
        Index("ix_repo_assignment_repo", "endpoint_normalized", "repo_key"),
        Index("ix_repo_assignment_connection", "connection_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    connection_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("repository_connection_records.connection_id", ondelete="CASCADE"),
        nullable=False,
    )
    endpoint_normalized: Mapped[str] = mapped_column(String(1024), nullable=False)
    repo_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    provider_repo_id: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    canonical_remote: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    display_name: Mapped[str] = mapped_column(String(2000), nullable=False)
    revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    verified: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class RepositoryRouteDefault(Base):
    """At most one default per (scope, repository, capability bundle).

    ``scope_ref`` is NULL for system scope, and NULLs compare distinct under
    both SQLite and Postgres unique indexes, so the uniqueness key uses the
    non-null ``scope_key`` (``"system"`` or ``"workspace:<ref>"``) instead of
    the raw nullable ``scope_ref``.  ``scope_type``/``scope_ref`` remain as
    readable data columns.  ``capability_bundle`` is the sorted, comma-joined
    operation bundle so one role cannot split reads and writes across
    different credentials.
    """

    __tablename__ = "repository_route_defaults"
    __table_args__ = (
        UniqueConstraint(
            "scope_key",
            "endpoint_normalized",
            "repo_key",
            "capability_bundle",
            name="uq_repo_route_default",
        ),
        Index("ix_repo_route_default_repo", "endpoint_normalized", "repo_key"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    scope_type: Mapped[str] = mapped_column(String(16), nullable=False)
    scope_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    scope_key: Mapped[str] = mapped_column(String(300), nullable=False)
    endpoint_normalized: Mapped[str] = mapped_column(String(1024), nullable=False)
    repo_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    capability_bundle: Mapped[str] = mapped_column(String(1024), nullable=False)
    connection_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("repository_connection_records.connection_id", ondelete="RESTRICT"),
        nullable=False,
    )
    policy_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    request_id: Mapped[str] = mapped_column(String(256), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class RepositoryConnectionAuditEvent(Base):
    """Append-only metadata-only audit for connection/assignment/default changes."""

    __tablename__ = "repository_connection_audit_events"
    __table_args__ = (
        UniqueConstraint(
            "owner_id", "request_id", "action", name="uq_repo_audit_request_action"
        ),
        Index("ix_repo_audit_connection", "connection_id"),
        Index("ix_repo_audit_created", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    owner_id: Mapped[str] = _owner_id_column()
    request_id: Mapped[str] = mapped_column(String(256), nullable=False)
    actor_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    connection_id: Mapped[str] = mapped_column(String(255), nullable=False)
    scope_type: Mapped[str] = mapped_column(String(16), nullable=False)
    scope_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    policy_revision: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    detail_json: Mapped[dict[str, Any]] = mapped_column(
        mutable_json_dict(), nullable=False, default=dict
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class OmnigentAccountIdentity(Base):
    """A MoonMind owner for one upstream account incarnation; no role cache."""

    __tablename__ = "omnigent_account_identities"
    __table_args__ = (
        Index(
            "uq_omnigent_account_active_incarnation",
            "upstream_id", "upstream_created_at", unique=True,
            postgresql_where=text("retired_at IS NULL"),
            sqlite_where=text("retired_at IS NULL"),
        ),
    )

    owner_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    upstream_id: Mapped[str] = mapped_column(String(255), nullable=False)
    upstream_created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    removal_pending_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OmnigentOwnerAdoption(Base):
    """Singleton receipt serializing adoption of the account-free owner."""

    __tablename__ = "omnigent_owner_adoption"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    adopter_owner_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("omnigent_account_identities.owner_id")
    )
    adopted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (CheckConstraint("id = 1", name="ck_omnigent_adoption_singleton"),)

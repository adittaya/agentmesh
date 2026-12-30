"""SQLAlchemy models for the AI management system.

Every table is project-scoped, matching the rest of AgentMesh. JSON payloads
are stored as ``Text`` (the project has no JSON column convention). Secrets
are always Fernet ciphertext produced by ``app.security.encrypt_secret``; the
plaintext key is never persisted.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.models import DEFAULT_PROJECT_ID, new_uuid, utcnow


class AIProviderConfig(Base):
    """Per-project, administrator-editable settings for a built-in provider."""

    __tablename__ = "ai_provider_configs"
    __table_args__ = (
        UniqueConstraint("project_id", "provider_key", name="uq_ai_provider_project_key"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID
    )
    provider_key: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Blank means "use the registry default". Admins can point a provider at a
    # compatible gateway without changing code.
    base_url: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    discovery_url: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    config_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class AIProviderCredential(Base):
    """An encrypted API key belonging to exactly one AI provider."""

    __tablename__ = "ai_provider_credentials"
    __table_args__ = (
        UniqueConstraint(
            "project_id", "provider_key", "key_fingerprint", name="uq_ai_credential_fingerprint"
        ),
        # Covers project-scoped credential rotation lookups (project_id leading).
        Index("ix_ai_credential_rotation", "project_id", "provider_key", "enabled", "status"),
        # Partial index matching the Supabase migration; only rows attributed
        # to a provider project need this lookup.
        Index(
            "ix_ai_credential_provider_project",
            "provider_project_id",
            postgresql_where=text("provider_project_id IS NOT NULL"),
            sqlite_where=text("provider_project_id IS NOT NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID
    )
    provider_key: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    label: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    key_fingerprint: Mapped[str] = mapped_column(String(16), nullable=False)
    secret_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    # The provider project this API key belongs to (e.g. Google AI Studio
    # project, OpenAI organization, Anthropic workspace). Nullable for
    # backward compatibility: existing keys without this value continue to
    # work but are not matched by active-project filtering.
    provider_project_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Health state: healthy | rate_limited | quota_exhausted | degraded | invalid.
    # "disabled" is expressed through the enabled flag, not this column.
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="healthy", index=True)
    cooldown_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Why the key is currently held out of rotation (rpm/tpm/daily/monthly/
    # credits/invalid/...). Empty when the key is healthy.
    unavailable_reason: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    # When a quota is expected to replenish (daily/monthly), if known.
    quota_reset_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    success_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failure_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Every execution attempt billed to this key, for per-key usage accounting.
    request_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class AICustomProvider(Base):
    """An administrator-defined provider that is not part of the built-in registry.

    Custom providers are stored per project and behave exactly like registry
    entries at execution time: they carry their own base URL, discovery path,
    auth header, protocol adapter and supported operations. Nothing about a
    custom provider is hardcoded — the administrator supplies every field.
    """

    __tablename__ = "ai_custom_providers"
    __table_args__ = (
        UniqueConstraint("project_id", "provider_key", name="uq_ai_custom_provider_key"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID
    )
    provider_key: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    adapter: Mapped[str] = mapped_column(String(30), nullable=False, default="openai_compatible")
    base_url: Mapped[str] = mapped_column(String(500), nullable=False)
    models_path: Mapped[str] = mapped_column(String(200), nullable=False, default="/models")
    auth_header: Mapped[str] = mapped_column(String(80), nullable=False, default="Authorization")
    auth_scheme: Mapped[str] = mapped_column(String(30), nullable=False, default="Bearer")
    extra_headers_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    operations_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    default_capabilities_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    streaming: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class AIModel(Base):
    """One physically available model from one provider.

    ``capabilities_json`` holds canonical capability keys such as
    ``text.chat``; ``metadata_json`` keeps the raw provider metadata so the
    classifier and the catalog can be re-evaluated later. ``variants_json``
    holds the model's own named varieties (reasoning effort levels, thinking
    modes, or any provider-specific names) exactly as they were captured.
    """

    __tablename__ = "ai_models"
    __table_args__ = (
        UniqueConstraint(
            "project_id", "provider_key", "provider_model_id", name="uq_ai_model_provider_id"
        ),
        Index("ix_ai_model_catalog", "project_id", "provider_key", "enabled"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID
    )
    provider_key: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    provider_model_id: Mapped[str] = mapped_column(String(255), nullable=False)
    display_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    capabilities_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    capability_overrides_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    # Four-state detection with evidence: {capability_key: {state, evidence[]}}.
    # Only non-unknown capabilities appear; absence means unknown, never
    # unsupported. Evidence records carry source/method/confidence/observed_at.
    capability_states_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    metadata_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    variants_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    # Input and output modalities are stored separately on purpose: image
    # input (understanding) must never imply image editing or generation.
    input_modalities_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    output_modalities_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    # Normalized per-model API operations: [{type, method, path, streaming}].
    endpoints_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    # Discovered reasoning configuration: {supported, mode, efforts, types,
    # default_effort, mandatory, budget_min, budget_max, budget_default,
    # param_names}. Built from provider metadata only — never invented.
    reasoning_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    # Provider-declared request parameters, preserving unknown/future fields:
    # [{name, type, allowed, required, default, description}].
    parameters_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    context_window: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Provider-advertised model-level RPM/RPD (per account/key), captured from
    # the provider's model catalog/API or entered from its console. These are
    # rotation hints only: they prefer keys with remaining budget and never
    # cause AgentMesh to reject a request on its own.
    rpm_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rpd_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Provider-advertised input tokens-per-minute hint (per project), used as
    # the advisory TPM budget when no per-(credential, model) row sets one.
    tpm_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Family grouping for catalog/routing variants: the model id without any
    # provider suffix (e.g. "google/gemini-helium" for "...:batch"). Suffixed
    # siblings are provider-listed catalog/routing/serving variants.
    family: Mapped[str] = mapped_column(String(255), nullable=False, default="", index=True)
    routing_suffix: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    input_cost_per_million: Mapped[float | None] = mapped_column(Float, nullable=True)
    output_cost_per_million: Mapped[float | None] = mapped_column(Float, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    source: Mapped[str] = mapped_column(String(20), nullable=False, default="discovered")
    discovered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class AICredentialModelQuota(Base):
    """Per-(API key, model) RPM/RPD limits and live usage windows.

    This is the quota architecture's centre of gravity. A quota belongs to the
    **credential + model** pair — not the key alone, not the profile, not the
    model catalog. The API key is just the credential used to reach the
    provider; the provider may impose different limits per model, and the same
    model under a different account (key) has entirely different limits.

    Rows are opt-in: a (credential, model) pair with no row — or a NULL limit —
    is unlimited on that dimension, so the platform never imposes quotas the
    administrator did not configure. Usage counters are shared globally for a
    (credential, model) pair across every profile that references it, which is
    why duplicating a profile can never multiply the available provider quota.

    Windows: RPM uses a fixed 60-second window anchored at ``rpm_window_start``;
    RPD uses a rolling 24-hour window anchored at ``rpd_window_start``.
    """

    __tablename__ = "ai_credential_model_quotas"
    __table_args__ = (
        UniqueConstraint("credential_id", "model_id", name="uq_ai_credential_model_quota"),
        Index("ix_ai_quota_provider", "project_id", "provider_key"),
        # Composite index for the hot quota lookup path: (credential, model, enabled)
        # supports the get_quota() query that filters on all three columns.
        Index("ix_ai_quota_lookup", "credential_id", "model_id", "enabled"),
        Index(
            "ix_ai_quota_scope",
            "project_id",
            "provider_key",
            "model_id",
            "quota_scope",
        ),
        # Gateway quotaRowsForModel() fetches by model_id; enabled/project_id
        # are filtered as part of the same lookup.
        Index("ix_ai_quota_model_enabled_project", "model_id", "enabled", "project_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID
    )
    # Denormalized from the credential for efficient provider-scoped queries.
    provider_key: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    credential_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("ai_provider_credentials.id", ondelete="CASCADE"),
        nullable=False,
    )
    model_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("ai_models.id", ondelete="CASCADE"), nullable=False
    )
    # NULL = unlimited / unknown on that dimension.
    rpm_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rpd_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tpm_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    concurrency_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Quota mode: manual | automatic | adaptive
    quota_mode: Mapped[str] = mapped_column(String(20), nullable=False, default="manual")
    # Scope at which the provider enforces this quota:
    # key | project | organization | model | account
    quota_scope: Mapped[str] = mapped_column(String(20), nullable=False, default="key")
    # Live usage within the current windows.
    rpm_usage: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rpd_usage: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tpm_usage: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tpm_reserved: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    active_concurrency: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rpm_window_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rpd_window_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    tpm_window_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Adaptive rate limit observed by backoff/recovery when quota is unknown.
    adaptive_rpm_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    adaptive_tpm_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Last trustworthy values parsed from provider rate-limit headers.
    header_limits_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    # Advisory rows track usage against provider-advertised model-level RPM/RPD
    # hints. They never reject a request; only configured (advisory=False) rows
    # enforce a local ceiling.
    advisory: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class AIDiscoveryRun(Base):
    """One scanner run against one provider: status, counts, stage report.

    Runs are recorded for every full scan, incremental sync, single-model
    refresh and manual rescan so administrators can see what happened, when,
    and why something failed — without the scanner ever writing model data
    outside the sync stage.
    """

    __tablename__ = "ai_discovery_runs"
    __table_args__ = (
        Index("ix_ai_discovery_run_provider", "project_id", "provider_key", "started_at"),
        Index("ix_ai_discovery_run_started", "started_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID
    )
    provider_key: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    # full | incremental | refresh | scheduled
    mode: Mapped[str] = mapped_column(String(20), nullable=False, default="full")
    # running | success | partial | failed
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="running", index=True)
    credential_label: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    models_found: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    models_added: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    models_updated: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    models_unchanged: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    errors_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    # Per-stage report: discovery / enrichment / normalization / verification /
    # synchronization, each with counts and notes.
    stages_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AICapabilityDefinition(Base):
    """A custom capability definition registered by an administrator or a
    custom provider.

    Definitions are merged into the in-memory registry at startup, so a newly
    introduced capability works everywhere (classification, catalog, filters)
    without any change to the model database schema.
    """

    __tablename__ = "ai_capability_definitions"
    __table_args__ = (
        UniqueConstraint("project_id", "capability_key", name="uq_ai_capability_project_key"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID
    )
    capability_key: Mapped[str] = mapped_column(String(120), nullable=False)
    category: Mapped[str] = mapped_column(String(40), nullable=False, default="advanced")
    label: Mapped[str] = mapped_column(String(160), nullable=False, default="")
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # Empty for administrator registrations; set when a custom provider
    # contributed the definition.
    source_provider: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )


class MCPInstance(Base):
    """A provider-based or universal MCP instance exposed to agents."""

    __tablename__ = "ai_mcp_instances"
    __table_args__ = (UniqueConstraint("project_id", "slug", name="uq_ai_instance_project_slug"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID
    )
    slug: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    instance_type: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    # Set only for provider instances. This is the hard isolation boundary.
    provider_key: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    # Universal instances list every provider they may route to.
    provider_keys_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    routing_policy: Mapped[str] = mapped_column(String(30), nullable=False, default="priority")
    round_robin_cursor: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    config_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    health_status: Mapped[str] = mapped_column(String(20), nullable=False, default="unknown")
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class MCPInstanceModel(Base):
    """An enabled/assigned model implementation inside one MCP instance."""

    __tablename__ = "ai_mcp_instance_models"
    __table_args__ = (UniqueConstraint("instance_id", "model_id", name="uq_ai_instance_model"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID, index=True
    )
    instance_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("ai_mcp_instances.id", ondelete="CASCADE"), nullable=False
    )
    model_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("ai_models.id", ondelete="CASCADE"), nullable=False, index=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    alias: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    required_capabilities_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )


class AIModelProfile(Base):
    """A reusable, named model configuration under one provider connection.

    A profile is the unit the administrator actually thinks in: "Main GPT on the
    Production account". It binds a discovered (or manually registered) model to
    *how* it should be served — which credential (a specific key, or automatic
    selection across the provider's pool), an optional model variant, an optional
    base URL override, and a routing priority. Profiles are independent of any
    single MCP endpoint, so one provider can host many profiles and endpoints can
    reuse them. Secrets are never stored here; a profile only references an
    existing credential by id.
    """

    __tablename__ = "ai_model_profiles"
    __table_args__ = (
        UniqueConstraint("project_id", "slug", name="uq_ai_profile_project_slug"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID
    )
    # Nullable so the permanent "Default" profile can exist before it is
    # configured: an administrator creates/uses it, then picks a provider and
    # model inside it. Routing skips profiles whose model cannot be resolved,
    # so an unconfigured profile is inert until completed.
    provider_key: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    slug: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    model_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("ai_models.id", ondelete="CASCADE"), nullable=True, index=True
    )
    source_profile_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("ai_model_profiles.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # Null credential means "pick automatically" from the provider's pool.
    credential_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("ai_provider_credentials.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    credential_rotation: Mapped[str] = mapped_column(String(30), nullable=False, default="round_robin")
    variant: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    # What this profile is for. Drives which models are suggested during the
    # guided setup and how the catalog groups it. One of USE_CASES keys.
    use_case: Mapped[str] = mapped_column(String(40), nullable=False, default="general")
    # "flexible" lets the system adapt to the model's native context window;
    # "custom" pins context_window below to an administrator-chosen limit.
    context_mode: Mapped[str] = mapped_column(String(20), nullable=False, default="flexible")
    context_window: Mapped[int | None] = mapped_column(Integer, nullable=True)
    base_url_override: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    config_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class AIProfileToken(Base):
    """A platform bearer token bound to exactly one model profile.

    Clients use this token with ``Authorization: Bearer <token>`` on the
    OpenAI-compatible ``/v1`` gateway (and ``/v1/bridge/{profile provider}``).
    Unlike a general control-plane API key, it grants only ``ai_gateway`` access
    restricted to its profile's provider and model. Only the SHA-256 hash is
    stored, so the plaintext is shown once at creation and can never be
    recovered; deleting the row immediately invalidates the token.
    """

    __tablename__ = "ai_profile_tokens"
    __table_args__ = (
        Index("ix_ai_profile_token_profile", "project_id", "profile_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID
    )
    profile_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("ai_model_profiles.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    prefix: Mapped[str] = mapped_column(String(24), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MCPInstanceProfile(Base):
    """Links an MCP endpoint to a model profile it exposes.

    Provider-based endpoints reference profiles from a single provider; universal
    endpoints reference profiles across several. The link can override the
    profile's priority or attach a local alias without touching the profile.
    """

    __tablename__ = "ai_instance_profiles"
    __table_args__ = (
        UniqueConstraint("instance_id", "profile_id", name="uq_ai_instance_profile"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID, index=True
    )
    instance_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("ai_mcp_instances.id", ondelete="CASCADE"), nullable=False
    )
    profile_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("ai_model_profiles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    alias: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )


class UniversalAlias(Base):
    """A stable logical model id, independent of physical provider model ids."""

    __tablename__ = "ai_universal_aliases"
    __table_args__ = (UniqueConstraint("project_id", "alias", name="uq_ai_universal_alias"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID
    )
    alias: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class UniversalAliasImplementation(Base):
    """A physical model implementation behind a universal alias.

    An implementation can be disabled without deleting its mapping, and its
    priority controls routing order.
    """

    __tablename__ = "ai_universal_implementations"
    __table_args__ = (
        UniqueConstraint("alias_id", "model_id", name="uq_ai_alias_implementation"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID, index=True
    )
    alias_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("ai_universal_aliases.id", ondelete="CASCADE"),
        nullable=False,
    )
    model_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("ai_models.id", ondelete="CASCADE"), nullable=False, index=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    required_capabilities_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )


class AIUsageRecord(Base):
    """One model execution attempt, for analytics, latency and health."""

    __tablename__ = "ai_usage_records"
    __table_args__ = (
        Index("ix_ai_usage_project_created", "project_id", "created_at"),
        # Supports SQL AVG(latency_ms) grouping in routing._latency_by_model().
        Index("ix_ai_usage_project_model_latency", "project_id", "model_id", "latency_ms"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID
    )
    instance_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    provider_key: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    credential_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    model_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    requested_model: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    operation: Mapped[str] = mapped_column(String(30), nullable=False)
    capability: Mapped[str] = mapped_column(String(60), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="success", index=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, index=True
    )


class AIErrorLog(Base):
    """A deduplicated operational error record for health diagnostics."""

    __tablename__ = "ai_error_logs"
    __table_args__ = (
        Index("ix_ai_error_project_created", "project_id", "created_at"),
        Index("ix_ai_error_project_updated", "project_id", "updated_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID
    )
    instance_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    provider_key: Mapped[str] = mapped_column(String(40), nullable=False, default="", index=True)
    credential_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    model_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    stage: Mapped[str] = mapped_column(String(30), nullable=False, default="execution")
    code: Mapped[str] = mapped_column(String(80), nullable=False, default="unknown")
    message: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    occurrences: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


# ── Stateful conversation routing & quota-aware load balancing ────────────────
# These tables give the gateway a durable, project-scoped record of every
# conversation, logical turn and individual provider generation, plus the
# tool-call execution ledger and routing/failover events. They are consulted and
# updated by app/ai/conversation.py and app/ai/routing.py; OpenCode never sees
# them directly — only the stable model id and the reconstructed history.


class AIConversation(Base):
    """One end-user conversation, spanning many logical turns and generations.

    ``conversation_id`` is the stable client-visible id for an entire
    conversation. OpenCode continues to address one model id throughout; the
    backend may switch the serving project/credential between turns (and within
    a turn on failover) without ever exposing the switch to the client.
    """

    __tablename__ = "ai_conversations"
    __table_args__ = (
        Index("ix_ai_conversation_project_updated", "project_id", "updated_at"),
        UniqueConstraint(
            "project_id",
            "conversation_id",
            name="uq_ai_conversation_project_conversation_id",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    conversation_id: Mapped[str] = mapped_column(
        String(128), nullable=False
    )
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID
    )
    # The model id the client asked for (never changed by routing).
    requested_model: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    # The provider model id currently pinned for affinity (may change on failover).
    served_model_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    provider_key: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    title: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    # open | closed | archived
    state: Mapped[str] = mapped_column(String(20), nullable=False, default="open")
    # Selected project/credential affinity for the current turn (sticky routing).
    affinity_credential_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    affinity_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_turn_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class AIConversationTurn(Base):
    """One logical user task within a conversation, including its tool-call cycle.

    A turn groups together all generations (and tool results) that belong to one
    user request. Sticky project affinity is attached to the turn so all
    generations within it prefer the same serving project unless quota or health
    forces a switch.
    """

    __tablename__ = "ai_conversation_turns"
    __table_args__ = (
        Index("ix_ai_turn_conversation", "conversation_id", "created_at"),
        Index("ix_ai_turn_project", "project_id", "created_at"),
        UniqueConstraint("project_id", "turn_id", name="uq_ai_turn_project_turn_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    turn_id: Mapped[str] = mapped_column(String(128), nullable=False)
    conversation_id: Mapped[str] = mapped_column(String(128), nullable=False)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID
    )
    # The model id the client asked for (stable across routing).
    requested_model: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    # The provider model id currently pinned for affinity (may change on failover).
    served_model_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    provider_key: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    # sticky | floating | manual
    affinity_mode: Mapped[str] = mapped_column(String(20), nullable=False, default="sticky")
    # credential id this turn is affinitized to (preference, not a hard lock).
    affinity_credential_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    # pending | continuing | completed | interrupted | failed
    state: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    # How many generations have been attempted for this turn.
    generation_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # How many project switches (failovers) this turn has undergone.
    failover_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Input/output tokens consumed across all generations of this turn.
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Provider-specific metadata needed to reconstruct history on replay.
    provider_metadata_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class AIGeneration(Base):
    """One individual provider generation request within a turn.

    Each generation is tied to exactly one (turn, credential, model) and records
    the full generation lifecycle so interrupted streams can be resumed or
    reported accurately without duplicating delivered output.
    """

    __tablename__ = "ai_generations"
    __table_args__ = (
        Index("ix_ai_generation_turn", "turn_id", "created_at"),
        Index("ix_ai_generation_credential", "credential_id", "created_at"),
        Index("ix_ai_generation_project_created", "project_id", "created_at"),
        # Retention cleanup deletes by global created_at cutoff.
        Index("ix_ai_generation_created_at", "created_at"),
        UniqueConstraint(
            "project_id", "generation_id", name="uq_ai_generation_project_generation_id"
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    generation_id: Mapped[str] = mapped_column(String(128), nullable=False)
    turn_id: Mapped[str] = mapped_column(String(128), nullable=False)
    conversation_id: Mapped[str] = mapped_column(String(128), nullable=False)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID
    )
    credential_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    model_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    requested_model: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    provider_key: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    # pending | reserved | generating | streaming | tool_call_pending |
    # waiting_for_tool_result | continuing | completed | failed | interrupted
    state: Mapped[str] = mapped_column(String(30), nullable=False, default="pending")
    # Operation being performed: chat | complete | tool_call | embed | ...
    operation: Mapped[str] = mapped_column(String(30), nullable=False, default="chat")
    # Provider-assigned request id, when available (for support/tracing).
    provider_request_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Estimated input tokens reserved before dispatch.
    input_tokens_est: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Actual input/output tokens reported by the provider (reconciled after).
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # How many bytes of text have already been delivered to the client, so a
    # resumed stream never repeats delivered content.
    delivered_chars: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Number of tool calls emitted by this generation.
    tool_call_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Whether the stream was interrupted mid-delivery.
    interrupted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class AIToolExecutionLedger(Base):
    """Durable record of every tool call in a turn, to prevent duplicate side effects.

    OpenCode executes the tool; AgentMesh only records intent and outcome. A
    generation failure never automatically replays a side-effecting tool call.
    """

    __tablename__ = "ai_tool_execution_ledger"
    __table_args__ = (
        Index("ix_ai_ledger_turn", "turn_id", "created_at"),
        Index("ix_ai_ledger_tool_call", "tool_call_id"),
        Index("ix_ai_ledger_idempotency", "idempotency_key"),
        UniqueConstraint("turn_id", "tool_call_id", name="uq_ai_ledger_turn_tool_call"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    turn_id: Mapped[str] = mapped_column(String(128), nullable=False)
    generation_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    conversation_id: Mapped[str] = mapped_column(String(128), nullable=False)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID
    )
    tool_call_id: Mapped[str] = mapped_column(String(128), nullable=False)
    tool_name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    # pending | executing | completed | failed | unknown
    execution_status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="pending"
    )
    # Reference to stored tool arguments/result (opaque to the ledger).
    result_reference: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # idempotency key the caller can supply to suppress duplicate execution.
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AIRoutingEvent(Base):
    """One routing/failover/quota decision, for dashboard observability."""

    __tablename__ = "ai_routing_events"
    __table_args__ = (
        Index("ix_ai_routing_event_project_created", "project_id", "created_at"),
        Index("ix_ai_routing_event_turn", "turn_id", "created_at"),
        # Retention cleanup deletes by global created_at cutoff.
        Index("ix_ai_routing_event_created_at", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    turn_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    conversation_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID
    )
    credential_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    model_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    # selection | failover | cooldown | quota_exhausted | retry | success
    event_type: Mapped[str] = mapped_column(String(30), nullable=False)
    category: Mapped[str] = mapped_column(String(30), nullable=False, default="")
    detail: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )


class AIThoughtSignature(Base):
    """Durable Gemini thought-signature vault, keyed by tool call id.

    Some clients (OpenCode, Codex with fallback metadata) strip unknown
    fields such as ``thought_signature`` and reasoning items when replaying
    history, which loses the signature Gemini strictly requires on
    functionCall parts. Storing signatures server-side by call id lets the
    gateway restore them on replay regardless of client behavior. Rows are
    written once when a signature is first seen and read on subsequent
    turns; the in-process cache in adapters is checked first.
    """

    __tablename__ = "ai_thought_signatures"

    call_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    signature: Mapped[str] = mapped_column(Text, nullable=False)
    provider_key: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, index=True
    )


class AIGatewayAffinity(Base):
    """Conversation-to-credential affinity binding (shared Worker/Python).

    One row per namespaced session key. The binding is a *preference*:
    selection tries it first only when quota reservation succeeds, and
    falls back (rebinding) on quota/health failure. Session keys are
    SHA-256 hashes of the namespace + client session identity, never raw
    session IDs. Rolling 30-minute expiry renewed on each successful use.
    """

    __tablename__ = "ai_gateway_affinities"
    __table_args__ = (
        UniqueConstraint("project_id", "session_key", name="uq_gateway_affinity_project_session"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False, default="default")
    session_key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    provider_key: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    model_id: Mapped[str] = mapped_column(String(36), nullable=False, default="", index=True)
    credential_id: Mapped[str] = mapped_column(String(36), nullable=False, default="", index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class AIContextCheckpoint(Base):
    """Latest gateway-side context compaction checkpoint per conversation.

    Written when the lifecycle manager condenses an oversized request
    history so restarts and diagnostics can observe what was compacted,
    when, and how much it saved. One row per (conversation key, model),
    updated in place on each subsequent compaction.
    """

    __tablename__ = "ai_context_checkpoints"
    __table_args__ = (
        UniqueConstraint("conv_key", "model_id", name="uq_context_checkpoint_conv_model"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    conv_key: Mapped[str] = mapped_column(String(64), nullable=False)
    model_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    provider_key: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    tokens_before: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tokens_after: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    summary_digest: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


# ── ACR: Persistent prompt history ──────────────────────────────────────────


class AIPromptHistory(Base):
    """Exact, verbatim user prompts captured for context retrieval and audit.

    Every user prompt is stored verbatim with its timestamp, associated user,
    project and session.  Prompts are never summarized or paraphrased here;
    they are the authoritative source of truth for context retrieval and
    replay.  Credentials embedded in a prompt are redacted before storage
    (see :class:`AICredentialVault`) so plaintext secrets never appear in
    conversation history.
    """

    __tablename__ = "ai_prompt_history"
    __table_args__ = (
        Index("ix_ai_prompt_history_project_created", "project_id", "created_at"),
        Index("ix_ai_prompt_history_conversation", "conversation_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID
    )
    conversation_id: Mapped[str] = mapped_column(String(128), nullable=False)
    turn_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    # Exact original user prompt text, never summarized or paraphrased.
    prompt_text: Mapped[str] = mapped_column(Text, nullable=False)
    # Normalized/redacted version safe for logging and context retrieval.
    sanitized_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # Turn position within the conversation (1-based, monotonically increasing).
    prompt_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # SHA-256 of prompt_text for deduplication / identity.
    prompt_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, index=True
    )


# ── ACR: Lightweight activity history ───────────────────────────────────────


class AIActivityHistory(Base):
    """Structured activity records produced by runtime events (no LLM needed).

    Tracks user, file and command activity observed through gateway
    handlers and tool-hook callbacks.  Only events the runtime can genuinely
    observe are recorded; file-access monitoring is limited to tool-call
    arguments that reference file paths (shell ``cat``/``grep`` etc. are not
    individually instrumented unless they pass through a file tool).
    """

    __tablename__ = "ai_activity_history"
    __table_args__ = (
        Index("ix_ai_activity_project_created", "project_id", "created_at"),
        Index("ix_ai_activity_conversation", "conversation_id", "created_at"),
        Index("ix_ai_activity_type_created", "activity_type", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID
    )
    conversation_id: Mapped[str] = mapped_column(String(128), nullable=False)
    turn_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    # user | file | command | turn | generation
    activity_type: Mapped[str] = mapped_column(String(30), nullable=False)
    # Short machine-readable name (e.g. ``prompt_received``, ``file_read``,
    # ``shell_execute``, ``tool_call``).
    activity_name: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    # Human-readable description.
    detail: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # Structured payload (JSON) — file paths, command, exit status, etc.
    metadata_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    # succeeded | failed | unknown | skipped
    outcome: Mapped[str] = mapped_column(String(20), nullable=False, default="unknown")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, index=True
    )


# ── ACR: Persistent credential vault ───────────────────────────────────────


class AICredentialVault(Base):
    """Secure, encrypted credential storage with session/project scoping.

    Credentials are never stored plaintext.  ``secret_encrypted`` is Fernet
    ciphertext produced by ``app.security.encrypt_secret``; the plaintext key
    is never persisted.  Restoration validates ownership and permission before
    returning the decrypted value.
    """

    __tablename__ = "ai_credential_vault"
    __table_args__ = (
        UniqueConstraint(
            "project_id", "scope", "scope_id", "secret_name",
            name="uq_ai_credential_vault_project_scope",
        ),
        Index("ix_ai_credential_vault_owner", "owner_type", "owner_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID
    )
    # session | project | global
    scope: Mapped[str] = mapped_column(String(20), nullable=False, default="session")
    scope_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    # human-readable name (e.g. ``RENDER_API_KEY``)
    secret_name: Mapped[str] = mapped_column(String(120), nullable=False)
    # Fernet-encrypted secret value.
    secret_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    # saved | available | verified | unverified | expired | disabled | revoked
    state: Mapped[str] = mapped_column(String(20), nullable=False, default="saved", index=True)
    # owner_type | owner_id identify who can restore this credential.
    owner_type: Mapped[str] = mapped_column(String(30), nullable=False, default="user")
    owner_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class AIProjectModelQuota(Base):
    """Project-level (provider project) RPM/RPD/TPM quota state.

    All credentials from the same provider project share one budget. This is the
    single source of truth for project-level quota exhaustion: once a project's
    RPD is exhausted, every credential from that project is blocked until the
    reset window expires. Both the Python backend and Cloudflare Workers
    consult this table before dispatching any upstream request.

    Rows are opt-in: a (provider_project_id, model_id) pair with no row — or NULL
    limits — is unlimited on that dimension. The project-level row is
    independent of per-(credential, model) rows in ai_credential_model_quotas;
    both must pass before a request is dispatched.
    """

    __tablename__ = "ai_project_model_quota"
    __table_args__ = (
        UniqueConstraint(
            "provider_project_id", "model_id", name="uq_ai_project_model_quota"
        ),
        Index(
            "ix_ai_project_quota_lookup",
            "provider_project_id",
            "model_id",
            "enabled",
        ),
        Index(
            "ix_ai_project_quota_exhausted",
            "project_quota_exhausted_at",
            "project_quota_reset_at",
            postgresql_where=text("project_quota_exhausted_at IS NOT NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID
    )
    # The provider project this quota applies to (e.g. Google AI Studio project,
    # OpenAI organization, Anthropic workspace). Covered by ix_ai_project_quota_lookup.
    provider_project_id: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_key: Mapped[str] = mapped_column(
        String(40), nullable=False, default="gemini"
    )
    model_id: Mapped[str] = mapped_column(String(36), nullable=False)
    # NULL = unlimited / unknown on that dimension.
    project_rpm_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    project_rpd_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    project_tpm_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Live usage within current windows.
    project_rpm_usage: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    project_rpd_usage: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    project_tpm_usage: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    project_tpm_reserved: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Window anchors (fixed 60s for RPM/TPM, rolling 24h for RPD).
    project_rpm_window_start: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    project_rpd_window_start: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    project_tpm_window_start: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Exhaustion tracking: when the project hit a limit and when it resets.
    project_quota_exhausted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    project_quota_reset_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    advisory: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )

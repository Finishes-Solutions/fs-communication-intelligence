"""Process settings read from environment variables.

Deployed apps read the ingestion mode from the PostgreSQL ``runtime_config``
revision (ADR-011), so it is not a setting here. These settings choose
backends and policies, and they fail closed: unsafe combinations raise at
startup instead of degrading quietly.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class DeploymentEnvironment(StrEnum):
    LOCAL = "local"
    DEVELOPMENT = "development"
    PRODUCTION = "production"


class AttachmentPolicy(StrEnum):
    """Open decision D-E1 (ADR-016)."""

    HOLD_MESSAGE = "hold_message"
    PUBLISH_PARTIAL = "publish_partial"
    EXEMPT_CID_INLINE = "exempt_cid_inline"


class ClassifierBackend(StrEnum):
    """Open decision D-C1 (ADR-017)."""

    AZURE_OPENAI = "azure_openai"
    DECISIONS_API = "decisions_api"
    FAKE = "fake"


class EmbedderBackend(StrEnum):
    AZURE_OPENAI = "azure_openai"
    FAKE = "fake"


class ScreenerBackend(StrEnum):
    AZURE = "azure"
    FAKE = "fake"


class GraphBackend(StrEnum):
    GRAPH = "graph"
    FIXTURE = "fixture"


class FirefliesBackend(StrEnum):
    API = "api"
    FIXTURE = "fixture"


class AuthMode(StrEnum):
    ENTRA = "entra"
    LOCAL_TEST = "local_test"


class SensitiveDataPolicy(StrEnum):
    """Bank, ID and card numbers and credentials: ``mask`` them and index the rest of
    the message (Matthew, 2026-10-28), or ``restrict`` the whole message."""

    MASK = "mask"
    RESTRICT = "restrict"


class GraphAuth(StrEnum):
    """``certificate``: app registration (operator's machine). ``managed_identity``: in Azure."""

    CERTIFICATE = "certificate"
    MANAGED_IDENTITY = "managed_identity"


class DatabaseAuth(StrEnum):
    """``password`` uses PGPASSWORD; ``entra`` fetches an Entra token for Azure PostgreSQL."""

    PASSWORD = "password"  # noqa: S105 - a mode name, not a credential
    ENTRA = "entra"


_FAKE_BACKENDS: dict[str, StrEnum] = {
    "classifier_backend": ClassifierBackend.FAKE,
    "embedder": EmbedderBackend.FAKE,
    "screener": ScreenerBackend.FAKE,
    "graph_backend": GraphBackend.FIXTURE,
    "fireflies_backend": FirefliesBackend.FIXTURE,
}

_LOCAL_DEFAULTS: dict[str, StrEnum] = {
    **_FAKE_BACKENDS,
    "attachment_unsupported_policy": AttachmentPolicy.PUBLISH_PARTIAL,
}

_CLOUD_DEFAULTS: dict[str, StrEnum] = {
    "classifier_backend": ClassifierBackend.AZURE_OPENAI,
    "embedder": EmbedderBackend.AZURE_OPENAI,
    "screener": ScreenerBackend.AZURE,
    "graph_backend": GraphBackend.GRAPH,
    "fireflies_backend": FirefliesBackend.API,
}


class SettingsError(ValueError):
    """Raised when settings are missing or unsafe for the deployment environment."""


class Settings(BaseSettings):
    """Environment-variable settings. Names match ``config/runtime.example.env``."""

    model_config = SettingsConfigDict(case_sensitive=False, extra="ignore", frozen=True)

    deployment_environment: DeploymentEnvironment
    attachment_unsupported_policy: AttachmentPolicy
    classifier_backend: ClassifierBackend
    classifier_decisions_api_approved: bool = False
    embedder: EmbedderBackend
    embedding_dimensions: int = 1536
    screener: ScreenerBackend
    graph_backend: GraphBackend
    auth_mode: AuthMode = AuthMode.ENTRA
    email_include_sent: bool = True
    email_backfill_since: datetime | None = None
    database_auth: DatabaseAuth = DatabaseAuth.PASSWORD

    # Microsoft Graph (GRAPH_BACKEND=graph). App-only, certificate credential;
    # the certificate file stays outside the repo.
    graph_auth: GraphAuth = GraphAuth.CERTIFICATE
    graph_tenant_id: str | None = None
    graph_client_id: str | None = None
    graph_certificate_path: str | None = None

    # Fireflies (ADR-022). The key belongs to a Fireflies user and is a secret: in
    # Azure the app setting is a Key Vault reference, never the value.
    fireflies_backend: FirefliesBackend
    teams_client_id: str | None = None
    dialpad_api_key: SecretStr | None = None
    dialpad_recap_secret: SecretStr | None = None
    dialpad_sms_secret: SecretStr | None = None
    dialpad_sms_report_id: SecretStr | None = None
    dialpad_account_ref: str | None = None
    conversation_sync: bool = False
    teams_history_enabled: bool = False
    fireflies_history_enabled: bool = False
    dialpad_history_enabled: bool = False
    fireflies_webhook_secret: SecretStr | None = None
    fireflies_api_key: SecretStr | None = None
    fireflies_api_url: str = "https://api.fireflies.ai/graphql"
    fireflies_account_ref: str = "finishes-solutions"

    # Azure AI services in the Finishes tenant, reached with Entra tokens.
    azure_openai_endpoint: str | None = None
    azure_openai_api_version: str = "2024-10-21"
    azure_openai_chat_deployment: str | None = None
    azure_openai_embedding_deployment: str = "text-embedding-3-large"
    azure_language_endpoint: str | None = None
    azure_content_safety_endpoint: str | None = None

    # Attachment text extraction without OCR or malware scanning: an exception
    # to L11 approved by Matthew on 2026-10-28 for the first real-mail run.
    attachment_extraction_enabled: bool = False
    # Attachments larger than this are neither read nor kept (50 MB: Matthew, 2026-11-18).
    attachment_max_bytes: int = 50 * 1024 * 1024
    sensitive_data_policy: SensitiveDataPolicy = SensitiveDataPolicy.MASK
    # Keep original attachment files in Blob Storage (evidence account, container
    # "attachments"), without malware scanning: approved by Matthew on 2026-10-28
    # (CLAUDE.md section 3a). Locally they go to LOCAL_ORIGINALS_DIR instead.
    attachment_store_originals: bool = False
    # Skip obvious bulk and automated mail before any paid step (approved by
    # Matthew on 2026-10-28; ci_processing.prefilter). Mail from these sender
    # domains (comma-separated) is always processed in full.
    bulk_prefilter_enabled: bool = True
    bulk_prefilter_allow_domains: str = ""
    evidence_blob_account: str | None = None
    evidence_blob_container: str = "attachments"
    local_originals_dir: str = "local/originals"

    # Ingestion Function App switches. Capture and processing stay off until
    # someone turns them on; the database mode (runtime_config) still applies.
    capture_enabled: bool = False
    capture_hours: float = 2.0
    capture_workers: int = 6
    processing_enabled: bool = False
    processing_minutes: float = 8.0
    processing_workers: int = 4
    # Embedding requests are paced to this many tokens per minute, shared by all
    # processing workers; keep it below the embedding deployment's quota (dev:
    # 350K TPM) so search queries still get through. 0 = no pacing (back off only
    # after HTTP 429).
    embedding_tokens_per_minute: int = 300_000

    # Hosted search API / MCP (Entra delegated tokens).
    entra_tenant_id: str | None = None
    search_public_url: str | None = None  # e.g. https://func-fs-ci-search-dev.azurewebsites.net
    search_api_client_id: str | None = None  # the search API app registration
    search_api_app_id_uri: str | None = None  # e.g. api://<client id>
    # Client IDs of the per-platform app registrations, shown on the console's
    # Connections page (scripts/azure/7-connections-page.sh). IDs, not secrets.
    mcp_client_id_claude: str | None = None
    mcp_client_id_chatgpt: str | None = None
    mcp_client_id_copilot: str | None = None
    # OAuth broker (ci_retrieval.broker): platforms connect with only the MCP URL.
    # On when both are set (scripts/azure/8-mcp-broker.sh); the secret comes from Key
    # Vault through an app-setting reference, never from the repository.
    mcp_broker_client_id: str | None = None
    mcp_broker_client_secret: SecretStr | None = None
    # More allowed return addresses (comma-separated https URLs; one ending in "/" is a
    # prefix), for a platform whose callback isn't in broker.ALLOWED_REDIRECTS. Outside
    # production also an exact http://localhost:<port>/<path>, to test on one's own computer.
    mcp_broker_extra_redirects: str = ""

    # Cost page: Azure Cost Management for this resource group (the admin
    # console's identity needs Cost Management Reader there).
    azure_subscription_id: str | None = None
    azure_resource_group: str = "fs-communication-intelligence"
    # The Azure OpenAI account whose deployments the console offers as models
    # (default: the first part of AZURE_OPENAI_ENDPOINT's host name).
    azure_openai_account: str | None = None

    # Admin console (apps/admin): the public SPA client the browser signs in
    # with. Tokens are for the search API registration, scope Communications.Console.
    admin_spa_client_id: str | None = None
    # The admin console's public address (e.g. https://func-fs-ci-adm-dev-1026.azurewebsites.net).
    # MCP results link to its read-only email page (/read/<id>), which only console
    # admins can open; without it, results carry no view_url.
    admin_public_url: str | None = None
    # Download links for agents (ci_retrieval.file_links, migration 0033): how long a
    # link opens without sign-in. Links are bearer secrets; keep this short.
    file_link_minutes: float = Field(default=15.0, gt=0, le=60)
    # Activity log (ci_retrieval.activity, migration 0044): how many days a row keeps
    # what was asked (search words and other arguments). 0 = never recorded. Who,
    # when, the action and the ids returned are kept regardless.
    audit_request_days: int = Field(default=90, ge=0, le=3650)
    # Largest file the MCP tool get_file returns inside its answer (embedded, base64);
    # larger files get a download link instead. Platforms may refuse less.
    mcp_inline_file_max_bytes: int = Field(default=4_000_000, ge=0, le=20_000_000)

    # Local-only principal for the MCP server and CLI (AUTH_MODE=local_test).
    local_test_principal_oid: str = "00000000-0000-0000-0000-00000000c0de"
    local_test_principal_roles: str = "Communications.Reader.All"

    @model_validator(mode="before")
    @classmethod
    def _apply_environment_defaults(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        values = {k.lower(): v for k, v in data.items() if v not in (None, "")}
        env = str(values.get("deployment_environment", "")).lower()
        if env == DeploymentEnvironment.LOCAL:
            defaults = _LOCAL_DEFAULTS
        elif env == DeploymentEnvironment.DEVELOPMENT:
            defaults = {
                **_CLOUD_DEFAULTS,
                "attachment_unsupported_policy": AttachmentPolicy.PUBLISH_PARTIAL,
            }
        else:
            # Production: no attachment-policy default, so a missing value fails.
            defaults = _CLOUD_DEFAULTS
        for key, value in defaults.items():
            values.setdefault(key, value)
        return values

    @field_validator("email_backfill_since")
    @classmethod
    def _backfill_is_utc(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("EMAIL_BACKFILL_SINCE must include a UTC offset")
        return value.astimezone(UTC)

    @field_validator("embedding_dimensions")
    @classmethod
    def _positive_dimensions(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("EMBEDDING_DIMENSIONS must be positive")
        return value

    @model_validator(mode="after")
    def _refuse_unsafe_combinations(self) -> Settings:
        local = self.deployment_environment is DeploymentEnvironment.LOCAL
        if self.auth_mode is AuthMode.LOCAL_TEST and not local:
            raise ValueError(
                "AUTH_MODE=local_test is only allowed when DEPLOYMENT_ENVIRONMENT=local"
            )
        if self.deployment_environment is DeploymentEnvironment.PRODUCTION:
            fakes = [name for name, fake in _FAKE_BACKENDS.items() if getattr(self, name) == fake]
            if fakes:
                raise ValueError(f"fake backends are not allowed in production: {', '.join(fakes)}")
        if (
            self.classifier_backend is ClassifierBackend.DECISIONS_API
            and not self.classifier_decisions_api_approved
        ):
            raise ValueError(
                "CLASSIFIER_BACKEND=decisions_api sends email content to OpenAI and requires "
                "CLASSIFIER_DECISIONS_API_APPROVED=true after data-processing approval (D-C1)"
            )
        return self

    def require(self, *names: str) -> None:
        """Raise ``SettingsError`` naming every unset setting a real backend needs."""
        missing = [n.upper() for n in names if not getattr(self, n)]
        if missing:
            raise SettingsError(f"set {', '.join(missing)} (see local/azure-dev.env.example)")

    @property
    def initial_capture_allowed(self) -> bool:
        """Initial mailbox capture is blocked until a backfill boundary is set (D-S2)."""
        return self.email_backfill_since is not None


def load_settings() -> Settings:
    """Read settings from the process environment, raising ``SettingsError`` on failure."""
    try:
        return Settings()  # values come from the environment
    except ValueError as exc:
        raise SettingsError(str(exc)) from exc

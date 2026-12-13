"""Shared construction of the transaction categorizer.

`load-transactions.py` builds the categorizer here so write-mode gating and
provider configuration have exactly one implementation.
"""

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass

from config import Config
from services.llm_categorizer import (
    OpenCodexCategorizer,
    OpenCodexConfig,
    normalize_base_url,
)
from services.research_packets import ResearchPacket
from services.transaction_categorization import CanonicalContext
from services.transaction_llm_approval import (
    ApprovalError,
    SUPPORTED_DATABASES,
    authorize_enriched_write_mode,
    authorize_write_mode,
)

WriteAuthorizer = Callable[[CanonicalContext, int], bool]
EnrichedWriteAuthorizer = Callable[[CanonicalContext, ResearchPacket, int], bool]


@dataclass(frozen=True)
class WriteAuthorizers:
    """The write gates one entry point resolved for one database (V33)."""

    legacy: WriteAuthorizer | None = None
    enriched: EnrichedWriteAuthorizer | None = None
    enriched_backup: EnrichedWriteAuthorizer | None = None
    use_backup_only: bool = False


def backup_provider_endpoint(config: Config) -> tuple[str, str]:
    """Resolve the backup model's own base URL and key.

    The backup model can sit on a different provider, so it may name its own
    endpoint through ``ENRICHED_TRANSACTION_LLM_BACKUP_BASE_URL`` and key
    through ``ENRICHED_TRANSACTION_LLM_BACKUP_API_KEY``. A blank URL and key
    keep the primary provider, so a same-provider backup needs no extra
    configuration. A backup URL requires its own key: the primary key is never
    sent to a second host.
    """
    backup_base_url = config.enriched_transaction_llm_backup_base_url
    backup_api_key = config.enriched_transaction_llm_backup_api_key
    if backup_base_url and not backup_api_key:
        raise ValueError(
            "ENRICHED_TRANSACTION_LLM_BACKUP_BASE_URL requires "
            "ENRICHED_TRANSACTION_LLM_BACKUP_API_KEY"
        )
    return (
        backup_base_url or config.llm_base_url,
        backup_api_key or config.llm_api_key,
    )


def backup_endpoint_is_distinct(config: Config) -> bool:
    """True when the backup runs on its own model or its own normalized URL."""
    backup_model = getattr(config, "enriched_transaction_llm_backup_model", "")
    if not backup_model:
        return False
    backup_base_url, _ = backup_provider_endpoint(config)
    if normalize_base_url(backup_base_url) != normalize_base_url(config.llm_base_url):
        return True
    return backup_model != config.enriched_transaction_llm_model


def build_categorizer(
    config: Config,
    write_authorizer: WriteAuthorizer | None = None,
    enriched_write_authorizer: EnrichedWriteAuthorizer | None = None,
    *,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
) -> OpenCodexCategorizer:
    """Build a categorizer bound to the configured provider endpoint.

    ``model`` selects the exact requested model ID; ``None`` keeps the
    unenriched ``TRANSACTION_LLM_MODEL``. The enriched path passes
    ``ENRICHED_TRANSACTION_LLM_MODEL`` so request bytes, cache identity, gold
    validation, and the approval fingerprint all bind one and the same model
    (V51). ``base_url`` and ``api_key`` override the primary provider; the
    backup categorizer uses them to reach its own endpoint.
    """
    return OpenCodexCategorizer(
        OpenCodexConfig(
            base_url=config.llm_base_url if base_url is None else base_url,
            api_key=config.llm_api_key if api_key is None else api_key,
            model=config.transaction_llm_model if model is None else model,
            timeout_seconds=config.transaction_llm_timeout_seconds,
            mode=config.transaction_llm_mode,
        ),
        write_authorizer=write_authorizer,
        enriched_write_authorizer=enriched_write_authorizer,
    )


def build_backup_categorizer(
    config: Config,
    enriched_write_authorizer: EnrichedWriteAuthorizer | None,
) -> OpenCodexCategorizer:
    """Build the backup model's categorizer, on its own provider when it has one."""
    base_url, api_key = backup_provider_endpoint(config)
    return build_categorizer(
        config,
        enriched_write_authorizer=enriched_write_authorizer,
        model=config.enriched_transaction_llm_backup_model,
        base_url=base_url,
        api_key=api_key,
    )


def write_authorizer_for(
    config: Config,
    database: str,
    choices_provider: Callable[[], Sequence[Mapping[str, object]]],
) -> WriteAuthorizer | None:
    """Resolve the write authorizer, failing closed before any DB mutation.

    Shadow mode needs no authorization and never reads the taxonomy.
    Explicit write mode raises ``ApprovalError`` when approval is missing
    or stale; it is never silently downgraded to shadow.
    """
    if config.transaction_llm_mode != "write":
        return None
    choices: Iterable[Mapping[str, object]] = choices_provider()
    return authorize_write_mode(
        database=database,
        base_url=config.llm_base_url,
        model=config.transaction_llm_model,
        choices=choices,
    )


def enriched_write_authorizer_for(
    config: Config,
    database: str,
    choices_provider: Callable[[], Sequence[Mapping[str, object]]],
    *,
    packet_resolver: Callable[[str], object],
    model: str | None = None,
    base_url: str | None = None,
) -> EnrichedWriteAuthorizer | None:
    """Resolve the packet-bound write authorizer, failing closed (V33).

    Shadow mode returns ``None`` without reading the taxonomy, so a shadow run
    never needs packet approval. The fingerprint binds the enriched model and
    the endpoint that serves it, because those are exactly what this path
    calls (V51). ``base_url`` overrides the primary provider so a backup model
    on another endpoint verifies against its own approval.
    """
    if config.transaction_llm_mode != "write":
        return None
    return authorize_enriched_write_mode(
        database=database,
        base_url=config.llm_base_url if base_url is None else base_url,
        model=model or config.enriched_transaction_llm_model,
        choices_provider=choices_provider,
        packet_resolver=packet_resolver,
    )


def write_authorizers_for(
    config: Config,
    database: str,
    choices_provider: Callable[[], Sequence[Mapping[str, object]]],
    *,
    packet_resolver: Callable[[str], object],
) -> WriteAuthorizers:
    """Resolve both write gates for one database, failing closed before mutation.

    Both databases are gated only by their own packet-bound approval: unknown
    rows are answered from frozen packet evidence, so the unenriched approval
    does not govern them and is not required for the run to start (V33).
    """
    if database in SUPPORTED_DATABASES:
        if backup_endpoint_is_distinct(config):
            backup = config.enriched_transaction_llm_backup_model
            backup_base_url, _ = backup_provider_endpoint(config)
            try:
                primary = enriched_write_authorizer_for(
                    config, database, choices_provider, packet_resolver=packet_resolver
                )
            except ApprovalError:
                return WriteAuthorizers(
                    enriched_backup=enriched_write_authorizer_for(
                        config,
                        database,
                        choices_provider,
                        packet_resolver=packet_resolver,
                        model=backup,
                        base_url=backup_base_url,
                    ),
                    use_backup_only=True,
                )
            try:
                fallback = enriched_write_authorizer_for(
                    config,
                    database,
                    choices_provider,
                    packet_resolver=packet_resolver,
                    model=backup,
                    base_url=backup_base_url,
                )
            except ApprovalError:
                fallback = None
            return WriteAuthorizers(enriched=primary, enriched_backup=fallback)
        return WriteAuthorizers(
            enriched=enriched_write_authorizer_for(
                config,
                database,
                choices_provider,
                packet_resolver=packet_resolver,
            )
        )
    return WriteAuthorizers(
        legacy=write_authorizer_for(config, database, choices_provider)
    )

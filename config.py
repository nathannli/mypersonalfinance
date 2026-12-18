import os

from dotenv import load_dotenv

from secrets_bao import load_bao_secrets

# The names Config reads that Bao can supply. TRANSACTION_LLM_MODE is policy,
# not a secret, so it stays in .env or the shell.
CONFIG_SECRET_NAMES = (
    "POSTGRES_CONNECTION_STRING",
    "WS_DEBIT_LINK",
    "WS_CREDIT_LINK",
    "LLM_BASE_URL",
    "LLM_API_KEY",
    "TRANSACTION_LLM_MODEL",
    "ENRICHED_TRANSACTION_LLM_MODEL",
    "ENRICHED_TRANSACTION_LLM_BACKUP_MODEL",
    "ENRICHED_TRANSACTION_LLM_BACKUP_BASE_URL",
    "ENRICHED_TRANSACTION_LLM_BACKUP_API_KEY",
    "TRANSACTION_LLM_TIMEOUT_SECONDS",
)


class Config:
    postgres_connection_string: str | None
    ws_debit_link: str | None
    ws_credit_link: str | None
    llm_base_url: str
    llm_api_key: str
    transaction_llm_model: str
    enriched_transaction_llm_model: str
    enriched_transaction_llm_backup_model: str
    enriched_transaction_llm_backup_base_url: str
    enriched_transaction_llm_backup_api_key: str
    transaction_llm_timeout_seconds: float
    transaction_llm_mode: str
    debug: bool

    def __init__(self, debug: bool = False):
        # .env lives next to config.py at project root
        project_root = os.path.dirname(os.path.abspath(__file__))
        dotenv_path = os.path.join(project_root, ".env")
        load_dotenv(dotenv_path=dotenv_path)
        load_bao_secrets(CONFIG_SECRET_NAMES)
        self.postgres_connection_string = os.getenv("POSTGRES_CONNECTION_STRING")
        self.ws_debit_link = os.getenv("WS_DEBIT_LINK")
        self.ws_credit_link = os.getenv("WS_CREDIT_LINK")
        self.llm_base_url = os.getenv("LLM_BASE_URL", "http://localhost:10100")
        self.llm_api_key = os.getenv("LLM_API_KEY", "")
        self.transaction_llm_model = os.getenv(
            "TRANSACTION_LLM_MODEL",
            "gpt-6-luna",
        )
        # The enriched path reads its own model so pinning the enriched default
        # never changes TRANSACTION_LLM_MODEL (V51).
        self.enriched_transaction_llm_model = os.getenv(
            "ENRICHED_TRANSACTION_LLM_MODEL",
            "gpt-6-luna",
        )
        self.enriched_transaction_llm_backup_model = os.getenv(
            "ENRICHED_TRANSACTION_LLM_BACKUP_MODEL", ""
        ).strip()
        # The backup model may live on another provider, so it carries its own
        # endpoint and key. A blank value keeps the primary provider.
        self.enriched_transaction_llm_backup_base_url = os.getenv(
            "ENRICHED_TRANSACTION_LLM_BACKUP_BASE_URL", ""
        ).strip()
        self.enriched_transaction_llm_backup_api_key = os.getenv(
            "ENRICHED_TRANSACTION_LLM_BACKUP_API_KEY", ""
        ).strip()
        timeout_value = os.getenv("TRANSACTION_LLM_TIMEOUT_SECONDS", "120")
        try:
            self.transaction_llm_timeout_seconds = float(timeout_value)
        except ValueError as exc:
            raise ValueError(
                "TRANSACTION_LLM_TIMEOUT_SECONDS must be a number"
            ) from exc
        if self.transaction_llm_timeout_seconds <= 0:
            raise ValueError("TRANSACTION_LLM_TIMEOUT_SECONDS must be positive")
        self.transaction_llm_mode = os.getenv("TRANSACTION_LLM_MODE", "shadow")
        if self.transaction_llm_mode not in {"shadow", "write"}:
            raise ValueError("TRANSACTION_LLM_MODE must be shadow or write")
        self.debug = debug
        if self.debug:
            print("postgres_connection_string=<redacted>")
            print(f"{self.ws_debit_link=}")
            print(f"{self.ws_credit_link=}")

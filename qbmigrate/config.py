"""Runtime configuration, read from environment variables (or a local .env file).

Secrets (QBO_CLIENT_SECRET) are never written by this tool; set them yourself
in your shell or in .env, which is git-ignored.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

AUTHORIZE_URL = "https://appcenter.intuit.com/connect/oauth2"
TOKEN_URL = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"
SCOPE = "com.intuit.quickbooks.accounting"
MINOR_VERSION = "75"

API_BASE = {
    "sandbox": "https://sandbox-quickbooks.api.intuit.com",
    "production": "https://quickbooks.api.intuit.com",
}


def load_dotenv(path: Path) -> None:
    """Minimal .env loader: KEY=VALUE lines; existing env vars win."""
    if not path.is_file():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key.strip(), value)


@dataclass
class Config:
    client_id: str
    client_secret: str
    environment: str
    redirect_uri: str
    token_file: Path
    state_dir: Path
    income_account: str
    expense_account: str
    asset_account: str
    item_name_separator: str
    legacy_account: str = "Legacy Migrated Data"
    legacy_item: str = "Incompatible Migrated Item"
    payment_account: str = ""

    @property
    def api_base(self) -> str:
        return API_BASE[self.environment]

    @classmethod
    def from_env(cls, require_credentials: bool = True) -> "Config":
        load_dotenv(Path.cwd() / ".env")
        env = os.environ.get("QBO_ENV", "sandbox").lower()
        if env not in API_BASE:
            raise SystemExit(f"QBO_ENV must be 'sandbox' or 'production', got {env!r}")
        cfg = cls(
            client_id=os.environ.get("QBO_CLIENT_ID", ""),
            client_secret=os.environ.get("QBO_CLIENT_SECRET", ""),
            environment=env,
            redirect_uri=os.environ.get("QBO_REDIRECT_URI", "http://localhost:8000/callback"),
            token_file=Path(os.environ.get("QBO_TOKEN_FILE", ".qbo_tokens.json")),
            state_dir=Path(os.environ.get("QBO_STATE_DIR", "migration_state")),
            income_account=os.environ.get("QBO_INCOME_ACCOUNT", "Sales of Product Income"),
            expense_account=os.environ.get("QBO_EXPENSE_ACCOUNT", "Cost of Goods Sold"),
            asset_account=os.environ.get("QBO_ASSET_ACCOUNT", "Inventory Asset"),
            item_name_separator=os.environ.get("QBO_ITEM_NAME_SEPARATOR", " - "),
            legacy_account=os.environ.get("QBO_LEGACY_ACCOUNT", "Legacy Migrated Data"),
            legacy_item=os.environ.get("QBO_LEGACY_ITEM", "Incompatible Migrated Item"),
            payment_account=os.environ.get("QBO_PAYMENT_DEPOSIT_ACCOUNT", ""),
        )
        if require_credentials:
            # Empty, or still the "<YOUR ... HERE>" placeholder from .env.example.
            missing = [n for n, v in (("QBO_CLIENT_ID", cfg.client_id),
                                      ("QBO_CLIENT_SECRET", cfg.client_secret))
                       if not v.strip() or (v.strip().startswith("<") and v.strip().endswith(">"))]
            if missing:
                raise SystemExit(
                    "Missing " + ", ".join(missing) + ". Set them in your environment or .env "
                    "(both are on the app's Keys page in the Intuit Developer Portal)."
                )
        return cfg

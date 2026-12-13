import json
import os
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "settings.json"


def load_settings(config_path=None) -> dict:
    path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    if os.getenv("SNOWFLAKE_USER"):
        cfg["snowflake"]["user"] = os.getenv("SNOWFLAKE_USER")
    if os.getenv("SNOWFLAKE_ROLE"):
        cfg["snowflake"]["role"] = os.getenv("SNOWFLAKE_ROLE")
    if os.getenv("SNOWFLAKE_WAREHOUSE"):
        cfg["snowflake"]["warehouse"] = os.getenv("SNOWFLAKE_WAREHOUSE")
    if os.getenv("SMTP_SERVER"):
        cfg["email"]["smtp_server"] = os.getenv("SMTP_SERVER")
    if os.getenv("SMTP_PORT"):
        cfg["email"]["smtp_port"] = int(os.getenv("SMTP_PORT"))

    return cfg


def save_settings(cfg: dict, config_path=None) -> None:
    path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    with open(path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)

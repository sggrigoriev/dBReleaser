import configparser
import os
from pathlib import Path
from urllib.parse import quote_plus


def find_config_file(explicit_path: Path | None = None) -> Path | None:
    """Finds dbr.ini in explicit path, DBR_CONFIG env, cwd, or ~/.config/dbr/."""
    candidates: list[Path] = []
    if explicit_path:
        candidates.append(explicit_path)
    if os.getenv("DBR_CONFIG"):
        candidates.append(Path(os.environ["DBR_CONFIG"]))

    candidates.extend([
        Path.cwd() / "dbr.ini",
        Path.home() / ".config" / "dbr" / "dbr.ini",
    ])

    for path in candidates:
        if path.is_file():
            return path
    return None


def load_profile(
    env_name: str | None = None,
    config_path: Path | None = None,
) -> tuple[str, Path]:
    """
    Resolves (dsn, repo_dir) from dbr.ini for the chosen environment profile,
    falling back to DBR_DSN / DBR_REPO_DIR environment variables.
    """
    cfg_file = find_config_file(config_path)
    target_env = env_name or os.getenv("DBR_ENV")

    if cfg_file:
        parser = configparser.ConfigParser()
        parser.read(cfg_file, encoding="utf-8")

        if not target_env:
            target_env = parser.get("default", "env", fallback="dev")

        if parser.has_section(target_env):
            sec = parser[target_env]
            if sec.get("dsn"):
                dsn = sec["dsn"]
            else:
                host = sec.get("host", "localhost")
                port = sec.get("port", "5432")
                dbname = sec.get("dbname", "dev_db")
                user = quote_plus(sec.get("user", "postgres"))
                password = quote_plus(sec.get("password", ""))
                dsn = f"postgresql://{user}:{password}@{host}:{port}/{dbname}"

            repo_str = sec.get(
                "repo_dir", os.getenv("DBR_REPO_DIR", "./db_repo")
            )
            return dsn, Path(repo_str).expanduser()

        if env_name:
            raise ValueError(
                f"Профиль [{env_name}] не найден в файле {cfg_file}"
            )

    dsn = os.getenv(
        "DBR_DSN", "postgresql://postgres:postgres@localhost:5432/dev_db"
    )
    repo_dir = Path(os.getenv("DBR_REPO_DIR", "./db_repo")).expanduser()
    return dsn, repo_dir

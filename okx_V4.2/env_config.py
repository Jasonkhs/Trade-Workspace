"""Load local project environment files without overriding shell variables."""
from pathlib import Path

from dotenv import load_dotenv


PROJECT_ROOT = Path(__file__).resolve().parent


def load_project_env():
    """Load the single project .env without overriding process variables."""
    load_dotenv(PROJECT_ROOT / ".env", override=False)

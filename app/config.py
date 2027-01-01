"""All settings, read once from the .env file."""
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


def env_list(name: str, default: str = "") -> list[str]:
    return [item.strip() for item in env(name, default).split(",") if item.strip()]


DATA = Path(env("DATA_DIR", str(ROOT / "data")))
DATA.mkdir(parents=True, exist_ok=True)

NAME = "Nodestra"
PROVIDER = env("PROVIDER", "ollama")  # the default model: "ollama" (local) or "claude" (cloud)
if PROVIDER not in ("ollama", "claude"):
    raise SystemExit("PROVIDER in .env must be ollama or claude. Gemini can only be chosen per chat.")
CLOUD = PROVIDER == "claude" or env("CLOUD", "off").lower() == "on"  # may anything use the cloud model?
OLLAMA_URL = env("OLLAMA_URL", "http://127.0.0.1:11434")
OLLAMA_MODEL = env("OLLAMA_MODEL", "qwen3.5:9b")
OLLAMA_CTX = int(env("OLLAMA_CTX", "16384"))
OLLAMA_THINK = env("OLLAMA_THINK", "false").lower() == "true"
EMBED_MODEL = env("EMBED_MODEL", "embeddinggemma")
CLAUDE_MODEL = env("CLAUDE_MODEL", "claude-opus-5-6")
GEMINI_API_KEY = env("GEMINI_API_KEY")  # optional and free, but only for chats without private data
GEMINI_MODEL = env("GEMINI_MODEL", "gemini-3.8-flash")

APP_TOKEN = env("APP_TOKEN")
ALLOWED_HOSTS = env_list("ALLOWED_HOSTS", "127.0.0.1,localhost")
FEATURES = env_list("FEATURES")
MAX_STEPS = int(env("MAX_STEPS", "8"))
CHECK_IN = " ".join(env("CHECK_IN").lower().split())  # when to look for useful jobs by itself (Phase 8)


def model_name(provider: str = "") -> str:
    return {"claude": CLAUDE_MODEL, "gemini": GEMINI_MODEL}.get(provider or PROVIDER, OLLAMA_MODEL)

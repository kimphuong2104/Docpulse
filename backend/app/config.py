import os
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(REPO_ROOT / ".env")

DATABASE_URL = os.environ["DATABASE_URL"]
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "25"))

EMBEDDING_PROVIDER = os.getenv("EMBEDDING_PROVIDER", "gemini").strip().lower()
EMBEDDING_API_KEY = os.environ["EMBEDDING_API_KEY"]
EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "gemini-embedding-001")
EMBEDDING_DIM = int(os.getenv("EMBEDDING_DIM", "3072"))

LLM_PROVIDER = os.getenv("LLM_PROVIDER", EMBEDDING_PROVIDER).strip().lower()
LLM_API_KEY = os.getenv("LLM_API_KEY", EMBEDDING_API_KEY)
LLM_MODEL = os.getenv(
    "LLM_MODEL",
    "gemini-2.5-flash" if LLM_PROVIDER == "gemini" else "gpt-4o-mini",
)
LLM_MODEL_FAST = os.getenv(
    "LLM_MODEL_FAST",
    "gemini-2.5-flash-lite" if LLM_PROVIDER == "gemini" else LLM_MODEL,
)
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL")
AI_CACHE_THRESHOLD = float(os.getenv("AI_CACHE_THRESHOLD", "0.95"))
AI_CACHE_TTL_SECONDS = int(os.getenv("AI_CACHE_TTL_SECONDS", "86400"))

_IN_CONTAINER = str(Path(__file__).resolve()).startswith("/app/")
UPLOAD_DIR = os.getenv("UPLOAD_DIR", "/data/uploads" if _IN_CONTAINER else str(REPO_ROOT / "data" / "uploads"))
JWT_SECRET = os.getenv("JWT_SECRET", "docpulse-local-jwt-secret-change-me")
RABBITMQ_URL = os.getenv("RABBITMQ_URL", "amqp://docpulse:docpulse@rabbitmq:5672/%2F")
REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379/0")
MINIO_ENDPOINT = os.getenv("MINIO_ENDPOINT", "minio:9000")
MINIO_PUBLIC_ENDPOINT = os.getenv("MINIO_PUBLIC_ENDPOINT", "localhost:9000")
MINIO_ACCESS_KEY = os.getenv("MINIO_ACCESS_KEY", "docpulse")
MINIO_SECRET_KEY = os.getenv("MINIO_SECRET_KEY", "docpulse-secret")
MINIO_BUCKET = os.getenv("MINIO_BUCKET", "docpulse-files")
MINIO_SECURE = os.getenv("MINIO_SECURE", "0").strip().lower() in {"1", "true", "yes"}

"""Resume PDFs and form screenshots: local files in dev, Cloud Storage in the cloud
(job containers are ephemeral and the dashboard is a separate service)."""
from __future__ import annotations

from pathlib import Path

from .config import Config


def publish(cfg: Config, local_path: str, key: str) -> str | None:
    if not cfg.bucket or not local_path or not Path(local_path).exists():
        return None
    from google.cloud import storage
    storage.Client(project=cfg.gcp_project).bucket(cfg.bucket).blob(key).upload_from_filename(local_path)
    return key


def fetch(cfg: Config, key: str) -> bytes | None:
    if not cfg.bucket or not key:
        return None
    from google.cloud import storage
    blob = storage.Client(project=cfg.gcp_project).bucket(cfg.bucket).blob(key)
    return blob.download_as_bytes() if blob.exists() else None

"""Settings for copy_to_nas.py.

Values come from NAS_COPY_* environment variables or the .env file next to
this module (see .env.example). Command-line arguments win over both.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="NAS_COPY_",
        env_file=Path(__file__).resolve().parent / ".env",
        env_ignore_empty=True,
        extra="ignore",
    )

    # Folder to copy, and the existing NAS folder that will contain it.
    source: Path | None = None
    destination: Path | None = None

    # File and folder names to skip (shell patterns), as a JSON list in .env.
    exclude: list[str] = [".DS_Store"]
    # Modified times this close count as equal; network shares round them.
    mtime_tolerance: float = Field(default=2.0, ge=0)
    # Keep a differing NAS file when it is newer than the one on this Mac.
    keep_newer: bool = False
    # How much to read and write at a time, in MiB.
    chunk_mib: int = Field(default=4, ge=1)
    # Extra attempts per file, and the wait between them in seconds.
    retries: int = Field(default=2, ge=0)
    retry_delay: float = Field(default=5.0, ge=0)

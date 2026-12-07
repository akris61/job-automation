"""Your own facts for application forms: config/applicant.yaml (copy config/applicant.example.yaml).

Read on every call, like the other config files. JOB_AUTOMATION_APPLICANT points at another file (tests use the example).
"""
from __future__ import annotations

import os
from pathlib import Path

import yaml

CONFIG = Path(__file__).resolve().parents[1] / "config"


def path() -> Path:
    if os.environ.get("JOB_AUTOMATION_APPLICANT"):
        return Path(os.environ["JOB_AUTOMATION_APPLICANT"])
    mine = CONFIG / "applicant.yaml"
    return mine if mine.exists() else CONFIG / "applicant.example.yaml"


def load() -> dict:
    return yaml.safe_load(path().read_text()) or {}


def get(key: str, default=None):
    return load().get(key, default)


def employers() -> tuple[str, ...]:
    """Lower-case names of employers on your resume: 'worked here before?' is never answered No for them."""
    return tuple(e.lower() for e in get("resume_employers", []))


def resume_filename() -> str:
    return get("resume_filename", "Resume.pdf")

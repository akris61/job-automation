import os
from pathlib import Path

# Tests run against the example applicant, never your own config/applicant.yaml.
os.environ["JOB_AUTOMATION_APPLICANT"] = str(Path(__file__).resolve().parents[1] / "config" / "applicant.example.yaml")

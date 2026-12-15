"""Run the repository's offline unit tests without a personal database or live model."""
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]

if __name__=="__main__":
    with tempfile.TemporaryDirectory() as temp:
        env = {k:v for k,v in os.environ.items() if not k.startswith("HUNING_")}
        env.update(HUNING_DB_PATH=str(Path(temp)/"unit.db"),HUNING_LLM_API_KEY="",HUNING_LLM_BASE_URL="",
                   HUNING_MEMORY_EXTRACTION_ENABLED="false")
        for role in ("SENSOR","OPERATOR","COMPANION","ADMIN"):
            env[f"HUNING_{role}_TOKEN"]=secrets.token_hex(20)
        sys.exit(subprocess.call([sys.executable,"-m","unittest","discover","-s","tests"],cwd=ROOT,env=env))

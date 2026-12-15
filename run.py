"""Run the single-user classroom build on loopback, with a separate SQLite database."""
import argparse
import os
from pathlib import Path

import uvicorn
from openai import OpenAI
from app.digital_help_config import ENDPOINT, MODEL, TIMEOUT

ROOT = Path(__file__).resolve().parent


def read_client(path):
    settings = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            key, sep, value = line.partition("=")
            if sep and key.strip() in {"HUNING_LLM_BASE_URL", "HUNING_LLM_MODEL", "HUNING_LLM_API_KEY"}:
                settings[key.strip()] = value.strip().strip("'\"")
    key = os.environ.get("HUNING_LLM_API_KEY") or settings.get("HUNING_LLM_API_KEY")
    if not key:
        return None
    url = os.environ.get("HUNING_LLM_BASE_URL") or settings.get("HUNING_LLM_BASE_URL", ENDPOINT)
    model = os.environ.get("HUNING_LLM_MODEL") or settings.get("HUNING_LLM_MODEL", MODEL)
    if url.rstrip("/") != ENDPOINT or model != MODEL:
        raise ValueError("请核对 DeepSeek 地址和模型名称")
    return OpenAI(api_key=key, base_url=ENDPOINT, timeout=TIMEOUT, max_retries=0)


def course_app(db, client):
    # The classroom page sends only explicitly selected digital-life questions to the model.
    os.environ.update(HUNING_DB_PATH=str(db), HUNING_LLM_MODEL=MODEL, HUNING_LLM_API_KEY="",
                      HUNING_LLM_BASE_URL="", HUNING_MEMORY_EXTRACTION_ENABLED="false")
    from app.main import create_app
    return create_app(db, companion_generator=False, companion_memory_extractor=False, digital_client=client)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env")
    parser.add_argument("--db", type=Path, default=ROOT / ".runtime" / "course.db")
    parser.add_argument("--port", type=int, default=8898)
    args = parser.parse_args()
    db = args.db.resolve()
    db.parent.mkdir(parents=True, exist_ok=True)
    client = read_client(args.env_file)
    try:
        print(f"http://127.0.0.1:{args.port}/companion", "DeepSeek" if client else "本地资料模式", flush=True)
        uvicorn.run(course_app(db, client), host="127.0.0.1", port=args.port, proxy_headers=False,
                    access_log=False, log_level="warning")
    finally:
        if client:
            client.close()


if __name__ == "__main__":
    main()

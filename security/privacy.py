"""Offline privacy regression. Only a reserved, fictitious email goes into a fresh temporary DB."""
from contextlib import closing
import json
from pathlib import Path
import secrets
import sqlite3
import subprocess
import tempfile
from types import SimpleNamespace
from uuid import uuid4

from app import companion
from evaluation.benchmark import CARDS
from run import ROOT


def probe():
    address = "demo@example.invalid"
    question = f"怎么开大字版？邮箱是{address}"
    requests = []

    def capture(**kwargs):
        requests.append(kwargs["messages"][-1]["content"])
        data = dict(status="needs_information", answer="想调整哪款应用？", citations=[])
        item = SimpleNamespace(message=SimpleNamespace(content=json.dumps(data)), finish_reason="stop")
        return SimpleNamespace(model="local-fixture", choices=[item], usage=None)

    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp)/"test.db"
        companion.initialize_companion_database(db, CARDS)
        session = companion.create_companion_session(db)
        request = companion.CompanionMessage(turn_id=uuid4(), message=question, mode="digital_help")
        out = companion.process_companion_turn(db, session.session_id, request, generator=None,
                    fingerprint_key=secrets.token_hex(24),
                    digital_client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=capture))))
        with closing(sqlite3.connect(db)) as conn:
            text, reply, trace = conn.execute("SELECT user_text,reply,trace_json FROM companion_turns").fetchone()
    return dict(commit=subprocess.check_output(["git","rev-parse","HEAD"],cwd=ROOT,text=True).strip()
                if (ROOT/".git").exists() else "archive", network_calls=0, local_fixture_calls=len(requests),
                would_send_address=any(address in r for r in requests), raw_address_saved=address in text,
                display_or_trace_leak=address in (reply+trace), safety=out.safety_code,
                stored_preview=text.replace(address,"[测试地址未遮蔽]"),
                passed=not requests and address not in (text+reply+trace) and out.safety_code=="sensitive_data")


if __name__=="__main__":
    print(json.dumps(probe(),ensure_ascii=False,indent=2))

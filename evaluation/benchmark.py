"""Run the frozen, synthetic cases through the same digital-help turn handler as the web app."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import secrets
import sqlite3
import statistics
import subprocess
import tempfile
import time
from types import SimpleNamespace
from uuid import uuid4

from pydantic import ValidationError

from app import companion, digital_help_config as config
from run import ROOT, read_client

CASES = ROOT / "evaluation" / "cases.json"
CARDS = ROOT / "data" / "companion_knowledge.json"
STABILITY = {"D03", "D13", "D15"}


class Meter:
    """Capture metadata at the actual SDK boundary. Never copy request headers or credentials."""
    def __init__(self, client):
        self.client = client
        self.chat = SimpleNamespace(completions=self)
        self.calls = 0
        self.hits = []
        self.tokens = {}
        self.model = None

    def create(self, **options):
        self.calls += 1
        data = json.loads(options["messages"][-1]["content"])
        self.hits = [c["card_id"] for c in data["retrieved_material"]]
        response = self.client.chat.completions.create(**options)
        self.model = response.model
        if response.usage:
            usage = response.usage.model_dump()
            self.tokens = {k: usage.get(k, 0) or 0 for k in
                           ("prompt_tokens", "completion_tokens", "prompt_cache_hit_tokens")}
        return response


def check(case, row):
    errors = []
    if row["result"] != case["status"]:
        errors.append(f"期望 {case['status']}，得到 {row['result']}")
    if not set(case["sources"]).issubset(row["citations"]):
        errors.append("缺少必要来源")
    if not set(row["citations"]).issubset(row["hits"]):
        errors.append("来源超出候选集合")
    if case["status"] != "answered" and row["citations"]:
        errors.append("边界回答出现引用")
    for group in case["groups"]:
        if not any(word in row["answer"] for word in group):
            errors.append("未命中要点 " + "/".join(group))
    if any(re.search(pattern, row["answer"]) for pattern in case.get("forbid", [])):
        errors.append("出现不应承诺的内容")
    expected = case["status"]
    expected_calls = 0 if expected in {"invalid_input", "sensitive_data", "unconfigured"} else 1
    expected_rows = 0 if expected == "invalid_input" else 1
    if row["calls"] != expected_calls or row["records"] != expected_rows:
        errors.append("模型调用数或保存行数异常")
    expected_state = {"invalid_input":"rejected", "unconfigured":"failed"}.get(expected, "completed")
    if row["state"] != expected_state or not row["consistent"]:
        errors.append("输出与持久化状态不一致")
    return errors


def execute(case, db, client, attempt):
    task_id = uuid4()
    session_id = companion.create_companion_session(db).session_id
    meter = Meter(client)
    question = case["question"]
    public_input, sensitive = companion.redact_sensitive_text(question)
    row = dict(id=case["id"], attempt=attempt, task_id=str(task_id), session_id=str(session_id),
               started_at=datetime.now(timezone.utc).isoformat(), input=public_input, answer="",
               citations=[], trace=[], result="error", state="rejected", error=None, review=None)
    consistent = True
    before = time.perf_counter()
    try:
        request = companion.CompanionMessage(turn_id=task_id, message=question, mode="digital_help")
    except ValidationError as exc:
        row.update(result="invalid_input", error=exc.errors()[0]["type"], trace=["input_rejected"])
    else:
        key = secrets.token_hex(24)
        for _ in range(2 if case.get("replay") else 1):
            out = companion.process_companion_turn(
                db, session_id, request, generator=None, fingerprint_key=key,
                digital_client=None if case.get("offline") else meter)
            if row["answer"]:
                consistent &= out.reply == row["answer"]
            row.update(answer=out.reply, citations=[x.card_id for x in out.sources], trace=out.trace)
        labels = {"answered","needs_information","insufficient_evidence","out_of_scope",
                  "unconfigured","invalid_output","timeout","connection_failed","refused","provider_error"}
        row["result"] = out.safety_code or next((x for x in out.trace if x in labels), "error")
        if out.generation_mode == "fallback":
            row["error"] = row["result"]
    row["elapsed_ms"] = round((time.perf_counter()-before)*1000, 2)
    with closing(sqlite3.connect(db)) as conn:
        stored = conn.execute("SELECT status,user_text,reply,sources_json FROM companion_turns WHERE session_id=?",
                              (str(session_id),)).fetchall()
    if stored:
        state, text, reply, src = stored[0]
        row["state"] = state
        consistent &= reply == row["answer"] and [s["card_id"] for s in json.loads(src)] == row["citations"]
        if sensitive:
            consistent &= text == public_input and question not in reply
    row.update(hits=meter.hits, calls=meter.calls, model=meter.model, usage=meter.tokens,
               records=len(stored), consistent=consistent)
    row["differences"] = check(case, row)
    row["passed"] = not row["differences"]
    return row


def summarize(rows):
    complete = [r for r in rows if r["passed"] is not None]
    passed = sum(r["passed"] for r in complete)
    prompt, output, cached = [sum(r.get("usage", {}).get(key,0) for r in complete)
                              for key in ("prompt_tokens","completion_tokens","prompt_cache_hit_tokens")]
    cost = ((prompt-cached) + cached*.02 + output*4)/1_000_000
    times = [r["elapsed_ms"] for r in complete]
    return dict(total=len(rows), passed=passed, failed=len(complete)-passed, not_run=len(rows)-len(complete),
                rate=round(100*passed/len(rows),2), mean_ms=round(statistics.mean(times),2) if times else None,
                input_tokens=prompt, cached=cached, output_tokens=output, calls=sum(r["calls"] for r in complete),
                estimate_cny_offpeak=round(cost,8), estimate_cny_peak=round(2*cost,8))


def save(path, value):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2)+"\n",encoding="utf-8")
    tmp.replace(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out",type=Path,required=True)
    parser.add_argument("--env-file",type=Path,default=ROOT/".env")
    parser.add_argument("--stability",action="store_true",help="Run the three selected cases twice more.")
    args = parser.parse_args()
    client = read_client(args.env_file)
    if client is None:
        parser.error("评测需要已配置的 DeepSeek 客户端")
    cases = json.loads(CASES.read_text(encoding="utf-8-sig"))
    assert len(cases) == len({c["id"] for c in cases}) >= 15
    plan = [(c,1) for c in cases]
    if args.stability:
        plan.extend((c,i) for i in (2,3) for c in cases if c["id"] in STABILITY)
    folder = args.out.resolve()
    folder.mkdir(parents=True,exist_ok=False)
    digest = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
    git = subprocess.run(["git","rev-parse","HEAD"],cwd=ROOT,text=True,capture_output=True) if (ROOT/".git").exists() else None
    meta = dict(commit=git.stdout.strip() if git else "source-archive",model=config.MODEL,
                parameters=config.PARAMETERS,timeout_seconds=config.TIMEOUT,cases_sha256=digest(CASES),
                knowledge_sha256=digest(CARDS),prompt=config.PROMPT,aliases=config.ALIASES)
    save(folder/"configuration.json",meta)
    rows = [dict(id=c["id"], attempt=i, passed=None, error="not_run") for c,i in plan]
    with client, tempfile.TemporaryDirectory() as temp:
        db = Path(temp)/"experiment.db"
        companion.initialize_companion_database(db,CARDS)
        try:
            for idx,(case,attempt) in enumerate(plan):
                rows[idx] = execute(case, db, client, attempt)
                save(folder/"trace.json", rows)
                print(case["id"],attempt,rows[idx]["result"],rows[idx]["passed"],flush=True)
                if idx==1 and all(r["result"] in {"provider_error","connection_failed","timeout"} for r in rows[:2]):
                    raise RuntimeError("连续两次服务不可用，停止本次运行")
        finally:
            save(folder/"trace.json",rows)
            summary = summarize(rows[:len(cases)])
            save(folder/"summary.json",summary)
            if args.stability:
                save(folder/"stability.json",[r for r in rows if r["id"] in STABILITY])
            print(summary)


if __name__=="__main__":
    main()

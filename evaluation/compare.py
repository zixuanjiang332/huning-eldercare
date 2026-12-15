"""Print one CSV row per frozen case. Only attempt 1 counts toward the headline rate."""
import csv
import json
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parents[1]


def compare(folders):
    runs=[]
    hashes=set()
    for path in folders:
        cfg=json.loads((path/"configuration.json").read_text("utf-8-sig"))
        hashes.add((cfg["cases_sha256"],cfg["knowledge_sha256"]))
        trace=json.loads((path/"trace.json").read_text("utf-8-sig"))
        runs.append({r["id"]:r for r in trace if r["attempt"]==1})
    assert len(hashes)==1 and all(r.keys()==runs[0].keys() for r in runs)
    out=csv.writer(sys.stdout,lineterminator="\n")
    out.writerow(["id"]+[f"{path.name}_{k}" for path in folders for k in ("verdict","result","ms","change")])
    for case in runs[0]:
        row=[case]
        for i,run in enumerate(runs):
            item=run[case]
            ok=item["passed"]
            old=runs[i-1][case]["passed"]
            change="base" if not i else "unmeasured" if None in (old,ok) else (
                "retained" if old and ok else "new_pass" if ok else "regression" if old else "still_failing")
            row.extend([{True:"pass",False:"fail",None:"not_run"}[ok],item.get("result"),item.get("elapsed_ms"),change])
        out.writerow(row)


if __name__=="__main__":
    folders=[Path(p) for p in sys.argv[1:]] or [ROOT/"evidence"/n for n in ("baseline","round1","round2","protected")]
    compare(folders)

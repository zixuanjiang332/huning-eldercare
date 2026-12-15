import json
import os
from contextlib import closing
from pathlib import Path

from app.main import connect_database, initialize_database


def main() -> None:
    db_path = Path(os.getenv("HUNING_DB_PATH", "data/huning.db"))
    initialize_database(db_path)

    with closing(connect_database(db_path)) as connection:
        connection.execute(
            """
            INSERT INTO resident_profiles (
                resident_id, communication_preferences_json, approved_care_notes_json,
                data_classification, source, reviewed_by, reviewed_at
            ) VALUES (?, ?, ?, 'synthetic', ?, ?, ?)
            ON CONFLICT(resident_id) DO UPDATE SET
                communication_preferences_json = excluded.communication_preferences_json,
                approved_care_notes_json = excluded.approved_care_notes_json,
                data_classification = excluded.data_classification,
                source = excluded.source,
                reviewed_by = excluded.reviewed_by,
                reviewed_at = excluded.reviewed_at
            """,
            (
                "resident-017",
                json.dumps(["从正面接近", "使用简短句子"], ensure_ascii=False),
                json.dumps(
                    ["演示资料：正式护理计划尚未录入，不得据此做医学判断。"],
                    ensure_ascii=False,
                ),
                "synthetic-demo-v1",
                "demo-reviewer",
                "2026-08-07T21:00:00+08:00",
            ),
        )
        connection.execute(
            """
            INSERT INTO approved_sops (
                sop_id, event_type, title, version, content, source,
                reviewed_by, reviewed_at, review_due_at, active
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
            ON CONFLICT(sop_id, version) DO UPDATE SET
                event_type = excluded.event_type,
                title = excluded.title,
                content = excluded.content,
                source = excluded.source,
                reviewed_by = excluded.reviewed_by,
                reviewed_at = excluded.reviewed_at,
                review_due_at = excluded.review_due_at,
                active = excluded.active
            """,
            (
                "sop-fall-demo",
                "elder.fall.detected.v1",
                "跌倒事件软件联调流程（非临床 SOP）",
                "demo-1.0",
                "护理员到场后记录时间，并按本机构经专业人员审核的正式流程处理；"
                "如果正式流程尚未录入，Agent 必须停止生成具体处置步骤并提示人工处理。",
                "synthetic-demo-v1",
                "demo-reviewer",
                "2026-08-07T21:00:00+08:00",
                "2027-12-31T23:59:59+08:00",
            ),
        )
        connection.commit()

    print(f"已向 {db_path} 写入合成档案和非临床演示流程。")


if __name__ == "__main__":
    main()

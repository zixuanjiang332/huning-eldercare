"""Local storage maintenance; restore requires an explicit stopped-service flag."""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import storage


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", help="数据库绝对路径；省略使用环境变量／默认本机目录")
    parser.add_argument("--backup", action="store_true", help="生成并验证一次快照")
    parser.add_argument("--restore", type=Path, help="恢复指定快照；先关闭服务")
    parser.add_argument("--service-stopped", action="store_true")
    args = parser.parse_args()
    from app.main import load_project_environment
    load_project_environment()
    path = storage.resolve_database_path(args.db)
    if args.restore:
        result = storage.restore_snapshot(path, args.restore, service_stopped=args.service_stopped)
    elif args.backup:
        result = storage.maintenance(path, force=True)
    else:
        result = storage.get_storage_status(path)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

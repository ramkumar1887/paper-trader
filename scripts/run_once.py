import asyncio
import json
import shutil
from pathlib import Path

from app import db
from app.main import run_all_strategies

ROOT = Path(__file__).resolve().parent.parent
DOCS_DIR = ROOT / "docs"


async def main() -> None:
    db.init_db()
    await run_all_strategies()
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    snapshot = db.fetch_dashboard_snapshot()
    (DOCS_DIR / "snapshot.json").write_text(json.dumps(snapshot, indent=2), encoding="utf-8")
    shutil.copyfile(ROOT / "app" / "static" / "index.html", DOCS_DIR / "index.html")
    print("Updated docs/snapshot.json and docs/index.html")


if __name__ == "__main__":
    asyncio.run(main())

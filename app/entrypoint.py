"""Container entrypoint supporting both full Postgres+Redis and standalone SQLite modes."""
from __future__ import annotations

import gzip
import os
import shutil
from pathlib import Path

import uvicorn

ROOT = Path(__file__).resolve().parent.parent
GZ_DB = ROOT / "data" / "vercel_db" / "jobradar.db.gz"
DEFAULT_DB = ROOT / "data" / "jobradar.db"


def bootstrap_sqlite():
    target = Path(os.getenv("SQLITE_PATH", str(DEFAULT_DB)))
    if not target.exists() and GZ_DB.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".part")
        with gzip.open(GZ_DB, "rb") as f_in, open(tmp, "wb") as f_out:
            shutil.copyfileobj(f_in, f_out, length=1024 * 1024)
        tmp.replace(target)
        print(f"bootstrapped SQLite snapshot -> {target}", flush=True)


def main():
    if os.getenv("JOBRADAR_MODE", "").lower() == "sqlite" or (
        not os.getenv("DATABASE_URL", "").startswith("postgres") and GZ_DB.exists()
    ):
        os.environ.setdefault("JOBRADAR_MODE", "sqlite")
        bootstrap_sqlite()
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("app.api:app", host="0.0.0.0", port=port)


if __name__ == "__main__":
    main()

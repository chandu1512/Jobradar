"""Vercel Serverless FastAPI entrypoint for JobRadar.

Decompresses the compact SQLite snapshot (data/vercel_db/jobradar.db.gz) into
/tmp once per cold start, then exposes the full FastAPI application in standalone mode.
"""
from __future__ import annotations

import gzip
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GZ_DB = ROOT / "data" / "vercel_db" / "jobradar.db.gz"
TMP_DB = Path("/tmp/jobradar.db")

if GZ_DB.exists() and not os.getenv("SQLITE_PATH"):
    if not TMP_DB.exists() or TMP_DB.stat().st_size == 0:
        tmp_partial = Path("/tmp/jobradar.db.part")
        with gzip.open(GZ_DB, "rb") as f_in, open(tmp_partial, "wb") as f_out:
            shutil.copyfileobj(f_in, f_out, length=1024 * 1024)
        tmp_partial.replace(TMP_DB)
    os.environ["SQLITE_PATH"] = str(TMP_DB)

os.environ.setdefault("JOBRADAR_MODE", "sqlite")
sys.path.insert(0, str(ROOT))

from app.api import app  # noqa: E402, F401

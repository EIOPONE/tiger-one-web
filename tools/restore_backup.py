"""Restore a Tiger One backup zip into a FRESH, EMPTY database.

    DATABASE_URL=postgresql://...   UPLOAD_DIR=/path/to/uploads \
    python tools/restore_backup.py tiger-one-backup-2026-12-28_0600.zip

Run from the project folder. Refuses to run against a database that already has data.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import backup  # noqa: E402
from app.database import engine  # noqa: E402
from app.main import UPLOAD_DIR  # noqa: E402

if len(sys.argv) != 2:
    sys.exit(__doc__)
m = backup.restore_backup(engine, Path(sys.argv[1]), UPLOAD_DIR)
print(f"Restored {m['rows']} rows across {len(m['tables'])} tables and {m['upload_files']} upload files (backup made {m['created_at']}).")

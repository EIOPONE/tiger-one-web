"""Full-system backup: every table (as JSON lines) + the uploads folder (POD
signatures, delivery photos) in one zip, built by the app itself.

Why in-app and not pg_dump: it needs no database tools or database firewall
holes — the home Synology just fetches a zip over HTTPS with a secret token —
and it carries the signature/photo files, which live outside the database and
which a database backup alone would miss. It is DB-agnostic (SQLite in dev,
Postgres in production) and restore_backup() loads it back into either.
"""
from __future__ import annotations

import base64
import json
import tempfile
import zipfile
from datetime import date, datetime, time, timezone
from decimal import Decimal
from pathlib import Path

from sqlalchemy import insert, select, text
from sqlalchemy.engine import Engine

from .models import Base

FORMAT_VERSION = 1


def _encode(value):
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return {"$dec": str(value)}
    if isinstance(value, datetime):
        return {"$dt": value.isoformat()}
    if isinstance(value, date):
        return {"$d": value.isoformat()}
    if isinstance(value, time):
        return {"$t": value.isoformat()}
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"$b": base64.b64encode(bytes(value)).decode()}
    return str(value)


def _decode(value):
    if isinstance(value, dict) and len(value) == 1:
        (k, v), = value.items()
        if k == "$dec":
            return Decimal(v)
        if k == "$dt":
            return datetime.fromisoformat(v)
        if k == "$d":
            return date.fromisoformat(v)
        if k == "$t":
            return time.fromisoformat(v)
        if k == "$b":
            return base64.b64decode(v)
    return value


def create_backup(engine: Engine, upload_dir: Path, dest: Path | None = None) -> Path:
    """Writes the backup zip and returns its path (a temp file unless dest given)."""
    if dest is None:
        fh = tempfile.NamedTemporaryFile(prefix="tiger-one-backup-", suffix=".zip", delete=False)
        fh.close()
        dest = Path(fh.name)
    counts: dict[str, int] = {}
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf, engine.connect() as conn:
        for table in Base.metadata.sorted_tables:
            n = 0
            with zf.open(f"data/{table.name}.jsonl", "w") as out:
                for row in conn.execute(select(table)).mappings():
                    out.write((json.dumps({c: _encode(row[c]) for c in row.keys()}) + "\n").encode())
                    n += 1
            counts[table.name] = n
        files = 0
        if upload_dir.exists():
            for f in sorted(upload_dir.rglob("*")):
                if f.is_file():
                    zf.write(f, f"uploads/{f.relative_to(upload_dir).as_posix()}")
                    files += 1
        zf.writestr("manifest.json", json.dumps({
            "format": FORMAT_VERSION, "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "tables": counts, "rows": sum(counts.values()), "upload_files": files,
        }, indent=2))
    return dest


def read_manifest(path: Path) -> dict:
    with zipfile.ZipFile(path) as zf:
        return json.loads(zf.read("manifest.json"))


def verify_backup(path: Path) -> dict:
    """Integrity check: zip CRCs are good and every table's row count matches the manifest."""
    with zipfile.ZipFile(path) as zf:
        bad = zf.testzip()
        if bad:
            raise ValueError(f"Corrupt backup (bad file: {bad})")
        manifest = json.loads(zf.read("manifest.json"))
        for name, expected in manifest["tables"].items():
            got = sum(1 for _ in zf.open(f"data/{name}.jsonl"))
            if got != expected:
                raise ValueError(f"Table {name}: {got} rows in file, manifest says {expected}")
    return manifest


def restore_backup(engine: Engine, path: Path, upload_dir: Path) -> dict:
    """Loads a backup into an EMPTY database (tables are created if missing) and
    copies the upload files back. Refuses to touch a database that already has
    data, so it can never overwrite a live system by accident."""
    manifest = verify_backup(path)
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if conn.execute(select(table).limit(1)).first() is not None:
                raise RuntimeError(f"Database is not empty (table {table.name} has rows). Restore into a fresh database.")
        with zipfile.ZipFile(path) as zf:
            for table in Base.metadata.sorted_tables:
                if table.name not in manifest["tables"]:
                    continue
                batch = []
                for line in zf.open(f"data/{table.name}.jsonl"):
                    row = {k: _decode(v) for k, v in json.loads(line).items() if k in table.c}
                    batch.append(row)
                    if len(batch) >= 500:
                        conn.execute(insert(table), batch)
                        batch = []
                if batch:
                    conn.execute(insert(table), batch)
        if engine.dialect.name == "postgresql":
            # Rows were inserted with explicit ids, so move each sequence past the highest id.
            for table in Base.metadata.sorted_tables:
                for col in table.primary_key.columns:
                    if col.type.python_type is int:
                        conn.execute(text(
                            f"SELECT setval(pg_get_serial_sequence('{table.name}', '{col.name}'), "
                            f"COALESCE((SELECT MAX({col.name}) FROM {table.name}), 1))"
                        ))
    with zipfile.ZipFile(path) as zf:
        for name in zf.namelist():
            if name.startswith("uploads/") and not name.endswith("/"):
                target = upload_dir / name[len("uploads/"):]
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(zf.read(name))
    return manifest

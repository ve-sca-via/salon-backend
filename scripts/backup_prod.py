"""
Back up the production database and public uploads to this computer.

    mise -E prod exec -- python scripts/backup_prod.py           # once a day; skips if today's exists
    mise -E prod exec -- python scripts/backup_prod.py --force   # another one now

Read-only on production. Writes to G:/vescavia/backups/lubist-prod (override with
LUBIST_BACKUP_DIR), outside every repo, because the dump holds customer data:
never commit, upload or share it. Restoring: docs/BACKUP_AND_RESTORE.md.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

PROJECT = "xqtaebvovddqzagnyewo"
ROOT = Path(os.environ.get("LUBIST_BACKUP_DIR", "G:/vescavia/backups/lubist-prod"))
PG_BIN = Path(os.environ.get("PG_BIN", "C:/Program Files/PostgreSQL/17/bin"))
SCHEMAS = ("public", "auth", "storage", "supabase_migrations")


def connection() -> dict[str, str]:
    """Temporary login the Supabase CLI creates for a dump. Never print it."""
    cli = shutil.which("supabase") or sys.exit("supabase CLI not found; run through `mise -E prod exec --`")
    out = subprocess.run([cli, "db", "dump", "--project-ref", PROJECT, "--dry-run"],
                         capture_output=True, text=True, encoding="utf-8", timeout=120)
    found = dict(re.findall(r'^export (PG\w+)="(.*)"$', out.stdout, re.M))
    # Newer CLIs put the project ref in PGHOST instead of PGUSER.
    if "PGPASSWORD" not in found or PROJECT not in found.get("PGUSER", "") + found.get("PGHOST", ""):
        sys.exit("The Supabase CLI gave no production login. Is SUPABASE_ACCESS_TOKEN set (mise -E prod)?")
    return {**os.environ, **found, "PGSSLMODE": "require", "PGCLIENTENCODING": "UTF8"}


def run(tool: str, *args: str, env: dict | None = None) -> str:
    done = subprocess.run([str(PG_BIN / f"{tool}.exe"), *args], env=env, capture_output=True,
                          text=True, encoding="utf-8", timeout=900)
    if done.returncode:
        sys.exit(f"{tool} failed: {done.stderr.strip()[-800:]}")
    return done.stdout


def sql(query: str, env: dict) -> list[list[str]]:
    text = run("psql", "-XAtq", "-F", "\t", "-v", "ON_ERROR_STOP=1", "-c", "SET ROLE postgres", "-c", query, env=env)
    return [line.split("\t") for line in text.splitlines() if line]


def live_counts(env: dict) -> dict[str, int]:
    tables = sql("SELECT format('%I.%I', schemaname, tablename) FROM pg_tables "
                 "WHERE schemaname IN ('public', 'auth') "
                 # Tables an extension owns (PostGIS) come back with the extension, so dumps skip them.
                 "AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.deptype = 'e' "
                 "AND d.objid = format('%I.%I', schemaname, tablename)::regclass) "
                 "AND has_table_privilege(format('%I.%I', schemaname, tablename), 'SELECT') ORDER BY 1", env)
    union = " UNION ALL ".join(f"SELECT '{t[0]}', count(*) FROM {t[0]}" for t in tables)
    return {name: int(count) for name, count in sql(union, env)}


def dumped_counts(dump: Path) -> dict[str, int]:
    """Read the whole dump back, which also proves it is not cut short."""
    script = dump.with_suffix(".check.sql")
    try:
        run("pg_restore", "--data-only", "-f", str(script), str(dump))
        counts, table = {}, None
        with script.open(encoding="utf-8", newline="\n") as lines:
            for line in lines:
                if table is None:
                    if match := re.match(r"COPY (\S+) \(.*\) FROM stdin;", line):
                        table = match[1]
                        counts[table] = 0
                elif line.rstrip("\r\n") == "\\.":
                    table = None
                else:
                    counts[table] += 1
        return counts
    finally:
        script.unlink(missing_ok=True)


def copy_files(env: dict) -> dict:
    """Mirror public buckets. Only new or changed files download; nothing is ever deleted."""
    rows = sql("SELECT o.bucket_id, o.name, coalesce((o.metadata->>'size')::bigint, 0), b.public "
               "FROM storage.objects o JOIN storage.buckets b ON b.id = o.bucket_id", env)
    failed, fetched, todo = [], 0, []
    for bucket, name, size, public in rows:
        if public != "t":
            continue
        target = ROOT / "files" / bucket / urllib.parse.quote(name, safe="/ ()")
        if not (target.exists() and target.stat().st_size == int(size)):
            todo.append((bucket, name, int(size), target))

    def fetch(item) -> str | None:
        bucket, name, size, target = item
        url = f"https://{PROJECT}.supabase.co/storage/v1/object/public/{bucket}/{urllib.parse.quote(name)}"
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "backup"}), timeout=60) as r:
                data = r.read()
            if len(data) != size:
                return f"{bucket}/{name}: got {len(data)} of {size} bytes"
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():  # replaced on the server: keep the old copy too
                target.rename(target.with_name(f"{target.name}.{datetime.now():%Y%m%d%H%M%S}.old"))
            target.write_bytes(data)
        except Exception as exc:
            return f"{bucket}/{name}: {exc}"
        return None

    with ThreadPoolExecutor(6) as pool:
        for problem in pool.map(fetch, todo):
            if problem:
                failed.append(problem)
            else:
                fetched += 1
    return {"public_total": sum(r[3] == "t" for r in rows), "downloaded": fetched, "failed": failed,
            "private_not_copied": sum(r[3] != "t" for r in rows)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--force", action="store_true", help="back up even if today already has one")
    args = parser.parse_args()

    now = datetime.now()
    done = sorted((ROOT / "database").glob(f"{now:%Y-%m-%d}_*/OK.json"))
    if done and not args.force:
        print(f"Today's backup already exists: {done[-1].parent}")
        return

    env = connection()
    folder = ROOT / "database" / f"{now:%Y-%m-%d_%H%M%S}"
    folder.mkdir(parents=True)
    dump = folder / "lubist.dump"
    with ThreadPoolExecutor(2) as pool:
        files_job = pool.submit(copy_files, env)
        before = live_counts(env)
        run("pg_dump", "--format=custom", "--role=postgres", "--no-password",
            *(f"--schema={s}" for s in SCHEMAS), "-f", str(dump), env=env)
        after, saved = live_counts(env), dumped_counts(dump)
        files = files_job.result()

    # A busy table may change while the dump runs, so accept anything between the two counts.
    wrong = {t: {"live": [before.get(t), n], "dump": saved.get(t)} for t, n in after.items()
             if not min(before.get(t, n), n) <= saved.get(t, -1) <= max(before.get(t, n), n)}
    report = {"taken": now.isoformat(timespec="seconds"), "tables_checked": len(after),
              "rows": sum(saved.values()), "bytes": dump.stat().st_size, "mismatches": wrong, "files": files}
    ok = not wrong and after and not files["failed"]
    (folder / ("OK.json" if ok else "FAILED.json")).write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    print(f"{'Backup OK' if ok else 'BACKUP HAS PROBLEMS'}: {folder}")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()

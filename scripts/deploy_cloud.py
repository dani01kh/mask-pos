"""Back up D1, apply additive schema updates, and deploy the tested cloud API."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tomllib
import uuid
from urllib.parse import urlsplit

import requests

PROJECT = Path(__file__).resolve().parents[1]
CLOUD = PROJECT / "cloudflare-pos-api"


def wrangler(*arguments):
    executable = "npx.cmd" if os.name == "nt" else "npx"
    result = subprocess.run([executable, "--yes", "wrangler", *arguments], cwd=CLOUD,
        capture_output=True, text=True, timeout=240,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    if result.returncode:
        raise RuntimeError((result.stderr + "\n" + result.stdout).strip())
    return result.stdout


def statements(text):
    pending = ""
    for line in text.splitlines(keepends=True):
        pending += line
        if sqlite3.complete_statement(pending):
            yield pending.strip()
            pending = ""
    if pending.strip():
        yield pending.strip()


def additive_migration(export):
    with closing(sqlite3.connect(":memory:")) as existing, closing(sqlite3.connect(":memory:")) as desired:
        for statement in statements(export):
            body = statement.lstrip()
            while body.startswith("--"):
                body = body.partition("\n")[2].lstrip()
            if body.upper().startswith("CREATE TABLE"):
                existing.execute(body)
        desired.executescript((CLOUD / "schema.sql").read_text(encoding="utf-8"))
        for filename in ["schema_upgrade_brand_location.sql", "schema_upgrade_discount_history.sql", "schema_upgrade_2026_07_11.sql", "schema_upgrade_2026_11_20.sql"]:
            for statement in statements((CLOUD / filename).read_text(encoding="utf-8")):
                try:
                    desired.execute(statement)
                except sqlite3.OperationalError as exc:
                    if "duplicate column name" not in str(exc):
                        raise
        table_names = {row[0] for row in existing.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        migration = []
        for table, definition in desired.execute("SELECT name,sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
            if table not in table_names:
                migration.append(definition + ";")
                continue
            current = {row[1] for row in existing.execute(f'PRAGMA table_info("{table}")')}
            for _, name, kind, required, default, primary_key in desired.execute(f'PRAGMA table_info("{table}")'):
                if name in current:
                    continue
                if primary_key:
                    raise ValueError(f"The existing {table} primary key requires manual migration")
                definition = f'ALTER TABLE "{table}" ADD COLUMN "{name}" {kind}'
                if required:
                    definition += " NOT NULL"
                if default is not None:
                    definition += " DEFAULT " + default
                migration.append(definition + ";")
        for definition, in desired.execute("SELECT sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL"):
            migration.append(definition.replace("CREATE UNIQUE INDEX ", "CREATE UNIQUE INDEX IF NOT EXISTS ", 1).replace("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ", 1) + ";")
    return "\n".join(migration) + "\n"


def deploy(repairs=None):
    wrangler("whoami")  # Stop before any changes if the account is disconnected.
    config = tomllib.loads((CLOUD / "wrangler.toml").read_text(encoding="utf-8"))
    database = config["d1_databases"][0]["database_name"]
    evidence = PROJECT / ".codex-diagnostics" / ("cloud-deploy-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8])
    evidence.mkdir(parents=True)
    backup = evidence / "before-deploy.sql"
    wrangler("d1", "export", database, "--remote", "--output", str(backup), "--skip-confirmation")
    migration = evidence / "additive-migration.sql"
    migration.write_text(additive_migration(backup.read_text(encoding="utf-8")), encoding="utf-8")
    wrangler("d1", "execute", database, "--remote", "--file", str(migration), "--yes")
    if repairs:
        wrangler("d1", "execute", database, "--remote", "--file", str(Path(repairs).resolve()), "--yes")
        checks = """SELECT
            (SELECT COUNT(*) FROM returns r LEFT JOIN sales s ON s.id=r.original_sale_id WHERE s.id IS NULL) AS missing_return_sales,
            (SELECT COUNT(*) FROM cash_shifts c LEFT JOIN employees e ON e.id=c.employee_id WHERE c.employee_id IS NOT NULL AND e.id IS NULL) AS missing_shift_employees,
            (SELECT COUNT(*) FROM bons b LEFT JOIN sales s ON s.id=b.original_sale_id WHERE b.original_sale_id IS NOT NULL AND s.id IS NULL) AS missing_voucher_sales,
            (SELECT COUNT(*) FROM bons b LEFT JOIN employees e ON e.id=b.issued_by_employee_id WHERE b.issued_by_employee_id IS NOT NULL AND e.id IS NULL) AS missing_voucher_employees,
            (SELECT COUNT(*) FROM bon_redemptions b LEFT JOIN sales s ON s.id=b.sale_id WHERE b.sale_id IS NOT NULL AND s.id IS NULL) AS missing_redemption_sales,
            (SELECT COUNT(*) FROM return_items ri JOIN returns r ON r.id=ri.return_id LEFT JOIN sale_items si ON si.id=ri.sale_item_id WHERE si.id IS NULL OR si.sale_id<>r.original_sale_id) AS unverified_return_lines"""
        verification = json.loads(wrangler("d1", "execute", database, "--remote", "--command", checks, "--json"))
        results = verification[0]["results"][0]
        (evidence / "reference-validation.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
        if any(int(value) for value in results.values()):
            raise RuntimeError("Cloud reference verification needs further review; the Worker was not published. See " + str(evidence))
    output = wrangler("deploy", "--keep-vars")
    (evidence / "deployment.txt").write_text(output, encoding="utf-8")
    cloud_config = json.loads((PROJECT / "cloudflare_pos_config.json").read_text(encoding="utf-8-sig"))
    origin = urlsplit(cloud_config["rest_url"])
    response = requests.get(f"{origin.scheme}://{origin.netloc}/health", timeout=15)
    response.raise_for_status()
    if response.json().get("sync_protocol") != 2:
        raise RuntimeError("The deployed API did not confirm protocol 2")
    print("Cloud protocol 2 deployed and verified. Database backup:", backup)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repairs", type=Path, help="Reviewed private reference-repair SQL")
    args = parser.parse_args()
    deploy(args.repairs)

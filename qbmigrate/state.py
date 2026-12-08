"""Resumable migration state: source-record -> QBO Id maps, plus a CSV audit report."""
from __future__ import annotations

import csv
import json
import os
from datetime import datetime, timezone
from pathlib import Path


class State:
    def __init__(self, directory: Path, realm_id: str):
        # One state folder per QBO company so a sandbox run never leaks into production.
        self.dir = directory / realm_id
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "id_map.json"
        self.data: dict = json.loads(self.path.read_text()) if self.path.is_file() else {}
        for k in ("accounts", "customers", "items", "items_skipped", "invoices", "payments", "deactivate"):
            self.data.setdefault(k, {})
        self.report_path = self.dir / "report.csv"
        new = not self.report_path.is_file()
        self._report = self.report_path.open("a", newline="")
        self._writer = csv.writer(self._report)
        if new:
            self._writer.writerow(["timestamp", "entity", "source", "result", "qbo_id", "message"])

    def __getitem__(self, key: str) -> dict:
        return self.data[key]

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, sort_keys=True))
        os.replace(tmp, self.path)

    def log(self, entity: str, source: str, result: str, qbo_id: str = "", message: str = "") -> None:
        self._writer.writerow([datetime.now(timezone.utc).isoformat(timespec="seconds"),
                               entity, source, result, qbo_id, message])
        self._report.flush()

    def close(self) -> None:
        self.save()
        self._report.close()

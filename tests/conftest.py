"""pytest 全局夹具：每个测试使用独立临时数据库。"""
import os
import sys
import tempfile

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.main import app  # noqa: E402


@pytest.fixture()
def client(monkeypatch):
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    monkeypatch.setenv("INSPECTION_DB", tmp.name)
    with TestClient(app) as c:
        yield c
    for suffix in ("", "-wal", "-shm"):
        try:
            os.unlink(tmp.name + suffix)
        except FileNotFoundError:
            pass


def csv_bytes(header, rows):
    lines = [",".join(header)]
    lines += [",".join(str(v) for v in r) for r in rows]
    return ("\n".join(lines) + "\n").encode("utf-8")


SAMPLE = [
    ("M1", "F-A", 100.0, 5),
    ("M1", "F-B", 200.0, 6),
    ("M2", "F-A", 300.0, 9),
]
SAMPLE_TOTALS = (600.0, 20)


@pytest.fixture()
def imported_day(client):
    """已导入一天数据，返回该 UTC 日。"""
    day = "2026-11-20"
    resp = client.post(
        "/api/imports",
        data={"day": day},
        files={"file": ("shift.csv", csv_bytes(
            ["机台", "布种", "验布米数", "疵点数"], SAMPLE), "text/csv")},
    )
    assert resp.status_code == 200, resp.text
    return day

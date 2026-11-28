"""导入相关：每天一份、CSV 解析、封存后拒绝导入。"""
from conftest import SAMPLE, SAMPLE_TOTALS, csv_bytes


def test_import_basic_and_density(client, imported_day):
    resp = client.post("/api/query", json={
        "start_day": imported_day, "end_day": imported_day,
    })
    assert resp.status_code == 200
    data = resp.json()
    assert (data["total_meters"], data["total_defects"]) == SAMPLE_TOTALS
    # 密度 = 总疵点 / 总米数
    assert data["density"] == 20 / 600
    assert data["per_day"][0]["source"] == "detail"


def test_import_only_one_file_per_day(client, imported_day):
    resp = client.post(
        "/api/imports",
        data={"day": imported_day},
        files={"file": ("x.csv", csv_bytes(
            ["machine", "fabric", "meters", "defects"], SAMPLE), "text/csv")},
    )
    assert resp.status_code == 409
    assert "每天只收一份" in resp.json()["error"]


def test_import_headerless_and_english_headers(client):
    # 无表头四列
    r1 = client.post(
        "/api/imports",
        data={"day": "2026-11-21"},
        files={"file": ("a.csv", b"M1,F-A,100,2\nM2,F-B,50,1\n", "text/csv")},
    )
    assert r1.status_code == 200, r1.text
    # 英文表头另一天
    r2 = client.post(
        "/api/imports",
        data={"day": "2026-11-22"},
        files={"file": ("b.csv", csv_bytes(
            ["machine", "fabric", "meters", "defects"], SAMPLE), "text/csv")},
    )
    assert r2.status_code == 200, r2.text


def test_import_bad_rows_rollback_whole_file(client):
    bad = b"machine,fabric,meters,defects\nM1,F-A,100,2\nM2,F-B,-5,x\n"
    resp = client.post(
        "/api/imports",
        data={"day": "2026-11-23"},
        files={"file": ("bad.csv", bad, "text/csv")},
    )
    assert resp.status_code == 400
    errors = resp.json()["details"]["errors"]
    assert any("米数" in e for e in errors)
    assert any("疵点" in e for e in errors)
    # 整批回滚：该日没有任何导入痕迹
    assert client.get("/api/imports").json() == []


def test_import_bad_date(client):
    resp = client.post(
        "/api/imports",
        data={"day": "2026/11/20"},
        files={"file": ("a.csv", b"M1,F-A,100,2\n", "text/csv")},
    )
    assert resp.status_code == 400


def test_import_empty_file_rejected(client):
    resp = client.post(
        "/api/imports",
        data={"day": "2026-11-23"},
        files={"file": ("empty.csv", b"\n  \n", "text/csv")},
    )
    assert resp.status_code == 400
    assert "为空" in resp.json()["error"]


def test_import_gbk_encoded_chinese_header(client):
    raw = "机台,布种,验布米数,疵点数\n一号机,帆布,120,3\n".encode("gbk")
    resp = client.post(
        "/api/imports",
        data={"day": "2026-11-24"},
        files={"file": ("gbk.csv", raw, "application/octet-stream")},
    )
    assert resp.status_code == 200, resp.text
    data = client.post("/api/query", json={
        "start_day": "2026-11-24", "end_day": "2026-11-24"}).json()
    assert data["total_meters"] == 120 and data["total_defects"] == 3


def test_query_returns_every_day_including_no_data(client, imported_day):
    # 区间跨三天，仅中间一天有数据
    data = client.post("/api/query", json={
        "start_day": "2026-11-19", "end_day": "2026-11-21"}).json()
    assert [d["day"] for d in data["per_day"]] == [
        "2026-11-19", "2026-11-20", "2026-11-21"]
    assert data["per_day"][0]["source"] is None
    assert data["per_day"][2]["source"] is None


def test_import_rejected_after_sealed(client, imported_day):
    client.post("/api/reports", json={
        "name": "r", "start_day": imported_day, "end_day": imported_day,
    })
    seal = client.post("/api/seals", json={"day": imported_day, "dimension": "machine"})
    assert seal.status_code == 200, seal.text
    again = client.post(
        "/api/imports",
        data={"day": imported_day},
        files={"file": ("a.csv", csv_bytes(
            ["machine", "fabric", "meters", "defects"], SAMPLE), "text/csv")},
    )
    assert again.status_code == 409
    assert "封存" in again.json()["error"]

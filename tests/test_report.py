"""登记拦截与查询不漏算/不重复计算。"""
from conftest import csv_bytes


def _import(client, day, rows):
    resp = client.post(
        "/api/imports",
        data={"day": day},
        files={"file": ("s.csv", csv_bytes(
            ["machine", "fabric", "meters", "defects"], rows), "text/csv")},
    )
    assert resp.status_code == 200, resp.text


def test_register_blocked_by_sealed_dimension_with_dates(client):
    day1, day2, day3 = "2026-11-20", "2026-11-21", "2026-11-22"
    _import(client, day1, [("M1", "F-A", 100, 2)])
    _import(client, day2, [("M2", "F-B", 100, 4)])
    _import(client, day3, [("M3", "F-C", 100, 6)])
    # 无筛选报表保证两天都可按机台封存
    client.post("/api/reports", json={
        "name": "all", "start_day": day1, "end_day": day3})
    client.post("/api/seals", json={"day": day1, "dimension": "machine"})
    client.post("/api/seals", json={"day": day2, "dimension": "fabric"})

    # 新报表带布种筛选：day1 按机台封存 -> 拒绝并指出日期
    r = client.post("/api/reports", json={
        "name": "fabric-only", "start_day": day1, "end_day": day3,
        "fabric": "F-A"})
    assert r.status_code == 409
    blocked = [b["day"] for b in r.json()["details"]["blocked_sealed_days"]]
    assert blocked == [day1]

    # 带机台筛选：day2 按布种封存 -> 拒绝并指出日期
    r = client.post("/api/reports", json={
        "name": "machine-only", "start_day": day1, "end_day": day3,
        "machine": "M1"})
    assert r.status_code == 409
    blocked = [b["day"] for b in r.json()["details"]["blocked_sealed_days"]]
    assert blocked == [day2]

    # 无筛选报表与两种封存都兼容，仍可登记
    ok = client.post("/api/reports", json={
        "name": "ok", "start_day": day1, "end_day": day3})
    assert ok.status_code == 201


def test_register_validates_date_range(client):
    r = client.post("/api/reports", json={
        "name": "bad", "start_day": "2026-11-22", "end_day": "2026-11-20"})
    assert r.status_code == 400


def test_query_counts_each_day_once_across_detail_and_summary(client):
    # 三天数据：day1 明细，day2 封存（机台），day3 明细
    day1, day2, day3 = "2026-11-20", "2026-11-21", "2026-11-22"
    _import(client, day1, [("M1", "F-A", 100, 2), ("M2", "F-A", 100, 4)])
    _import(client, day2, [("M1", "F-A", 300, 6)])
    _import(client, day3, [("M1", "F-A", 50, 1)])
    client.post("/api/reports", json={
        "name": "all", "start_day": day1, "end_day": day3})
    client.post("/api/seals", json={"day": day2, "dimension": "machine"})

    # 登记一张跨三天的报表，明细+汇总混合取数
    rid = client.post("/api/reports", json={
        "name": "span", "start_day": day1, "end_day": day3}).json()["id"]
    data = client.get(f"/api/reports/{rid}").json()
    # 米数 100+100+300+50=550，疵点 2+4+6+1=13，既不漏也不重
    assert data["total_meters"] == 550
    assert data["total_defects"] == 13
    assert data["density"] == 13 / 550
    sources = {d["day"]: d["source"] for d in data["per_day"]}
    assert sources[day1] == "detail"
    assert sources[day2] == "summary:machine"
    assert sources[day3] == "detail"


def test_machine_filter_works_after_machine_seal(client):
    day1, day2 = "2026-11-20", "2026-11-21"
    _import(client, day1, [("M1", "F-A", 100, 2), ("M2", "F-A", 100, 8)])
    _import(client, day2, [("M1", "F-B", 100, 4)])
    client.post("/api/reports", json={
        "name": "m1", "start_day": day1, "end_day": day2, "machine": "M1"})
    client.post("/api/seals", json={"day": day1, "dimension": "machine"})
    rid = client.post("/api/reports", json={
        "name": "m1b", "start_day": day1, "end_day": day2,
        "machine": "M1"}).json()["id"]
    data = client.get(f"/api/reports/{rid}").json()
    # 只计 M1：day1 疵点 2 / 米 100，day2 疵点 4 / 米 100
    assert data["total_meters"] == 200
    assert data["total_defects"] == 6


def test_ad_hoc_query_warns_unsourceable_sealed_day(client):
    day = "2026-11-20"
    _import(client, day, [("M1", "F-A", 100, 2)])
    client.post("/api/reports", json={
        "name": "all", "start_day": day, "end_day": day})
    client.post("/api/seals", json={"day": day, "dimension": "machine"})
    # 按布种的临时查询：封存日无法取数，明确列出且不计入合计
    r = client.post("/api/query", json={
        "start_day": day, "end_day": day, "fabric": "F-A"})
    assert r.status_code == 200
    data = r.json()
    assert data["unsourceable_sealed_days"][0]["day"] == day
    assert data["total_meters"] == 0 and data["total_defects"] == 0
    assert data["density"] is None


def test_missing_report_404(client):
    assert client.get("/api/reports/999").status_code == 400


def test_zero_meters_density_is_none(client):
    day = "2026-11-20"
    _import(client, day, [("M1", "F-A", 0, 0)])
    r = client.post("/api/query",
                    json={"start_day": day, "end_day": day}).json()
    assert r["total_meters"] == 0 and r["density"] is None

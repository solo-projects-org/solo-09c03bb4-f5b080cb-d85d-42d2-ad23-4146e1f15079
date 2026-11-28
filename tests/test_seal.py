"""封存规则：供数校验、两维度障碍清单、整日替换、只留一份。"""
from conftest import SAMPLE_TOTALS, csv_bytes


def _register(client, day, machine=None, fabric=None, name=None):
    body = {"name": name or f"r-{machine}-{fabric}",
            "start_day": day, "end_day": day}
    if machine:
        body["machine"] = machine
    if fabric:
        body["fabric"] = fabric
    resp = client.post("/api/reports", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def test_seal_machine_succeeds_when_all_reports_servable(client, imported_day):
    _register(client, imported_day, machine="M1")          # 按机台可取
    _register(client, imported_day)                         # 无筛选，两者皆可
    resp = client.post("/api/seals",
                       json={"day": imported_day, "dimension": "machine"})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["dimension"] == "machine"
    assert data["detail_rows_deleted"] == 3
    # 汇总按机台只有两组，米数/疵点合计与明细一致
    groups = data["summary_groups"]
    assert sorted(g["machine"] for g in groups) == ["M1", "M2"]
    assert sum(g["meters"] for g in groups) == SAMPLE_TOTALS[0]
    assert sum(g["defects"] for g in groups) == SAMPLE_TOTALS[1]


def test_seal_fabric_blocks_and_lists_both_dimensions(client, imported_day):
    # 该报表带布种筛选：按机台汇总无法供数；按布种可以
    rid = _register(client, imported_day, fabric="F-A", name="布种报表")
    resp = client.post("/api/seals",
                       json={"day": imported_day, "dimension": "machine"})
    assert resp.status_code == 409
    d = resp.json()["details"]
    ids = [b["report_id"] for b in d["unserveable_reports"]]
    assert ids == [rid]
    # 备选按布种没有障碍
    assert d["alternative_unserveable_reports"] == []
    # 明细保留：临时查询仍可从明细取数
    q = client.post("/api/query",
                    json={"start_day": imported_day, "end_day": imported_day})
    assert q.json()["per_day"][0]["source"] == "detail"


def test_both_dimensions_blocked_lists_each(client, imported_day):
    id_m = _register(client, imported_day, machine="M1", name="只筛机台")
    id_f = _register(client, imported_day, fabric="F-A", name="只筛布种")
    resp = client.post("/api/seals",
                       json={"day": imported_day, "dimension": "machine"})
    assert resp.status_code == 409
    d = resp.json()["details"]
    # 按机台：布种报表取不到
    assert [b["report_id"] for b in d["unserveable_reports"]] == [id_f]
    # 按布种：机台报表取不到
    assert [b["report_id"]
            for b in d["alternative_unserveable_reports"]] == [id_m]


def test_seal_twice_rejected(client, imported_day):
    _register(client, imported_day)
    first = client.post("/api/seals",
                        json={"day": imported_day, "dimension": "fabric"})
    assert first.status_code == 200
    second = client.post("/api/seals",
                         json={"day": imported_day, "dimension": "fabric"})
    assert second.status_code == 409
    # 只保留一种维度的汇总
    seals = client.get("/api/seals").json()
    assert len(seals) == 1 and seals[0]["dimension"] == "fabric"
    # 明细已整日删除
    q = client.post("/api/query",
                    json={"start_day": imported_day, "end_day": imported_day})
    assert q.json()["per_day"][0]["source"] == "summary:fabric"


def test_seal_without_import(client):
    resp = client.post("/api/seals",
                       json={"day": "2026-11-25", "dimension": "machine"})
    assert resp.status_code == 400


def test_report_with_both_filters_blocks_machine_dimension(client, imported_day):
    rid = _register(client, imported_day, machine="M1", fabric="F-A",
                    name="双维度报表")
    resp = client.post("/api/seals",
                       json={"day": imported_day, "dimension": "machine"})
    assert resp.status_code == 409
    assert [b["report_id"]
            for b in resp.json()["details"]["unserveable_reports"]] == [rid]
    # 按布种同样无法供数（缺机台维度）
    alt = resp.json()["details"]["alternative_unserveable_reports"]
    assert [b["report_id"] for b in alt] == [rid]


def test_seal_replaces_detail_but_totals_unchanged(client, imported_day):
    _register(client, imported_day)
    before = client.post("/api/query", json={
        "start_day": imported_day, "end_day": imported_day}).json()
    client.post("/api/seals",
                json={"day": imported_day, "dimension": "machine"})
    after = client.post("/api/query", json={
        "start_day": imported_day, "end_day": imported_day}).json()
    assert (before["total_meters"], before["total_defects"]) == \
           (after["total_meters"], after["total_defects"])
    assert before["density"] == after["density"]

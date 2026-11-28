"""并发自测：封存期间登记/查询仍可用；同天重复导入只有一份成功。"""
import threading

from conftest import csv_bytes


def test_concurrent_import_only_one_wins(client):
    day = "2026-11-20"
    payload = csv_bytes(["machine", "fabric", "meters", "defects"],
                        [("M1", "F-A", 100, 2)])
    results = []

    def worker():
        r = client.post(
            "/api/imports",
            data={"day": day},
            files={"file": ("s.csv", payload, "text/csv")},
        )
        results.append(r.status_code)

    threads = [threading.Thread(target=worker) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results).count(200) == 1
    assert sorted(results).count(409) == 4
    assert len(client.get("/api/imports").json()) == 1


def test_concurrent_seal_and_register_serialized(client, imported_day):
    # 封存前先登记无筛选报表，保证封存可成功
    client.post("/api/reports", json={
        "name": "base", "start_day": imported_day, "end_day": imported_day})

    outcomes = []

    def seal():
        r = client.post("/api/seals",
                        json={"day": imported_day, "dimension": "machine"})
        outcomes.append(("seal", r.status_code))

    def register_ok():
        # 无筛选登记与按机台封存兼容：无论先后都应成功
        r = client.post("/api/reports", json={
            "name": "no-filter",
            "start_day": imported_day, "end_day": imported_day})
        outcomes.append(("register-ok", r.status_code))

    def register_blocked_or_early():
        # 带布种筛选：封存前成功（201），封存后被拦截（409），二者都合法
        r = client.post("/api/reports", json={
            "name": "fabric-filter",
            "start_day": imported_day, "end_day": imported_day,
            "fabric": "F-A"})
        outcomes.append(("register-fabric", r.status_code))

    threads = [
        threading.Thread(target=seal),
        threading.Thread(target=register_ok),
        threading.Thread(target=register_blocked_or_early),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    seal_status = [s for name, s in outcomes if name == "seal"][0]
    ok_status = [s for name, s in outcomes if name == "register-ok"][0]
    fabric_status = [s for name, s in outcomes if name == "register-fabric"][0]
    assert ok_status == 201
    assert fabric_status in (201, 409)

    if seal_status == 200:
        # 封存先落库：带布种筛选的登记必然被拦截
        assert fabric_status == 409
        q = client.post("/api/query", json={
            "start_day": imported_day, "end_day": imported_day}).json()
        assert q["total_meters"] == 600 and q["total_defects"] == 20
        assert q["per_day"][0]["source"] == "summary:machine"
    else:
        # 布种报表先登记：按机台封存无法供数，必须拒绝且明细保留
        assert seal_status == 409
        q = client.post("/api/query", json={
            "start_day": imported_day, "end_day": imported_day}).json()
        assert q["per_day"][0]["source"] == "detail"
        seals = client.get("/api/seals").json()
        assert seals == []

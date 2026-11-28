"""导入调度自测：同日 FIFO 串行、跨日最多两日并行、坏表退回后处理下一份。

覆盖需求：
* 同一 UTC 日按服务收齐文件的先后排队，前一份有入库结果后才校验下一份；
* 最多两个日期同时处理，同日排队不占名额，另一日可在大表校验期间入库；
* 坏表/写入失败不留明细与导入登记，同日接着处理下一份；
* 当天已入库或已封存时，等候的和新到的同日文件直接退回，跳过 CSV 校验；
* 报表只在整批提交完成后才查得到对应明细。
"""
import threading
import time
from collections import defaultdict

from conftest import csv_bytes

from app.import_queue import ImportGate


GOOD = csv_bytes(["machine", "fabric", "meters", "defects"],
                 [("M1", "F-A", 100, 2)])
BAD = b"machine,fabric,meters,defects\nM1,F-A,100,2\nM2,F-B,-5,x\n"


def test_gate_serializes_same_day_and_caps_parallel_days():
    """闸门单元测试：同日串行、并行日期数永不超过上限、排队计数正确。"""
    gate = ImportGate(max_parallel_days=2)
    state_lock = threading.Lock()
    active: set[str] = set()
    max_active = 0
    overlaps_same_day = 0
    day_concurrency = defaultdict(int)

    def worker(day):
        nonlocal max_active, overlaps_same_day
        with gate.slot(day):
            with state_lock:
                active.add(day)
                max_active = max(max_active, len(active))
                day_concurrency[day] += 1
                if day_concurrency[day] > 1:
                    overlaps_same_day += 1
            time.sleep(0.05)
            with state_lock:
                active.discard(day)
                day_concurrency[day] -= 1

    # A 日 4 份、B 日 3 份、C 日 2 份、D 日 1 份，全部同时提交
    jobs = [("2026-11-20", 4), ("2026-11-21", 3),
            ("2026-11-22", 2), ("2026-11-23", 1)]
    threads = []
    for day, count in jobs:
        for _ in range(count):
            threads.append(threading.Thread(target=worker, args=(day,)))
    for t in threads:
        t.start()
    time.sleep(0.02)  # 让首批任务进入处理
    snap = gate.status()
    assert snap["max_parallel_days"] == 2
    assert len(snap["active_days"]) <= 2
    for t in threads:
        t.join()
    assert max_active <= 2
    assert overlaps_same_day == 0  # 同日任何时刻只有一份在处理
    assert gate.status()["active_days"] == []
    assert gate.status()["waiting_days"] == []


def _post(client, day, payload):
    return client.post(
        "/api/imports",
        data={"day": day},
        files={"file": ("s.csv", payload, "text/csv")},
    )


def test_bad_file_rolled_back_then_next_same_day_file_imports(client):
    """坏表退回（无任何落库）后，同日下一份正常入库。"""
    day = "2026-11-20"
    bad_resp = _post(client, day, BAD)
    assert bad_resp.status_code == 400
    # 明细和导入登记都不生效
    assert client.get("/api/imports").json() == []
    q = client.post("/api/query", json={"start_day": day, "end_day": day}).json()
    assert q["total_meters"] == 0 and q["total_defects"] == 0

    ok_resp = _post(client, day, GOOD)
    assert ok_resp.status_code == 200, ok_resp.text
    assert ok_resp.json()["imported_rows"] == 1
    imports = client.get("/api/imports").json()
    assert [r["day"] for r in imports] == [day]
    q = client.post("/api/query", json={"start_day": day, "end_day": day}).json()
    assert q["total_meters"] == 100 and q["total_defects"] == 2


def test_same_day_queue_max_two_days_parallel_and_other_day_sneaks_in(client, monkeypatch):
    """同日三份排队不占名额；两个日期占满后第三个日期等待，名额释放即进入。"""
    from app import services

    day_a, day_b, day_c = "2026-11-20", "2026-11-21", "2026-11-22"
    state_lock = threading.Lock()
    inside: set[str] = set()
    max_seen = {"value": 0}
    hold = threading.Event()          # 不置位：占住名额模拟“大表仍在校验”
    a_started = threading.Event()
    b_started = threading.Event()
    c_started = threading.Event()

    def hook(day):
        with state_lock:
            inside.add(day)
            max_seen["value"] = max(max_seen["value"], len(inside))
        if day == day_a:
            a_started.set()
            hold.wait(5)
        elif day == day_b:
            b_started.set()
            hold.wait(5)  # B 同样占住名额，构造“两日占满”的确定时刻
        elif day == day_c:
            c_started.set()

    monkeypatch.setattr(services, "before_csv_parse", hook)
    outcomes = []

    def submit(day, payload=GOOD):
        r = _post(client, day, payload)
        outcomes.append((day, r.status_code))
        with state_lock:
            inside.discard(day)

    t_a1 = threading.Thread(target=submit, args=(day_a,))
    t_a2 = threading.Thread(target=submit, args=(day_a,))
    t_a3 = threading.Thread(target=submit, args=(day_a,))
    t_b = threading.Thread(target=submit, args=(day_b,))
    t_c = threading.Thread(target=submit, args=(day_c,))

    t_a1.start()
    assert a_started.wait(2), "A 的第一份应立即占住名额"
    t_a2.start()
    t_a3.start()
    time.sleep(0.3)  # 让同日两份进入等待
    t_b.start()
    assert b_started.wait(2), "B 日应占第二个名额（同日排队不占名额）"
    t_c.start()
    time.sleep(0.3)
    assert not c_started.is_set(), "两个名额已占满，C 日必须等待"
    # 队列快照应反映：A、B 处理中；A 还有 2 份排队；C 在等名额
    snap = client.get("/api/imports/queue").json()
    assert snap["max_parallel_days"] == 2
    assert sorted(snap["active_days"]) == [day_a, day_b]
    assert snap["waiting_counts"] == {day_a: 2, day_c: 1}

    # 由独立计时器释放 A，避免在等待该线程的同时持有释放开关
    timer = threading.Timer(0.2, hold.set)
    timer.start()
    for t in (t_a1, t_a2, t_a3, t_b, t_c):
        t.join(timeout=10)
    timer.join()

    assert len(outcomes) == 5
    status_by_day = {}
    for day, code in outcomes:
        status_by_day.setdefault(day, []).append(code)
    assert status_by_day[day_b] == [200]
    assert status_by_day[day_c] == [200]
    # A 日只有第一份成功，后两份按“每天只收一份”直接退回（未做 CSV 写入）
    assert sorted(status_by_day[day_a]) == [200, 409, 409]
    assert max_seen["value"] == 2, "任何时刻处理中的日期都不能超过 2 个"

    imported = sorted(r["day"] for r in client.get("/api/imports").json())
    assert imported == [day_a, day_b, day_c]


def test_other_day_imports_while_big_table_still_validating(client, monkeypatch):
    """A 日大表仍在 CSV 校验期间，B 日小表占第二个名额完成入库。"""
    from app import services

    day_a, day_b = "2026-11-20", "2026-11-21"
    a_started = threading.Event()
    release_a = threading.Event()
    b_finished = threading.Event()

    def hook(day):
        if day == day_a:
            a_started.set()
            release_a.wait(5)

    monkeypatch.setattr(services, "before_csv_parse", hook)
    big = csv_bytes(["machine", "fabric", "meters", "defects"],
                    [("M1", f"F-{i}", 100, i) for i in range(200)])
    results = []

    def big_table():
        r = _post(client, day_a, big)
        results.append((day_a, r.status_code))

    def small_table():
        # 等 A 占住名额并开始“长时间校验”后再提交
        assert a_started.wait(2)
        r = _post(client, day_b, GOOD)
        results.append((day_b, r.status_code))
        b_finished.set()

    t_a = threading.Thread(target=big_table)
    t_b = threading.Thread(target=small_table)
    t_a.start()
    t_b.start()
    # B 在 A 仍在校验期间完成入库
    assert b_finished.wait(5), "B 日小表应在 A 日大表校验期间完成入库"
    imports = client.get("/api/imports").json()
    assert [r["day"] for r in imports] == [day_b]
    release_a.set()
    t_a.join(10)
    t_b.join(10)
    assert dict(results) == {day_a: 200, day_b: 200}
    assert sorted(r["day"] for r in client.get("/api/imports").json()) == [
        day_a, day_b]


def test_waiting_same_day_file_rejected_without_csv_validation_after_import(client, monkeypatch):
    """前一份入库后，等候中的同日第二份直接退回，且不解析其（坏）CSV。"""
    from app import services

    day = "2026-11-20"
    first_in = threading.Event()
    release = threading.Event()
    parsed_days = []
    real_parse = services.parse_csv

    def spy_parse(raw):
        parsed_days.append(day)
        return real_parse(raw)

    def hook(d):
        if d == day and not first_in.is_set():
            first_in.set()
            release.wait(5)

    monkeypatch.setattr(services, "before_csv_parse", hook)
    monkeypatch.setattr(services, "parse_csv", spy_parse)
    results = []

    def first():
        results.append(("first", _post(client, day, GOOD).status_code))

    def second():
        # 坏 CSV：若被解析必然 400；预期走预检查直接 409，不触发解析
        results.append(("second", _post(client, day, BAD).status_code))

    t1 = threading.Thread(target=first)
    t1.start()
    assert first_in.wait(2)
    t2 = threading.Thread(target=second)
    t2.start()
    time.sleep(0.3)
    release.set()
    t1.join(5)
    t2.join(5)
    assert dict(results) == {"first": 200, "second": 409}
    assert len(parsed_days) == 1, "第二份应跳过 CSV 校验"
    # 坏表内容没有任何落库痕迹
    q = client.post("/api/query", json={"start_day": day, "end_day": day}).json()
    assert q["total_meters"] == 100 and q["total_defects"] == 2


def test_new_same_day_file_rejected_after_day_sealed(client, imported_day, monkeypatch):
    """已封存日新到的文件直接退回（409），不做 CSV 校验。"""
    from app import services

    day = imported_day
    client.post("/api/reports", json={
        "name": "r", "start_day": day, "end_day": day})
    seal = client.post("/api/seals", json={"day": day, "dimension": "machine"})
    assert seal.status_code == 200

    calls = []
    real_parse = services.parse_csv

    def spy(raw):
        calls.append(1)
        return real_parse(raw)

    monkeypatch.setattr(services, "parse_csv", spy)
    resp = _post(client, day, BAD)
    assert resp.status_code == 409
    assert calls == []
    assert "封存" in resp.json()["error"]


def test_report_only_visible_after_whole_batch_finishes(client, monkeypatch):
    """导入未完成前报表查不到该日明细，完成后立即可查。"""
    from app import services

    day = "2026-11-20"
    started = threading.Event()
    release = threading.Event()

    def hook(d):
        started.set()
        release.wait(5)

    monkeypatch.setattr(services, "before_csv_parse", hook)
    t = threading.Thread(target=lambda: _post(client, day, GOOD))
    t.start()
    assert started.wait(2)
    # 处理中：该日还没有任何明细
    q = client.post("/api/query", json={"start_day": day, "end_day": day}).json()
    assert q["per_day"][0]["source"] is None
    assert q["total_meters"] == 0
    release.set()
    t.join(5)

    q = client.post("/api/query", json={"start_day": day, "end_day": day}).json()
    assert q["per_day"][0]["source"] == "detail"
    assert q["total_meters"] == 100 and q["total_defects"] == 2

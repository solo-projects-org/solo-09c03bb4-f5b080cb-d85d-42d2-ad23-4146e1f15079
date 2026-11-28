"""核心业务逻辑：导入、登记、封存、查询。

约定
----
* 日期均为 UTC 日，字符串 ``YYYY-MM-DD``。
* 密度 = 总疵点数 / 总验布米数；总米数为 0 时密度为 None。
* 封存日只保留按机台或按布种一种维度的日汇总，明细整日删除。
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import sqlite3
from dataclasses import dataclass

from .db import connect
from .import_queue import ImportGate


class ServiceError(Exception):
    """业务错误，HTTP 层映射为状态码。"""

    status_code = 400

    def __init__(self, message: str, details: dict | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}


class ConflictError(ServiceError):
    status_code = 409


# ---------------------------------------------------------------- 日期工具
def parse_day(value: str) -> dt.date:
    try:
        return dt.date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ServiceError(f"日期格式应为 YYYY-MM-DD：{value!r}") from exc


def daterange(start: str, end: str) -> list[str]:
    """闭区间内的全部 UTC 日。"""
    s, e = parse_day(start), parse_day(end)
    if s > e:
        raise ServiceError("起始日不能晚于结束日")
    days = []
    cur = s
    while cur <= e:
        days.append(cur.isoformat())
        cur += dt.timedelta(days=1)
    return days


def utc_today() -> str:
    return dt.datetime.now(dt.timezone.utc).date().isoformat()


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def density(defects: float, meters: float) -> float | None:
    return None if meters == 0 else defects / meters


# ---------------------------------------------------------------- CSV 解析
HEADER_ALIASES = {
    "machine": {"machine", "机台", "机台号", "机器"},
    "fabric": {"fabric", "布种", "品种", "面料"},
    "meters": {"meters", "验布米数", "米数", "验布量"},
    "defects": {"defects", "疵点数", "疵点", "缺陷数"},
}


@dataclass
class CsvRow:
    machine: str
    fabric: str
    meters: float
    defects: int


def parse_csv(raw: bytes) -> list[CsvRow]:
    """解析结班 CSV。

    支持表头（中英文列名）或无表头四列：机台、布种、验布米数、疵点数。
    整份文件任何一行非法都抛出 ServiceError，由调用方整批回滚。
    """
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("gbk")  # 兼容 Excel 另存的中文 CSV

    reader = csv.reader(io.StringIO(text))
    rows = [[cell.strip() for cell in row] for row in reader]
    rows = [row for row in rows if any(cell for cell in row)]  # 跳过空行
    if not rows:
        raise ServiceError("CSV 内容为空")

    first = [c.lower() for c in rows[0]]
    header_map: dict[int, str] | None = None
    for col, name in enumerate(first):
        for field, aliases in HEADER_ALIASES.items():
            if name in aliases:
                header_map = header_map or {}
                header_map[col] = field
    if header_map is not None:
        if len(header_map) < 4:
            raise ServiceError(
                "表头无法识别全部四列，需要：机台(machine)、布种(fabric)、"
                "验布米数(meters)、疵点数(defects)"
            )
        data_rows = rows[1:]
        col_of = {field: col for col, field in header_map.items()}
    else:
        data_rows = rows
        col_of = {"machine": 0, "fabric": 1, "meters": 2, "defects": 3}

    errors: list[str] = []
    parsed: list[CsvRow] = []
    for idx, row in enumerate(data_rows, start=2 if header_map else 1):
        if len(row) < 4:
            errors.append(f"第 {idx} 行：不足 4 列")
            continue
        machine, fabric, meters_raw, defects_raw = (
            row[col_of["machine"]],
            row[col_of["fabric"]],
            row[col_of["meters"]],
            row[col_of["defects"]],
        )
        if not machine:
            errors.append(f"第 {idx} 行：机台为空")
        if not fabric:
            errors.append(f"第 {idx} 行：布种为空")
        try:
            meters = float(meters_raw)
            if meters < 0:
                errors.append(f"第 {idx} 行：验布米数不能为负（{meters_raw}）")
        except ValueError:
            errors.append(f"第 {idx} 行：验布米数不是数字（{meters_raw!r}）")
            meters = -1
        try:
            defects = int(defects_raw)
            if defects < 0:
                errors.append(f"第 {idx} 行：疵点数不能为负（{defects_raw}）")
        except ValueError:
            errors.append(f"第 {idx} 行：疵点数不是非负整数（{defects_raw!r}）")
            defects = -1
        if machine and fabric and meters >= 0 and defects >= 0:
            parsed.append(CsvRow(machine, fabric, meters, defects))

    if errors:
        raise ServiceError("CSV 校验失败", {"errors": errors})
    if not parsed:
        raise ServiceError("CSV 没有有效数据行")
    return parsed


# ---------------------------------------------------------------- 导入
#: 进程内导入闸门：同日串行、跨日最多两个 UTC 日并行（单进程服务）
import_gate = ImportGate()


def _day_already_settled(conn: sqlite3.Connection, day: str) -> str | None:
    """轻量预检查：当天已入库或已封存时返回拒绝原因，否则返回 None。

    只读短事务，不做任何 CSV 校验，等候中的同日文件也能立刻被退回。
    """
    if conn.execute(
        "SELECT 1 FROM import_batch WHERE day=?", (day,)
    ).fetchone():
        return f"{day} 已导入过结班 CSV，每天只收一份"
    if conn.execute(
        "SELECT 1 FROM sealed_day WHERE day=?", (day,)
    ).fetchone():
        return f"{day} 已封存，明细热库已清理，不能再导入"
    return None


def _persist_import(day: str, rows: list[CsvRow]) -> dict:
    """单事务写入明细与导入登记；任一步失败整体回滚，不留任何痕迹。"""
    conn = connect()
    try:
        # IMMEDIATE：立即拿写锁，把并发导入/封存的检查与写入串行化
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute(
            "SELECT 1 FROM import_batch WHERE day=?", (day,)
        ).fetchone():
            conn.rollback()
            raise ConflictError(f"{day} 已导入过结班 CSV，每天只收一份")
        if conn.execute(
            "SELECT 1 FROM sealed_day WHERE day=?", (day,)
        ).fetchone():
            conn.rollback()
            raise ConflictError(f"{day} 已封存，明细热库已清理，不能再导入")

        conn.executemany(
            "INSERT INTO inspection_detail(day, machine, fabric, meters, defects)"
            " VALUES (?,?,?,?,?)",
            [(day, r.machine, r.fabric, r.meters, r.defects) for r in rows],
        )
        conn.execute(
            "INSERT INTO import_batch(day, row_count, imported_at) VALUES (?,?,?)",
            (day, len(rows), now_iso()),
        )
        conn.commit()
        return {"day": day, "imported_rows": len(rows)}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def import_csv(day: str, raw: bytes) -> dict:
    """按 UTC 日导入结班 CSV，每天只收一份。

    调度由 :data:`import_gate` 控制：同日文件按到达顺序逐份处理，
    前一份没有入库结果（成功/失败）前不校验下一份；跨日最多两个
    UTC 日并行。已入库或已封存的同日文件在进入校验前直接退回，
    省去 CSV 解析。
    """
    parse_day(day)
    with import_gate.slot(day):
        # 轻量预检查（只读，自动提交）：已入库/已封存直接退回，不解析 CSV
        pre_conn = connect()
        try:
            reason = _day_already_settled(pre_conn, day)
        finally:
            pre_conn.close()
        if reason:
            raise ConflictError(reason)

        # 扩展点：测试可覆写以模拟“大表仍在校验”的长耗时，制造并行交错
        before_csv_parse(day)
        rows = parse_csv(raw)  # 坏表在此抛错：明细与导入登记都不会写入
        return _persist_import(day, rows)


def before_csv_parse(day: str) -> None:
    """CSV 解析前的回调，默认空操作；测试可覆写以控制并发时序。"""


# ---------------------------------------------------------------- 报表登记
def _sealed_rows(conn: sqlite3.Connection, days: list[str]) -> list[sqlite3.Row]:
    if not days:
        return []
    marks = ",".join("?" for _ in days)
    return conn.execute(
        f"SELECT day, dimension FROM sealed_day WHERE day IN ({marks}) ORDER BY day",
        days,
    ).fetchall()


def validate_report_against_seals(
    conn: sqlite3.Connection, start: str, end: str, machine: str | None,
    fabric: str | None,
) -> list[dict]:
    """返回与登记条件冲突的封存日列表（空列表表示可登记）。

    封存按机台分组后，保留数据无法按布种筛选；反之亦然。
    """
    blocked = []
    for row in _sealed_rows(conn, daterange(start, end)):
        if row["dimension"] == "machine" and fabric:
            blocked.append({"day": row["day"], "sealed_dimension": "machine",
                            "reason": "该日仅按机台汇总，无法按布种取数"})
        if row["dimension"] == "fabric" and machine:
            blocked.append({"day": row["day"], "sealed_dimension": "fabric",
                            "reason": "该日仅按布种汇总，无法按机台取数"})
    return blocked


def create_report(
    name: str, start: str, end: str, machine: str | None, fabric: str | None,
) -> dict:
    days = daterange(start, end)  # 校验日期与顺序
    machine = (machine or "").strip() or None
    fabric = (fabric or "").strip() or None

    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        blocked = validate_report_against_seals(conn, start, end, machine, fabric)
        if blocked:
            conn.rollback()
            raise ConflictError(
                "筛选条件超出部分封存日保留的维度，登记被拒绝",
                {"blocked_sealed_days": blocked},
            )
        cur = conn.execute(
            "INSERT INTO registered_report(name, start_day, end_day, machine, fabric,"
            " created_at) VALUES (?,?,?,?,?,?)",
            (name, start, end, machine, fabric, now_iso()),
        )
        conn.commit()
        return {
            "id": cur.lastrowid,
            "name": name,
            "start_day": start,
            "end_day": end,
            "machine": machine,
            "fabric": fabric,
            "days_covered": len(days),
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def list_reports(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM registered_report ORDER BY id"
    ).fetchall()
    return [dict(r) for r in rows]


def get_report(conn: sqlite3.Connection, report_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM registered_report WHERE id=?", (report_id,)
    ).fetchone()
    if row is None:
        raise ServiceError(f"报表 {report_id} 不存在")
    return row


# ---------------------------------------------------------------- 封存
def reports_covering(conn: sqlite3.Connection, day: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM registered_report WHERE start_day <= ? AND end_day >= ?"
        " ORDER BY id",
        (day, day),
    ).fetchall()


def report_served_by_dimension(
    report: sqlite3.Row, dimension: str
) -> bool:
    """汇总维度能否为该报表在当天精确供数。

    报表的每一个筛选条件都必须能落在保留维度上；被丢掉的筛选会让
    汇总值偏大，不视为可供数。
    """
    if dimension == "machine":
        # 按机台汇总：机台筛选可施加，布种筛选无处施加
        return report["fabric"] is None
    # 按布种汇总：布种筛选可施加，机台筛选无处施加
    return report["machine"] is None


def blockers_for(reports: list[sqlite3.Row], dimension: str) -> list[dict]:
    out = []
    for r in reports:
        if not report_served_by_dimension(r, dimension):
            missing = "布种" if dimension == "machine" else "机台"
            out.append({
                "report_id": r["id"],
                "report_name": r["name"],
                "machine": r["machine"],
                "fabric": r["fabric"],
                "reason": f"报表需要按{missing}筛选，但按"
                          f"{'机台' if dimension == 'machine' else '布种'}汇总后无该维度数据",
            })
    return out


def seal_day(day: str, dimension: str) -> dict:
    """封存一天：校验 -> 整日汇总 -> 删除明细，单事务原子完成。"""
    parse_day(day)
    if dimension not in ("machine", "fabric"):
        raise ServiceError("分组维度只能是 machine（按机台）或 fabric（按布种）")

    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        sealed = conn.execute(
            "SELECT dimension FROM sealed_day WHERE day=?", (day,)
        ).fetchone()
        if sealed:
            conn.rollback()
            raise ConflictError(
                f"{day} 已按{'机台' if sealed['dimension']=='machine' else '布种'}封存，"
                "每天只能保留一份汇总"
            )
        if not conn.execute(
            "SELECT 1 FROM import_batch WHERE day=?", (day,)
        ).fetchone():
            conn.rollback()
            raise ServiceError(f"{day} 尚未导入结班 CSV，无可封存数据")

        reports = reports_covering(conn, day)
        chosen_blockers = blockers_for(reports, dimension)
        other = "fabric" if dimension == "machine" else "machine"
        other_blockers = blockers_for(reports, other)

        if chosen_blockers:
            conn.rollback()
            raise ConflictError(
                f"按{'机台' if dimension == 'machine' else '布种'}分组无法为所有涉及"
                f"{day}的已登记报表供数，明细保留未封存",
                {
                    "day": day,
                    "requested_dimension": dimension,
                    "unserveable_reports": chosen_blockers,
                    "alternative_dimension": other,
                    "alternative_unserveable_reports": other_blockers,
                },
            )

        group_col = dimension
        detail_count = conn.execute(
            "SELECT COUNT(*) AS c FROM inspection_detail WHERE day=?", (day,)
        ).fetchone()["c"]
        summary_rows = conn.execute(
            f"SELECT {group_col} AS key_name, SUM(meters) AS meters,"
            " SUM(defects) AS defects FROM inspection_detail WHERE day=?"
            " GROUP BY key_name ORDER BY key_name",
            (day,),
        ).fetchall()
        conn.executemany(
            "INSERT INTO daily_summary(day, dimension, key_name, meters, defects)"
            " VALUES (?,?,?,?,?)",
            [(day, dimension, r["key_name"], r["meters"], int(r["defects"]))
             for r in summary_rows],
        )
        conn.execute("DELETE FROM inspection_detail WHERE day=?", (day,))
        conn.execute("DELETE FROM import_batch WHERE day=?", (day,))
        conn.execute(
            "INSERT INTO sealed_day(day, dimension, sealed_at) VALUES (?,?,?)",
            (day, dimension, now_iso()),
        )
        conn.commit()
        return {
            "day": day,
            "dimension": dimension,
            "summary_groups": [
                {
                    dimension: r["key_name"],
                    "meters": r["meters"],
                    "defects": int(r["defects"]),
                    "density": density(int(r["defects"]), r["meters"]),
                }
                for r in summary_rows
            ],
            "detail_rows_deleted": detail_count,
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------- 查询
def _empty_day(day: str) -> dict:
    return {"day": day, "meters": 0.0, "defects": 0, "density": None,
            "source": None}


def query_series(
    conn: sqlite3.Connection, start: str, end: str,
    machine: str | None, fabric: str | None, *, ad_hoc: bool,
) -> dict:
    """按 UTC 日汇总查询区间。

    未封存日走明细表（可按机台/布种精确过滤），封存日走汇总表
    （只能按封存维度过滤）；两类存储按日互斥，因此不漏算也不重复计算。
    """
    days = daterange(start, end)
    machine = (machine or "").strip() or None
    fabric = (fabric or "").strip() or None

    sealed = {r["day"]: r["dimension"] for r in _sealed_rows(conn, days)}
    detail_days = [d for d in days if d not in sealed]

    per_day = {d: _empty_day(d) for d in days}
    unsourceable: list[dict] = []

    # 1) 未封存日：明细
    if detail_days:
        marks = ",".join("?" for _ in detail_days)
        sql = (
            f"SELECT day, SUM(meters) AS meters, SUM(defects) AS defects"
            f" FROM inspection_detail WHERE day IN ({marks})"
        )
        params: list = list(detail_days)
        if machine:
            sql += " AND machine=?"
            params.append(machine)
        if fabric:
            sql += " AND fabric=?"
            params.append(fabric)
        sql += " GROUP BY day"
        for r in conn.execute(sql, params):
            per_day[r["day"]] = {
                "day": r["day"], "meters": r["meters"],
                "defects": int(r["defects"]),
                "density": density(int(r["defects"]), r["meters"]),
                "source": "detail",
            }

    # 2) 封存日：汇总表，只能按被保留的维度过滤
    for day, dim in sealed.items():
        # 报表/查询上任何落不到保留维度上的筛选都会导致无法精确取数
        if dim == "machine" and fabric:
            unsourceable.append({
                "day": day, "sealed_dimension": "machine",
                "reason": "该日仅按机台汇总，无法按布种筛选",
            })
            continue
        if dim == "fabric" and machine:
            unsourceable.append({
                "day": day, "sealed_dimension": "fabric",
                "reason": "该日仅按布种汇总，无法按机台筛选",
            })
            continue
        sql = ("SELECT SUM(meters) AS meters, SUM(defects) AS defects"
               " FROM daily_summary WHERE day=? AND dimension=?")
        params: list = [day, dim]
        if dim == "machine" and machine:
            sql += " AND key_name=?"
            params.append(machine)
        if dim == "fabric" and fabric:
            sql += " AND key_name=?"
            params.append(fabric)
        r = conn.execute(sql, params).fetchone()
        meters = r["meters"] or 0.0
        defects = int(r["defects"] or 0)
        per_day[day] = {
            "day": day, "meters": meters, "defects": defects,
            "density": density(defects, meters), "source": f"summary:{dim}",
        }

    total_meters = sum(d["meters"] for d in per_day.values())
    total_defects = sum(d["defects"] for d in per_day.values())
    result = {
        "start_day": start,
        "end_day": end,
        "machine": machine,
        "fabric": fabric,
        "per_day": [per_day[d] for d in days],
        "total_meters": total_meters,
        "total_defects": total_defects,
        "density": density(total_defects, total_meters),
    }
    if ad_hoc:
        result["unsourceable_sealed_days"] = unsourceable
    elif unsourceable:  # 已登记报表理论上不会出现（登记时已拦截）
        raise ConflictError(
            "已登记报表与封存维度不一致，无法完整取数",
            {"unsourceable_sealed_days": unsourceable},
        )
    return result

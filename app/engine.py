"""核对引擎：版号对照登记、日报按版核对、入仓与重查。

规则（对应需求）：
1. 组串号↔设备序列号按版一一对照，登记后固定，不可覆盖。
2. 有版号：按该版核整批；缺版号：对上传时已登记的各版逐一核对。
3. 版内找不到组串号、或同设备同日电量冲突 → 排除该版。
4. 各可行版对每行的设备归属一致 → 可入仓；否则歧义，原表保留待核。
5. 同设备同日等值日报只记一笔（UNIQUE(serial, date) + 跳过等值重复）。
6. 重查（收到带版日报入仓后）按已入仓明细消歧；确认时再复核，未过整批不写。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime

from .csv_utils import CsvError


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def log(conn: sqlite3.Connection, event: str, batch_id: int | None, detail: str) -> None:
    conn.execute(
        "INSERT INTO op_logs(ts, event, batch_id, detail) VALUES (?,?,?,?)",
        (_now(), event, batch_id, detail),
    )


def list_versions(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT v.*, (SELECT COUNT(*) FROM string_mappings m WHERE m.version=v.version) "
            "AS n FROM versions v ORDER BY v.version"
        )
    )


def get_mapping(conn: sqlite3.Connection, version: str) -> dict[str, str]:
    return dict(
        conn.execute(
            "SELECT string_no, serial FROM string_mappings WHERE version=?", (version,)
        ).fetchall()
    )


def register_versions(
    conn: sqlite3.Connection, rows: list[dict], form_version: str | None
) -> list[str]:
    """登记对照。form_version 给整份 CSV 统一指定版号（文件无版号列时）。"""
    grouped: dict[str, list[dict]] = {}
    for r in rows:
        version = (form_version or r.get("version") or "").strip()
        if not version:
            raise CsvError(
                "缺少版号：请在表单填写版号，或在 CSV 中提供 version/版号 列"
            )
        grouped.setdefault(version, []).append(r)

    existing = {
        r["version"]
        for r in conn.execute("SELECT version FROM versions").fetchall()
    }
    clash = sorted(set(grouped) & existing)
    if clash:
        raise CsvError(
            "版号 " + "、".join(clash) + " 已登记且固定，不能覆盖或追加"
        )

    ts = _now()
    registered: list[str] = []
    for version, vrows in sorted(grouped.items()):
        strings = [r["string_no"] for r in vrows]
        serials = [r["serial"] for r in vrows]
        if len(set(strings)) != len(strings):
            raise CsvError(f"版号 {version} 内组串号有重复，无法建立一一对照")
        if len(set(serials)) != len(serials):
            raise CsvError(f"版号 {version} 内设备序列号有重复，无法建立一一对照")
        conn.execute("INSERT INTO versions(version, created_at) VALUES (?,?)", (version, ts))
        conn.executemany(
            "INSERT INTO string_mappings(version, string_no, serial) VALUES (?,?,?)",
            [(version, r["string_no"], r["serial"]) for r in vrows],
        )
        registered.append(version)
    log(conn, "register_versions", None, f"登记版号：{'、'.join(registered)}")
    conn.commit()
    return registered


def _view_for_version(
    conn: sqlite3.Connection, version: str, rows: list[sqlite3.Row]
) -> dict:
    mapping = get_mapping(conn, version)
    view_rows: list[dict] = []
    unknown: list[dict] = []
    for row in rows:
        serial = mapping.get(row["string_no"])
        if serial is None:
            unknown.append(dict(row))
            view_rows.append(
                {
                    "row_id": row["id"],
                    "line_no": row["line_no"],
                    "string_no": row["string_no"],
                    "date": row["date"],
                    "wh": row["wh"],
                    "serial": None,
                    "wh_conflict": 0,
                    "missing": 1,
                }
            )
        else:
            view_rows.append(
                {
                    "row_id": row["id"],
                    "line_no": row["line_no"],
                    "string_no": row["string_no"],
                    "date": row["date"],
                    "wh": row["wh"],
                    "serial": serial,
                    "wh_conflict": 0,
                    "missing": 0,
                }
            )

    # 同设备同日电量冲突
    groups: dict[tuple, set] = {}
    for vr in view_rows:
        if vr["serial"] is None:
            continue
        groups.setdefault((vr["serial"], vr["date"]), set()).add(vr["wh"])
    conflict_keys = {k for k, whs in groups.items() if len(whs) > 1}
    conflicts: list[dict] = []
    for vr in view_rows:
        if (vr["serial"], vr["date"]) in conflict_keys:
            vr["wh_conflict"] = 1
            conflicts.append(vr)

    reasons: list[str] = []
    feasible = True
    if unknown:
        feasible = False
        reasons.append(f"{len(unknown)} 行组串号在该版查不到")
    if conflict_keys:
        feasible = False
        reasons.append(f"{len(conflict_keys)} 个设备-日期存在电量冲突")

    # 候选入仓记录（去重，等值只留一笔）
    records = sorted(
        {
            (vr["serial"], vr["date"], vr["wh"])
            for vr in view_rows
            if vr["serial"] is not None and not vr["wh_conflict"]
        }
    )
    return {
        "version": version,
        "feasible": feasible,
        "reasons": reasons,
        "rows": view_rows,
        "unknown": unknown,
        "conflicts": conflicts,
        "records": records,
    }


def evaluate_batch(
    conn: sqlite3.Connection, batch_id: int, recheck: bool = False
) -> dict:
    """核对一个批次。recheck=True 时对缺版批次结合已入仓明细消歧。"""
    batch = conn.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
    if batch is None:
        raise ValueError(f"批次 {batch_id} 不存在")
    rows = conn.execute(
        "SELECT * FROM batch_rows WHERE batch_id=? ORDER BY line_no", (batch_id,)
    ).fetchall()

    declared = batch["declared_version"]
    known = json.loads(batch["known_versions"])
    registered = {r["version"] for r in conn.execute("SELECT version FROM versions")}
    if declared:
        candidates = [declared]
    else:
        candidates = list(known)

    views: dict[str, dict] = {}
    not_registered: list[str] = []
    for version in candidates:
        if version not in registered:
            not_registered.append(version)
            continue
        views[version] = _view_for_version(conn, version, rows)

    feasible_versions = [v for v, vw in views.items() if vw["feasible"]]
    notes: list[str] = []
    if not_registered:
        notes.append("候选版号未登记：" + "、".join(not_registered))

    outcome = "infeasible"
    target_version: str | None = None
    records: list[tuple] = []

    if not feasible_versions:
        if not views:
            notes.append("没有可核对的已登记版号，原表保留待核")
        else:
            notes.append("所有候选版均被排除（查无组串号或电量冲突），原表保留待核")
    else:
        # 各可行版对每行的设备归属是否一致
        row_serials: dict[int, set] = {}
        for version in feasible_versions:
            for vr in views[version]["rows"]:
                if vr["serial"] is not None:
                    row_serials.setdefault(vr["row_id"], set()).add(vr["serial"])
        consistent = all(len(s) == 1 for s in row_serials.values())

        if declared:
            # 有版号：唯一候选，归属无需跨版比较
            outcome = "ready"
            target_version = declared
            records = views[declared]["records"]
        elif consistent:
            outcome = "ready"
            target_version = feasible_versions[0]
            records = views[target_version]["records"]
            if len(feasible_versions) > 1:
                notes.append(
                    f"{len(feasible_versions)} 个可行版（{'、'.join(feasible_versions)}）归属一致"
                )
        else:
            outcome = "ambiguous"
            notes.append("各可行版设备归属不一致，原表保留待核")

        # 缺版批次重查：用已入仓明细消歧。
        # - 同设备同日且电量不同 → 该版与入仓事实冲突，排除；
        # - 同设备同日等值 → 直接支持该版；
        # - 同设备已有其他日期日报 → 该设备在仓内存在，支持该版归属。
        if recheck and not declared:
            wh_rows = conn.execute(
                "SELECT serial, date, wh FROM warehouse"
            ).fetchall()
            wh_index = {(r["serial"], r["date"]): r["wh"] for r in wh_rows}
            serials_in_warehouse = {r["serial"] for r in wh_rows}
            supported: dict[str, int] = {}
            for version in feasible_versions:
                contradicted = 0
                hits = 0
                for serial, d, wh in views[version]["records"]:
                    known_wh = wh_index.get((serial, d))
                    if known_wh is not None:
                        if known_wh == wh:
                            hits += 1
                        else:
                            contradicted += 1
                    elif serial in serials_in_warehouse:
                        hits += 1  # 设备已在仓内有日报，归属被入仓事实支持
                if contradicted:
                    views[version]["feasible"] = False
                    views[version]["reasons"].append(
                        f"与已入仓明细冲突 {contradicted} 笔，重查排除该版"
                    )
                elif hits:
                    supported[version] = hits

            survivors = [v for v in feasible_versions if views[v]["feasible"]]
            if not survivors:
                outcome = "infeasible"
                target_version = None
                records = []
                notes.append("重查：所有可行版均与已入仓明细冲突")
            elif len(supported) == 1:
                # 恰好一个可行版与已入仓明细一致 → 据其消歧
                only = next(iter(supported))
                outcome = "ready"
                target_version = only
                records = views[only]["records"]
                notes.append(
                    f"重查：仅版号 {only} 与已入仓明细一致（{supported[only]} 笔），据其消歧入仓"
                )
            else:
                row_serials = {}
                for version in survivors:
                    for vr in views[version]["rows"]:
                        if vr["serial"] is not None:
                            row_serials.setdefault(vr["row_id"], set()).add(
                                vr["serial"]
                            )
                still_consistent = all(len(s) == 1 for s in row_serials.values())
                if still_consistent:
                    outcome = "ready"
                    target_version = survivors[0]
                    records = views[target_version]["records"]
                    if supported:
                        notes.append(
                            "重查：与入仓明细吻合的版号 "
                            + "、".join(f"{v}({n}笔)" for v, n in sorted(supported.items()))
                        )
                else:
                    outcome = "ambiguous"
                    target_version = None
                    records = []
                    if supported:
                        notes.append(
                            "重查：多个版号（"
                            + "、".join(sorted(supported))
                            + "）与入仓明细一致，归属仍有歧义"
                        )
                    else:
                        notes.append("重查：暂无入仓明细可消歧")

    return {
        "batch": batch,
        "declared": declared,
        "candidate_versions": candidates,
        "views": views,
        "feasible_versions": feasible_versions,
        "outcome": outcome,
        "note": "；".join(notes),
        "target_version": target_version,
        "records": records,
    }


def persist_analysis(conn: sqlite3.Connection, batch_id: int, result: dict) -> None:
    """保存本次核对视图（覆盖旧视图），并更新批次结论。"""
    conn.execute("DELETE FROM batch_analysis_views WHERE batch_id=?", (batch_id,))
    for version, vw in result["views"].items():
        for vr in vw["rows"]:
            conn.execute(
                "INSERT INTO batch_analysis_views"
                "(batch_id, version, feasible, reason, wh_conflict, string_no, serial, date, wh, row_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    batch_id,
                    version,
                    1 if vw["feasible"] else 0,
                    "；".join(vw["reasons"]),
                    vr["wh_conflict"],
                    vr["string_no"],
                    vr["serial"],
                    vr["date"],
                    vr["wh"],
                    vr["row_id"],
                ),
            )
    conn.execute(
        "UPDATE batches SET outcome=?, note=? WHERE id=?",
        (result["outcome"], result["note"], batch_id),
    )
    conn.commit()


def create_batch(
    conn: sqlite3.Connection,
    filename: str,
    declared_version: str | None,
    known_versions: list[str],
    rows: list[dict],
) -> int:
    cur = conn.execute(
        "INSERT INTO batches(filename, declared_version, known_versions, status, uploaded_at) "
        "VALUES (?,?,?,'pending',?)",
        (filename, declared_version, json.dumps(known_versions), _now()),
    )
    batch_id = cur.lastrowid
    conn.executemany(
        "INSERT INTO batch_rows(batch_id, line_no, string_no, date, wh) VALUES (?,?,?,?,?)",
        [
            (batch_id, i + 1, r["string_no"], r["date"], r["wh"])
            for i, r in enumerate(rows)
        ],
    )
    log(
        conn,
        "upload",
        batch_id,
        f"上传 {filename}，"
        + (f"声明版号 {declared_version}" if declared_version else "缺版号"),
    )
    conn.commit()
    return batch_id


def confirm_batch(conn: sqlite3.Connection, batch_id: int) -> dict:
    """确认入仓：按当前已入仓明细复核，未通过整批不写。"""
    batch = conn.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
    if batch is None:
        return {"ok": False, "reason": "批次不存在"}
    if batch["status"] == "warehoused":
        return {"ok": False, "reason": "该批次已入仓，不能重复确认"}

    # 确认：按当前已登记版号与入仓明细复核。
    # 不做自动消歧（缺版批次的消歧只由手动/入仓后自动重查触发）；
    # 预审不是 ready 直接整批不写。
    result = evaluate_batch(conn, batch_id, recheck=False)
    persist_analysis(conn, batch_id, result)
    if result["outcome"] != "ready":
        reason = result["note"] or {
            "ambiguous": "各可行版设备归属不一致，保留原表待核",
            "infeasible": "无可行版（查无组串号或电量冲突），保留原表待核",
        }.get(result["outcome"], "核对未通过，整批不写")
        log(conn, "confirm_failed", batch_id, reason)
        conn.commit()
        return {"ok": False, "reason": reason, "outcome": result["outcome"]}

    target = result["target_version"]
    # 与已入仓明细复核：同设备同日不同电量 → 整批不写
    conflicts: list[str] = []
    for serial, d, wh in result["records"]:
        row = conn.execute(
            "SELECT wh FROM warehouse WHERE serial=? AND date=?", (serial, d)
        ).fetchone()
        if row is not None and row["wh"] != wh:
            conflicts.append(f"{serial} {d} 已入仓 {row['wh']} ≠ 本批 {wh}")
    if conflicts:
        reason = "与已入仓明细冲突，整批不写：" + "；".join(conflicts[:5])
        conn.execute(
            "UPDATE batches SET note=? WHERE id=?", (reason, batch_id)
        )
        log(conn, "confirm_failed", batch_id, reason)
        conn.commit()
        return {"ok": False, "reason": reason, "outcome": "infeasible"}

    inserted = 0
    skipped = 0
    try:
        for serial, d, wh in result["records"]:
            cur = conn.execute(
                "INSERT OR IGNORE INTO warehouse(serial, date, wh, batch_id, warehoused_at) "
                "VALUES (?,?,?,?,?)",
                (serial, d, wh, batch_id, _now()),
            )
            if cur.rowcount:
                inserted += 1
            else:
                skipped += 1  # 同设备同日等值日报，只记一笔

        conn.execute(
            "UPDATE batches SET status='warehoused', confirmed_at=?, outcome='ready' WHERE id=?",
            (_now(), batch_id),
        )
        log(
            conn,
            "confirm_ok",
            batch_id,
            f"按版号 {target} 入仓 {inserted} 笔，等值重复跳过 {skipped} 笔",
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    # 入仓后自动重查其他缺版待核批次
    auto = recheck_pending_unversioned(conn, exclude_batch_id=batch_id)
    return {
        "ok": True,
        "inserted": inserted,
        "skipped": skipped,
        "target_version": target,
        "auto_rechecked": auto,
    }


def recheck_pending_unversioned(
    conn: sqlite3.Connection, exclude_batch_id: int | None = None
) -> list[dict]:
    pending = conn.execute(
        "SELECT id FROM batches WHERE status='pending' AND declared_version IS NULL"
        + (" AND id != ?" if exclude_batch_id is not None else ""),
        (exclude_batch_id,) if exclude_batch_id is not None else (),
    ).fetchall()
    done: list[dict] = []
    for row in pending:
        result = evaluate_batch(conn, row["id"], recheck=True)
        persist_analysis(conn, row["id"], result)
        log(conn, "auto_recheck", row["id"], f"自动重查结论：{result['outcome']}")
        done.append(
            {
                "batch_id": row["id"],
                "outcome": result["outcome"],
                "note": result["note"],
            }
        )
    conn.commit()
    return done


def query_reports(conn: sqlite3.Connection, serial: str) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT w.*, b.filename FROM warehouse w JOIN batches b ON b.id=w.batch_id "
            "WHERE w.serial=? ORDER BY w.date",
            (serial,),
        )
    )

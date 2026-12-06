import pytest

from app import engine
from app.csv_utils import CsvError


V1 = [
    {"version": "v1", "string_no": "STR-01", "serial": "SN-1001"},
    {"version": "v1", "string_no": "STR-02", "serial": "SN-1002"},
    {"version": "v1", "string_no": "STR-03", "serial": "SN-1003"},
    {"version": "v1", "string_no": "STR-04", "serial": "SN-1004"},
]
V2 = [
    {"version": "v2", "string_no": "STR-01", "serial": "SN-1001"},
    {"version": "v2", "string_no": "STR-02", "serial": "SN-1002"},
    {"version": "v2", "string_no": "STR-03", "serial": "SN-2003"},
    {"version": "v2", "string_no": "STR-04", "serial": "SN-2004"},
]


def _register_both(conn):
    engine.register_versions(conn, V1, None)
    engine.register_versions(conn, V2, None)


def _upload(conn, rows, declared=None):
    known = [r["version"] for r in engine.list_versions(conn)]
    bid = engine.create_batch(conn, "t.csv", declared, known, rows)
    result = engine.evaluate_batch(conn, bid)
    engine.persist_analysis(conn, bid, result)
    return bid, result


def test_register_is_fixed(conn):
    engine.register_versions(conn, V1, None)
    with pytest.raises(CsvError, match="已登记且固定"):
        engine.register_versions(conn, V1, None)
    # 一一对照：序列号重复拒绝
    bad = [
        {"version": "v3", "string_no": "A", "serial": "X1"},
        {"version": "v3", "string_no": "B", "serial": "X1"},
    ]
    with pytest.raises(CsvError, match="序列号有重复"):
        engine.register_versions(conn, bad, None)


def test_declared_version_happy_path_and_dedup(conn):
    _register_both(conn)
    rows = [
        {"string_no": "STR-01", "date": "2026-11-01", "wh": 5200},
        {"string_no": "STR-02", "date": "2026-11-01", "wh": 4800},
        {"string_no": "STR-01", "date": "2026-11-01", "wh": 5200},  # 等值重复
    ]
    bid, result = _upload(conn, rows, declared="v1")
    assert result["outcome"] == "ready"
    assert result["target_version"] == "v1"
    assert len(result["records"]) == 2  # 批内等值重复合并，只留一笔
    out = engine.confirm_batch(conn, bid)
    assert out["ok"] and out["inserted"] == 2 and out["skipped"] == 0
    assert (
        conn.execute(
            "SELECT COUNT(*) c FROM warehouse WHERE serial='SN-1001' AND date='2026-11-01'"
        ).fetchone()["c"]
        == 1
    )


def test_declared_version_unknown_string_excludes_version(conn):
    _register_both(conn)
    rows = [
        {"string_no": "STR-01", "date": "2026-11-01", "wh": 5200},
        {"string_no": "STR-99", "date": "2026-11-01", "wh": 100},
    ]
    bid, result = _upload(conn, rows, declared="v1")
    assert result["outcome"] == "infeasible"
    assert result["views"]["v1"]["feasible"] is False
    assert result["views"]["v1"]["unknown"][0]["string_no"] == "STR-99"
    out = engine.confirm_batch(conn, bid)
    assert out["ok"] is False
    assert conn.execute("SELECT COUNT(*) c FROM warehouse").fetchone()["c"] == 0


def test_wh_conflict_excludes_version(conn):
    _register_both(conn)
    rows = [
        {"string_no": "STR-01", "date": "2026-11-04", "wh": 5000},
        {"string_no": "STR-02", "date": "2026-11-04", "wh": 4700},
        {"string_no": "STR-02", "date": "2026-11-04", "wh": 4750},
    ]
    bid, result = _upload(conn, rows, declared="v1")
    assert result["outcome"] == "infeasible"
    assert len(result["views"]["v1"]["conflicts"]) == 2


def test_unversioned_consistent_across_versions(conn):
    _register_both(conn)
    rows = [
        {"string_no": "STR-01", "date": "2026-11-02", "wh": 5300},
        {"string_no": "STR-02", "date": "2026-11-02", "wh": 4900},
    ]
    bid, result = _upload(conn, rows)
    assert result["outcome"] == "ready"
    assert set(result["feasible_versions"]) == {"v1", "v2"}
    # STR-01/02 两版归属相同
    out = engine.confirm_batch(conn, bid)
    assert out["ok"]
    assert conn.execute(
        "SELECT serial FROM warehouse WHERE date='2026-11-02' ORDER BY serial"
    ).fetchall()
    serials = [
        r["serial"]
        for r in conn.execute(
            "SELECT serial FROM warehouse WHERE date='2026-11-02' ORDER BY serial"
        )
    ]
    assert serials == ["SN-1001", "SN-1002"]


def test_unversioned_ambiguous_kept_pending(conn):
    _register_both(conn)
    rows = [
        {"string_no": "STR-03", "date": "2026-11-03", "wh": 6200},
        {"string_no": "STR-04", "date": "2026-11-03", "wh": 5700},
    ]
    bid, result = _upload(conn, rows)
    assert result["outcome"] == "ambiguous"
    assert result["target_version"] is None
    out = engine.confirm_batch(conn, bid)
    assert out["ok"] is False
    assert conn.execute("SELECT COUNT(*) c FROM warehouse").fetchone()["c"] == 0
    # 原表保留
    assert conn.execute(
        "SELECT COUNT(*) c FROM batch_rows WHERE batch_id=?", (bid,)
    ).fetchone()["c"] == 2


def test_frozen_known_versions_at_upload(conn):
    # 只有 v1 时上传缺版批次
    engine.register_versions(conn, V1, None)
    rows = [{"string_no": "STR-01", "date": "2026-11-05", "wh": 100}]
    bid, result = _upload(conn, rows)
    assert result["candidate_versions"] == ["v1"]
    # 之后才登记 v2，不影响该批候选
    engine.register_versions(conn, V2, None)
    result2 = engine.evaluate_batch(conn, bid)
    assert result2["candidate_versions"] == ["v1"]


def test_no_version_registered_is_infeasible(conn):
    rows = [{"string_no": "STR-01", "date": "2026-11-05", "wh": 100}]
    bid, result = _upload(conn, rows)
    assert result["outcome"] == "infeasible"
    assert "没有可核对的已登记版号" in result["note"]


def test_recheck_resolves_ambiguous_with_warehouse(conn):
    _register_both(conn)
    # 1) 带版 v1 先入仓 STR-03 -> SN-1003
    b1, r1 = _upload(
        conn,
        [{"string_no": "STR-03", "date": "2026-11-01", "wh": 6000}],
        declared="v1",
    )
    assert engine.confirm_batch(conn, b1)["ok"]

    # 2) 缺版歧义批次，STR-03 同日（不同电量没关系，重查看设备是否匹配）
    b2, r2 = _upload(
        conn,
        [{"string_no": "STR-03", "date": "2026-11-02", "wh": 6200}],
    )
    assert r2["outcome"] == "ambiguous"
    # 重查：用 2026-11-01 的入仓事实消歧。两版对 STR-03 归属不同，
    # v1 视图 SN-1003 有入仓记录，v2 视图 SN-2003 无任何入仓记录 → v1 被支持
    result3 = engine.evaluate_batch(conn, b2, recheck=True)
    assert result3["outcome"] == "ready"
    assert result3["target_version"] == "v1"


def test_recheck_contradiction_excludes_version(conn):
    _register_both(conn)
    # v1 入仓 SN-1003 2026-11-01 = 6000
    b1, _ = _upload(
        conn,
        [{"string_no": "STR-03", "date": "2026-11-01", "wh": 6000}],
        declared="v1",
    )
    engine.confirm_batch(conn, b1)
    # 缺版批次 STR-03 同日不同电量：v1 视图直接与入仓冲突
    b2, _ = _upload(
        conn,
        [{"string_no": "STR-03", "date": "2026-11-01", "wh": 9999}],
    )
    result = engine.evaluate_batch(conn, b2, recheck=True)
    assert result["views"]["v1"]["feasible"] is False
    # v1 因与入仓明细冲突被排除后，仅剩 v2 可行 → 按 v2 入仓
    assert result["outcome"] == "ready"
    assert result["target_version"] == "v2"


def test_confirm_rechecks_against_warehouse_and_rejects_batch(conn):
    _register_both(conn)
    # 先入仓 SN-1001 2026-11-01 = 5200
    b1, _ = _upload(
        conn,
        [{"string_no": "STR-01", "date": "2026-11-01", "wh": 5200}],
        declared="v1",
    )
    engine.confirm_batch(conn, b1)
    # 另一带版批次同设备同日不同电量 → 确认整批不写
    b2, r2 = _upload(
        conn,
        [{"string_no": "STR-01", "date": "2026-11-01", "wh": 5300}],
        declared="v1",
    )
    assert r2["outcome"] == "ready"  # 预审（无仓冲突检查）可过
    out = engine.confirm_batch(conn, b2)
    assert out["ok"] is False
    assert conn.execute(
        "SELECT wh FROM warehouse WHERE serial='SN-1001' AND date='2026-11-01'"
    ).fetchone()["wh"] == 5200


def test_equal_value_second_batch_skips_and_other_lines_insert(conn):
    _register_both(conn)
    b1, _ = _upload(
        conn,
        [{"string_no": "STR-01", "date": "2026-11-01", "wh": 5200}],
        declared="v1",
    )
    engine.confirm_batch(conn, b1)
    b2, _ = _upload(
        conn,
        [
            {"string_no": "STR-01", "date": "2026-11-01", "wh": 5200},  # 等值跳过
            {"string_no": "STR-02", "date": "2026-11-01", "wh": 4800},
        ],
        declared="v1",
    )
    out = engine.confirm_batch(conn, b2)
    assert out["ok"] and out["inserted"] == 1 and out["skipped"] == 1
    assert conn.execute("SELECT COUNT(*) c FROM warehouse").fetchone()["c"] == 2


def test_auto_recheck_after_confirm(conn):
    _register_both(conn)
    # 先挂一个歧义待核批次
    b_amb, _ = _upload(
        conn,
        [{"string_no": "STR-03", "date": "2026-11-02", "wh": 6200}],
    )
    assert engine.evaluate_batch(conn, b_amb)["outcome"] == "ambiguous"
    # 带版 v1 入仓后自动重查
    b1, _ = _upload(
        conn,
        [{"string_no": "STR-03", "date": "2026-11-01", "wh": 6000}],
        declared="v1",
    )
    out = engine.confirm_batch(conn, b1)
    ids = [x["batch_id"] for x in out["auto_rechecked"]]
    assert b_amb in ids


def test_unknown_string_in_one_version_other_survives(conn):
    # v2 缺少 STR-05 映射；缺版批次含 STR-05 → v2 被排除，v1 可行 → 可入仓
    v1 = V1 + [{"version": "v1", "string_no": "STR-05", "serial": "SN-1005"}]
    engine.register_versions(conn, v1, None)
    engine.register_versions(conn, V2, None)
    bid, result = _upload(
        conn,
        [{"string_no": "STR-05", "date": "2026-11-06", "wh": 300}],
    )
    assert result["views"]["v2"]["feasible"] is False
    assert result["outcome"] == "ready"
    assert result["target_version"] == "v1"

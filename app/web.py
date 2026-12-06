"""Flask 路由：预审、确认、重查与按序列号查询。"""
from __future__ import annotations

import os
import threading

from flask import (
    Blueprint,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    send_from_directory,
    url_for,
)

from . import engine
from .csv_utils import CsvError, parse_batch_csv, parse_mapping_csv
from .db import get_db, init_app

bp = Blueprint("main", __name__)
_write_lock = threading.Lock()

SAMPLE_FILES = {
    "mapping_v1_v2": "sample_mapping_v1_v2.csv",
    "batch_v1_clean": "sample_batch_v1_clean.csv",
    "batch_unversioned_clean": "sample_batch_unversioned_clean.csv",
    "batch_ambiguous": "sample_batch_ambiguous.csv",
    "batch_v1_conflict": "sample_batch_v1_conflict.csv",
}


def _read_upload(field: str) -> bytes:
    file = request.files.get(field)
    if file is None or not file.filename:
        raise CsvError("请选择要上传的 CSV 文件")
    if not file.filename.lower().endswith(".csv"):
        raise CsvError("只接受 .csv 文件")
    return file.read()


@bp.route("/")
def index():
    conn = get_db()
    versions = engine.list_versions(conn)
    batches = conn.execute(
        "SELECT * FROM batches ORDER BY id DESC LIMIT 10"
    ).fetchall()
    stats = {
        "versions": conn.execute("SELECT COUNT(*) c FROM versions").fetchone()["c"],
        "pending": conn.execute(
            "SELECT COUNT(*) c FROM batches WHERE status='pending'"
        ).fetchone()["c"],
        "warehoused": conn.execute(
            "SELECT COUNT(*) c FROM batches WHERE status='warehoused'"
        ).fetchone()["c"],
        "reports": conn.execute("SELECT COUNT(*) c FROM warehouse").fetchone()["c"],
    }
    logs = conn.execute("SELECT * FROM op_logs ORDER BY id DESC LIMIT 8").fetchall()
    return render_template(
        "index.html", versions=versions, batches=batches, stats=stats, logs=logs
    )


@bp.route("/versions")
def versions_page():
    conn = get_db()
    versions = engine.list_versions(conn)
    detail = {
        v["version"]: conn.execute(
            "SELECT * FROM string_mappings WHERE version=? ORDER BY string_no",
            (v["version"],),
        ).fetchall()
        for v in versions
    }
    return render_template("versions.html", versions=versions, detail=detail)


@bp.route("/versions/import", methods=["POST"])
def import_mapping():
    form_version = (request.form.get("version") or "").strip() or None
    with _write_lock:
        conn = get_db()
        try:
            raw = _read_upload("file")
            rows = parse_mapping_csv(raw)
            registered = engine.register_versions(conn, rows, form_version)
        except CsvError as exc:
            flash(f"对照导入失败：{exc}", "error")
            return redirect(url_for("main.versions_page"))
        flash(f"版号 { '、'.join(registered) } 已登记并固定（共 {len(rows)} 条对照）", "ok")
    return redirect(url_for("main.versions_page"))


@bp.route("/batches")
def batches_page():
    conn = get_db()
    batches = conn.execute("SELECT * FROM batches ORDER BY id DESC").fetchall()
    return render_template("batches.html", batches=batches)


@bp.route("/batches/upload", methods=["POST"])
def upload_batch():
    form_version = (request.form.get("version") or "").strip() or None
    with _write_lock:
        conn = get_db()
        try:
            raw = _read_upload("file")
            rows = parse_batch_csv(raw)
        except CsvError as exc:
            flash(f"日报上传失败：{exc}", "error")
            return redirect(url_for("main.batches_page"))

        versions_in_file = {r["version"] for r in rows if r.get("version")}
        if form_version:
            declared = form_version
        elif len(versions_in_file) == 1:
            declared = next(iter(versions_in_file))
        elif versions_in_file:
            flash("日报 CSV 内版号列出现多个不同版号，请整批使用同一版号", "error")
            return redirect(url_for("main.batches_page"))
        else:
            declared = None

        if declared is not None:
            exists = conn.execute(
                "SELECT 1 FROM versions WHERE version=?", (declared,)
            ).fetchone()
            if not exists:
                flash(f"版号 {declared} 尚未登记，无法按该版核对", "error")
                return redirect(url_for("main.batches_page"))
            known = engine.list_versions(conn)
            known_versions = [v["version"] for v in known]
        else:
            # 关键：冻结“上传时”已登记的版号，之后新登记版不影响本批
            known_versions = [
                r["version"] for r in engine.list_versions(conn)
            ]

        filename = request.files["file"].filename
        batch_id = engine.create_batch(
            conn, filename, declared, known_versions, rows
        )
        result = engine.evaluate_batch(conn, batch_id, recheck=False)
        engine.persist_analysis(conn, batch_id, result)
        engine.log(conn, "precheck", batch_id, f"预审结论：{result['outcome']}；{result['note']}")
        conn.commit()
        flash(f"批次 #{batch_id} 预审完成：{result['outcome']}", "ok")
    return redirect(url_for("main.batch_detail", id=batch_id))


@bp.route("/batches/<int:id>")
def batch_detail(id: int):
    conn = get_db()
    batch = conn.execute("SELECT * FROM batches WHERE id=?", (id,)).fetchone()
    if batch is None:
        flash("批次不存在", "error")
        return redirect(url_for("main.batches_page"))
    rows = conn.execute(
        "SELECT * FROM batch_rows WHERE batch_id=? ORDER BY line_no", (id,)
    ).fetchall()
    views = conn.execute(
        "SELECT * FROM batch_analysis_views WHERE batch_id=? ORDER BY version, row_id",
        (id,),
    ).fetchall()
    view_map: dict[str, list] = {}
    view_meta: dict[str, dict] = {}
    for v in views:
        view_map.setdefault(v["version"], []).append(v)
        view_meta[v["version"]] = {
            "feasible": v["feasible"],
            "reason": v["reason"],
        }
    result = engine.evaluate_batch(conn, id, recheck=False)
    return render_template(
        "batch_detail.html",
        batch=batch,
        rows=rows,
        view_map=view_map,
        view_meta=view_meta,
        result=result,
    )


@bp.route("/batches/<int:id>/recheck", methods=["POST"])
def recheck_batch(id: int):
    with _write_lock:
        conn = get_db()
        batch = conn.execute("SELECT * FROM batches WHERE id=?", (id,)).fetchone()
        if batch is None:
            flash("批次不存在", "error")
            return redirect(url_for("main.batches_page"))
        result = engine.evaluate_batch(conn, id, recheck=True)
        engine.persist_analysis(conn, id, result)
        engine.log(conn, "manual_recheck", id, f"手动重查结论：{result['outcome']}；{result['note']}")
        conn.commit()
        flash(f"重查完成，结论：{result['outcome']}（{result['note']}）", "ok")
    return redirect(url_for("main.batch_detail", id=id))


@bp.route("/batches/<int:id>/confirm", methods=["POST"])
def confirm_batch(id: int):
    with _write_lock:
        conn = get_db()
        outcome = engine.confirm_batch(conn, id)
    if outcome["ok"]:
        flash(
            f"已入仓 {outcome['inserted']} 笔（等值重复跳过 {outcome['skipped']} 笔），"
            f"采用版号 {outcome['target_version']}；"
            f"自动重查待核批次 {len(outcome['auto_rechecked'])} 个",
            "ok",
        )
    else:
        flash(f"确认未通过，整批不写：{outcome['reason']}", "error")
    return redirect(url_for("main.batch_detail", id=id))


@bp.route("/query")
def query_page():
    serial = (request.args.get("serial") or "").strip()
    reports = []
    if serial:
        conn = get_db()
        reports = engine.query_reports(conn, serial)
    return render_template("query.html", serial=serial, reports=reports)


@bp.route("/samples/<key>")
def sample_file(key: str):
    if key not in SAMPLE_FILES:
        flash("样例不存在", "error")
        return redirect(url_for("main.index"))
    return send_from_directory(
        current_app.config["SAMPLE_DIR"], SAMPLE_FILES[key], as_attachment=True
    )


@bp.route("/samples/seed", methods=["POST"])
def seed_samples():
    """一键载入样例对照（仅当还没有任何版号时允许，保护固定数据）。"""
    with _write_lock:
        conn = get_db()
        if engine.list_versions(conn):
            flash("库中已有登记版号，样例对照固定不可再载入；如需演示请清空数据库", "error")
            return redirect(url_for("main.index"))
        path = os.path.join(current_app.config["SAMPLE_DIR"], SAMPLE_FILES["mapping_v1_v2"])
        with open(path, "rb") as fh:
            rows = parse_mapping_csv(fh.read())
        registered = engine.register_versions(conn, rows, None)
        flash(f"已载入样例对照版号：{'、'.join(registered)}，可接着上传样例日报", "ok")
    return redirect(url_for("main.versions_page"))


@bp.route("/healthz")
def healthz():
    return {"status": "ok"}


def create_app(config: dict | None = None) -> "Flask":
    from flask import Flask

    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY", "dev-secret-change-me"),
        DATABASE=os.environ.get(
            "DATABASE_PATH", os.path.join(os.getcwd(), "data", "warehouse.db")
        ),
        SAMPLE_DIR=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "samples"),
        MAX_CONTENT_LENGTH=10 * 1024 * 1024,
    )
    if config:
        app.config.update(config)
    init_app(app)
    app.register_blueprint(bp)
    return app

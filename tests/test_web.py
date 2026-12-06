import io


def _post_csv(client, path, content, filename="x.csv", extra=None):
    data = {"file": (io.BytesIO(content.encode()), filename)}
    if extra:
        data.update(extra)
    return client.post(path, data=data, content_type="multipart/form-data", follow_redirects=True)


def test_pages_render(client):
    for path in ["/", "/versions", "/batches", "/query?serial=SN-1001", "/healthz"]:
        rv = client.get(path)
        assert rv.status_code == 200


def test_full_flow_via_web(client, sample_dir):
    with open(f"{sample_dir}/sample_mapping_v1_v2.csv", "rb") as fh:
        rv = client.post(
            "/versions/import",
            data={"file": (io.BytesIO(fh.read()), "mapping.csv")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
    assert rv.status_code == 200 and "已登记并固定" in rv.text

    # 重复导入同版号被拒
    with open(f"{sample_dir}/sample_mapping_v1_v2.csv", "rb") as fh:
        rv = _post_csv(client, "/versions/import", fh.read().decode(), "mapping.csv")
    assert "已登记且固定" in rv.text

    # 带版干净批次：先上传预审，暂不确认
    with open(f"{sample_dir}/sample_batch_v1_clean.csv", "rb") as fh:
        rv = _post_csv(client, "/batches/upload", fh.read().decode(), "clean.csv")
    clean_path = rv.request.path
    assert "预审完成：ready" in rv.text
    # 详情页
    assert "拟采用版号" in rv.text and "SN-1001" in rv.text

    # 缺版歧义批次：保留待核，展示候选归属
    with open(f"{sample_dir}/sample_batch_ambiguous.csv", "rb") as fh:
        rv = _post_csv(client, "/batches/upload", fh.read().decode(), "amb.csv")
    amb_path = rv.request.path
    assert "预审完成：ambiguous" in rv.text
    assert "SN-1003" in rv.text and "SN-2003" in rv.text
    # 确认按钮不可用（禁用），直接 POST 也会被引擎拒绝
    rv = client.post(amb_path + "/confirm", follow_redirects=True)
    assert "确认未通过，整批不写" in rv.text

    # 重查：此时仓内还没有任何入仓明细 → 仍歧义
    rv = client.post(amb_path + "/recheck", follow_redirects=True)
    assert "结论：ambiguous" in rv.text and "暂无入仓明细可消歧" in rv.text

    # 确认带版干净批次（批内等值重复在入仓前已合并，实际写入 3 笔）
    rv = client.post(clean_path + "/confirm", follow_redirects=True)
    assert "已入仓 3 笔" in rv.text and "等值重复跳过 0 笔" in rv.text

    # 序列号查询
    rv = client.get("/query?serial=SN-1001")
    assert "2026-11-01" in rv.text and "5200" in rv.text

    # 入仓后再重查歧义批：仓内 SN-1003 支持 v1 归属 → 可入仓
    rv = client.post(amb_path + "/recheck", follow_redirects=True)
    assert "结论：ready" in rv.text
    rv = client.get(amb_path)
    assert "可入仓" in rv.text

    # 带版 v1 再入仓 STR-03 另一日，确认后自动重查待核批次
    rv = _post_csv(
        client,
        "/batches/upload",
        "version,string_no,date,wh\nv1,STR-03,2026-11-02,6000\n",
        "v1b.csv",
    )
    detail_path = rv.request.path
    rv2 = client.post(detail_path + "/confirm", follow_redirects=True)
    assert "自动重查待核批次 1 个" in rv2.text

    # 缺版归属一致批次
    with open(f"{sample_dir}/sample_batch_unversioned_clean.csv", "rb") as fh:
        rv = _post_csv(client, "/batches/upload", fh.read().decode(), "uv.csv")
    uv_path = rv.request.path
    assert "预审完成：ready" in rv.text
    rv = client.post(uv_path + "/confirm", follow_redirects=True)
    assert "已入仓 2 笔" in rv.text


def test_conflict_batch_rejected_via_web(client, sample_dir):
    with open(f"{sample_dir}/sample_mapping_v1_v2.csv", "rb") as fh:
        client.post(
            "/versions/import",
            data={"file": (io.BytesIO(fh.read()), "mapping.csv")},
            content_type="multipart/form-data",
        )
    with open(f"{sample_dir}/sample_batch_v1_conflict.csv", "rb") as fh:
        rv = _post_csv(client, "/batches/upload", fh.read().decode(), "conf.csv")
    assert "预审完成：infeasible" in rv.text
    assert "同设备同日电量冲突" in rv.text
    rv = client.post("/batches/1/confirm", follow_redirects=True)
    assert "整批不写" in rv.text


def test_bad_csv_rejected(client, sample_dir):
    with open(f"{sample_dir}/sample_mapping_v1_v2.csv", "rb") as fh:
        client.post(
            "/versions/import",
            data={"file": (io.BytesIO(fh.read()), "mapping.csv")},
            content_type="multipart/form-data",
        )
    rv = _post_csv(client, "/batches/upload", "string_no,date,wh\nSTR-01,not-a-date,10\n")
    assert "日报上传失败" in rv.text and "日期" in rv.text
    rv = _post_csv(client, "/batches/upload", "string_no,date,wh\nSTR-01,2026-11-01,1.5\n")
    assert "整数" in rv.text


def test_undeclared_version_rejected(client, sample_dir):
    with open(f"{sample_dir}/sample_mapping_v1_v2.csv", "rb") as fh:
        client.post(
            "/versions/import",
            data={"file": (io.BytesIO(fh.read()), "mapping.csv")},
            content_type="multipart/form-data",
        )
    rv = _post_csv(
        client,
        "/batches/upload",
        "string_no,date,wh\nSTR-01,2026-11-01,10\n",
        "x.csv",
        extra={"version": "v9"},
    )
    assert "尚未登记" in rv.text


def test_sample_downloads(client):
    for key in [
        "mapping_v1_v2",
        "batch_v1_clean",
        "batch_unversioned_clean",
        "batch_ambiguous",
        "batch_v1_conflict",
    ]:
        rv = client.get(f"/samples/{key}")
        assert rv.status_code == 200
        assert rv.data  # 文件非空


def test_seed_samples_and_protection(client):
    # 空库可一键载入
    rv = client.post("/samples/seed", follow_redirects=True)
    assert "已载入样例对照版号：v1、v2" in rv.text
    # 已有版号后拒绝再次载入，保护固定数据
    rv = client.post("/samples/seed", follow_redirects=True)
    assert "已有登记版号" in rv.text

"""CSV 解析（对照导入与日报上传共用）。

表头支持英文与中文别名；日期必须为 YYYY-MM-DD；电量必须是非负整数瓦时。
任何一行不合法都整批拒绝，由调用方向页面返回错误信息。
"""
from __future__ import annotations

import csv
import io
from datetime import date


class CsvError(ValueError):
    """CSV 格式或字段校验错误。"""


MAPPING_ALIASES = {
    "version": {"version", "版号", "版本", "版本号"},
    "string_no": {"string_no", "string", "组串号", "组串编号", "串号"},
    "serial": {"serial", "serial_no", "设备序列号", "序列号", "设备号"},
}

BATCH_ALIASES = {
    "version": {"version", "版号", "版本", "版本号"},
    "string_no": {"string_no", "string", "组串号", "组串编号", "串号"},
    "date": {"date", "日期", "发电日期"},
    "wh": {"wh", "kwh", "电量", "瓦时", "发电量", "日电量"},
}


def _decode(raw: bytes) -> str:
    # 兼容带 BOM 的 Excel 导出
    return raw.decode("utf-8-sig", errors="strict")


def _header_map(fieldnames, aliases: dict[str, set[str]]) -> dict[str, str]:
    if not fieldnames:
        raise CsvError("CSV 没有表头")
    normalized = {fn.strip().lower(): fn for fn in fieldnames if fn is not None}
    result: dict[str, str] = {}
    for key, names in aliases.items():
        for name in names:
            if name.lower() in normalized:
                result[key] = normalized[name.lower()]
                break
    return result


def _parse_date(value: str, line: int) -> str:
    value = value.strip()
    try:
        y, m, d = value.split("-")
        date(int(y), int(m), int(d))  # 触发 ValueError 当日期不合法
    except (ValueError, TypeError) as exc:
        raise CsvError(f"第 {line} 行日期 {value!r} 不合法，应为 YYYY-MM-DD") from exc
    return value


def parse_mapping_csv(raw: bytes) -> list[dict]:
    """解析组串号-序列号对照 CSV。

    每行返回 {version?, string_no, serial}。版号可由整列提供，
    也可由表单的 version 参数统一提供。
    """
    try:
        text = _decode(raw)
    except UnicodeDecodeError as exc:
        raise CsvError("文件不是 UTF-8 编码，请另存为 UTF-8 CSV") from exc
    reader = csv.DictReader(io.StringIO(text))
    hmap = _header_map(reader.fieldnames, MAPPING_ALIASES)
    missing = {"string_no", "serial"} - set(hmap)
    if missing:
        raise CsvError(
            "对照 CSV 缺少必需列：" + "、".join(sorted(missing))
            + "（可用列名：version/版号, string_no/组串号, serial/设备序列号）"
        )
    rows: list[dict] = []
    seen: set[tuple] = set()
    for i, raw_row in enumerate(reader, start=2):
        if raw_row is None:
            continue
        row = {k: (v.strip() if isinstance(v, str) else v) for k, v in raw_row.items()}
        string_no = row.get(hmap["string_no"], "") or ""
        serial = row.get(hmap["serial"], "") or ""
        if not string_no or not serial:
            raise CsvError(f"第 {i} 行组串号或设备序列号为空")
        version = ""
        if "version" in hmap:
            version = (row.get(hmap["version"], "") or "").strip()
        key = (version, string_no)
        if key in seen:
            raise CsvError(f"第 {i} 行组串号 {string_no!r} 在文件内重复")
        seen.add(key)
        rows.append({"version": version, "string_no": string_no, "serial": serial})
    if not rows:
        raise CsvError("CSV 没有数据行")
    return rows


def parse_batch_csv(raw: bytes) -> list[dict]:
    """解析日发电日报 CSV，返回 [{version?, string_no, date, wh}]。"""
    try:
        text = _decode(raw)
    except UnicodeDecodeError as exc:
        raise CsvError("文件不是 UTF-8 编码，请另存为 UTF-8 CSV") from exc
    reader = csv.DictReader(io.StringIO(text))
    hmap = _header_map(reader.fieldnames, BATCH_ALIASES)
    missing = {"string_no", "date", "wh"} - set(hmap)
    if missing:
        raise CsvError(
            "日报 CSV 缺少必需列：" + "、".join(sorted(missing))
            + "（可用列名：version/版号, string_no/组串号, date/日期, wh/电量）"
        )
    rows: list[dict] = []
    for i, raw_row in enumerate(reader, start=2):
        row = {k: (v.strip() if isinstance(v, str) else v) for k, v in raw_row.items()}
        string_no = row.get(hmap["string_no"], "") or ""
        if not string_no:
            raise CsvError(f"第 {i} 行组串号为空")
        date_s = _parse_date(row.get(hmap["date"], "") or "", i)
        wh_raw = (row.get(hmap["wh"], "") or "").strip()
        try:
            wh = int(wh_raw)
        except ValueError as exc:
            raise CsvError(f"第 {i} 行电量 {wh_raw!r} 不是整数（单位：瓦时）") from exc
        if wh < 0:
            raise CsvError(f"第 {i} 行电量为负数：{wh}")
        version = ""
        if "version" in hmap:
            version = (row.get(hmap["version"], "") or "").strip()
        rows.append(
            {"version": version, "string_no": string_no, "date": date_s, "wh": wh}
        )
    if not rows:
        raise CsvError("CSV 没有数据行")
    return rows

import pytest

from app.csv_utils import CsvError, parse_batch_csv, parse_mapping_csv


def test_parse_mapping_chinese_headers():
    raw = "版号,组串号,设备序列号\nv1,A,S1\nv1,B,S2\n".encode()
    rows = parse_mapping_csv(raw)
    assert rows == [
        {"version": "v1", "string_no": "A", "serial": "S1"},
        {"version": "v1", "string_no": "B", "serial": "S2"},
    ]


def test_parse_mapping_missing_column():
    with pytest.raises(CsvError, match="缺少必需列"):
        parse_mapping_csv("foo,bar\n1,2\n".encode())


def test_parse_mapping_duplicate_string():
    raw = "version,string_no,serial\nv1,A,S1\nv1,A,S2\n".encode()
    with pytest.raises(CsvError, match="重复"):
        parse_mapping_csv(raw)


def test_parse_batch_bad_date():
    raw = "string_no,date,wh\nA,2026/11/01,100\n".encode()
    with pytest.raises(CsvError, match="日期"):
        parse_batch_csv(raw)


def test_parse_batch_wh_must_be_integer():
    raw = "string_no,date,wh\nA,2026-11-01,12.5\n".encode()
    with pytest.raises(CsvError, match="整数"):
        parse_batch_csv(raw)


def test_parse_batch_negative_wh():
    raw = "string_no,date,wh\nA,2026-11-01,-3\n".encode()
    with pytest.raises(CsvError, match="负数"):
        parse_batch_csv(raw)


def test_parse_batch_bom_and_chinese():
    raw = "﻿组串号,日期,电量\nA,2026-11-01,100\n".encode("utf-8")
    rows = parse_batch_csv(raw)
    assert rows[0]["string_no"] == "A"
    assert rows[0]["wh"] == 100

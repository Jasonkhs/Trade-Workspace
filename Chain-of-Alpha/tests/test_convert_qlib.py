"""手工构造极小 Qlib 归档，不联网下载，也不依赖预装 Qlib。"""

from __future__ import annotations

import hashlib
import io
import json
import struct
import tarfile

import pytest

from chainofalpha.convert_qlib import convert_archive
from chainofalpha.data import load_inputs


def add_member(archive, name, content):
    member = tarfile.TarInfo("qlib_bin/" + name)
    member.size = len(content)
    archive.addfile(member, io.BytesIO(content))


def add_feature(archive, symbol, field, offset, readings):
    # 小端单精度，首元素是首条记录在全市场日历中的位置，不是行情。
    payload = struct.pack(f"<{len(readings) + 1}f", offset, *readings)
    add_member(archive, f"features/{symbol}/{field}.day.bin", payload)


@pytest.fixture
def tiny_market(tmp_path):
    source = tmp_path / "tiny.tar.gz"
    with tarfile.open(source, "w:gz") as bundle:
        add_member(
            bundle,
            "calendars/day.txt",
            b"2020-01-02\n2020-01-03\n2020-01-06\n2020-01-07\n",
        )
        # 特意倒排，后加入的小代码不能出现在首日固定样本中。
        add_member(
            bundle,
            "instruments/csi500.txt",
            b"SZ000005\t2020-01-02\t2020-01-06\nSH600001\t2020-01-06\t2020-01-07\n",
        )
        for symbol, offset, prices in [
            ("sz000005", 0, [1, 2, 3, 4]),
            ("sh600001", 1, [4, 6, 5]),
        ]:
            for key in ("open", "close", "vwap"):
                add_feature(bundle, symbol, key, offset, prices)
            add_feature(bundle, symbol, "high", offset, [p + 0.25 for p in prices])
            add_feature(bundle, symbol, "low", offset, [p - 0.25 for p in prices])
            # 成交量以手、总额以千元记录。换算后每个交易日 2000 股。
            add_feature(bundle, symbol, "volume", offset, [20] * len(prices))
            add_feature(bundle, symbol, "amount", offset, [p * 2 for p in prices])
            add_feature(bundle, symbol, "factor", offset, [0.25] * len(prices))
        add_feature(bundle, "sh000905", "close", 0, [100, 110, 115, 112])
    return {
        "archive": source,
        "index": "csi500",
        "start": "2020-01-03",
        "end": "2020-01-07",
        "output": tmp_path / "market.csv",
        "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
    }


def test_dynamic_constituents_and_binary_units(tiny_market):
    convert_archive(**tiny_market)
    quality = json.loads(
        tiny_market["output"].with_suffix(".quality.json").read_text(encoding="utf-8")
    )
    assert quality["sha256"] == tiny_market["sha256"]
    assert quality["symbols"] == 2 and quality["calendar_days"] == 3
    assert quality["rows"] == 6 and quality["in_universe_rows"] == 4
    fields, benchmark, members = load_inputs(tiny_market["output"])
    assert list(benchmark) == [110, 115, 112]
    assert list(members.index.strftime("%Y-%m-%d")) == [
        "2020-01-03",
        "2020-01-06",
        "2020-01-07",
    ]
    assert list(members["SZ000005"]) == [True, True, False]
    assert list(members["SH600001"]) == [False, True, True]
    # 已归一的价格不重复乘复权因子。池外仍保留退池估值、入池前历史。
    assert list(fields["close"]["SH600001"]) == pytest.approx([4, 6, 5])
    assert list(fields["close"]["SZ000005"]) == pytest.approx([2, 3, 4])
    assert list(fields["volume"]["SZ000005"]) == pytest.approx([2000] * 3)
    assert list(fields["amount"]["SZ000005"]) == pytest.approx([4000, 6000, 8000])
    assert list(fields["vwap"]["SZ000005"]) == pytest.approx([2, 3, 4])


def test_limit_uses_only_first_day_and_rejects_bad_digest(tiny_market):
    with pytest.raises(ValueError):
        convert_archive(**{**tiny_market, "sha256": "0" * 64})
    assert not tiny_market["output"].exists()
    convert_archive(**tiny_market, limit=1)
    _, _, members = load_inputs(tiny_market["output"])
    assert list(members.columns) == ["SZ000005"]
    assert list(members["SZ000005"]) == [True, True, False]


def test_incomplete_archive_cannot_leave_plausible_partial_csv(tiny_market):
    source = tiny_market["archive"]
    with tarfile.open(source, "w:gz") as bundle:
        add_member(bundle, "calendars/day.txt", b"2020-01-03\n2020-01-06\n2020-01-07\n")
        add_member(
            bundle, "instruments/csi500.txt", b"SZ000005\t2020-01-03\t2020-01-07\n"
        )
        add_feature(bundle, "sz000005", "close", 0, [10, 11, 12])
    tiny_market["sha256"] = hashlib.sha256(source.read_bytes()).hexdigest()
    with pytest.raises(ValueError):
        convert_archive(**tiny_market)
    assert not tiny_market["output"].exists()
    assert not tiny_market["output"].with_suffix(".quality.json").exists()

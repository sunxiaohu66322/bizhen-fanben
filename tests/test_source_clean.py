# -*- coding: utf-8 -*-
"""源文清洗（广告行 + 年龄锚定）与文风可信度闸门的单元测试。"""
import tempfile

from app.services.adaptive import export_pkg as ep
from app.services.adaptive import source_clean as sc
from app.services.adaptive.preprocess import build_from_text

SAMPLE = (
    "第一章 试\n"
    "下载自搜书吧：www.soushu2023.com\n"
    "备用地址：www.soushu2024.com\n"
    "他把书合上，关灯睡了。\n"
    "第二章 雨\n"
    "他推开窗，雨停了。\n"
)


def test_ad_line_detects_watermark_lines():
    assert sc.is_ad_line("下载自搜书吧：www.soushu2023.com")
    assert sc.is_ad_line("备用地址：www.soushu2024.com")
    assert not sc.is_ad_line("他把书合上，关灯睡了。")
    assert not sc.is_ad_line("他打开 www 网页找了半天资料，最后关掉睡觉。")


def test_clean_ad_text_keeps_line_numbers():
    cleaned, info = sc.clean_ad_text(SAMPLE)
    assert info["ad_lines_removed"] == 2
    assert info["line_count_preserved"]
    assert cleaned.count("\n") == SAMPLE.count("\n")
    assert "soushu" not in cleaned and "备用地址" not in cleaned
    assert "他把书合上，关灯睡了。" in cleaned
    assert build_from_text(cleaned)["total_chapters"] == 2


def test_prepare_source_caches_and_preserves_lines():
    original = sc.run_age_anchor
    sc.run_age_anchor = lambda text, work, **kw: (text, {"status": "skipped"})
    try:
        _check_cache()
    finally:
        sc.run_age_anchor = original


def _check_cache():
    with tempfile.TemporaryDirectory() as td:
        out1, meta1 = sc.prepare_source(SAMPLE, work_dir=td)
        out2, meta2 = sc.prepare_source(SAMPLE, work_dir=td)
    assert meta1["line_count_preserved"] and out1.count("\n") == SAMPLE.count("\n")
    assert meta2.get("cached") is True and out2 == out1


def test_style_trust_low_when_coverage_is_thin():
    trust = ep._style_trust(total_chapters=5, deep_chapters=0, actual_read_ratio=0.0875,
                            sample_count=5, sample_target=5, sample_chapters=[1])
    assert trust["confidence"] == "low"
    assert trust["promptUsage"] == "reference_only"


def test_style_trust_formal_when_full_read():
    trust = ep._style_trust(total_chapters=5, deep_chapters=5, actual_read_ratio=1.0,
                            sample_count=5, sample_target=5, sample_chapters=[1, 2, 3, 4, 5])
    assert trust["confidence"] == "high"
    assert trust["promptUsage"] == "formal"


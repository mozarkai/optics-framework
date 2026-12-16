import json
import pytest
from scripts.benchmark_gate import compare_benchmarks, load_medians_ms, main


@pytest.mark.white_box
def test_compare_benchmarks_detects_regression():
    report, regressed = compare_benchmarks(
        {"test_fast": 10.0, "test_slow": 10.0},
        {"test_fast": 8.0, "test_slow": 12.5},
    )
    assert regressed is True
    assert "Faster" in report
    assert "Regressed" in report
    assert "+25.0%" in report


@pytest.mark.white_box
def test_compare_benchmarks_handles_stable_and_new():
    report, regressed = compare_benchmarks(
        {"test_existing": 20.0},
        {"test_existing": 20.5, "test_added": 4.2},
    )
    assert regressed is False
    assert "Stable" in report
    assert "NEW" in report


@pytest.mark.white_box
def test_main_cli_exit_codes(tmp_path):
    base_file = tmp_path / "base.json"
    pr_file = tmp_path / "pr.json"
    out_file = tmp_path / "summary.md"

    base_file.write_text(
        json.dumps({"benchmarks": [{"name": "b1", "stats": {"median": 0.01}}]}),
        encoding="utf-8",
    )
    pr_file.write_text(
        json.dumps({"benchmarks": [{"name": "b1", "stats": {"median": 0.0102}}]}),
        encoding="utf-8",
    )

    code = main([str(base_file), str(pr_file), str(out_file)])
    assert code == 0
    assert load_medians_ms(base_file)["b1"] == pytest.approx(10.0)
    assert "Optics CI Speed & Latency Report" in out_file.read_text(encoding="utf-8")

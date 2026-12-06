"""HTML reports escape test data and never overwrite an existing file."""
from optics_framework.helper.html_report import render_report


def test_html_report_escapes_untrusted_content(tmp_path):
    source = tmp_path / "report.xml"
    source.write_text(
        '<testsuite><testcase name="&lt;script&gt;" status="FAIL"><failure message="bad &amp; worse"/>'
        '<kw name="Click" status="FAIL"/></testcase></testsuite>', encoding="utf-8",
    )
    result = render_report(source)
    assert "&lt;script&gt;" in result
    assert "<summary><script>" not in result
    assert 'id="query" type="search"' in result
    assert "script-src 'sha256-" in result
    assert "bad &amp; worse" in result
    assert "Click" in result
    assert "FAIL: 1" in result


def test_cli_does_not_overwrite_report(tmp_path, cli):
    source = tmp_path / "report.xml"
    source.write_text("<testsuite/>", encoding="utf-8")
    output = tmp_path / "report.html"
    args = ("report", str(source), "--output", str(output))
    first = cli(*args)
    assert first.returncode == 0
    assert "<h1>Optics test report</h1>" in output.read_text(encoding="utf-8")
    output.write_text("keep", encoding="utf-8")
    second = cli(*args)
    assert second.returncode != 0
    assert output.read_text(encoding="utf-8") == "keep"

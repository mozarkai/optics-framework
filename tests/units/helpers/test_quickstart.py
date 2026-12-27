import pytest
import yaml


@pytest.mark.parametrize("platform, sample, first_case", [
    ("android", "android", "Android Suite Setup"),
    ("ios", "ios", "iOS Suite Setup"),
])
def test_quickstart_offers_the_sample_of_the_platform_chosen(cli, typed, tmp_path, platform, sample, first_case):
    typed("mobile", platform, "n", "y", "proj", str(tmp_path), "n", "n")
    result = cli("quickstart")

    assert result.returncode == 0, result.stderr
    assert f"Start from the '{sample}' example" in result.stdout
    test_cases = (tmp_path / "proj" / "test_cases" / "test_cases.csv").read_text(encoding="utf-8")
    assert test_cases.splitlines()[1].startswith(first_case)
    config = yaml.safe_load((tmp_path / "proj" / "config.yaml").read_text(encoding="utf-8"))
    assert config["driver_sources"][0]["appium"]["capabilities"]["platformName"].lower() == platform

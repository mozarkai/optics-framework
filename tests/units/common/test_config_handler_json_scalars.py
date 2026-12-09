"""Issue 2061: a YAML mapping request body's plain scalars are read by JSON's grammar.

``load_api_yaml`` must send unquoted values the way JSON writes them:
numbers as JSON numbers, ``true``/``false``/``null`` literals only, and
anything else (YAML 1.1's octals, base-60, NO/YES, trailing-zero floats, ...)
as text exactly as written.
"""

import pytest

from optics_framework.common.config_handler import load_api_yaml

_HEADER = """\
api:
  collections:
    c1:
      name: C1
      base_url: "http://127.0.0.1:9/v1/"
      apis:
        call:
          name: Call
          endpoint: "/echo"
          request:
            method: POST
"""

_CASES = [
    # (unquoted YAML value, value sent by the JSON-grammar read)
    ("0123", "0123"),          # YAML 1.1 octal -> 83; JSON keeps the text
    ("12:30", "12:30"),       # YAML 1.1 base-60 -> 750; JSON keeps the text
    ("NO", "NO"),             # YAML 1.1 boolean -> False; JSON keeps the text
    ("YES", "YES"),
    ("1.10", "1.10"),         # YAML 1.1/JSON number -> 1.1; JSON keeps the text
    ("2", 2),                 # JSON integer stays a number
    ("10.5", 10.5),           # JSON float stays a number
    ("true", True),           # JSON literal
    ("false", False),
    ("null", None),
    ("0o17", "0o17"),        # YAML 1.1 octal -> 15; not JSON, keeps the text
    (".NaN", ".NaN"),        # not a JSON literal (json NaN guard), keeps the text
    ("1e999", "1e999"),      # overflows to Infinity; not finite JSON, keeps the text
    ('"0123"', "0123"),      # quoted scalars are already text
]


@pytest.mark.white_box
@pytest.mark.parametrize("value,expected", _CASES)
def test_mapping_body_plain_scalars_read_by_json_grammar(tmp_path, value, expected):
    body = _HEADER + f"            body:\n              v: {value}\n"
    path = tmp_path / "api.yaml"
    path.write_text(body, encoding="utf-8")
    data = load_api_yaml(str(path))
    (sent,) = data["api"]["collections"]["c1"]["apis"]["call"]["request"]["body"].values()
    assert sent == expected
    assert type(sent) is type(expected) or (sent is None and expected is None)


@pytest.mark.white_box
def test_mapping_body_nested_and_sequence_values_read_by_json_grammar(tmp_path):
    body = _HEADER + """\
            body:
              meta:
                code: 0123
              list:
                - 12:30
                - NO
"""
    path = tmp_path / "api.yaml"
    path.write_text(body, encoding="utf-8")
    data = load_api_yaml(str(path))
    sent = data["api"]["collections"]["c1"]["apis"]["call"]["request"]["body"]
    assert sent["meta"]["code"] == "0123"
    assert sent["list"] == ["12:30", "NO"]


@pytest.mark.white_box
def test_mapping_body_outside_json_paths_keeps_yaml_1_1(tmp_path):
    """The JSON-grammar read applies to request body paths only, not the rest of the file."""
    body = _HEADER + """\
            body:
              keep: "quoted"
"""
    path = tmp_path / "api.yaml"
    path.write_text(body, encoding="utf-8")
    data = load_api_yaml(str(path))
    assert data["api"]["collections"]["c1"]["apis"]["call"]["request"]["body"]["keep"] == "quoted"


@pytest.mark.white_box
def test_several_body_keys_in_one_mapping(tmp_path):
    body = _HEADER + """\
            body:
              zip: 0123
              starts: 12:30
              answer: NO
              version: 1.10
              qty: 2
              price: 10.5
              active: true
"""
    path = tmp_path / "api.yaml"
    path.write_text(body, encoding="utf-8")
    data = load_api_yaml(str(path))
    sent = data["api"]["collections"]["c1"]["apis"]["call"]["request"]["body"]
    assert sent == {
        "zip": "0123",
        "starts": "12:30",
        "answer": "NO",
        "version": "1.10",
        "qty": 2,
        "price": 10.5,
        "active": True,
    }

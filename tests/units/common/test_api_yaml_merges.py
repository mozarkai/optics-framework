from optics_framework.common.config_handler import parse_yaml


def test_shared_collection_anchor_retains_merged_fields_and_body_scalars():
    text = """\
collections:
  first: &collection
    <<:
      name: Orders
      base_url: https://example.test
      apis:
        create:
          request:
            body: {zip: 0123, active: true}
  second: *collection
"""
    parsed = parse_yaml(text, "api.yaml", api_bodies=True)
    for name in ("first", "second"):
        collection = parsed["collections"][name]
        assert collection["name"] == "Orders"
        assert collection["base_url"] == "https://example.test"
        assert collection["apis"]["create"]["request"]["body"] == {"zip": "0123", "active": True}

"""What a Selenium entry of config.yaml needs, without the Selenium client, so ``optics doctor`` checks it on any machine."""
from typing import Any


def require_capabilities(config: dict[str, Any]) -> dict[str, Any]:
    """The capabilities of a Selenium config; ValueError when it has none."""
    capabilities = config.get("capabilities", {})
    if not capabilities:
        raise ValueError("Selenium capabilities not found in config")
    return capabilities

import json
from pathlib import Path


class MessageRegistry:
    """Dotted-key lookup over messages.json with .format() interpolation.

    Example:
        msg.get("cart.empty_generic")
        msg.get("order.confirmed_received", order_code="12345678901")
    """

    def __init__(self, path: Path):
        self._data = json.loads(path.read_text(encoding="utf-8"))

    def get(self, key: str, **params) -> str:
        node = self._data
        for part in key.split("."):
            node = node[part]
        if not isinstance(node, str):
            raise KeyError(f"message key {key!r} is not a string leaf")
        return node.format(**params) if params else node


msg = MessageRegistry(Path(__file__).parent / "messages.json")

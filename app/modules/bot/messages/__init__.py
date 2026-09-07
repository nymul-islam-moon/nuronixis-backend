import json
from pathlib import Path


# backend/app/modules/bot/messages/__init__.py → backend/config/bot_messages.json
_CONFIG_PATH: Path = (
    Path(__file__).resolve().parent.parent.parent.parent.parent
    / "config"
    / "bot_messages.json"
)


class MessageRegistry:
    """Dotted-key lookup over bot_messages.json with .format() interpolation.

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


msg = MessageRegistry(_CONFIG_PATH)

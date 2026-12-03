"""What the stages of the pipeline share for one incoming message."""
from dataclasses import dataclass
from typing import Any


@dataclass
class MessageContext:
    """Everything one message carries through the stages. A stage reads what earlier stages left here and
    writes what later stages need; a stage answers by sending and returning True, or passes by returning False."""
    _ai_tried: Any = None
    _has_form_signal: Any = None
    _parsed_form: Any = None
    access_token: Any = None
    db: Any = None
    event: Any = None
    message: Any = None
    page: Any = None
    page_id: Any = None
    sender_psid: Any = None
    session_row: Any = None
    text: Any = None

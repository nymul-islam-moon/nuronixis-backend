"""The order of the stages."""
from .entry_gates import bot_off_gate
from .entry_gates import owner_hold_gate
from .entry_gates import owner_flag_gate
from .entry_gates import subscription_gate
from .entry_gates import hard_length_gate
from .links_and_media import post_link_stage
from .links_and_media import attachment_stage
from .order_form import text_guards_stage
from .order_form import order_form_stage
from .routing import waiting_customer_stage
from .routing import direct_name_stage
from .routing import command_routing_stage
from .checkout_commands import place_order_stage
from .checkout_commands import order_code_stage
from .checkout_commands import cart_lines_stage
from .checkout_commands import digits_guard_stage
from .routing import ai_fallback_stage

ENTRY_STAGES = (
    bot_off_gate,
    owner_hold_gate,
    owner_flag_gate,
    subscription_gate,
    hard_length_gate,
    post_link_stage,
    attachment_stage,
)

TEXT_STAGES = (
    text_guards_stage,
    order_form_stage,
    waiting_customer_stage,
    direct_name_stage,
    command_routing_stage,
    place_order_stage,
    order_code_stage,
    cart_lines_stage,
    digits_guard_stage,
    ai_fallback_stage,
)

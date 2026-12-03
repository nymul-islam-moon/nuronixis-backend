# Design system

The backend has no user interface, so there is no UI design system here. The panels' components, layout, colours
and table patterns are documented in the frontend repository:
[`nuronixis-frontend/docs/design-system.md`](https://github.com/nymul-islam-moon/nuronixis-frontend/blob/develop/docs/design-system.md).

What the backend does decide for the UI:

| Concern | Backend rule | Where |
|---|---|---|
| Response shape the UI renders | `ApiResponse` envelope; lists as `data.items` + `data.pagination` | [api.md](api.md#1-response-envelope) |
| Table behaviour | paging, search and sort happen on the server; unknown sort → 422 | `app/core/list_query.py` |
| User-facing error text | the `message` of an error response is shown to the user, so write it as a plain sentence | `app/core/exception_handlers.py` |
| Bot messages customers see in Messenger | one catalog, `config/bot_messages.json` (Bangla text), read with `msg.get("category.key")` | `app/modules/bot/messages/` |
| Public website content | home page, legal pages, FAQ and branding come from `/api/site/*` | `app/modules/site/` |
| HTML reports generated in this repo | dark theme by default (dark background, light text, muted borders) | [`AGENTS.md`](../AGENTS.md) |

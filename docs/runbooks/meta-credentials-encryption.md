# Meta credentials encryption

`pages.meta_page_access_token` and `pages.meta_app_secret` are encrypted at
rest with Fernet (`app/core/secret_box.py`). Stored values look like
`enc:v1:gAAAA...`.

## Turning it on

1. Generate a key (once):

   ```bash
   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```

2. Add it to `.env` as `META_CREDENTIALS_KEY=<key>` and keep a copy in your
   password manager.
3. Rebuild/restart the backend. On startup every page whose credentials are
   still plain text is encrypted (`[bootstrap.credentials] encrypted Meta
   credentials for N page(s)` in the log). Later restarts change nothing.

Without the key, credentials are stored as plain text and a warning is logged.

## Losing or changing the key

- A missing key with encrypted rows fails loudly: "Stored Meta credentials are
  encrypted but META_CREDENTIALS_KEY is not set."
- A wrong key fails with "META_CREDENTIALS_KEY does not match."
- If the key is lost, the stored tokens cannot be recovered: reconnect each
  page's Meta credentials from the admin panel.
- To rotate, decrypt with the old key and re-save with the new one (not
  automated yet).

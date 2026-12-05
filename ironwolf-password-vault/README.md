# IronWolf Password Vault

Separate IronWolf Studios web app.

- Client-side AES-GCM vault encryption using a PBKDF2-derived key.
- Cloud sync stores ciphertext only.
- SQLite account/session data persisted on Railway volume at `/data`.
- Start: `node server.js`
- Health: `/health`

Set `SESSION_SECRET` and `DATA_DIR=/data` in the Railway service variables.

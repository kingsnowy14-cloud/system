# IronWolf Password Vault

Separate IronWolf web app. Browser-side AES-256-GCM encryption with PBKDF2-SHA-256 (310,000 iterations); server stores only ciphertext, salt and IV. Account passwords are stored as scrypt hashes.

Railway: set root directory to `/password-vault`, start command `uvicorn app:app --host 0.0.0.0 --port $PORT`, attach a persistent volume at `/data`, and set `DATA_DIR=/data`.

Security note: initial implementation only. Before storing critical credentials, add rate limiting, independent security review, automated tests, backup/export and account recovery policy. Losing the master password makes the vault unrecoverable.

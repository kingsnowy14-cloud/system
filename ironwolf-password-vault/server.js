const express = require('express');
const session = require('express-session');
const SQLiteStore = require('connect-sqlite3')(session);
const Database = require('better-sqlite3');
const bcrypt = require('bcryptjs');
const helmet = require('helmet');
const rateLimit = require('express-rate-limit');
const path = require('path');
const fs = require('fs');

const app = express();
app.set('trust proxy', 1);
const dataDir = process.env.DATA_DIR || '/data';
fs.mkdirSync(dataDir, { recursive: true });
const db = new Database(path.join(dataDir, 'vault.db'));
db.pragma('journal_mode = WAL');
db.exec(`
CREATE TABLE IF NOT EXISTS users (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 username TEXT NOT NULL UNIQUE,
 password_hash TEXT NOT NULL,
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS vaults (
 user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
 salt TEXT NOT NULL,
 iv TEXT NOT NULL,
 ciphertext TEXT NOT NULL,
 updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
`);
app.use(helmet({ contentSecurityPolicy: false, crossOriginEmbedderPolicy: false }));
app.use(express.json({ limit: '2mb' }));
app.use(session({
  store: new SQLiteStore({ db: 'sessions.sqlite', dir: dataDir }),
  secret: process.env.SESSION_SECRET,
  resave: false,
  saveUninitialized: false,
  name: 'iwv.sid',
  cookie: { httpOnly: true, secure: 'auto', sameSite: 'strict', maxAge: 1000 * 60 * 60 * 12 }
}));
const authLimit = rateLimit({ windowMs: 15 * 60 * 1000, limit: 12, standardHeaders: true, legacyHeaders: false });
const requireAuth = (req,res,next) => req.session.userId ? next() : res.status(401).json({ error: 'Bitte anmelden.' });

app.get('/health', (_req,res) => res.json({ ok: true, service: 'ironwolf-password-vault' }));
app.post('/api/register', authLimit, async (req,res) => {
  const username = String(req.body.username || '').trim().toLowerCase();
  const password = String(req.body.password || '');
  if (!/^[a-z0-9._-]{3,32}$/.test(username)) return res.status(400).json({ error: 'Benutzername: 3–32 Zeichen (a-z, 0-9, Punkt, _ oder -).' });
  if (password.length < 12 || password.length > 200) return res.status(400).json({ error: 'Das Konto-Passwort muss mindestens 12 Zeichen lang sein.' });
  try {
    const hash = await bcrypt.hash(password, 12);
    const info = db.prepare('INSERT INTO users (username,password_hash) VALUES (?,?)').run(username, hash);
    req.session.userId = Number(info.lastInsertRowid);
    res.json({ ok: true, username });
  } catch (e) {
    if (String(e.message).includes('UNIQUE')) return res.status(409).json({ error: 'Dieser Benutzername ist bereits vergeben.' });
    res.status(500).json({ error: 'Registrierung fehlgeschlagen.' });
  }
});
app.post('/api/login', authLimit, async (req,res) => {
  const username = String(req.body.username || '').trim().toLowerCase();
  const password = String(req.body.password || '');
  const user = db.prepare('SELECT * FROM users WHERE username = ?').get(username);
  if (!user || !(await bcrypt.compare(password, user.password_hash))) return res.status(401).json({ error: 'Benutzername oder Passwort falsch.' });
  req.session.regenerate(err => {
    if (err) return res.status(500).json({ error: 'Anmeldung fehlgeschlagen.' });
    req.session.userId = user.id;
    res.json({ ok: true, username: user.username });
  });
});
app.post('/api/logout', requireAuth, (req,res) => req.session.destroy(() => res.json({ ok: true })));
app.get('/api/me', requireAuth, (req,res) => {
  const user = db.prepare('SELECT username FROM users WHERE id = ?').get(req.session.userId);
  res.json({ username: user?.username || '' });
});
app.get('/api/vault', requireAuth, (req,res) => {
  const row = db.prepare('SELECT salt,iv,ciphertext,updated_at FROM vaults WHERE user_id = ?').get(req.session.userId);
  res.json({ vault: row || null });
});
app.put('/api/vault', requireAuth, (req,res) => {
  const { salt, iv, ciphertext } = req.body || {};
  if (![salt,iv,ciphertext].every(v => typeof v === 'string' && v.length > 0) || salt.length > 256 || iv.length > 256 || ciphertext.length > 1500000) {
    return res.status(400).json({ error: 'Ungültige oder zu große Tresordaten.' });
  }
  db.prepare(`INSERT INTO vaults (user_id,salt,iv,ciphertext,updated_at) VALUES (?,?,?,?,CURRENT_TIMESTAMP)
    ON CONFLICT(user_id) DO UPDATE SET salt=excluded.salt, iv=excluded.iv, ciphertext=excluded.ciphertext, updated_at=CURRENT_TIMESTAMP`)
    .run(req.session.userId, salt, iv, ciphertext);
  res.json({ ok: true, updatedAt: new Date().toISOString() });
});
app.use(express.static(path.join(__dirname, 'public')));
app.get('*', (_req,res) => res.sendFile(path.join(__dirname, 'public', 'index.html')));
const port = process.env.PORT || 3000;
if (!process.env.SESSION_SECRET) { console.error('SESSION_SECRET fehlt'); process.exit(1); }
app.listen(port, '0.0.0.0', () => console.log('IronWolf Password Vault läuft auf Port ' + port));

const express = require('express');
const session = require('express-session');
const bcrypt = require('bcryptjs');
const helmet = require('helmet');
const rateLimit = require('express-rate-limit');
const path = require('path');
const fs = require('fs');

const app = express();
app.set('trust proxy', 1);
const dataDir = process.env.DATA_DIR || '/data';
fs.mkdirSync(dataDir, { recursive: true });
const dbFile = path.join(dataDir, 'vault-data.json');
let db = { users: [], vaults: {} };
try { if (fs.existsSync(dbFile)) db = JSON.parse(fs.readFileSync(dbFile, 'utf8')); } catch (e) { console.error('Datenbankdatei konnte nicht gelesen werden:', e.message); }
function persist() {
  const temp = dbFile + '.tmp';
  fs.writeFileSync(temp, JSON.stringify(db), { mode: 0o600 });
  fs.renameSync(temp, dbFile);
}
app.use(helmet({ contentSecurityPolicy: false, crossOriginEmbedderPolicy: false }));
app.use(express.json({ limit: '2mb' }));
app.use(session({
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
  if (db.users.some(u => u.username === username)) return res.status(409).json({ error: 'Dieser Benutzername ist bereits vergeben.' });
  const user = { id: Date.now().toString(36) + Math.random().toString(36).slice(2), username, password_hash: await bcrypt.hash(password, 12) };
  db.users.push(user); persist();
  req.session.userId = user.id;
  res.json({ ok: true, username });
});
app.post('/api/login', authLimit, async (req,res) => {
  const username = String(req.body.username || '').trim().toLowerCase();
  const password = String(req.body.password || '');
  const user = db.users.find(u => u.username === username);
  if (!user || !(await bcrypt.compare(password, user.password_hash))) return res.status(401).json({ error: 'Benutzername oder Passwort falsch.' });
  req.session.regenerate(err => {
    if (err) return res.status(500).json({ error: 'Anmeldung fehlgeschlagen.' });
    req.session.userId = user.id;
    res.json({ ok: true, username: user.username });
  });
});
app.post('/api/logout', requireAuth, (req,res) => req.session.destroy(() => res.json({ ok: true })));
app.get('/api/me', requireAuth, (req,res) => {
  const user = db.users.find(u => u.id === req.session.userId);
  if (!user) return res.status(401).json({ error: 'Sitzung ungültig.' });
  res.json({ username: user.username });
});
app.get('/api/vault', requireAuth, (req,res) => res.json({ vault: db.vaults[req.session.userId] || null }));
app.put('/api/vault', requireAuth, (req,res) => {
  const { salt, iv, ciphertext } = req.body || {};
  if (![salt,iv,ciphertext].every(v => typeof v === 'string' && v.length > 0) || salt.length > 256 || iv.length > 256 || ciphertext.length > 1500000) return res.status(400).json({ error: 'Ungültige oder zu große Tresordaten.' });
  db.vaults[req.session.userId] = { salt, iv, ciphertext, updated_at: new Date().toISOString() };
  persist();
  res.json({ ok: true, updatedAt: new Date().toISOString() });
});
app.use(express.static(path.join(__dirname, 'public')));
app.get('*', (_req,res) => res.sendFile(path.join(__dirname, 'public', 'index.html')));
const port = process.env.PORT || 3000;
if (!process.env.SESSION_SECRET) { console.error('SESSION_SECRET fehlt'); process.exit(1); }
app.listen(port, '0.0.0.0', () => console.log('IronWolf Password Vault läuft auf Port ' + port));

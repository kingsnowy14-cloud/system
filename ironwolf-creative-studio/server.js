const http=require('http'),fs=require('fs'),path=require('path'),crypto=require('crypto');
const root=__dirname,PORT=process.env.PORT||3000;
const CLIENT=process.env.DISCORD_CLIENT_ID,SECRET=process.env.DISCORD_CLIENT_SECRET,BOT=process.env.DISCORD_TOKEN;
const BASE='https://ironwolf-draw-tool.up.railway.app',REDIRECT=BASE+'/auth/callback',SESSION_SECRET=process.env.IW_SESSION_SECRET||process.env.DASHBOARD_SECRET_KEY;
const sessions=new Map(),states=new Map(),openverseImages=new Map();
const types={'.html':'text/html; charset=utf-8','.css':'text/css','.js':'text/javascript','.png':'image/png','.jpg':'image/jpeg','.svg':'image/svg+xml','.webp':'image/webp'};
function sign(value){return crypto.createHmac('sha256',SESSION_SECRET||'missing-secret').update(value).digest('base64url')}
function setCookie(res,name,value,maxAge=600){res.setHeader('Set-Cookie',(res.getHeader('Set-Cookie')||[]).concat(name+'='+value+'; HttpOnly; Secure; SameSite=Lax; Path=/; Max-Age='+maxAge))}
function getCookie(req,name){const m=(req.headers.cookie||'').split(';').map(x=>x.trim()).find(x=>x.startsWith(name+'='));return m?m.slice(name.length+1):''}
function getSession(req){try{const [id,sig]=getCookie(req,'iw_session').split('.');if(!id||!sig||!SESSION_SECRET||sig!==sign(id))return null;const s=sessions.get(id);if(!s||s.exp<Date.now()){sessions.delete(id);return null}return s}catch{return null}}
function saveSession(res,s){const id=crypto.randomBytes(32).toString('base64url');s.exp=Date.now()+8*60*60*1000;sessions.set(id,s);setCookie(res,'iw_session',id+'.'+sign(id),8*60*60)}
function json(res,status,obj){res.writeHead(status,{'Content-Type':'application/json; charset=utf-8','Cache-Control':'no-store'});res.end(JSON.stringify(obj))}
async function discord(url,opts={}){const r=await fetch('https://discord.com/api/v10'+url,opts);let data={};try{data=await r.json()}catch{}return {ok:r.ok,status:r.status,data}}
async function botHasGuild(id){if(!BOT)return false;const r=await discord('/guilds/'+encodeURIComponent(id),{headers:{Authorization:'Bot '+BOT}});return r.ok}
async function authStatus(req){const s=getSession(req);if(!s)return {state:'needs_login'};if(!BOT||!CLIENT||!SESSION_SECRET)return {state:'setup_error'};if(!s.adminGuilds.length)return {state:'no_admin_servers',user:s.user};if(!s.selectedGuild)return {state:'select_server',user:s.user};const g=s.adminGuilds.find(x=>x.id===s.selectedGuild);if(!g||!(await botHasGuild(s.selectedGuild))){s.selectedGuild=null;return {state:'select_server',user:s.user}}return {state:'authorized',user:s.user,guild:g}}
function readBody(req){return new Promise((resolve,reject)=>{let b='';req.on('data',c=>{b+=c;if(b.length>10000)reject(new Error('Body too large'))});req.on('end',()=>{try{resolve(JSON.parse(b||'{}'))}catch{reject(new Error('Invalid JSON'))}});req.on('error',reject)})}
function inviteUrl(guildId){const q=new URLSearchParams({client_id:CLIENT,scope:'bot applications.commands',permissions:'8',guild_id:guildId,disable_guild_select:'true'});return 'https://discord.com/oauth2/authorize?'+q.toString()}
const server=http.createServer(async(req,res)=>{try{
 const u=new URL(req.url,'http://localhost');
 if(u.pathname==='/healthz'){res.writeHead(200);return res.end('ok')}

 if(u.pathname==='/api/openverse'){
  const q=(u.searchParams.get('q')||'').trim().slice(0,100);if(!q)return json(res,400,{error:'Suchbegriff fehlt'});
  const api='https://api.openverse.org/v1/images/?'+new URLSearchParams({q,license_type:'modification',license:'by,by-sa,cc0,pdm',page_size:'18',mature:'false'}).toString();
  const r=await fetch(api,{headers:{'Accept':'application/json','User-Agent':'IronWolf-Creative-Studio/1.0'}});
  if(!r.ok)return json(res,502,{error:'Die Bildsuche ist momentan nicht verfügbar.'});
  const d=await r.json();const results=(d.results||[]).filter(x=>x.id&&x.thumbnail).map(x=>({id:x.id,title:x.title||'Ohne Titel',creator:x.creator||'Unbekannt',license:x.license||'Unbekannt',license_version:x.license_version||'',foreign_landing_url:x.foreign_landing_url||'https://openverse.org/'}));
  for(const x of (d.results||[]))if(x.id&&x.thumbnail)openverseImages.set(x.id,x.thumbnail);
  return json(res,200,{results});
 }
 if(u.pathname==='/api/openverse-image'){
  const id=u.searchParams.get('id')||'',src=openverseImages.get(id);if(!src){res.writeHead(404);return res.end('Image not found')}
  let target;try{target=new URL(src)}catch{res.writeHead(400);return res.end('Bad image URL')}
  if(target.protocol!=='https:'){res.writeHead(400);return res.end('Invalid image URL')}
  const imageResponse=await fetch(target,{headers:{'User-Agent':'IronWolf-Creative-Studio/1.0'}});
  if(!imageResponse.ok){res.writeHead(502);return res.end('Image unavailable')}
  const type=imageResponse.headers.get('content-type')||'image/jpeg';if(!type.startsWith('image/')){res.writeHead(415);return res.end('Not an image')}
  const bytes=Buffer.from(await imageResponse.arrayBuffer());res.writeHead(200,{'Content-Type':type,'Cache-Control':'public, max-age=3600','X-Content-Type-Options':'nosniff'});return res.end(bytes);
 }
\n if(u.pathname==='/api/session')return json(res,200,await authStatus(req));
 if(u.pathname==='/auth/login'){
  if(!CLIENT||!SECRET||!BOT||!SESSION_SECRET)return json(res,503,{error:'Discord OAuth is not configured'});
  const state=crypto.randomBytes(24).toString('hex');states.set(state,Date.now()+10*60*1000);
  setCookie(res,'iw_state',state+'.'+sign(state),600);
  const q=new URLSearchParams({client_id:CLIENT,response_type:'code',redirect_uri:REDIRECT,scope:'identify guilds'});
  res.writeHead(302,{Location:'https://discord.com/oauth2/authorize?'+q.toString()});return res.end()
 }
 if(u.pathname==='/auth/callback'){
  const state=u.searchParams.get('state')||'',parts=getCookie(req,'iw_state').split('.'),stored=parts[0],sig=parts[1];
  if(!stored||stored!==state||sig!==sign(stored)||!states.has(stored)||states.get(stored)<Date.now()){res.writeHead(400);return res.end('Discord login expired. Please try again.')}
  states.delete(stored);
  if(u.searchParams.get('error')){res.writeHead(302,{Location:'/'});return res.end()}
  const token=await fetch('https://discord.com/api/v10/oauth2/token',{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded'},body:new URLSearchParams({client_id:CLIENT,client_secret:SECRET,grant_type:'authorization_code',code:u.searchParams.get('code')||'',redirect_uri:REDIRECT})});
  const td=await token.json();if(!token.ok||!td.access_token){res.writeHead(502);return res.end('Discord sign-in failed. Please try again.')}
  const headers={Authorization:'Bearer '+td.access_token};
  const [me,memberGuilds]=await Promise.all([discord('/users/@me',{headers}),discord('/users/@me/guilds',{headers})]);
  if(!me.ok||!memberGuilds.ok||!Array.isArray(memberGuilds.data)){res.writeHead(502);return res.end('Could not read your Discord servers. Please reconnect.')}
  const adminGuilds=memberGuilds.data.filter(g=>g.owner===true||((BigInt(g.permissions||'0')&8n)===8n)).map(g=>({id:g.id,name:g.name,icon:g.icon||null,owner:!!g.owner}));
  saveSession(res,{user:{id:me.data.id,username:me.data.username,global_name:me.data.global_name,avatar:me.data.avatar},adminGuilds,selectedGuild:null});
  setCookie(res,'iw_state','',0);res.writeHead(302,{Location:'/'});return res.end()
 }
 if(u.pathname==='/api/servers'){
  const s=getSession(req);if(!s)return json(res,401,{error:'Bitte zuerst Discord verbinden.'});
  const guilds=await Promise.all(s.adminGuilds.map(async g=>({...g,botInstalled:await botHasGuild(g.id)})));
  return json(res,200,{guilds})
 }
 if(u.pathname==='/api/select-server'&&req.method==='POST'){
  const s=getSession(req);if(!s)return json(res,401,{error:'Bitte zuerst Discord verbinden.'});
  const body=await readBody(req),guild=s.adminGuilds.find(g=>g.id===String(body.guildId||''));
  if(!guild)return json(res,403,{error:'Du hast auf diesem Server keine Administratorrechte.'});
  if(!(await botHasGuild(guild.id)))return json(res,200,{state:'bot_missing',inviteUrl:inviteUrl(guild.id),guildName:guild.name});
  s.selectedGuild=guild.id;return json(res,200,{state:'authorized',guildName:guild.name})
 }
 if(u.pathname==='/auth/logout'){const s=getSession(req);if(s){for(const [id,v] of sessions)if(v===s)sessions.delete(id)}setCookie(res,'iw_session','',0);res.writeHead(302,{Location:'/'});return res.end()}
 if(u.pathname==='/'||u.pathname==='/index.html'){
  const status=await authStatus(req);
  if(status.state!=='authorized'){
   const html=fs.readFileSync(path.join(root,'index.html'),'utf8').replace('</body>','<div id="authGate" data-state="'+status.state+'" data-user="'+(status.user?String(status.user.username||''):'')+'"></div><script src="/auth-gate.js"></script></body>');
   res.writeHead(200,{'Content-Type':'text/html; charset=utf-8','Cache-Control':'no-store'});return res.end(html)
  }
 }
 const p=decodeURIComponent(u.pathname);const file=path.resolve(root,'.'+p);
 if(file!==root&&!file.startsWith(root+path.sep)){res.writeHead(403);return res.end('Forbidden')}
 fs.readFile(file,(err,data)=>{if(err){res.writeHead(404);return res.end('Not found')}res.writeHead(200,{'Content-Type':types[path.extname(file)]||'application/octet-stream','Cache-Control':'no-store'});res.end(data)});
}catch(e){console.error('request error',e);json(res,500,{error:'Internal server error'})}});
server.listen(PORT,'0.0.0.0');

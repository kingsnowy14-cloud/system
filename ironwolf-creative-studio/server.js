const http=require('http'),fs=require('fs'),path=require('path'),crypto=require('crypto');
const root=__dirname,PORT=process.env.PORT||3000;
const CLIENT=process.env.DISCORD_CLIENT_ID,SECRET=process.env.DISCORD_CLIENT_SECRET,BOT=process.env.DISCORD_TOKEN;
const BASE='https://ironwolf-draw-tool.up.railway.app',REDIRECT=BASE+'/auth/callback',SESSION_SECRET=process.env.IW_SESSION_SECRET||process.env.DASHBOARD_SECRET_KEY;
const sessions=new Map(),states=new Map(),openverseImages=new Map();
const HUB_DIR=process.env.HUB_DIR||'/data/creative-hub',HUB_META=path.join(HUB_DIR,'images.json');
fs.mkdirSync(HUB_DIR,{recursive:true});
function readHub(){try{return JSON.parse(fs.readFileSync(HUB_META,'utf8'))}catch{return []}}
function writeHub(items){fs.writeFileSync(HUB_META,JSON.stringify(items,null,2))}
function safeName(v){return String(v||'Mein Bild').replace(/[<>:"/\\|?*\x00-\x1f]/g,'').trim().slice(0,70)||'Mein Bild'}
async function notifyDownload(ownerId,imageName,downloaderName,downloaderId){if(!BOT||!ownerId||ownerId===downloaderId)return false;try{const dm=await discord('/users/@me/channels',{method:'POST',headers:{Authorization:'Bot '+BOT,'Content-Type':'application/json'},body:JSON.stringify({recipient_id:ownerId})});if(!dm.ok)return false;const msg=await discord('/channels/'+dm.data.id+'/messages',{method:'POST',headers:{Authorization:'Bot '+BOT,'Content-Type':'application/json'},body:JSON.stringify({content:'🐺 Dein Bild **'+imageName.replace(/[*_`~|]/g,'')+'** wurde gerade von **'+String(downloaderName||'einem Nutzer').replace(/[*_`~|]/g,'')+'** aus dem IronWolf Bilder-Hub heruntergeladen.\n\nDein Werk erreicht neue Leute! 🎨'})});return msg.ok}catch(e){console.error('DM notification failed',e);return false}}
const types={'.html':'text/html; charset=utf-8','.css':'text/css','.js':'text/javascript','.png':'image/png','.jpg':'image/jpeg','.svg':'image/svg+xml','.webp':'image/webp'};
function sign(value){return crypto.createHmac('sha256',SESSION_SECRET||'missing-secret').update(value).digest('base64url')}
function setCookie(res,name,value,maxAge=600){res.setHeader('Set-Cookie',(res.getHeader('Set-Cookie')||[]).concat(name+'='+value+'; HttpOnly; Secure; SameSite=Lax; Path=/; Max-Age='+maxAge))}
function getCookie(req,name){const m=(req.headers.cookie||'').split(';').map(x=>x.trim()).find(x=>x.startsWith(name+'='));return m?m.slice(name.length+1):''}
function getSession(req){try{const [id,sig]=getCookie(req,'iw_session').split('.');if(!id||!sig||!SESSION_SECRET||sig!==sign(id))return null;const s=sessions.get(id);if(!s||s.exp<Date.now()){sessions.delete(id);return null}return s}catch{return null}}
function verifySsoTicket(ticket){try{const i=String(ticket||'').lastIndexOf('.');if(i<1)return null;const payload=ticket.slice(0,i),sig=ticket.slice(i+1);if(!SESSION_SECRET||sig!==sign(payload))return null;const data=JSON.parse(Buffer.from(payload,'base64url').toString());if(data.aud!==new URL(BASE).hostname||!data.sub||!data.exp||data.exp*1000<Date.now())return null;return data}catch{return null}}
function saveSession(res,s){const id=crypto.randomBytes(32).toString('base64url');s.exp=Date.now()+8*60*60*1000;sessions.set(id,s);setCookie(res,'iw_session',id+'.'+sign(id),8*60*60)}
function json(res,status,obj){res.writeHead(status,{'Content-Type':'application/json; charset=utf-8','Cache-Control':'no-store'});res.end(JSON.stringify(obj))}
async function discord(url,opts={}){const r=await fetch('https://discord.com/api/v10'+url,opts);let data={};try{data=await r.json()}catch{}return {ok:r.ok,status:r.status,data}}
async function botHasGuild(id){if(!BOT)return false;const r=await discord('/guilds/'+encodeURIComponent(id),{headers:{Authorization:'Bot '+BOT}});return r.ok}
async function authStatus(req){const s=getSession(req);if(!s)return {state:'needs_login'};if(!BOT||!CLIENT||!SESSION_SECRET)return {state:'setup_error'};if(!s.adminGuilds.length)return {state:'no_admin_servers',user:s.user};if(!s.selectedGuild)return {state:'select_server',user:s.user};const g=s.adminGuilds.find(x=>x.id===s.selectedGuild);if(!g||!(await botHasGuild(s.selectedGuild))){s.selectedGuild=null;return {state:'select_server',user:s.user}}return {state:'authorized',user:s.user,guild:g}}
function readBody(req,max=10000){return new Promise((resolve,reject)=>{let b='';req.on('data',c=>{b+=c;if(b.length>max)reject(new Error('Body too large'));});req.on('end',()=>{try{resolve(JSON.parse(b||'{}'))}catch{reject(new Error('Invalid JSON'))}});req.on('error',reject)})}
function inviteUrl(guildId){const q=new URLSearchParams({client_id:CLIENT,scope:'bot applications.commands',permissions:'8',guild_id:guildId,disable_guild_select:'true'});return 'https://discord.com/oauth2/authorize?'+q.toString()}
function recordSiteVisit(req,res,pagePath){
 let visitor=getCookie(req,'iw_site_visitor');
 if(!/^[a-f0-9]{32}$/.test(visitor)){visitor=crypto.randomBytes(16).toString('hex');setCookie(res,'iw_site_visitor',visitor,31536000)}
 const secret=process.env.SITE_ANALYTICS_SECRET;
 if(!secret)return;
 fetch(process.env.SITE_ANALYTICS_URL||'https://ironwolf-bot.up.railway.app/api/site-analytics/track',{
  method:'POST',headers:{'Content-Type':'application/json','X-IronWolf-Analytics-Key':secret},
  body:JSON.stringify({site:'creative',path:pagePath,visitor_id:visitor}),signal:AbortSignal.timeout(2000)
 }).catch(()=>{});
}
const server=http.createServer(async(req,res)=>{try{
 const u=new URL(req.url,'http://localhost');
 if(u.pathname==='/healthz'){res.writeHead(200);return res.end('ok')}

 if(u.pathname==='/api/openverse'){
  const q=(u.searchParams.get('q')||'').trim().slice(0,120);if(!q)return json(res,400,{error:'Suchbegriff fehlt'});
  const page=Math.max(1,Math.min(5,Number(u.searchParams.get('page')||1)));
  const params=new URLSearchParams({action:'query',generator:'search',gsrsearch:q+' (illustration OR drawing OR engraving OR line art)',gsrnamespace:'6',gsrlimit:'50',gsroffset:String((page-1)*50),prop:'imageinfo|categories',iiprop:'url|extmetadata',iiurlwidth:'1000',cllimit:'30',format:'json',origin:'*'});
  const r=await fetch('https://commons.wikimedia.org/w/api.php?'+params.toString(),{headers:{'Accept':'application/json','User-Agent':'IronWolfCreativeStudio/1.0 (coloring template search)'}});
  if(!r.ok)return json(res,502,{error:'Die Illustrationssuche ist momentan nicht verfügbar.'});
  const d=await r.json(),pages=Object.values(d.query?.pages||{});
  const clean=v=>String(v||'').replace(/<[^>]*>/g,' ').replace(/&amp;/g,'&').replace(/&#039;/g,"'").replace(/&quot;/g,'"').replace(/\s+/g,' ').trim();
  const rejected=/photograph|photography|photo of|selfie|portrait photo|screenshot|logo|map/i;
  const results=[];
  for(const p of pages){
   const info=p.imageinfo?.[0],meta=info?.extmetadata||{},cats=(p.categories||[]).map(x=>x.title.replace(/^Category:/,'')).join(' ');
   if(!info?.thumburl||!info?.url||!/^image\/(jpeg|png|webp|svg\+xml)$/i.test(info.mime||''))continue;
   if((info.width||0)<500||(info.height||0)<350)continue;
   const title=clean(p.title.replace(/^File:/,'')),context=title+' '+cats+' '+clean(meta.ImageDescription?.value||'');
   if(rejected.test(context))continue;
   const license=clean(meta.LicenseShortName?.value||meta.UsageTerms?.value||'');
   if(!/public domain|cc0|cc by(?:-sa)?(?:\s|$)/i.test(license))continue;
   const id=String(p.pageid),creator=clean(meta.Artist?.value||meta.Credit?.value||'Unbekannt');
   const score=(/illustrat|drawing|line art|coloring|engraving|woodcut|lithograph|botanical|natural history|scientific/i.test(context)?5:0)+(/vector|clip art|ink drawing/i.test(context)?3:0);
   results.push({id,title,creator,license,width:info.width||0,height:info.height||0,foreign_landing_url:info.descriptionurl||('https://commons.wikimedia.org/wiki/'+encodeURIComponent(p.title)),score});
   openverseImages.set(id,{thumb:info.thumburl,full:info.url});
  }
  results.sort((a,b)=>b.score-a.score);
  return json(res,200,{results:results.map(({score,...item})=>item),source:'Wikimedia Commons'});
 }
 if(u.pathname==='/api/openverse-image'){
  const id=u.searchParams.get('id')||'',record=openverseImages.get(id),src=record?(u.searchParams.get('full')==='1'?(record.full||record.thumb):record.thumb):null;if(!src){res.writeHead(404);return res.end('Image not found')}
  let target;try{target=new URL(src)}catch{res.writeHead(400);return res.end('Bad image URL')}
  if(target.protocol!=='https:'||!/(^|\.)wikimedia\.org$/.test(target.hostname)){res.writeHead(400);return res.end('Invalid image URL')}
  const imageResponse=await fetch(target,{headers:{'User-Agent':'IronWolfCreativeStudio/1.0'}});
  if(!imageResponse.ok){res.writeHead(502);return res.end('Image unavailable')}
  const type=imageResponse.headers.get('content-type')||'image/jpeg';if(!type.startsWith('image/')){res.writeHead(415);return res.end('Not an image')}
  const bytes=Buffer.from(await imageResponse.arrayBuffer());res.writeHead(200,{'Content-Type':type,'Cache-Control':'public, max-age=3600','X-Content-Type-Options':'nosniff'});return res.end(bytes);
 }
 if(u.pathname==='/api/hub/images'&&req.method==='GET'){
  const status=await authStatus(req);if(status.state!=='authorized')return json(res,403,{error:'Bitte zuerst mit Discord verbinden und einen Server auswählen.'});
  const items=readHub().sort((a,b)=>b.createdAt-a.createdAt).map(({id,name,creatorName,downloads,createdAt,mime})=>({id,name,creatorName,downloads,createdAt,mime}));
  return json(res,200,{images:items});
 }
 if(u.pathname==='/api/hub/upload'&&req.method==='POST'){
  const status=await authStatus(req);if(status.state!=='authorized')return json(res,403,{error:'Nicht autorisiert.'});
  const body=await readBody(req,12*1024*1024),name=safeName(body.name),mime=String(body.mime||'');
  if(!['image/png','image/jpeg','image/webp'].includes(mime))return json(res,415,{error:'Erlaubt sind PNG, JPG und WEBP.'});
  const raw=String(body.data||'').replace(/^data:image\/(png|jpeg|webp);base64,/,'');
  if(!raw||raw.length>10*1024*1024)return json(res,413,{error:'Bild fehlt oder ist größer als 7,5 MB.'});
  const bytes=Buffer.from(raw,'base64');if(bytes.length>8*1024*1024)return json(res,413,{error:'Maximale Bildgröße: 8 MB.'});
  const sig=bytes.subarray(0,12).toString('hex');
  const valid=mime==='image/png'?sig.startsWith('89504e470d0a1a0a'):mime==='image/jpeg'?sig.startsWith('ffd8ff'):sig.startsWith('52494646')&&bytes.subarray(8,12).toString()==='WEBP';
  if(!valid)return json(res,415,{error:'Die Datei passt nicht zum angegebenen Bildformat.'});
  const id=crypto.randomBytes(12).toString('hex'),ext=mime==='image/png'?'png':mime==='image/jpeg'?'jpg':'webp';
  fs.writeFileSync(path.join(HUB_DIR,id+'.'+ext),bytes,{flag:'wx'});
  const items=readHub();items.push({id,name,mime,ext,ownerId:status.user.id,creatorName:status.user.global_name||status.user.username||'IronWolf Artist',downloads:0,createdAt:Date.now()});writeHub(items);
  return json(res,201,{ok:true,id});
 }
 if(u.pathname.startsWith('/api/hub/preview/')){
  const status=await authStatus(req);if(status.state!=='authorized')return json(res,403,{error:'Nicht autorisiert.'});
  const id=u.pathname.split('/').pop(),item=readHub().find(x=>x.id===id);if(!item)return json(res,404,{error:'Bild nicht gefunden.'});
  const file=path.join(HUB_DIR,item.id+'.'+item.ext);if(!fs.existsSync(file))return json(res,404,{error:'Bilddatei fehlt.'});
  res.writeHead(200,{'Content-Type':item.mime,'Cache-Control':'private, max-age=120','X-Content-Type-Options':'nosniff'});return fs.createReadStream(file).pipe(res);
 }
 if(u.pathname.startsWith('/api/hub/download/')){
  const status=await authStatus(req);if(status.state!=='authorized')return json(res,403,{error:'Nicht autorisiert.'});
  const id=u.pathname.split('/').pop(),items=readHub(),item=items.find(x=>x.id===id);if(!item)return json(res,404,{error:'Bild nicht gefunden.'});
  const file=path.join(HUB_DIR,item.id+'.'+item.ext);if(!fs.existsSync(file))return json(res,404,{error:'Bilddatei fehlt.'});
  item.downloads=(item.downloads||0)+1;writeHub(items);
  const notified=await notifyDownload(item.ownerId,item.name,status.user.global_name||status.user.username||'Ein Nutzer',status.user.id);
  res.writeHead(200,{'Content-Type':item.mime,'Content-Length':fs.statSync(file).size,'Cache-Control':'no-store','X-Image-Name':encodeURIComponent(item.name),'X-Image-Creator':encodeURIComponent(item.creatorName),'X-Notification-Sent':notified?'1':'0'});return fs.createReadStream(file).pipe(res);
 }
 if(u.pathname==='/api/hub/my-images'){
  const status=await authStatus(req);if(status.state!=='authorized')return json(res,403,{error:'Nicht autorisiert.'});
  return json(res,200,{images:readHub().filter(x=>x.ownerId===status.user.id).map(({id,name,downloads,createdAt})=>({id,name,downloads,createdAt}))});
 }
 if(u.pathname==='/api/session')return json(res,200,await authStatus(req));
 if(u.pathname==='/auth/login'){
  if(!SESSION_SECRET)return json(res,503,{error:'IronWolf SSO is not configured'});
  const dashboard=(process.env.DASHBOARD_PUBLIC_URL||'https://ironwolf-bot.up.railway.app').replace(/\\/$/,'');
  const returnUrl=BASE+'/auth/sso-callback';
  const q=new URLSearchParams({return:returnUrl});
  res.writeHead(302,{Location:dashboard+'/sso/authorize?'+q.toString(),'Cache-Control':'no-store'});return res.end()
 }
 if(u.pathname==='/auth/sso-callback'){
  const ticket=verifySsoTicket(u.searchParams.get('ticket'));
  if(!ticket){res.writeHead(400);return res.end('IronWolf sign-in expired or invalid. Please try again.')}
  const guilds=Array.isArray(ticket.guilds)?ticket.guilds.filter(g=>g.owner===true||((BigInt(g.permissions||'0')&8n)===8n)).map(g=>({id:String(g.id),name:String(g.name||'Discord server'),icon:g.icon||null,owner:!!g.owner})):[]; 
  saveSession(res,{user:{id:String(ticket.sub),username:String(ticket.username||'Discord user'),global_name:String(ticket.username||'Discord user'),avatar:null},adminGuilds:guilds,selectedGuild:null});
  res.writeHead(302,{Location:'/','Cache-Control':'no-store'});return res.end()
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
  recordSiteVisit(req,res,u.pathname);
  const status=await authStatus(req);
  if(status.state!=='authorized'){
   const html=fs.readFileSync(path.join(root,'index.html'),'utf8').replace('</body>','<div id="authGate" data-state="'+status.state+'" data-user="'+(status.user?String(status.user.username||''):'')+'"></div><script src="/auth-gate.js"></script></body>');
   res.writeHead(200,{'Content-Type':'text/html; charset=utf-8','Cache-Control':'no-store'});return res.end(html)
  }
 }
 const p=decodeURIComponent(u.pathname);const file=path.resolve(root,'.'+p);
 if(file!==root&&!file.startsWith(root+path.sep)){res.writeHead(403);return res.end('Forbidden')}
 fs.readFile(file,(err,data)=>{if(err){res.writeHead(404);return res.end('Not found')}let output=data;if((types[path.extname(file)]||'').startsWith('text/html')){let page=data.toString('utf8');if(!page.includes('id="iwSiteSwitch"')&&page.includes('</body>'))page=page.replace('</body>',"<style id=\"ironwolf-site-switcher\">#iwSiteSwitch{position:fixed;right:20px;bottom:20px;z-index:99999;font:600 14px/1.4 system-ui,sans-serif}#iwSiteSwitch>summary{list-style:none;cursor:pointer;background:#172536;color:#f5f2e9;border:1px solid #c99d50;border-radius:999px;padding:12px 17px;box-shadow:0 8px 28px #0008}#iwSiteSwitch>summary::-webkit-details-marker{display:none}#iwSiteSwitch[open]>summary{border-radius:16px 16px 0 0}#iwSiteSwitch .iw-sites{position:absolute;right:0;bottom:100%;width:220px;padding:9px;background:#111b29;border:1px solid #c99d50;border-radius:15px 15px 0 15px;box-shadow:0 8px 28px #0008;display:grid;gap:5px}#iwSiteSwitch .iw-sites a{display:block;color:#f5f2e9;text-decoration:none;padding:11px 12px;border-radius:9px}#iwSiteSwitch .iw-sites a:hover{background:#ffffff15;color:#f2c975}@media(max-width:600px){#iwSiteSwitch{right:12px;bottom:12px}#iwSiteSwitch>summary{padding:10px 14px}}</style><details id=\"iwSiteSwitch\"><summary>🌐 IronWolf-Websites</summary><nav class=\"iw-sites\" aria-label=\"IronWolf-Websites\"><a href=\"https://ironwolf-bot.up.railway.app/\">🐺 Dashboard</a><a href=\"https://ironwolf-qrcode.up.railway.app/\">▦ QR-Code</a><a href=\"https://ironwolf-draw-tool.up.railway.app/\">🎨 Creative Studio</a><a href=\"https://ironwolf-giveaway.up.railway.app/\">🎡 Glücksrad & Kalender</a></nav></details>"+'</body>');output=Buffer.from(page)}res.writeHead(200,{'Content-Type':types[path.extname(file)]||'application/octet-stream','Cache-Control':'no-store'});res.end(output)});
}catch(e){console.error('request error',e);json(res,500,{error:'Internal server error'})}});
server.listen(PORT,'0.0.0.0');

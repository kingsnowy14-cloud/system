'use strict';
const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');

const PORT = Number(process.env.PORT || 8080);
const CLIENT_ID = process.env.DISCORD_CLIENT_ID || '';
const CLIENT_SECRET = process.env.DISCORD_CLIENT_SECRET || '';
const BOT_TOKEN = process.env.DISCORD_TOKEN || '';
const SESSION_SECRET = process.env.IW_SESSION_SECRET || '';
const PUBLIC_URL = (process.env.PUBLIC_URL || '').replace(/\/$/, '');
const DATA_DIR = process.env.DATA_DIR || '/data';
const STORE_FILE = path.join(DATA_DIR, 'giveaways.json');
const STATIC_DIR = path.join(__dirname, 'public');
const MIME = {'.html':'text/html; charset=utf-8','.css':'text/css; charset=utf-8','.js':'text/javascript; charset=utf-8','.svg':'image/svg+xml'};
const SESSION_AGE = 7 * 24 * 60 * 60;
let store = {wheels:[], draws:[]};
// Keep OAuth session data server-side so large Discord server lists never exceed browser cookie limits.
const sessions = new Map();
try {
  fs.mkdirSync(DATA_DIR,{recursive:true});
  if (fs.existsSync(STORE_FILE)) {
    const old = JSON.parse(fs.readFileSync(STORE_FILE,'utf8'));
    store = {...store,...old};
    if (!Array.isArray(store.wheels)) store.wheels = [];
    if (!Array.isArray(store.draws)) store.draws = [];
  }
} catch(e) { console.error('Store load failed:',e.message); }
function save(){fs.mkdirSync(DATA_DIR,{recursive:true});const tmp=STORE_FILE+'.tmp';fs.writeFileSync(tmp,JSON.stringify(store,null,2));fs.renameSync(tmp,STORE_FILE);}
function b64(v){return Buffer.from(v).toString('base64url');}
function sign(v){return crypto.createHmac('sha256',SESSION_SECRET).update(v).digest('base64url');}
function cookie(name,value,maxAge){return name+'='+value+'; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age='+maxAge;}
function cookies(req){return Object.fromEntries((req.headers.cookie||'').split(';').map(x=>x.trim()).filter(Boolean).map(x=>{const i=x.indexOf('=');return [x.slice(0,i),x.slice(i+1)];}));}
function setSession(user,guilds){const id=crypto.randomBytes(32).toString('base64url');sessions.set(id,{user,guilds,exp:Date.now()+SESSION_AGE*1000});for(const [key,value] of sessions)if(value.exp<=Date.now())sessions.delete(key);return cookie('iw_giveaway_session',id+'.'+sign(id),SESSION_AGE);}
function session(req){try{const token=cookies(req).iw_giveaway_session||'';const i=token.lastIndexOf('.');if(i<1)return null;const id=token.slice(0,i),sig=token.slice(i+1),expected=sign(id);if(sig.length!==expected.length||!crypto.timingSafeEqual(Buffer.from(sig),Buffer.from(expected)))return null;const data=sessions.get(id);if(!data||data.exp<=Date.now()){sessions.delete(id);return null;}return data;}catch{return null;}}
function verifySsoTicket(ticket){try{const i=String(ticket||'').lastIndexOf('.');if(i<1)return null;const payload=ticket.slice(0,i),sig=ticket.slice(i+1),expected=sign(payload);if(sig.length!==expected.length||!crypto.timingSafeEqual(Buffer.from(sig),Buffer.from(expected)))return null;const data=JSON.parse(Buffer.from(payload,'base64url').toString());const host=new URL(PUBLIC_URL).hostname;if(data.aud!==host||!data.exp||data.exp*1000<Date.now()||!data.sub)return null;return data;}catch{return null;}}
function send(res,status,data,headers={}){res.writeHead(status,{'Content-Type':'application/json; charset=utf-8','Cache-Control':'no-store',...headers});res.end(JSON.stringify(data));}
function text(res,status,value,headers={}){res.writeHead(status,{'Content-Type':'text/plain; charset=utf-8','Cache-Control':'no-store',...headers});res.end(value);}
function redirect(res,url,setCookies=[]){res.writeHead(302,{Location:url,'Cache-Control':'no-store',...(setCookies.length?{'Set-Cookie':setCookies}:{})});res.end();}
function readBody(req){return new Promise((resolve,reject)=>{let b='';req.on('data',c=>{b+=c;if(b.length>40000){reject(new Error('Request too large'));req.destroy();}});req.on('end',()=>{try{resolve(JSON.parse(b||'{}'));}catch{reject(new Error('Invalid JSON'));}});req.on('error',reject);});}
function clean(s,max=300){return String(s??'').trim().replace(/[<>]/g,'').slice(0,max);}
function slugify(s){return clean(s,70).toLowerCase().normalize('NFKD').replace(/[\u0300-\u036f]/g,'').replace(/[^a-z0-9]+/g,'-').replace(/^-|-$/g,'')||'gluecksrad';}
function adminGuild(g){return g.owner===true||(BigInt(g.permissions||'0')&8n)===8n;}
async function discord(p,options={}){const r=await fetch('https://discord.com/api/v10'+p,{...options,headers:{...(options.headers||{}),Authorization:options.bot?'Bot '+BOT_TOKEN:options.headers?.Authorization||''}});const body=await r.text();let data={};try{data=body?JSON.parse(body):{};}catch{}if(!r.ok)throw new Error(data.message||'Discord API error '+r.status);return data;}
function requireMember(req,res,guildId){const s=session(req);if(!s){send(res,401,{error:'Bitte zuerst mit Discord anmelden.'});return null;}const g=s.guilds.find(x=>x.id===guildId);if(!g){send(res,403,{error:'Du musst Mitglied des ausgewählten Discord-Servers sein.'});return null;}return {s,g};}
function requireAdmin(req,res,guildId){const auth=requireMember(req,res,guildId);if(!auth)return null;if(!adminGuild(auth.g)){send(res,403,{error:'Zum Veröffentlichen und Drehen benötigst du Administratorrechte auf diesem Discord-Server.'});return null;}return auth;}
async function botInGuild(id){try{await discord('/guilds/'+id,{bot:true});return true;}catch{return false;}}
function inviteUrl(guildId){return 'https://discord.com/oauth2/authorize?client_id='+encodeURIComponent(CLIENT_ID)+'&scope=bot%20applications.commands&permissions=8&guild_id='+encodeURIComponent(guildId)+'&disable_guild_select=true';}
function publicWheel(w){return {id:w.id,slug:w.slug,title:w.title,prize:w.prize,description:w.description,endsAt:w.endsAt,winnersCount:w.winnersCount||1,guildId:w.guildId,guildName:w.guildName,entries:(w.entries||[]).map(e=>({id:e.id,text:e.text})),status:w.status,result:w.result?{entryId:w.result.entryId,text:w.result.text,index:w.result.index,winners:w.result.winners||[{entryId:w.result.entryId,text:w.result.text}],drawnAt:w.result.drawnAt,method:w.result.method}:null,createdAt:w.createdAt,publishedAt:w.publishedAt||null,channelId:w.channelId||null,announcementMessageId:w.announcementMessageId||null};}
function findWheel(id){return store.wheels.find(w=>w.id===id||w.slug===id);}
function validInternal(req){const supplied=String(req.headers['x-ironwolf-internal-key']||'');if(!SESSION_SECRET||supplied.length!==SESSION_SECRET.length)return false;return crypto.timingSafeEqual(Buffer.from(supplied),Buffer.from(SESSION_SECRET));}
async function performSpin(w,actorId){if(w.status==='spun')throw new Error('Das Rad wurde bereits gedreht.');if(!Array.isArray(w.entries)||!w.entries.length)throw new Error('Füge zuerst mindestens einen Eintrag hinzu.');if(!w.publishedAt)throw new Error('Veröffentliche das Gewinnspiel zuerst in Discord.');const pool=[...w.entries],count=Math.max(1,Math.min(Number(w.winnersCount)||1,pool.length)),winners=[];for(let i=0;i<count;i++){const j=i+crypto.randomInt(pool.length-i);[pool[i],pool[j]]=[pool[j],pool[i]];winners.push({entryId:pool[i].id,text:pool[i].text,discordId:pool[i].discordId||null,index:w.entries.findIndex(e=>e.id===pool[i].id)});}const winner=winners[0],entryCount=w.entries.length,winningIds=new Set(winners.map(x=>x.entryId));w.status='spun';w.result={entryId:winner.entryId,text:winner.text,index:winner.index,winners,actorId:String(actorId||''),drawnAt:new Date().toISOString(),method:'crypto.randomInt'};w.entries=w.entries.filter(e=>!winningIds.has(e.id));store.draws.push({wheelId:w.id,guildId:w.guildId,entryCount,result:w.result,removedWinnerIds:[...winningIds]});save();if(w.channelId){try{const winnerText=winners.map((x,i)=>'**'+(i+1)+'. Gewinner**\n🏆 '+(x.discordId?'<@'+x.discordId+'>':'')+' '+x.text).join('\n\n');const winnerIds=winners.map(x=>x.discordId).filter(Boolean);await discord('/channels/'+w.channelId+'/messages',{bot:true,method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({content:winnerIds.length?'🎉 Herzlichen Glückwunsch '+winnerIds.map(id=>'<@'+id+'>').join(' ')+'! Ihr habt gewonnen!':null,allowed_mentions:{users:winnerIds},embeds:[{color:0xD6A84F,author:{name:'IRONWOLF STUDIOS · GEWINNSPIEL'},title:'🏆 Die Gewinner stehen fest!',description:'Die Teilnahme ist beendet und die Gewinner wurden fair ausgelost.\n\n'+winnerText,fields:[{name:'🎁 Gewinn',value:w.prize,inline:true},{name:'👥 Gewinner',value:String(winners.length),inline:true},{name:'🎡 Glücksrad',value:'[Ergebnis ansehen]('+PUBLIC_URL+'/w/'+w.slug+')',inline:false}],footer:{text:'IronWolf · Fair ausgelost und protokolliert'},timestamp:new Date().toISOString()}]})});}catch(e){console.error('[WHEEL] Winner announcement failed:',e.message);}}return w.result;}

const giveawayJobs = new Set();
async function processGiveaways(){
  const now=Date.now();
  for(const w of store.wheels){
    if(!w.publishedAt||w.status!=='active'||!w.endsAt||giveawayJobs.has(w.id))continue;
    const end=Date.parse(w.endsAt);
    if(!Number.isFinite(end))continue;
    if(!w.reminderSentAt && end>now && end-now<=5*60*1000){
      giveawayJobs.add(w.id);
      try{
        if(w.channelId){
          const ts=Math.floor(end/1000);
          await discord('/channels/'+w.channelId+'/messages',{bot:true,method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({
            embeds:[{color:0xE5A33B,author:{name:'IRONWOLF STUDIOS · LETZTE CHANCE'},title:'⏰ Noch 5 Minuten!',description:'Das Gewinnspiel **'+w.title+'** endet in **5 Minuten**! Du kannst noch teilnehmen – klicke auf den Button in der ursprünglichen Gewinnspiel-Nachricht.',fields:[{name:'🎁 Gewinn',value:w.prize,inline:true},{name:'🏆 Gewinner',value:String(w.winnersCount||1),inline:true},{name:'⏳ Ende',value:'<t:'+ts+':R>',inline:false}],footer:{text:'IronWolf Glücksrad · Viel Glück!'} }],
            allowed_mentions:{parse:[]}
          })});
        }
        w.reminderSentAt=new Date().toISOString();save();
        console.log('[GIVEAWAY] Five-minute reminder sent for '+w.id);
      }catch(e){console.error('[GIVEAWAY] Reminder failed for '+w.id+':',e.message);}
      finally{giveawayJobs.delete(w.id);}
    }
    if(end<=now){
      giveawayJobs.add(w.id);
      try{
        if(!Array.isArray(w.entries)||!w.entries.length){
          w.status='ended';w.endedAt=new Date().toISOString();save();
          if(w.channelId)await discord('/channels/'+w.channelId+'/messages',{bot:true,method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({embeds:[{color:0x777777,title:'🎟️ Gewinnspiel beendet',description:'**'+w.title+'** ist beendet. Leider gab es keine Teilnahmen, daher konnte kein Gewinner ausgelost werden.',fields:[{name:'🎁 Gewinn',value:w.prize,inline:true}],footer:{text:'IronWolf Glücksrad'} }]})});
        }else{
          await performSpin(w,'automatic');
        }
        if(w.announcementMessageId&&w.channelId){
          try{await discord('/channels/'+w.channelId+'/messages/'+w.announcementMessageId,{bot:true,method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify({components:[],allowed_mentions:{parse:[]}})});}catch(e){console.error('[GIVEAWAY] Could not close participation button:',e.message);}
        }
        console.log('[GIVEAWAY] Automatically closed and processed '+w.id);
      }catch(e){console.error('[GIVEAWAY] Automatic draw failed for '+w.id+':',e.message);}
      finally{giveawayJobs.delete(w.id);}
    }
  }
}
setInterval(()=>{processGiveaways().catch(e=>console.error('[GIVEAWAY] Scheduler error:',e.message));},15000);

async function route(req,res){
 const url=new URL(req.url,'http://localhost'),p=url.pathname;
 if(req.method==='GET'&&p==='/healthz')return send(res,200,{ok:true});
 if(req.method==='GET'&&p==='/api/me'){const s=session(req);return send(res,200,{user:s?.user||null});}
 if(req.method==='GET'&&p==='/api/servers'){const s=session(req);if(!s)return send(res,401,{error:'Bitte mit Discord anmelden.'});const rows=await Promise.all(s.guilds.map(async g=>{const isAdmin=adminGuild(g),botInstalled=isAdmin?await botInGuild(g.id):false;return {id:g.id,name:g.name,icon:g.icon,isAdmin,botInstalled,inviteUrl:isAdmin&&!botInstalled?inviteUrl(g.id):null}}));return send(res,200,{servers:rows});}
 if(req.method==='GET'&&p==='/api/channels'){const id=url.searchParams.get('guild')||'';const auth=requireAdmin(req,res,id);if(!auth)return;if(!await botInGuild(id))return send(res,409,{error:'Der IronWolf-Bot fehlt auf diesem Server.',inviteUrl:inviteUrl(id)});const channels=await discord('/guilds/'+id+'/channels',{bot:true});return send(res,200,{channels:channels.filter(c=>[0,5].includes(c.type)).map(c=>({id:c.id,name:c.name,type:c.type}))});}
 if(req.method==='GET'&&p==='/api/wheels'){return send(res,200,{wheels:store.wheels.slice().sort((a,b)=>Date.parse(b.createdAt)-Date.parse(a.createdAt)).map(publicWheel)});}
 if(req.method==='POST'&&p==='/api/wheels'){const b=await readBody(req),guildId=clean(b.guildId,30),auth=requireAdmin(req,res,guildId);if(!auth)return;if(!await botInGuild(guildId))return send(res,409,{error:'Der IronWolf-Bot muss zuerst auf diesem Server sein.',inviteUrl:inviteUrl(guildId)});const title=clean(b.title,90),prize=clean(b.prize,160),description=clean(b.description,1000),endsAt=new Date(b.endsAt),winnersCount=Math.max(1,Math.min(20,Math.floor(Number(b.winnersCount)||1)));if(!title||!prize||!Number.isFinite(endsAt.getTime())||endsAt<=new Date())return send(res,400,{error:'Bitte Titel, Gewinn und einen zukünftigen Endzeitpunkt angeben.'});const w={id:crypto.randomUUID(),slug:slugify(title)+'-'+crypto.randomBytes(3).toString('hex'),title,prize,description,endsAt:endsAt.toISOString(),winnersCount,guildId,guildName:auth.g.name,createdBy:auth.s.user.id,createdAt:new Date().toISOString(),status:'active',entries:[],channelId:null,announcementMessageId:null,publishedAt:null,result:null};store.wheels.push(w);save();return send(res,201,{wheel:publicWheel(w)});}
 if(req.method==='GET'&&p.startsWith('/api/wheels/')){const id=p.split('/')[3],w=findWheel(id);if(!w)return send(res,404,{error:'Glücksrad nicht gefunden.'});return send(res,200,{wheel:publicWheel(w)});}
 const entryMatch=p.match(/^\/api\/wheels\/([^/]+)\/entries$/);
 if(entryMatch&&req.method==='POST'){const w=findWheel(entryMatch[1]);if(!w)return send(res,404,{error:'Glücksrad nicht gefunden.'});const auth=requireMember(req,res,w.guildId);if(!auth)return;if(w.status==='spun')return send(res,409,{error:'Die Ziehung ist bereits abgeschlossen.'});const b=await readBody(req),value=clean(b.text,90);if(!value)return send(res,400,{error:'Bitte einen Namen oder Eintrag eingeben.'});if(w.entries.length>=100)return send(res,409,{error:'Maximal 100 Einträge pro Glücksrad.'});const entry={id:crypto.randomUUID(),text:value,addedBy:auth.s.user.id,addedAt:new Date().toISOString()};w.entries.push(entry);save();return send(res,201,{wheel:publicWheel(w)});}
 if(entryMatch&&req.method==='DELETE'){const w=findWheel(entryMatch[1]);if(!w)return send(res,404,{error:'Glücksrad nicht gefunden.'});const auth=requireMember(req,res,w.guildId);if(!auth)return;if(w.status==='spun')return send(res,409,{error:'Die Ziehung ist bereits abgeschlossen.'});const b=await readBody(req),target=w.entries.find(e=>e.id===String(b.entryId));if(target&&target.addedBy!==auth.s.user.id&&!adminGuild(auth.g))return send(res,403,{error:'Du kannst nur eigene Einträge entfernen.'});w.entries=w.entries.filter(e=>e.id!==String(b.entryId));save();return send(res,200,{wheel:publicWheel(w)});}
 const publishMatch=p.match(/^\/api\/wheels\/([^/]+)\/publish$/);
 if(publishMatch&&req.method==='POST'){const w=findWheel(publishMatch[1]);if(!w)return send(res,404,{error:'Glücksrad nicht gefunden.'});const auth=requireAdmin(req,res,w.guildId);if(!auth)return;const b=await readBody(req),channelId=clean(b.channelId,30);let ch;try{ch=await discord('/channels/'+channelId,{bot:true});}catch{return send(res,400,{error:'Der ausgewählte Kanal ist für den Bot nicht erreichbar.'});}if(ch.guild_id!==w.guildId||![0,5].includes(ch.type))return send(res,400,{error:'Der Kanal gehört nicht zum ausgewählten Server.'});w.channelId=channelId;const link=PUBLIC_URL+'/w/'+w.slug;try{const msg=await discord('/channels/'+channelId+'/messages',{bot:true,method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({embeds:[{color:0xD6A84F,author:{name:'IRONWOLF STUDIOS · COMMUNITY GIVEAWAY'},title:'🎁 '+w.title,url:link,description:(w.description?w.description+'\n\n':'')+'Klicke direkt hier auf **🎟️ Teilnehmen**. Der Bot trägt deinen Discord-Account automatisch ein – du musst keinen Namen auf der Website eingeben.\n\nNach Teilnahmeschluss kann der veranstaltende Server-Administrator die Ziehung starten.',fields:[{name:'🎁 Zu gewinnen',value:w.prize,inline:true},{name:'🏆 Gewinner',value:String(w.winnersCount||1),inline:true},{name:'⏳ Teilnahmeschluss',value:'<t:'+Math.floor(Date.parse(w.endsAt)/1000)+':F>\n<t:'+Math.floor(Date.parse(w.endsAt)/1000)+':R>',inline:false},{name:'🎟️ Bereits eingetragen',value:String(w.entries.length),inline:true}],footer:{text:'IronWolf Glücksrad · '+w.guildName+' · Viel Glück!'},timestamp:new Date().toISOString()}],components:[{type:1,components:[{type:2,style:3,label:'🎟️ Teilnehmen',custom_id:'iwgive:join:'+w.id}]}]})});w.announcementMessageId=msg.id;w.publishedAt=new Date().toISOString();save();return send(res,200,{ok:true,wheel:publicWheel(w),url:link});}catch(e){return send(res,502,{error:'Discord-Ankündigung fehlgeschlagen: '+e.message});}}
 const spinMatch=p.match(/^\/api\/wheels\/([^/]+)\/spin$/);
 if(spinMatch&&req.method==='POST'){const w=findWheel(spinMatch[1]);if(!w)return send(res,404,{error:'Glücksrad nicht gefunden.'});const auth=requireAdmin(req,res,w.guildId);if(!auth)return;try{const result=await performSpin(w,auth.s.user.id);return send(res,200,{wheel:publicWheel(w),result});}catch(e){return send(res,409,{error:e.message});}}
 if(req.method==='POST'&&p==='/api/discord/join'){if(!validInternal(req))return send(res,403,{error:'Interne Authentifizierung fehlgeschlagen.'});const b=await readBody(req),w=findWheel(String(b.wheelId||'')),guildId=String(b.guildId||''),userId=String(b.userId||'');if(!w||w.guildId!==guildId)return send(res,404,{error:'Dieses Gewinnspiel wurde nicht gefunden.'});if(w.status!=='active'||!w.publishedAt)return send(res,409,{error:'Die Teilnahme ist bereits geschlossen.'});if(Date.now()>=Date.parse(w.endsAt))return send(res,409,{error:'Die Teilnahmefrist ist abgelaufen.'});if(!userId||!/^\d{15,22}$/.test(userId))return send(res,400,{error:'Discord-Konto konnte nicht erkannt werden.'});if(w.entries.some(e=>e.discordId===userId))return send(res,409,{error:'Du bist bereits bei diesem Gewinnspiel eingetragen.'});if(w.entries.length>=5000)return send(res,409,{error:'Die maximale Teilnehmerzahl wurde erreicht.'});const username=clean(b.username||b.globalName||'Discord-Mitglied',90);const entry={id:crypto.randomUUID(),text:username,discordId:userId,addedBy:userId,addedAt:new Date().toISOString()};w.entries.push(entry);save();if(w.announcementMessageId&&w.channelId){try{const ts=Math.floor(Date.parse(w.endsAt)/1000);await discord('/channels/'+w.channelId+'/messages/'+w.announcementMessageId,{bot:true,method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify({embeds:[{color:0xD6A84F,author:{name:'IRONWOLF STUDIOS · COMMUNITY GIVEAWAY'},title:'🎁 '+w.title,description:(w.description?w.description+'\n\n':'')+'Klicke auf **🎟️ Teilnehmen**, damit dein Discord-Account automatisch eingetragen wird.\n\nDie Ziehung startet nach Teilnahmeschluss durch den Veranstalter.',fields:[{name:'🎁 Zu gewinnen',value:w.prize,inline:true},{name:'🏆 Gewinner',value:String(w.winnersCount||1),inline:true},{name:'⏳ Teilnahmeschluss',value:'<t:'+ts+':F>\n<t:'+ts+':R>',inline:false},{name:'🎟️ Teilnehmer',value:String(w.entries.length),inline:true}],footer:{text:'IronWolf Glücksrad · '+w.guildName+' · Viel Glück!'},timestamp:new Date(w.publishedAt).toISOString()}],components:[{type:1,components:[{type:2,style:3,label:'🎟️ Teilnehmen',custom_id:'iwgive:join:'+w.id}]}]})});}catch(e){console.error('[WHEEL] Giveaway message refresh failed:',e.message);}}return send(res,201,{ok:true,wheel:publicWheel(w)});}
 if(req.method==='POST'&&p==='/api/discord/spin'){if(!validInternal(req))return send(res,403,{error:'Interne Authentifizierung fehlgeschlagen.'});const b=await readBody(req),guildId=String(b.guildId||''),wheelId=String(b.wheelId||'');const w=wheelId?findWheel(wheelId):store.wheels.filter(x=>x.guildId===guildId&&x.status==='active'&&x.publishedAt).sort((a,b)=>Date.parse(b.createdAt)-Date.parse(a.createdAt))[0];if(!w||w.guildId!==guildId)return send(res,404,{error:'Kein aktives veröffentlichtes Glücksrad für diesen Server gefunden.'});try{const result=await performSpin(w,b.userId);return send(res,200,{wheel:publicWheel(w),result});}catch(e){return send(res,409,{error:e.message});}}
 return send(res,404,{error:'Not found'});
}
const server=http.createServer(async(req,res)=>{
 try{
  const url=new URL(req.url,'http://localhost');
  if(req.method==='GET'&&url.pathname==='/healthz')return send(res,200,{ok:true});
  if(req.method==='GET'&&url.pathname==='/auth/login'){if(!CLIENT_ID||!CLIENT_SECRET||!PUBLIC_URL||!SESSION_SECRET)return text(res,503,'Discord-Anmeldung ist nicht vollständig konfiguriert. Bitte CLIENT_ID, CLIENT_SECRET, PUBLIC_URL und IW_SESSION_SECRET in Railway prüfen.');const next=url.searchParams.get('next')||'/',safeNext=next.startsWith('/')&&!next.startsWith('//')?next:'/';const state=crypto.randomBytes(24).toString('hex');const redirectUri=PUBLIC_URL+'/auth/callback';const authorize='https://discord.com/oauth2/authorize?'+new URLSearchParams({client_id:CLIENT_ID,response_type:'code',redirect_uri:redirectUri,scope:'identify guilds',state,prompt:'consent'}).toString();return redirect(res,authorize,[cookie('iw_giveaway_state',state,600),cookie('iw_giveaway_next',b64(safeNext),600)]);}
  if(req.method==='GET'&&url.pathname==='/auth/sso-callback'){const c=cookies(req),ticket=verifySsoTicket(url.searchParams.get('ticket'));if(!ticket)return text(res,400,'IronWolf-Anmeldung ungültig oder abgelaufen.');const guilds=Array.isArray(ticket.guilds)?ticket.guilds.map(g=>({id:String(g.id),name:String(g.name||'Discord server'),icon:g.icon||null,owner:!!g.owner,permissions:String(g.permissions||'0')})):[];const sessionCookie=setSession({id:String(ticket.sub),username:String(ticket.username||'Discord user'),avatar:null},guilds);let next='/';try{const decoded=Buffer.from(c.iw_giveaway_next||'','base64url').toString();if(decoded.startsWith('/')&&!decoded.startsWith('//'))next=decoded;}catch{}return redirect(res,next,[sessionCookie,cookie('iw_giveaway_next','',0)]);}if(req.method==='GET'&&url.pathname==='/auth/callback'){const c=cookies(req),state=url.searchParams.get('state'),code=url.searchParams.get('code');if(!code||!state||state!==c.iw_giveaway_state)return text(res,400,'Ungültige OAuth-Anfrage.');const tokenRes=await fetch('https://discord.com/api/oauth2/token',{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded'},body:new URLSearchParams({client_id:CLIENT_ID,client_secret:CLIENT_SECRET,grant_type:'authorization_code',code,redirect_uri:PUBLIC_URL+'/auth/callback'})});const token=await tokenRes.json();if(!token.access_token)return text(res,502,'Discord-Anmeldung fehlgeschlagen.');const headers={Authorization:'Bearer '+token.access_token};const [user,guilds]=await Promise.all([fetch('https://discord.com/api/v10/users/@me',{headers}).then(r=>r.json()),fetch('https://discord.com/api/v10/users/@me/guilds',{headers}).then(r=>r.json())]);const sessionCookie=setSession({id:user.id,username:user.global_name||user.username,avatar:user.avatar},Array.isArray(guilds)?guilds.map(g=>({id:g.id,name:g.name,icon:g.icon,owner:g.owner,permissions:g.permissions})):[]);let next='/';try{const decoded=Buffer.from(c.iw_giveaway_next||'','base64url').toString();if(decoded.startsWith('/')&&!decoded.startsWith('//'))next=decoded;}catch{}return redirect(res,next,[sessionCookie,cookie('iw_giveaway_state','',0),cookie('iw_giveaway_next','',0)]);}
  if(req.method==='GET'&&url.pathname==='/auth/logout'){const token=cookies(req).iw_giveaway_session||'',i=token.lastIndexOf('.');if(i>0)sessions.delete(token.slice(0,i));return redirect(res,'/?mode=discord',[cookie('iw_giveaway_session','',0)]);}
  if(url.pathname.startsWith('/api/')){if(!SESSION_SECRET)return send(res,503,{error:'Session-Signatur ist nicht konfiguriert.'});return await route(req,res);}
  if(req.method==='GET'&&url.pathname.startsWith('/w/')){const slug=url.pathname.slice(3),w=findWheel(slug);if(!w)return text(res,404,'Glücksrad nicht gefunden.');const html=fs.readFileSync(path.join(STATIC_DIR,'index.html'),'utf8').replace('<!-- WHEEL_BOOTSTRAP -->','<script>window.IRONWOLF_WHEEL_SLUG='+JSON.stringify(slug)+'</script>');res.writeHead(200,{'Content-Type':'text/html; charset=utf-8','Cache-Control':'no-store'});return res.end(html);}
  if(req.method==='GET'){const rel=url.pathname==='/'?'index.html':decodeURIComponent(url.pathname.slice(1)),target=path.resolve(STATIC_DIR,rel);if(!target.startsWith(STATIC_DIR+path.sep)&&target!==path.join(STATIC_DIR,'index.html'))return text(res,403,'Forbidden');try{const data=fs.readFileSync(target);res.writeHead(200,{'Content-Type':MIME[path.extname(target)]||'application/octet-stream','Cache-Control':target.endsWith('.html')?'no-store':'public, max-age=3600'});return res.end(data);}catch{return text(res,404,'Not found');}}
  return text(res,405,'Method not allowed');
 }catch(e){console.error('[WHEEL]',e);if(!res.headersSent)send(res,500,{error:'Interner Fehler. Bitte später erneut versuchen.'});}
});
server.listen(PORT,'0.0.0.0',()=>console.log('IronWolf Glücksrad listening on '+PORT));

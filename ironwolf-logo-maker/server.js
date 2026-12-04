const http = require("http");
const fs = require("fs");
const path = require("path");
const crypto = require("crypto");
const root = path.join(__dirname, "public");
const PORT = process.env.PORT || 3000;
const BASE_URL = process.env.PUBLIC_URL || "https://ironwolf-logo-maker-production.up.railway.app";
const CLIENT_ID = process.env.DISCORD_CLIENT_ID || "";
const CLIENT_SECRET = process.env.DISCORD_CLIENT_SECRET || "";
const BOT_TOKEN = process.env.DISCORD_TOKEN || "";
const SESSION_SECRET = process.env.IW_SESSION_SECRET || process.env.DASHBOARD_SECRET_KEY || crypto.randomBytes(32).toString("hex");
const REDIRECT_URI = BASE_URL + "/auth/callback";
const sessions = new Map();
const oauthStates = new Map();
const types = {".html":"text/html; charset=utf-8",".css":"text/css; charset=utf-8",".js":"text/javascript; charset=utf-8",".svg":"image/svg+xml",".png":"image/png",".ico":"image/x-icon"};
const send=(res,status,body,headers={})=>{res.writeHead(status,{"content-type":"text/plain; charset=utf-8","cache-control":"no-store",...headers});res.end(body)};
const json=(res,status,obj)=>send(res,status,JSON.stringify(obj),{"content-type":"application/json; charset=utf-8"});
const cookie=(res,name,value,maxAge)=>res.setHeader("Set-Cookie",name+"="+value+"; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age="+maxAge);
const parseCookies=req=>Object.fromEntries((req.headers.cookie||"").split(";").map(v=>v.trim()).filter(Boolean).map(v=>{const i=v.indexOf("=");return [v.slice(0,i),v.slice(i+1)]}));
const sign=value=>crypto.createHmac("sha256",SESSION_SECRET).update(value).digest("hex");
function getSession(req){const raw=parseCookies(req).iw_logo_session||"";const dot=raw.lastIndexOf(".");if(dot<1)return null;const id=raw.slice(0,dot),sig=raw.slice(dot+1);if(!/^[a-f0-9]{64}$/.test(id)||!/^[a-f0-9]{64}$/.test(sig)||!crypto.timingSafeEqual(Buffer.from(sig),Buffer.from(sign(id))))return null;const s=sessions.get(id);if(!s||s.expires<Date.now()){sessions.delete(id);return null}return {id,...s}}
function requireSession(req,res){const s=getSession(req);if(!s){json(res,401,{error:"Bitte zuerst mit Discord anmelden."});return null}return s}
async function discord(pathname,options={}){const r=await fetch("https://discord.com/api/v10"+pathname,options);const body=await r.json().catch(()=>({}));if(!r.ok)throw new Error(body.message||("Discord API "+r.status));return body}
function redirect(res,url){res.writeHead(302,{Location:url,"cache-control":"no-store"});res.end()}
async function handle(req,res){
 const url=new URL(req.url,BASE_URL),pathname=url.pathname;
 if(pathname==="/healthz")return send(res,200,"ok");
 if(pathname==="/auth/login"){
  if(!CLIENT_ID||!CLIENT_SECRET)return send(res,503,"Discord OAuth ist noch nicht konfiguriert. Bitte Discord Client ID und Secret in Railway hinterlegen.");
  const state=crypto.randomBytes(24).toString("hex");oauthStates.set(state,Date.now()+10*60*1000);cookie(res,"iw_logo_oauth",state,600);
  const params=new URLSearchParams({client_id:CLIENT_ID,redirect_uri:REDIRECT_URI,response_type:"code",scope:"identify guilds",state,prompt:"consent"});
  return redirect(res,"https://discord.com/oauth2/authorize?"+params.toString());
 }
 if(pathname==="/auth/callback"){
  const state=url.searchParams.get("state"),expires=oauthStates.get(state);oauthStates.delete(state);
  if(!state||!expires||expires<Date.now())return send(res,400,"Discord-Anmeldung abgelaufen. Bitte erneut versuchen.");
  if(url.searchParams.has("error"))return redirect(res,"/?login=cancelled");
  try{
   const tokenResponse=await fetch("https://discord.com/api/v10/oauth2/token",{method:"POST",headers:{"Content-Type":"application/x-www-form-urlencoded"},body:new URLSearchParams({client_id:CLIENT_ID,client_secret:CLIENT_SECRET,grant_type:"authorization_code",code:url.searchParams.get("code")||"",redirect_uri:REDIRECT_URI})});
   const token=await tokenResponse.json();if(!tokenResponse.ok)throw new Error(token.error_description||"OAuth token konnte nicht abgerufen werden");
   const headers={Authorization:"Bearer "+token.access_token};
   const [user,guilds]=await Promise.all([discord("/users/@me",{headers}),discord("/users/@me/guilds",{headers})]);
   const id=crypto.randomBytes(32).toString("hex");sessions.set(id,{user:{id:user.id,username:user.username,global_name:user.global_name||user.username,avatar:user.avatar},guilds:guilds.filter(g=>g.owner||((BigInt(g.permissions||"0")&8n)===8n)).map(g=>({id:g.id,name:g.name,icon:g.icon,owner:!!g.owner})),selectedGuild:null,expires:Date.now()+7*24*60*60*1000});
   cookie(res,"iw_logo_session",id+"."+sign(id),7*24*60*60);return redirect(res,"/");
  }catch(e){console.error("[AUTH] callback:",e.message);return send(res,502,"Discord-Anmeldung fehlgeschlagen. Bitte später erneut versuchen.");}
 }
 if(pathname==="/auth/logout"){const s=getSession(req);if(s)sessions.delete(s.id);cookie(res,"iw_logo_session","",0);return redirect(res,"/");}
 if(pathname==="/api/me"){const s=getSession(req);return json(res,200,{authenticated:!!s,user:s?.user||null,selectedGuild:s?.selectedGuild||null,serverAccess:!!s?.selectedGuild});}
 if(pathname==="/api/servers"){
  const s=requireSession(req,res);if(!s)return;
  const list=await Promise.all(s.guilds.map(async g=>{let botInstalled=false;if(BOT_TOKEN){try{await discord("/guilds/"+g.id,{headers:{Authorization:"Bot "+BOT_TOKEN}});botInstalled=true}catch{botInstalled=false}}return {...g,botInstalled}}));
  return json(res,200,{servers:list});
 }
 if(pathname==="/api/select-server"&&req.method==="POST"){
  const s=requireSession(req,res);if(!s)return;
  let body="";for await(const chunk of req)body+=chunk;
  let data;try{data=JSON.parse(body)}catch{return json(res,400,{error:"Ungültige Anfrage"})}
  const guild=s.guilds.find(g=>g.id===data.guildId);if(!guild)return json(res,403,{error:"Du bist auf diesem Server nicht als Administrator berechtigt."});
  if(!BOT_TOKEN)return json(res,503,{error:"Bot-Prüfung ist noch nicht konfiguriert."});
  try{await discord("/guilds/"+guild.id,{headers:{Authorization:"Bot "+BOT_TOKEN}})}catch{
   const invite="https://discord.com/oauth2/authorize?"+new URLSearchParams({client_id:CLIENT_ID,scope:"bot applications.commands",permissions:"8",guild_id:guild.id,disable_guild_select:"true"}).toString();
   return json(res,200,{botInstalled:false,invite});
  }
  const current=sessions.get(s.id);current.selectedGuild={id:guild.id,name:guild.name};return json(res,200,{botInstalled:true,selectedGuild:current.selectedGuild});
 }
 if(pathname==="/api/clear-server"&&req.method==="POST"){const s=requireSession(req,res);if(!s)return;sessions.get(s.id).selectedGuild=null;return json(res,200,{ok:true})}
 if(pathname==="/app.js"&&!getSession(req))return send(res,401,"Anmeldung erforderlich");
 let file=(pathname==="/"||pathname==="/index.html")?(getSession(req)?"index.html":"login.html"):decodeURIComponent(pathname).replace(/^\/+/, "");
 const target=path.resolve(root,file);if(!target.startsWith(root+path.sep))return send(res,403,"Forbidden");
 fs.readFile(target,(err,data)=>{if(err)return send(res,404,"Not found");res.writeHead(200,{"content-type":types[path.extname(target)]||"application/octet-stream","cache-control":"no-cache"});res.end(data)});
}
http.createServer((req,res)=>{handle(req,res).catch(e=>{console.error("[HTTP]",e);if(!res.headersSent)json(res,500,{error:"Interner Fehler"});else res.end()})}).listen(PORT,"0.0.0.0",()=>console.log("IronWolf Logo Maker listening on "+PORT));

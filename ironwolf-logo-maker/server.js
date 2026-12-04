const http = require("http");
const fs = require("fs");
const path = require("path");
const root = path.join(__dirname, "public");
const types = {".html":"text/html; charset=utf-8",".css":"text/css; charset=utf-8",".js":"text/javascript; charset=utf-8",".svg":"image/svg+xml",".png":"image/png",".ico":"image/x-icon"};
http.createServer((req,res)=>{
  const pathname = new URL(req.url, "http://localhost").pathname;
  if (pathname === "/healthz") { res.writeHead(200,{"content-type":"text/plain"}); return res.end("ok"); }
  let file = pathname === "/" ? "index.html" : decodeURIComponent(pathname).replace(/^\/+/, "");
  const target = path.resolve(root,file);
  if (!target.startsWith(root + path.sep)) { res.writeHead(403); return res.end("Forbidden"); }
  fs.readFile(target,(err,data)=>{
    if(err){res.writeHead(404,{"content-type":"text/plain; charset=utf-8"});return res.end("Not found");}
    res.writeHead(200,{"content-type":types[path.extname(target)]||"application/octet-stream","cache-control":"no-cache"});
    res.end(data);
  });
}).listen(process.env.PORT||3000,"0.0.0.0",()=>console.log("IronWolf Logo Maker listening"));

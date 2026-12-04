const $=id=>document.getElementById(id);
const canvas=$("logoCanvas"),ctx=canvas.getContext("2d");
const state={symbol:"wolf",template:"wolf",text:"IRONWOLF",font:"Impact",fontSize:42,primary:"#f4f4f5",accent:"#e34b35",background:"#17191e",transparent:true,layout:"stack",symbolSize:100,spacing:18,zoom:100};
const symbols={wolf:"🐺",crown:"♛",flame:"♨",star:"✦",shield:"⬟",bolt:"ϟ",skull:"☠",none:""};
function drawWolf(cx,cy,size,color,accent){
 const s=size/100;ctx.save();ctx.translate(cx,cy);ctx.scale(s,s);
 ctx.lineJoin="round";ctx.lineCap="round";
 ctx.beginPath();ctx.moveTo(-47,-38);ctx.lineTo(-24,-28);ctx.lineTo(-12,-44);ctx.lineTo(0,-34);ctx.lineTo(12,-44);ctx.lineTo(24,-28);ctx.lineTo(47,-38);ctx.lineTo(38,4);ctx.quadraticCurveTo(28,36,0,49);ctx.quadraticCurveTo(-28,36,-38,4);ctx.closePath();ctx.fillStyle=color;ctx.fill();
 ctx.beginPath();ctx.moveTo(-30,-20);ctx.lineTo(-17,-8);ctx.lineTo(-6,-14);ctx.lineTo(0,-4);ctx.lineTo(6,-14);ctx.lineTo(17,-8);ctx.lineTo(30,-20);ctx.lineTo(22,12);ctx.lineTo(0,34);ctx.lineTo(-22,12);ctx.closePath();ctx.fillStyle=accent;ctx.fill();
 ctx.beginPath();ctx.moveTo(-20,-8);ctx.lineTo(-7,-3);ctx.lineTo(-12,3);ctx.closePath();ctx.fillStyle="#101114";ctx.fill();
 ctx.beginPath();ctx.moveTo(20,-8);ctx.lineTo(7,-3);ctx.lineTo(12,3);ctx.closePath();ctx.fill();
 ctx.beginPath();ctx.moveTo(-8,14);ctx.lineTo(0,20);ctx.lineTo(8,14);ctx.lineTo(0,28);ctx.closePath();ctx.fillStyle=color;ctx.fill();
 ctx.restore();
}
function drawSymbol(cx,cy,size){
 if(state.symbol==="none")return;
 if(state.symbol==="wolf"){drawWolf(cx,cy,size,state.primary,state.accent);return}
 ctx.save();ctx.textAlign="center";ctx.textBaseline="middle";ctx.font="bold "+size+"px Georgia";ctx.fillStyle=state.primary;ctx.shadowColor=state.accent;ctx.shadowBlur=9;ctx.fillText(symbols[state.symbol]||"",cx,cy);ctx.restore();
}
function render(){
 ctx.clearRect(0,0,canvas.width,canvas.height);
 if(!state.transparent){ctx.fillStyle=state.background;ctx.fillRect(0,0,canvas.width,canvas.height)}
 const hasSymbol=state.symbol!=="none"&&state.layout!=="text",hasText=state.layout!=="symbol"&&state.text.trim();
 const symSize=150*state.symbolSize/100, spacing=Number(state.spacing);
 ctx.textAlign="center";ctx.textBaseline="middle";
 ctx.font="900 "+state.fontSize+"px "+JSON.stringify(state.font);
 const textWidth=hasText?ctx.measureText(state.text).width:0;
 if(state.layout==="inline"&&hasSymbol&&hasText){
   const total=symSize+spacing+Math.min(textWidth,500),start=500-total/2;
   drawSymbol(start+symSize/2,350,symSize*.65);
   ctx.font="900 "+state.fontSize+"px "+JSON.stringify(state.font);ctx.fillStyle=state.primary;ctx.fillText(state.text,start+symSize+spacing+Math.min(textWidth,500)/2,350,500);
 }else if(hasSymbol&&hasText){
   const total=symSize+spacing+state.fontSize*1.35,start=350-total/2;
   drawSymbol(500,start+symSize/2,symSize);
   ctx.font="900 "+state.fontSize+"px "+JSON.stringify(state.font);ctx.fillStyle=state.primary;ctx.fillText(state.text,500,start+symSize+spacing+state.fontSize*.55,820);
 }else if(hasSymbol){drawSymbol(500,350,symSize*1.3)}
 else if(hasText){ctx.font="900 "+state.fontSize+"px "+JSON.stringify(state.font);ctx.fillStyle=state.primary;ctx.fillText(state.text,500,350,850)}
 if(state.template==="badge"){
   ctx.save();ctx.strokeStyle=state.accent;ctx.lineWidth=7;ctx.beginPath();ctx.arc(500,350,250,0,Math.PI*2);ctx.stroke();ctx.restore();
 }
 $("status").textContent="Änderungen live angezeigt";
 $("primaryHex").textContent=state.primary.toUpperCase();$("accentHex").textContent=state.accent.toUpperCase();$("backgroundHex").textContent=state.background.toUpperCase();
}
function update(key,value){state[key]=value;render()}
function setTemplate(name){
 state.template=name;
 if(name==="wolf"){state.symbol="wolf";state.layout="stack"}
 if(name==="monogram"){state.symbol="none";state.text="IW";state.font="Arial";state.layout="text"}
 if(name==="badge"){state.symbol="shield";state.text="YOUR BRAND";state.layout="stack"}
 $("logoText").value=state.text;$("font").value=state.font;$("layout").value=state.layout;
 document.querySelectorAll(".template").forEach(b=>b.classList.toggle("active",b.dataset.template===name));
 document.querySelectorAll(".symbol").forEach(b=>b.classList.toggle("selected",b.dataset.symbol===state.symbol));
 render();
}
document.querySelectorAll(".template").forEach(b=>b.addEventListener("click",()=>setTemplate(b.dataset.template)));
document.querySelectorAll(".symbol").forEach(b=>b.addEventListener("click",()=>{state.symbol=b.dataset.symbol;document.querySelectorAll(".symbol").forEach(x=>x.classList.toggle("selected",x===b));render()}));
$("logoText").addEventListener("input",e=>update("text",e.target.value));
$("font").addEventListener("change",e=>update("font",e.target.value));
$("fontSize").addEventListener("input",e=>update("fontSize",Math.max(18,Math.min(100,Number(e.target.value)||42))));
$("primaryColor").addEventListener("input",e=>update("primary",e.target.value));
$("accentColor").addEventListener("input",e=>update("accent",e.target.value));
$("backgroundColor").addEventListener("input",e=>update("background",e.target.value));
$("transparent").addEventListener("change",e=>update("transparent",e.target.checked));
$("layout").addEventListener("change",e=>update("layout",e.target.value));
$("symbolSize").addEventListener("input",e=>{$("symbolSizeValue").value=e.target.value+"%";update("symbolSize",Number(e.target.value))});
$("spacing").addEventListener("input",e=>{$("spacingValue").value=e.target.value;update("spacing",Number(e.target.value))});
function download(){render();const a=document.createElement("a");a.download="ironwolf-logo.png";a.href=canvas.toDataURL("image/png");a.click();$("status").textContent="PNG wurde exportiert"}
$("download").addEventListener("click",download);$("downloadBottom").addEventListener("click",download);
$("reset").addEventListener("click",()=>{Object.assign(state,{symbol:"wolf",template:"wolf",text:"IRONWOLF",font:"Impact",fontSize:42,primary:"#f4f4f5",accent:"#e34b35",background:"#17191e",transparent:true,layout:"stack",symbolSize:100,spacing:18});$("logoText").value=state.text;$("font").value=state.font;$("fontSize").value=state.fontSize;$("primaryColor").value=state.primary;$("accentColor").value=state.accent;$("backgroundColor").value=state.background;$("transparent").checked=true;$("layout").value=state.layout;$("symbolSize").value=100;$("spacing").value=18;setTemplate("wolf")});
$("zoomIn").addEventListener("click",()=>{state.zoom=Math.min(130,state.zoom+10);canvas.style.width=state.zoom+"%";$("zoomLabel").textContent=state.zoom+"%"});
$("zoomOut").addEventListener("click",()=>{state.zoom=Math.max(60,state.zoom-10);canvas.style.width=state.zoom+"%";$("zoomLabel").textContent=state.zoom+"%"});
$("fullscreen").addEventListener("click",()=>{const el=$("stage");if(!document.fullscreenElement)el.requestFullscreen?.();else document.exitFullscreen?.()});
render();

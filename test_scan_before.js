const mk = (props={}) => Object.assign({
 value:"", checked:false, files:[], disabled:false, hidden:false, textContent:"", children:[], events:{},
 addEventListener(name,cb){this.events[name]=cb;}, focus(){this.focused=true;},
 click(){return this.onclick?.({target:this});}, append(...c){this.children.push(...c);}, replaceChildren(...c){this.children=c;}
}, props);
const fields = Object.fromEntries(["manual","barcode","front","back","title","media_type","creator","narrator","year","season","runtime","first_disc","disc_count"].map(k=>[k,mk()]));
fields.media_type.value="movie"; fields.disc_count.value="1";
const formFixture=mk({elements:{namedItem:key=>fields[key]}});
const els={barcode:fields.barcode};
const document=mk({querySelector(){return formFixture;},getElementById(id){return els[id] ||= mk();},
 createElement(tag){return mk({tag});}, createTextNode(textContent){return mk({textContent});}});
const calls=[], googles=[], timers=[];
const window=mk({open(...args){googles.push(args);},dispatchEvent(e){this.events[e.type]?.(e);},confirm(){return true;}});
const Event=function(type){this.type=type;};
let stoppedCamera=false;
const BarcodeDetector=class {
 static async getSupportedFormats(){ return ["ean_8"]; }
 async detect(){ return [{rawValue:"11223344"}]; }
};
window.BarcodeDetector=BarcodeDetector;
const navigator={mediaDevices:{async getUserMedia(){return {getTracks(){return [{stop(){stoppedCamera=true;}}];}};}}};
document.getElementById("preview").play=async()=>{};

const CustomEvent=function(type,{detail}){this.type=type;this.detail=detail;};
const setInterval=()=>{};
const setTimeout=fn=>(timers.push(fn),timers.length-1);
const clearTimeout=id=>{if(id!=null)timers[id]=null;};
// jsc is not a browser. Provide only the URL behavior under test.
const URL=function(base){let query="";this.searchParams={set:(k,v)=>{query=encodeURIComponent(k)+"="+encodeURIComponent(v);}};Object.defineProperty(this,"href",{get:()=>base+(query?"?"+query:"")});};
const fetch=async(url,options)=>{
 calls.push({url,options});
 let result;
 if(url==="/api/status"){
  result={drives:[{name:"A",control_port:"/dev/disk/by-path/port-a",exists:true,media:{tray:"open",present:false}}],
    armed:null};
 }else if(url.startsWith("/api/barcode/")){
  result=[{title:"Hello & Goodbye? #+",source:"Saved",media_type:"audiobook",creator:"Author",
     narrator:"Reader",year:2002,release_date:"2002-03-04",confidence:96,first_disc:4,disc_count:2}];
 }else if(url.endsWith("/preview")) result={staging:"/tmp/preview",library:"/lib/preview"};
 else result={armed:true};
 return {ok:true,json:async()=>result};
};

const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(require('node:path').join(__dirname,'../static/mice/visual-preview.js'),'utf8');
function setup(initial, saved = true) {
  const events = {}, fileEvents = {}, pageEvents = {}, pictures = [];
  const crop = {value:initial};
  const status = {}, reset = {}, preview = {};
  const ctx = {drawImage(){},strokeRect(){},fillRect(){}};
  const canvas = {getContext:()=>ctx, getBoundingClientRect:()=>({left:0,top:0}),
    clientLeft:0,clientTop:0,clientWidth:100,clientHeight:100,setPointerCapture(){}};
  const file = {files:[],addEventListener:(k,fn)=>fileEvents[k]=fn};
  const page = {value:1,addEventListener:(k,fn)=>pageEvents[k]=fn};
  const form = {elements:{crop,file,page,csrfmiddlewaretoken:{value:'token'}}};
  const panel = {dataset:{visualPreviewUrl:'/preview',...(saved?{visualSourceUrl:'/image?source=1'}:{})},
    isConnected:true,closest:()=>form,querySelector:s=>({canvas,'[data-visual-status]':status,'[data-visual-reset]':reset,'[data-visual-preview]':preview}[s])};
  const document = {querySelectorAll:s=>s==='#visual-search-form'?[]:[panel],addEventListener:(k,fn)=>events[k]=fn};
  class Image { constructor(){this.naturalWidth=1000;this.naturalHeight=1000;pictures.push(this);} }
  class FormData {append(){}}
  vm.runInNewContext(source,{document,Image,FormData,fetch:async()=>({ok:true,json:async()=>({image:'test'})})});
  events.DOMContentLoaded();
  return {crop,canvas,status,reset,preview,file,fileEvents,pageEvents,pictures};
}
const point = (x,y)=>({clientX:x,clientY:y,button:0,pointerId:1});
test('saved crop is restored, redraw replaces it and whole-page reset clears it',()=>{
  const s=setup('[0.1,0.2,0.8,0.9]');
  assert.equal(s.pictures[0].src,'/image?source=1');
  s.pictures[0].onload();
  assert.equal(s.crop.value,'[0.1,0.2,0.8,0.9]');
  s.canvas.onpointerdown(point(90,80));
  s.canvas.onpointermove(point(10,20));
  s.canvas.onpointerup(point(10,20));
  assert.equal(s.crop.value,'[0.1,0.2,0.9,0.8]');
  s.reset.onclick();
  assert.equal(s.crop.value,'');
});
test('cancelled or tiny gesture preserves saved selection',()=>{
  const s=setup('[0.1,0.2,0.8,0.9]');
  s.pictures[0].onload();
  s.canvas.onpointerdown(point(20,20)); s.canvas.onpointermove(point(80,80));
  s.canvas.onpointercancel();
  assert.equal(s.crop.value,'[0.1,0.2,0.8,0.9]');
  s.canvas.onpointerdown(point(30,40)); s.canvas.onpointerup(point(30,40));
  assert.equal(s.crop.value,'[0.1,0.2,0.8,0.9]');
});
test('replacement clears selection; returning to saved source restores baseline',async()=>{
  const s=setup('[0.1,0.2,0.8,0.9]');
  s.file.files=[{}]; s.fileEvents.change(); assert.equal(s.crop.value,'');
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(s.pictures[1].src,'data:image/jpeg;base64,test');
  s.file.files=[]; s.fileEvents.change();
  s.pictures[1].onload(); s.pictures[2].onload();
  assert.equal(s.crop.value,'[0.1,0.2,0.8,0.9]');
});
test('legacy source is not falsely displayed as full page',()=>{
  const s=setup('',false);
  assert.equal(s.pictures.length,0);
});

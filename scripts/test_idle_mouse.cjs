/* Run the real animation on a deterministic clock with a recording canvas. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(require('node:path').join(__dirname, '../static/mice/idle-mouse.js'), 'utf8');

function simulate(width, height, step) {
  let now=0, seed=18, frame, start, depth=0, clips=0, enabled='1';
  const events={}, sizes=new Set();
  const math=Object.create(Math);
  math.random=()=> (seed=seed*16807%2147483647)/2147483647;
  const pen=new Proxy({
    save(){ depth++; }, restore(){ depth--; }, clip(){ clips++; },
    createLinearGradient(){ return {addColorStop(){}}; }
  }, {get(obj,key) {
    return obj[key] || ((...args)=>{assert.ok(args.every(Number.isFinite),String(key));});
  }});
  const listen=(name,fn)=>{events[name]=fn;};
  const context={
    Math:math, innerWidth:width, innerHeight:height, performance:{now:()=>now},
    requestAnimationFrame(fn){frame=fn;}, cancelAnimationFrame(){frame=null;},
    setTimeout(fn,ms){assert.equal(ms,60000); start=fn;}, clearTimeout(){start=null;},
    window:{micePreferences:{get:key=>key==='mouse'?enabled:'1'},addEventListener:listen},
    document:{documentElement:{dataset:{uiUser:'test'}},body:{append(){}},addEventListener:listen,
      createElement:()=>({getContext:()=>pen,setAttribute(){},remove(){}})}
  };
  vm.runInNewContext(source.replace('  configure();','  globalThis.state=()=>({phase,mouse,cheese,home,holes}); configure();'),context);
  start();
  let deliveries=0, last='roam', bounced=false;
  const sequence=[];
  while(now<130000){
    now+=step;
    frame(now);
    const {phase,mouse,cheese,home,holes}=context.state();
    assert.equal(depth,0);
    assert.ok(holes.length<=4);
    for(const hole of holes)sizes.add(hole.size);
    if(cheese?.bounces===1)bounced=true;
    if(phase===last)continue;
    last=phase;
    if(!['roam','dig'].includes(phase))sequence.push(phase);
    if(phase==='notice'){assert.ok(cheese.y<0);bounced=false;}
    if(phase==='grab'){
      assert.ok(bounced && cheese.held && cheese.landed);
      assert.ok(Math.abs(mouse.x+mouse.facing*25-cheese.x)<1e-6);
    }
    if(phase==='return'){
      const d=h=>Math.hypot(mouse.x-h.x,mouse.y-h.y);
      assert.equal(d(home),Math.min(...holes.map(d)));
      assert.ok(cheese.held);
    }
    if(phase==='hidden'){
      assert.deepEqual(sequence.splice(0),['notice','chase','grab','return','enter','hidden']);
      assert.ok(clips>0);
      assert.equal(cheese,null);
      deliveries++;
    }
  }
  assert.ok(deliveries>=3);
  assert.equal(sizes.size,3);
  events.keydown();
  assert.equal(frame,null);
  start();
  events.pointermove();
  assert.equal(context.state().phase,'return');
  enabled='0';
  events['mice:preferences']();
  assert.equal(frame,null);
  assert.equal(start,null);
}
simulate(1366,768,16);
simulate(390,844,33);
console.log('Idle mouse: cheese delivery, burrows, pointer escape and reset passed');

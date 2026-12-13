/* Pure math regression checks using the actual dashboard helper definitions.
 * No browser, npm dependencies or server required. */
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const source=fs.readFileSync(require('node:path').join(__dirname,'../static/mice/analyst-dashboard.js'),'utf8');
const sandbox={document:{addEventListener(){}},Math,Number,Array};
const marker='  let poll=null;';
assert.ok(source.includes(marker));
vm.runInNewContext(source.replace(marker,'  globalThis.visualMath={flowMetrics,barScale,newFlowState,retargetFlow,advanceFlow,FLOW_TWEEN_MS};\n'+marker),sandbox);
const {flowMetrics,barScale}=sandbox.visualMath;
assert.equal(flowMetrics(0).particles,0);
assert.equal(flowMetrics(0).width,1);
assert.equal(flowMetrics(-1).particles,0);
assert.equal(flowMetrics(NaN).particles,0);
for(const n of [1,10,100,500,10000,100000]){
  const t=Math.min(1,Math.log10(1+n)/Math.log10(10001));
  const m=flowMetrics(n);
  assert.equal(m.width,6+30*t);
  assert.equal(m.particles,2+Math.floor(6*t));
  assert.equal(m.duration,6-3.5*t);
  assert.ok(m.particles*9<=72);
}
let previous=flowMetrics(1);
for(const n of [10,100,500,1000,10000,100000,1000000000]){
  const m=flowMetrics(n);
  assert.ok(m.width>=previous.width&&m.width<=36);
  assert.ok(m.particles>=previous.particles&&m.particles<=8);
  assert.ok(m.duration<=previous.duration&&m.duration>=2.5);
  previous=m;
}
assert.equal(flowMetrics(10000).width,36);
assert.equal(flowMetrics(10000).duration,2.5);
assert.equal(flowMetrics(10000).particles,8);
for(const n of [0,1,7,28,101,10000,100000]){
  const {top,ticks}=barScale(n);
  assert.ok(top>=n&&ticks.length>=2&&ticks.length<=6);
  assert.equal(ticks[0],0);
  assert.equal(ticks.at(-1),top);
  assert.ok(ticks.every(Number.isInteger));
}
console.log('Analytics visual math: OK');

const {newFlowState,retargetFlow,advanceFlow,FLOW_TWEEN_MS}=sandbox.visualMath;
const state=newFlowState(10),initial=state.width;
advanceFlow(state,100);
const phase=state.phase;
retargetFlow(state,10000);
assert.equal(state.width,initial);
assert.equal(state.phase,phase);
advanceFlow(state,FLOW_TWEEN_MS/2);
assert.ok(state.width>initial&&state.width<36);
const movingPhase=state.phase;
retargetFlow(state,10000);
assert.equal(state.elapsed,FLOW_TWEEN_MS/2);
assert.equal(state.phase,movingPhase);
advanceFlow(state,FLOW_TWEEN_MS/2);
assert.equal(state.width,36);
assert.equal(state.particles,8);
retargetFlow(state,0);
assert.equal(state.targetParticles,0);
assert.equal(state.particles,8);
assert.equal(state.width,36);
advanceFlow(state,FLOW_TWEEN_MS/2);
assert.ok(state.width>1&&state.width<36);
const interrupted=state.width;
retargetFlow(state,100);
assert.equal(state.width,interrupted);
advanceFlow(state,FLOW_TWEEN_MS);
assert.equal(state.width,flowMetrics(100).width);
assert.equal(state.speed,1/flowMetrics(100).duration);
console.log('Continuous flow interpolation: OK');

const idle=newFlowState(10000,0);
assert.equal(idle.width,36);
assert.equal(idle.particles,0);
retargetFlow(idle,10000,10);
advanceFlow(idle,FLOW_TWEEN_MS);
assert.equal(idle.width,36);
assert.equal(idle.particles,flowMetrics(10).particles);
retargetFlow(idle,10000,0);
advanceFlow(idle,FLOW_TWEEN_MS/2);
assert.ok(idle.speed>0&&idle.dotOpacity>0);
advanceFlow(idle,FLOW_TWEEN_MS/2);
assert.equal(idle.particles,0);
assert.equal(idle.width,36);
console.log('Live rates independent of cumulative width: OK');

/* Search category names locally; preserve actual category IDs. */
(() => {
  function initialize(){
    document.querySelectorAll('[data-analyst-categories]').forEach(root=>{
      if(root.dataset.ready)return;
      root.dataset.ready='1';
      const search=root.querySelector('[data-category-search]');
      const options=[...root.querySelectorAll('[data-category-option]')];
      const summary=root.querySelector('[data-category-summary]');
      const normalize=s=>s.normalize('NFKC').toLocaleLowerCase('ru').trim();
      search.addEventListener('input',e=>{
        e.stopPropagation();
        const q=normalize(search.value);
        let count=0;
        options.forEach(row=>{row.hidden=!normalize(row.textContent+' '+row.querySelector('input').value).includes(q);if(!row.hidden)count++;});
        root.querySelector('[data-category-empty]').hidden=count>0;
      });
      search.addEventListener('change',e=>e.stopPropagation());
      search.addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();e.stopPropagation();}if(e.key==='Escape'){root.querySelector('details').open=false;}});
      root.addEventListener('change',()=>{const n=options.filter(r=>r.querySelector('input').checked).length;summary.textContent=n?'Выбрано: '+n:'Все категории';});
      root.querySelector('[data-category-clear]').addEventListener('click',()=>{const checked=options.map(r=>r.querySelector('input')).filter(x=>x.checked);checked.forEach(x=>x.checked=false);if(checked.length)checked[0].dispatchEvent(new Event('change',{bubbles:true}));});
    });
  }
  let pickerState=null;
  document.addEventListener('htmx:beforeRequest',event=>{
    if(event.detail.target?.id!=='mice-content')return;
    const form=event.detail.elt.closest('form[data-live-filter]');
    const picker=form?.querySelector('[data-analyst-categories]');
    pickerState=picker?{open:picker.querySelector('details').open,search:picker.querySelector('[data-category-search]').value,scroll:picker.querySelector('.analyst-category-options').scrollTop}:null;
  });
  document.addEventListener('htmx:afterSettle',event=>{
    initialize();
    if(event.detail.target?.id!=='mice-content')return;
    const picker=document.querySelector('[data-analyst-categories]');
    if(picker&&pickerState){picker.querySelector('details').open=pickerState.open;const search=picker.querySelector('[data-category-search]');search.value=pickerState.search;search.dispatchEvent(new Event('input',{bubbles:true}));picker.querySelector('.analyst-category-options').scrollTop=pickerState.scroll;}
    pickerState=null;
  });
  document.addEventListener('htmx:beforeSwap',event=>{
    const {target,xhr}=event.detail;
    if(target?.id==='analytics-result'&&[401,403].includes(xhr.status)){
      target.closest('[data-analytics-root]')?.remove();
    }
  });
  document.addEventListener('DOMContentLoaded',initialize);
})();

/* Native SVG analytics and read-only live polling. No third-party libraries. */
(() => {
  const NS='http://www.w3.org/2000/svg';
  const colors={HIGH:'#ef4444',MEDIUM:'#eab308',LOW:'#22c55e',INBOUND:'#60a5fa',OUTBOUND:'#a78bfa',INTERNAL:'#2dd4bf',UNKNOWN:'#94a3b8'};
  const directions={INBOUND:'Входящие',OUTBOUND:'Исходящие',INTERNAL:'Внутренние',UNKNOWN:'Неизвестно'};
  const paths={mail:'M3 5h18v14H3z M3 6l9 7 9-7',shield:'M12 3 4 6v6c0 5 8 9 8 9s8-4 8-9V6z M8 12l3 3 5-6',activity:'M2 12h5l3-7 4 14 3-7h5',alert:'M12 3 4 6v6c0 5 8 9 8 9s8-4 8-9V6z M12 8v5m0 3h.01',receive:'M12 3v12m-5-5 5 5 5-5M4 17v4h16v-4',queue:'M3 6h18M3 12h18M3 18h18',cpu:'M7 7h10v10H7z M9 3v4m6-4v4M9 17v4m6-4v4M3 9h4m-4 6h4m10-6h4m-4 6h4'};
  const number=n=>Number(n||0).toLocaleString('ru-RU');
  const el=(tag,cls,text)=>{const e=document.createElement(tag);if(cls)e.className=cls;if(text!==undefined)e.textContent=text;return e;};
  function svgEl(tag,attrs={},text){const e=document.createElementNS(NS,tag);Object.entries(attrs).forEach(([k,v])=>e.setAttribute(k,String(v)));if(text!==undefined)e.textContent=text;return e;}
  function chart(host,w,h,title){const s=svgEl('svg',{viewBox:'0 0 '+w+' '+h,role:'img','aria-label':title});host.replaceChildren(s);return s;}
  function append(s,tag,attrs,text){const e=svgEl(tag,attrs,text);s.append(e);return e;}
  const label=(s,x,y,t,attrs={})=>append(s,'text',{x,y,...attrs},t);
  function link(root,path,params={}){const p=new URLSearchParams(root.dataset.dateQuery);Object.entries(params).forEach(([k,v])=>p.set(k,v));return path+'?'+p;}
  function legend(host,rows){const d=el('div','analytics-legend');rows.forEach(r=>{const x=el('span'),dot=el('i','analytics-dot');dot.style.background=r.color;x.append(dot,document.createTextNode(r.label));d.append(x);});host.append(d);}
  function kpis(host,rows){host.replaceChildren(...rows.map(r=>{const e=el(r.href?'a':'div','analytics-kpi');if(r.href)e.href=r.href;if(r.icon){const s=svgEl('svg',{viewBox:'0 0 24 24','aria-hidden':'true'});append(s,'path',{d:paths[r.icon]});s.style.color=r.color;e.append(s);}const v=el('strong','',number(r.value)+(r.suffix||''));if(r.color)v.style.color=r.color;e.append(v,el('small','',r.label));if(r.detail)e.append(el('small','analytics-kpi-detail',r.detail));return e;}));}
  // Fixed logarithmic scale: independent of the total or other channels.
  // Counts are today's cumulative counts, not measured instantaneous throughput.
  function flowMetrics(value,rate=value) {
    const valid=n=>Number.isFinite(Number(n))?Math.max(0,Math.floor(Number(n))):0;
    const scale=n=>Math.min(1,Math.log10(1+n)/Math.log10(10001));
    const n=valid(value),r=valid(rate),t=scale(r);
    return {width:n?6+30*scale(n):1,particles:r?2+Math.floor(6*t):0,duration:r?6-3.5*t:0};
  }
  function barScale(value) {
    const max=Math.max(0,Math.ceil(value));
    const raw=Math.max(1,max/4),power=10**Math.floor(Math.log10(raw));
    const step=[1,2,2.5,5,10].map(v=>Math.max(1,Math.ceil(v*power))).find(v=>v>=raw)||Math.ceil(raw);
    const top=Math.max(step,Math.ceil(max/step)*step);
    return {top,ticks:Array.from({length:Math.round(top/step)+1},(_,i)=>i*step)};
  }
  // One shared numeric axis. Text stays HTML so long policy names wrap
  // naturally; the grid, rectangular bars and ticks are native SVG.
  function bars(host,rows){
    const shown=rows.slice(0,30);
    if(!shown.length){host.replaceChildren(el('p','muted','Нет данных за период'));return;}
    const {top,ticks}=barScale(Math.max(...shown.map(r=>Number(r.count)||0)));
    const block=el('div','analytics-horizontal-bars');
    shown.forEach(r=>{
      const row=el(r.href?'a':'div','analytics-horizontal-row');
      if(r.href)row.href=r.href;
      row.append(el('span','analytics-horizontal-name',r.name));
      const plot=svgEl('svg',{viewBox:'0 0 1000 30',preserveAspectRatio:'none',role:'img','aria-label':r.name+': '+number(r.count),class:'analytics-horizontal-plot'});
      ticks.forEach(v=>append(plot,'line',{x1:v/top*1000,x2:v/top*1000,y1:0,y2:30,stroke:'var(--border)','stroke-width':1,'vector-effect':'non-scaling-stroke'}));
      if(r.count>0){
        const rect=append(plot,'rect',{x:0,y:3,width:r.count/top*1000,height:24,rx:0,fill:r.color||'var(--chart-bar)'});
        append(rect,'title',{},r.name+': '+number(r.count));
      }
      row.append(plot,el('b','analytics-horizontal-value',number(r.count)));
      block.append(row);
    });
    const axis=el('div','analytics-horizontal-axis');
    axis.append(el('span'));
    const axisSvg=svgEl('svg',{viewBox:'0 0 1000 8',preserveAspectRatio:'none','aria-hidden':'true'});
    append(axisSvg,'line',{x1:0,x2:1000,y1:1,y2:1,stroke:'var(--muted)','vector-effect':'non-scaling-stroke'});
    ticks.forEach(v=>append(axisSvg,'line',{x1:v/top*1000,x2:v/top*1000,y1:1,y2:7,stroke:'var(--muted)','vector-effect':'non-scaling-stroke'}));
    const scale=el('div','analytics-horizontal-scale');scale.append(axisSvg);
    const values=el('div','analytics-horizontal-ticks');
    ticks.forEach((v,i)=>{const tick=el('span','',number(v));tick.style.left=(v/top*100)+'%';if(!i)tick.classList.add('first');if(i===ticks.length-1)tick.classList.add('last');values.append(tick);});
    scale.append(values);axis.append(scale,el('span'));block.append(axis);
    if(rows.length>shown.length)block.append(el('p','analytics-note','Показано '+shown.length+' из '+rows.length));
    host.replaceChildren(block);
  }
  function donut(host,rows,title){const total=rows.reduce((s,r)=>s+r.count,0),s=chart(host,260,180,title);s.classList.add('analytics-donut');const cx=130,cy=86,r=58,c=2*Math.PI*r;append(s,'circle',{cx,cy,r,fill:'none',stroke:'var(--border)','stroke-width':22});let offset=0;rows.forEach(row=>{if(!row.count)return;const length=c*row.count/total;const g=append(s,'circle',{cx,cy,r,fill:'none',stroke:row.color,'stroke-width':22,'stroke-dasharray':length+' '+(c-length),'stroke-dashoffset':-offset,transform:'rotate(-90 130 86)'});append(g,'title',{},row.label+': '+number(row.count));offset+=length;});label(s,130,86,number(total),{'text-anchor':'middle',style:'font-size:27px;font-weight:700'});label(s,130,105,title,{'text-anchor':'middle',opacity:.65});const l=el('div','analytics-bars');rows.forEach(row=>{const a=el(row.href?'a':'div','analytics-bar-label');if(row.href)a.href=row.href;const left=el('span'),d=el('i','analytics-dot');d.style.background=row.color;left.append(d,document.createTextNode(' '+row.label));a.append(left,el('b','',number(row.count)+(total?' · '+Math.round(row.count/total*100)+'%':'')));l.append(a);});host.append(l);}
  function timeline(host,rows,keys,opts={}){const s=chart(host,800,230,opts.title||'Динамика');const w=800,h=230,l=48,r=12,t=12,b=34,pw=w-l-r,ph=h-t-b;const largest=Math.max(0,...rows.map(row=>opts.stacked?keys.reduce((sum,k)=>sum+(row[k.key]||0),0):Math.max(...keys.map(k=>row[k.key]||0))));const max=Math.max(4,Math.ceil(largest/4)*4);const y=v=>t+ph*(1-v/max);for(let i=0;i<=4;i++){const v=max*i/4,yy=y(v);append(s,'line',{x1:l,x2:w-r,y1:yy,y2:yy,stroke:'currentColor',opacity:.12,'stroke-dasharray':'3 4'});label(s,l-7,yy+4,number(v),{'text-anchor':'end',opacity:.65});}if(!largest)label(s,400,110,'Нет событий за период',{'text-anchor':'middle',opacity:.7});const step=pw/Math.max(1,rows.length),x=i=>l+step*(i+.5);if(opts.stacked){rows.forEach((row,i)=>{let sum=0;keys.forEach(k=>{const v=row[k.key]||0;if(v){const bar=append(s,'rect',{x:x(i)-step*.32,y:y(sum+v),width:Math.max(.5,step*.64),height:ph*v/max,fill:k.color,rx:1});append(bar,'title',{},row.t+' '+k.label+': '+v);}sum+=v;});});}else{keys.forEach((k,i)=>{const pts=rows.map((row,j)=>x(j)+','+y(row[k.key]||0));if(!pts.length)return;if(i===0&&opts.area){append(s,'path',{d:'M'+pts.join(' L')+' L'+x(rows.length-1)+','+y(0)+' L'+x(0)+','+y(0)+' Z',fill:k.color,opacity:.13});}append(s,'polyline',{points:pts.join(' '),fill:'none',stroke:k.color,'stroke-width':2.5,'stroke-linejoin':'round'});if(pts.length===1)append(s,'circle',{cx:x(0),cy:y(rows[0][k.key]||0),r:3,fill:k.color});});}
  const indexes=[...new Set([0,Math.floor((rows.length-1)/4),Math.floor((rows.length-1)/2),Math.floor((rows.length-1)*.75),rows.length-1])].filter(i=>i>=0&&i<rows.length);indexes.forEach(i=>{const d=new Date(rows[i].t),o=opts.minute?{hour:'2-digit',minute:'2-digit'}:opts.hour?{day:'2-digit',month:'2-digit',hour:'2-digit'}:{day:'2-digit',month:'2-digit',timeZone:'UTC'};label(s,x(i),h-10,d.toLocaleString('ru-RU',o),{'text-anchor':i===0?'start':i===rows.length-1?'end':'middle',opacity:.7});});legend(host,keys.map(k=>({label:k.label,color:k.color})));}
  function mergeSeries(a,b,ak,bk){const map=new Map();a.forEach(r=>map.set(r.t,{t:r.t,[ak]:r.count??((r.high||0)+(r.medium||0)+(r.low||0))}));b.forEach(r=>map.set(r.t,{...(map.get(r.t)||{t:r.t}),[bk]:r.count??((r.high||0)+(r.medium||0)+(r.low||0))}));return [...map.values()].sort((x,y)=>x.t.localeCompare(y.t));}
  function padded(rows,start,end,bucket){const map=new Map(rows.map(r=>[new Date(r.t).getTime(),r])),d=new Date(start);d.setUTCSeconds(0,0);if(bucket!=='minute')d.setUTCMinutes(0);if(!['hour','minute'].includes(bucket))d.setUTCHours(0);if(bucket==='week')d.setUTCDate(d.getUTCDate()-((d.getUTCDay()+6)%7));if(bucket==='month')d.setUTCDate(1);const result=[];while(d<new Date(end)&&result.length<1500){result.push({t:d.toISOString(),...(map.get(d.getTime())||{})});if(bucket==='month')d.setUTCMonth(d.getUTCMonth()+1);else d.setTime(d.getTime()+({minute:60000,hour:3600000,day:86400000,week:604800000}[bucket]||86400000));}return result;}
  function minuteSeries(data){const end=new Date(data.updated);end.setUTCSeconds(0,0);end.setUTCMinutes(end.getUTCMinutes()+1);return padded(mergeSeries(data.traffic,data.activity.completion_series,'mail','completed'),new Date(end.getTime()-60*60000),end,'minute');}
  function heat(host,rows){const s=chart(host,520,178,'Инциденты по дням недели и часам (UTC)');const max=Math.max(1,...rows.map(r=>r.count)),map=new Map(rows.map(r=>[r.day+':'+r.hour,r.count]));['Пн','Вт','Ср','Чт','Пт','Сб','Вс'].forEach((day,i)=>{label(s,27,19+i*21,day,{'text-anchor':'end',opacity:.7});for(let j=0;j<24;j++){const v=map.get((i+1)+':'+j)||0;const r=append(s,'rect',{x:35+j*19,y:5+i*21,width:16,height:17,rx:2,fill:'#6366f1',opacity:v?.15+.85*v/max:.07});append(r,'title',{},day+' '+String(j).padStart(2,'0')+':00 UTC — '+v);}});[0,6,12,18,23].forEach(i=>label(s,43+i*19,171,String(i).padStart(2,'0'),{'text-anchor':'middle',opacity:.7}));legend(host,[{label:'Интенсивность инцидентов (0 → '+max+')',color:'#6366f1'}]);}
  function categories(root,host,rows){const wrap=el('div','ui-table-scroll'),t=el('table','ui-data-table');const head=t.createTHead().insertRow();['Категория','Писем','Инцидентов'].forEach(n=>head.append(el('th','',n)));const body=t.createTBody();rows.forEach(r=>{const tr=body.insertRow(),a=el('a','',r.name);a.href=link(root,'/incidents/',{category:r.id,status:''});tr.insertCell().append(a);tr.insertCell().textContent=number(r.messages);tr.insertCell().textContent=number(r.count);});if(!rows.length){const c=body.insertRow().insertCell();c.colSpan=3;c.textContent='Нет действующих оснований за период';}wrap.append(t);host.replaceChildren(wrap);}
  const flowInk={HIGH:'var(--live-high-ink)',MEDIUM:'var(--live-medium-ink)',LOW:'var(--live-low-ink)',INBOUND:'var(--live-inbound-ink)',OUTBOUND:'var(--live-outbound-ink)',INTERNAL:'var(--live-internal-ink)',UNKNOWN:'var(--live-unknown-ink)'};
  // Persistent SVG geometry and a single animation clock, independent of polling.
  const FLOW_TWEEN_MS=650;
  const FLOW_PHASES=[0,.5,.25,.75,.125,.625,.375,.875];
  const FLOW_SAMPLES=128;
  const flowControllers=new WeakMap();
  function newFlowState(count,rate=count){
    const m=flowMetrics(count,rate),speed=m.duration?1/m.duration:0,opacity=count||rate?1:0,dotOpacity=m.particles?1:0;
    return {width:m.width,speed,opacity,dotOpacity,fromWidth:m.width,fromSpeed:speed,fromOpacity:opacity,
      fromDotOpacity:dotOpacity,targetWidth:m.width,targetSpeed:speed,targetOpacity:opacity,targetDotOpacity:dotOpacity,
      particles:m.particles,targetParticles:m.particles,phase:0,elapsed:FLOW_TWEEN_MS};
  }
  function retargetFlow(state,count,rate=count){
    const m=flowMetrics(count,rate),speed=m.duration?1/m.duration:0,opacity=count||rate?1:0,dotOpacity=m.particles?1:0;
    if(state.targetWidth===m.width&&state.targetSpeed===speed&&state.targetOpacity===opacity&&state.targetParticles===m.particles)return;
    state.fromWidth=state.width;state.fromSpeed=state.speed;state.fromOpacity=state.opacity;state.fromDotOpacity=state.dotOpacity;
    state.targetWidth=m.width;state.targetSpeed=speed;state.targetOpacity=opacity;state.targetDotOpacity=dotOpacity;
    state.targetParticles=m.particles;
    // Keep existing particles until a zero-rate channel has decelerated and faded.
    if(m.particles)state.particles=m.particles;
    state.elapsed=0;
  }
  function advanceFlow(state,ms){
    state.elapsed=Math.min(FLOW_TWEEN_MS,state.elapsed+ms);
    const t=state.elapsed/FLOW_TWEEN_MS,ease=t*t*(3-2*t);
    state.width=state.fromWidth+(state.targetWidth-state.fromWidth)*ease;
    state.speed=state.fromSpeed+(state.targetSpeed-state.fromSpeed)*ease;
    state.opacity=state.fromOpacity+(state.targetOpacity-state.fromOpacity)*ease;
    state.dotOpacity=state.fromDotOpacity+(state.targetDotOpacity-state.fromDotOpacity)*ease;
    if(state.particles)state.phase=(state.phase+state.speed*ms/1000)%1;
    if(t===1)state.particles=state.targetParticles;
  }
  function flowRows(data){
    const f=data.flow,activity=data.activity;
    const counts=new Map(data.directions.map(r=>[r.key,r.count]));
    const left=Object.keys(directions).map((key,i)=>({key,label:directions[key],count:counts.get(key)||0,rate:activity.directions[key]||0,color:colors[key],ink:flowInk[key],y:44+i*84,left:true}));
    const right=[
      {key:'clean',label:'Без инцидентов',count:f.no_incident,color:'#4ade80',ink:flowInk.LOW},
      {key:'LOW',label:'LOW',count:f.low,color:colors.LOW,ink:flowInk.LOW},
      {key:'MEDIUM',label:'MEDIUM',count:f.medium,color:colors.MEDIUM,ink:flowInk.MEDIUM},
      {key:'HIGH',label:'HIGH',count:f.high,color:colors.HIGH,ink:flowInk.HIGH},
      {key:'pending',label:'В обработке / неполный',count:Math.max(0,f.total-f.analyzed),color:'#94a3b8',ink:flowInk.UNKNOWN}
    ].map((r,i)=>({...r,rate:activity.outcomes[r.key.toLowerCase()]||0,key:'out-'+r.key,y:35+i*72,left:false}));
    return [...left,...right];
  }
  function createFlow(host,data){
    const svg=chart(host,900,365,'Прохождение почтового трафика');
    const channels=new Map();
    for(const row of flowRows(data)){
      const y=row.y,d=row.left?'M230 '+y+' C335 '+y+',320 182,407 182':'M493 182 C580 182,575 '+y+',659 '+y;
      const group=append(svg,'g',{'data-flow-channel':row.key});
      const state=newFlowState(row.count,row.rate);
      const path=append(group,'path',{d,stroke:row.ink,'stroke-width':state.width,'vector-effect':'non-scaling-stroke',fill:'none',class:'analytics-flow-line','data-flow-line':''});
      const length=path.getTotalLength();
      // Cache arc-length samples once, not once per particle and frame.
      const points=Array.from({length:FLOW_SAMPLES+1},(_,i)=>path.getPointAtLength(length*i/FLOW_SAMPLES));
      const particles=FLOW_PHASES.map((_,i)=>append(group,'circle',{r:3.1,fill:row.ink,class:'analytics-flow-particle','data-flow-particle':i,'aria-hidden':'true',visibility:'hidden'}));
      append(group,'rect',{x:row.left?218:661,y:y-18,width:7,height:36,rx:3,fill:row.ink});
      const attrs=row.left?{'text-anchor':'end'}:{};
      label(group,row.left?205:680,y-4,row.label,{...attrs,style:'font-size:15px'});
      const count=label(group,row.left?205:680,y+15,number(row.count),{...attrs,style:'font-size:15px;font-weight:650;fill:'+row.ink,'data-flow-count':''});
      const rateLabel=row.left?label(group,205,y+29,number(row.rate)+' /мин',{'text-anchor':'end',style:'font-size:11px;fill:var(--muted)','data-flow-rate':''}):append(group,'title',{},row.label+': '+number(row.rate)+' писем/мин');
      channels.set(row.key,{state,path,points,particles,count,rateLabel,lastWidth:null,lastOpacity:null,lastDotOpacity:null});
    }
    append(svg,'rect',{x:393,y:119,width:114,height:126,rx:13,fill:'var(--live-node-bg)',stroke:'var(--live-node-border)','stroke-width':1.5});
    // The existing paths, channel particles and queue counter are independent.
    // Crop the caption embedded in both brand images inside a nested viewport.
    const brand=append(svg,'svg',{x:401,y:147,width:98,height:70,style:'width:98px;height:70px;overflow:hidden',opacity:.67});
    for(const theme of ['light','dark']){
      const href=host.dataset[theme==='light'?'logoLight':'logoDark'];
      if(href)append(brand,'image',{href,x:0,y:0,width:98,height:98,preserveAspectRatio:'xMidYMid meet',class:'analytics-brand-'+theme,'aria-hidden':'true'});
    }
    const cloud=append(svg,'foreignObject',{x:396,y:122,width:108,height:120,'aria-hidden':'true','pointer-events':'none'});
    const canvas=document.createElementNS('http://www.w3.org/1999/xhtml','canvas');
    canvas.width=432;canvas.height=480;
    canvas.style.cssText='width:108px;height:120px;display:block';
    cloud.append(canvas);
    const pen=canvas.getContext('2d');
    let moving=false,queueSize=0,queuePhase=0,queuePalette=[];
    function populate(snapshot){
      const rows=flowRows(snapshot);
      queueSize=Math.max(0,Math.floor(Number(snapshot.activity.queue.queued)||0));
      function palette(left){
        const active=rows.filter(row=>row.left===left&&row.rate>0);
        const total=active.reduce((sum,row)=>sum+row.rate,0);
        const style=getComputedStyle(host);
        const ink=row=>style.getPropertyValue(row.ink.slice(4,-1)).trim()||'#94a3b8';
        return f=>{
          let value=f*total;
          for(const row of active)if((value-=row.rate)<=0)return ink(row);
          return style.getPropertyValue('--live-unknown-ink').trim()||'#94a3b8';
        };
      }
      const input=palette(true),output=palette(false);
      moving=!!queueSize&&rows.some(row=>row.rate>0);
      queuePalette=Array.from({length:32},(_,i)=>[input((i+.5)/32),output((i+.5)/32)]);
      paintQueue(0);
    }
    function paintQueue(dt){
      if(!pen)return;
      if(moving)queuePhase=(queuePhase+dt*.00012)%1;
      pen.clearRect(0,0,canvas.width,canvas.height);
      // Exactly one mark per queued message, no SVG nodes or per-message objects.
      // Batch paths by colour; adapt radius to density rather than truncate counts.
      const radius=Math.min(8,Math.sqrt(canvas.width*canvas.height/Math.max(1,queueSize))*.24);
      const buckets=queuePalette.length;
      for(let bucket=0;bucket<buckets;bucket++){
        for(let side=0;side<2;side++){
          pen.beginPath();
          for(let i=bucket;i<queueSize;i+=buckets){
            const t=(i*.618033988749895+queuePhase)%1;
            if((t<.55?0:1)!==side)continue;
            const x=radius+(canvas.width-2*radius)*t;
            const y=canvas.height/2+Math.sin(i*2.4+.85)*(canvas.height/2-radius)*Math.sin(t*Math.PI);
            pen.moveTo(x+radius,y);
            pen.arc(x,y,radius,0,Math.PI*2);
          }
          pen.fillStyle=queuePalette[bucket][side];
          pen.fill();
        }
      }
    }
    populate(data);
    append(svg,'title',{},'MICE');
    append(svg,'rect',{x:393,y:258,width:114,height:48,rx:7,fill:'var(--live-node-bg)',stroke:'var(--live-medium-ink)','stroke-opacity':.6});
    label(svg,450,275,'В очереди',{'text-anchor':'middle',style:'font-size:11px;fill:var(--muted)'});
    const queueLabel=label(svg,450,294,number(data.activity.queue.queued),{'text-anchor':'middle',style:'font-size:17px;font-weight:650;fill:var(--live-medium-ink)','data-flow-queue':''});
    // Live traffic is an explicitly opened animated monitor, independent of OS motion preferences.
    let frame=null,last=null,stale=false,disposed=false;
    function draw(channel){
      const {state,path,points,particles}=channel;
      const width=state.width.toFixed(3),opacity=state.opacity.toFixed(3);
      if(channel.lastWidth!==width){path.setAttribute('stroke-width',width);channel.lastWidth=width;}
      if(channel.lastOpacity!==opacity){path.style.setProperty('--flow-strength',opacity);channel.lastOpacity=opacity;}
      const dotOpacity=state.dotOpacity.toFixed(3);
      if(channel.lastDotOpacity!==dotOpacity){particles.forEach(dot=>dot.style.opacity=dotOpacity);channel.lastDotOpacity=dotOpacity;}
      particles.forEach((dot,i)=>{
        const visible=i<state.particles;
        const visibility=visible?'visible':'hidden';
        if(dot.getAttribute('visibility')!==visibility)dot.setAttribute('visibility',visibility);
        if(!visible)return;
        const pos=((state.phase+FLOW_PHASES[i])%1)*FLOW_SAMPLES;
        const index=Math.min(FLOW_SAMPLES-1,Math.floor(pos)),fraction=pos-index;
        const p=points[index],q=points[index+1];
        dot.setAttribute('cx',(p.x+(q.x-p.x)*fraction).toFixed(2));
        dot.setAttribute('cy',(p.y+(q.y-p.y)*fraction).toFixed(2));
      });
    }
    function cancel(){
      if(frame!==null)window.cancelAnimationFrame(frame);
      frame=null;last=null;
    }
    function tick(now){
      frame=null;
      if(disposed||!host.isConnected||document.hidden||stale){last=null;return;}
      // Clamp after a suspended/busy frame: do not teleport particles.
      const dt=last===null?0:Math.min(50,Math.max(0,now-last));
      last=now;
      if(moving)paintQueue(dt);
      let active=moving;
      for(const channel of channels.values()){
        advanceFlow(channel.state,dt);
        draw(channel);
        active=active||channel.state.particles>0||channel.state.elapsed<FLOW_TWEEN_MS;
      }
      if(active)frame=window.requestAnimationFrame(tick);
      else last=null;
    }
    function sync(){
      if(disposed)return;
      if(document.hidden||stale||!host.isConnected){
        cancel();
        for(const channel of channels.values())draw(channel);
      }else{
        for(const channel of channels.values())draw(channel);
        if(frame===null&&(moving||[...channels.values()].some(c=>c.state.particles||c.state.elapsed<FLOW_TWEEN_MS)))
          frame=window.requestAnimationFrame(tick);
      }
    }
    function update(next){
      for(const row of flowRows(next)){
        const channel=channels.get(row.key);
        if(!channel)continue;
        channel.count.textContent=number(row.count);
        channel.rateLabel.textContent=row.left?number(row.rate)+' /мин':row.label+': '+number(row.rate)+' писем/мин';
        retargetFlow(channel.state,row.count,row.rate);
      }
      populate(next);
      queueLabel.textContent=number(next.activity.queue.queued);
      sync();
    }
    function setStale(value){stale=value;sync();}
    function destroy(){
      disposed=true;cancel();
      document.removeEventListener('visibilitychange',sync);
      flowControllers.delete(host);
    }
    document.addEventListener('visibilitychange',sync);
    sync();
    return {update,setStale,destroy};
  }
  function flow(host,data){
    let controller=flowControllers.get(host);
    if(!controller){controller=createFlow(host,data);flowControllers.set(host,controller);}
    else controller.update(data);
    return controller;
  }
  function render(root,data){const f=data.flow;root.querySelectorAll('[data-chart]').forEach(host=>{switch(host.dataset.chart){
    case 'period':host.textContent='Период: '+new Date(data.start).toLocaleString('ru-RU')+' — '+new Date(data.end).toLocaleString('ru-RU');break;
    case 'kpis':kpis(host,[{label:'Получено писем',value:f.total,href:link(root,'/messages/')},{label:'Проанализировано',value:f.analyzed,href:link(root,'/messages/',{status:'ANALYZED'})},{label:'Инцидентов',value:data.total,href:link(root,'/incidents/',{status:''})},{label:'Доля писем с инцидентами',value:data.rate,suffix:'%',href:link(root,'/messages/',{incidents:'yes'})}]);break;
    case 'live-kpis':{const a=data.activity;kpis(host,[
      {label:'Писем сегодня',value:f.total,color:flowInk.INBOUND,icon:'mail'},
      {label:'Приём · писем/мин',value:a.received,color:flowInk.INBOUND,icon:'receive',detail:'SMTP: '+number(a.smtp_receipts)+' доставок/мин · 552: '+number(a.smtp_rejected ?? 0)+' отказов/мин'},
      {label:'Анализ · писем/мин',value:a.completed,color:flowInk.LOW,icon:'activity',detail:'Сохранённые оценки, включая неполные'},
      {label:'В очереди',value:a.queue.queued,color:flowInk.MEDIUM,icon:'queue'},
      {label:'Анализируются',value:a.queue.running,color:flowInk.INTERNAL,icon:'cpu'},
      {label:'HIGH сегодня',value:f.high,color:flowInk.HIGH,icon:'alert'}
    ]);break;}
    case 'investigation-kpis':kpis(host,[{label:'Инцидентов периода',value:data.total},{label:'Открытые сейчас',value:data.open},{label:'Закрытия по аудиту',value:data.closed_count},{label:'Ложные срабатывания',value:data.false_positive}]);break;
    case 'timeline':timeline(host,padded(data.timeline,data.start,data.end,data.bucket),[{key:'low',label:'LOW',color:colors.LOW},{key:'medium',label:'MEDIUM',color:colors.MEDIUM},{key:'high',label:'HIGH',color:colors.HIGH}],{stacked:true,hour:data.bucket==='hour'});break;
    case 'directions':donut(host,data.directions.map(r=>({label:directions[r.key],count:r.count,color:colors[r.key]})),'писем');break;
    case 'bands':donut(host,['high','medium','low'].map(k=>({label:k.toUpperCase(),count:data.bands[k],color:colors[k.toUpperCase()],href:link(root,'/incidents/',{status:'',severity:k})})),'инцидентов');break;
    case 'policies':bars(host,data.policies.map(r=>({...r,href:link(root,'/incidents/',{status:'',policy:r.name,policy_exact:'1'})})));break;
    case 'incident-directions':bars(host,data.incident_directions.map(r=>({name:directions[r.key],count:r.count,color:colors[r.key]})));break;
    case 'heat':heat(host,data.heat);break;
    case 'categories':categories(root,host,data.categories);break;
    case 'investigations':timeline(host,padded(mergeSeries(data.created,data.closed,'created','closed'),data.start,data.end,data.bucket),[{key:'created',label:'Создано',color:'#a78bfa'},{key:'closed',label:'Закрытия',color:colors.LOW}],{hour:data.bucket==='hour'});break;
    case 'statuses':bars(host,data.statuses.map(r=>({...r,href:link(root,'/incidents/',{status:r.key})})));break;
    case 'analysts':bars(host,data.analysts);break;
    case 'domains':bars(host,data.domains);break;
    case 'flow':flow(host,data);break;
    case 'live-timeline':timeline(host,minuteSeries(data),[{key:'mail',label:'Поступило',color:flowInk.INBOUND},{key:'completed',label:'Обработано (оценки)',color:flowInk.LOW}],{area:true,minute:true});break;
    case 'events':{const previous=new Set(JSON.parse(host.dataset.events||'[]'));const keys=data.events.map(e=>e.id);host.replaceChildren(...data.events.map((e,i)=>{const d=el('div','analytics-event'+(previous.has(keys[i])?'':' new-event')),badge=el('b','',e.kind);badge.style.color=flowInk[e.kind]||flowInk.INBOUND;const text=el('div');text.append(el('strong','',e.label),el('small','',e.detail));d.append(el('small','',new Date(e.time).toLocaleTimeString('ru-RU')),badge,text);return d;}));host.dataset.events=JSON.stringify(keys);if(!data.events.length)host.append(el('p','muted','За последние 60 минут новых событий нет'));break;}
  }});const stamp=root.querySelector('[data-live-time]');if(stamp)stamp.textContent='Обновлено: '+new Date(data.updated).toLocaleTimeString('ru-RU');}
  let poll=null;
  function initialize(){
    const root=document.querySelector('[data-analytics-root]');
    if(poll&&(!root||poll.root!==root)){clearInterval(poll.timer);clearTimeout(poll.retry);poll.controller?.abort();poll.flow?.destroy();poll=null;}
    if(!root)return;
    const source=root.querySelector('#mice-analytics-data');
    const charts=root.querySelector('[data-analytics-charts]');
    charts.hidden=!source;
    if(!source)return;
    if(root.dataset.snapshot!==source.dataset.updated){
      render(root,JSON.parse(source.textContent));
      root.dataset.snapshot=source.dataset.updated;
    }
    if(root.dataset.analyticsReady)return;
    root.dataset.analyticsReady='1';
    root.querySelector('[data-print-report]')?.addEventListener('click',()=>window.print());
    if(root.dataset.tab!=='live')return;
    const screen=root.querySelector('[data-live-screen]'),status=root.querySelector('[data-live-status]');
    const fullscreen=root.querySelector('[data-live-fullscreen]');
    status.textContent=source.dataset.refreshing==='true'?'● Обновление…':'● LIVE';
    fullscreen.addEventListener('click',async()=>{
      try{
        if(document.fullscreenElement)await document.exitFullscreen();
        else if(screen.requestFullscreen)await screen.requestFullscreen();
        else throw Error('fullscreen');
      }catch(e){status.textContent='Полноэкранный режим недоступен';}
    });
    screen.addEventListener('fullscreenchange',()=>{
      const active=document.fullscreenElement===screen;
      fullscreen.setAttribute('aria-label',active?'Выйти из полноэкранного режима':'Полноэкранный режим');
      fullscreen.title=fullscreen.getAttribute('aria-label');
      fullscreen.setAttribute('aria-pressed',String(active));
    });
    const state={root,timer:null,controller:null,flow:flowControllers.get(root.querySelector('[data-chart=flow]'))};poll=state;
    async function refresh(){
      if(!root.isConnected||document.hidden||state.controller)return;
      clearTimeout(state.retry);
      state.controller=new AbortController();
      const timeout=setTimeout(()=>state.controller?.abort(),12000);
      try{
        const res=await fetch(root.dataset.url+'?live_data=1',{headers:{'X-MICE-Period-Poll':'1'},credentials:'same-origin',cache:'no-store',signal:state.controller.signal});
        if(res.redirected||[401,403].includes(res.status)){
          charts.hidden=true;
          clearInterval(state.timer);
          return;
        }
        if(res.status===202){
          const preview=await res.json();
          if(!root.isConnected)return;
          charts.hidden=!preview.updated;
          if(preview.updated)render(root,preview);
          status.textContent='● Обновление…';
          state.retry=setTimeout(refresh,750);
          return;
        }
        if(!res.ok||!res.headers.get('content-type')?.includes('application/json'))throw Error('snapshot');
        const next=await res.json();
        if(root.isConnected){charts.hidden=false;render(root,next);status.textContent='● LIVE';status.classList.remove('stale');screen.classList.remove('analytics-stale');state.flow?.setStale(false);}
      }catch(e){if(root.isConnected){status.textContent='● Нет обновления';status.classList.add('stale');screen.classList.add('analytics-stale');state.flow?.setStale(true);}}
      finally{clearTimeout(timeout);state.controller=null;}
    }
    state.timer=setInterval(refresh,5000);
  }
  document.addEventListener('htmx:beforeSwap',event=>{
    const {target,xhr}=event.detail;
    if(target?.id==='analytics-result'&&[401,403].includes(xhr.status)){
      target.closest('[data-analytics-root]')?.remove();
    }
  });
  document.addEventListener('DOMContentLoaded',initialize);document.addEventListener('htmx:afterSettle',initialize);
})();

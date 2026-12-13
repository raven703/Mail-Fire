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
  document.addEventListener('DOMContentLoaded',initialize);
})();

/* Native SVG analytics and read-only live polling. No third-party libraries. */
(() => {
  const NS='http://www.w3.org/2000/svg';
  const colors={HIGH:'#ef4444',MEDIUM:'#eab308',LOW:'#22c55e',INBOUND:'#60a5fa',OUTBOUND:'#a78bfa',INTERNAL:'#2dd4bf',UNKNOWN:'#94a3b8'};
  const directions={INBOUND:'Входящие',OUTBOUND:'Исходящие',INTERNAL:'Внутренние',UNKNOWN:'Неизвестно'};
  const paths={mail:'M3 5h18v14H3z M3 6l9 7 9-7',shield:'M12 3 4 6v6c0 5 8 9 8 9s8-4 8-9V6z M8 12l3 3 5-6',activity:'M2 12h5l3-7 4 14 3-7h5',alert:'M12 3 4 6v6c0 5 8 9 8 9s8-4 8-9V6z M12 8v5m0 3h.01'};
  const number=n=>Number(n||0).toLocaleString('ru-RU');
  const el=(tag,cls,text)=>{const e=document.createElement(tag);if(cls)e.className=cls;if(text!==undefined)e.textContent=text;return e;};
  function svgEl(tag,attrs={},text){const e=document.createElementNS(NS,tag);Object.entries(attrs).forEach(([k,v])=>e.setAttribute(k,String(v)));if(text!==undefined)e.textContent=text;return e;}
  function chart(host,w,h,title){const s=svgEl('svg',{viewBox:'0 0 '+w+' '+h,role:'img','aria-label':title});host.replaceChildren(s);return s;}
  function append(s,tag,attrs,text){const e=svgEl(tag,attrs,text);s.append(e);return e;}
  const label=(s,x,y,t,attrs={})=>append(s,'text',{x,y,...attrs},t);
  function link(root,path,params={}){const p=new URLSearchParams(root.dataset.dateQuery);Object.entries(params).forEach(([k,v])=>p.set(k,v));return path+'?'+p;}
  function legend(host,rows){const d=el('div','analytics-legend');rows.forEach(r=>{const x=el('span'),dot=el('i','analytics-dot');dot.style.background=r.color;x.append(dot,document.createTextNode(r.label));d.append(x);});host.append(d);}
  function kpis(host,rows){host.replaceChildren(...rows.map(r=>{const e=el(r.href?'a':'div','analytics-kpi');if(r.href)e.href=r.href;if(r.icon){const s=svgEl('svg',{viewBox:'0 0 24 24','aria-hidden':'true'});append(s,'path',{d:paths[r.icon]});s.style.color=r.color;e.append(s);}const v=el('strong','',number(r.value)+(r.suffix||''));if(r.color)v.style.color=r.color;e.append(v,el('small','',r.label));return e;}));}
  function bars(host,rows){const max=Math.max(1,...rows.map(r=>r.count));const b=el('div','analytics-bars');rows.slice(0,30).forEach(r=>{const a=el(r.href?'a':'div','analytics-bar-row');if(r.href)a.href=r.href;const l=el('div','analytics-bar-label');l.append(el('span','',r.name),el('b','',number(r.count)));const track=svgEl('svg',{viewBox:'0 0 100 8',preserveAspectRatio:'none',role:'img','aria-label':r.name+': '+number(r.count),class:'analytics-bar-track'});append(track,'rect',{width:100,height:8,rx:4,fill:'var(--border)'});append(track,'rect',{width:r.count/max*100,height:8,rx:4,fill:r.color||'#60a5fa'});a.append(l,track);b.append(a);});if(!rows.length)b.append(el('p','muted','Нет данных за период'));host.replaceChildren(b);}
  function donut(host,rows,title){const total=rows.reduce((s,r)=>s+r.count,0),s=chart(host,260,180,title);s.classList.add('analytics-donut');const cx=130,cy=86,r=58,c=2*Math.PI*r;append(s,'circle',{cx,cy,r,fill:'none',stroke:'var(--border)','stroke-width':22});let offset=0;rows.forEach(row=>{if(!row.count)return;const length=c*row.count/total;const g=append(s,'circle',{cx,cy,r,fill:'none',stroke:row.color,'stroke-width':22,'stroke-dasharray':length+' '+(c-length),'stroke-dashoffset':-offset,transform:'rotate(-90 130 86)'});append(g,'title',{},row.label+': '+number(row.count));offset+=length;});label(s,130,86,number(total),{'text-anchor':'middle',style:'font-size:27px;font-weight:700'});label(s,130,105,title,{'text-anchor':'middle',opacity:.65});const l=el('div','analytics-bars');rows.forEach(row=>{const a=el(row.href?'a':'div','analytics-bar-label');if(row.href)a.href=row.href;const left=el('span'),d=el('i','analytics-dot');d.style.background=row.color;left.append(d,document.createTextNode(' '+row.label));a.append(left,el('b','',number(row.count)+(total?' · '+Math.round(row.count/total*100)+'%':'')));l.append(a);});host.append(l);}
  function timeline(host,rows,keys,opts={}){const s=chart(host,800,230,opts.title||'Динамика');const w=800,h=230,l=48,r=12,t=12,b=34,pw=w-l-r,ph=h-t-b;const largest=Math.max(0,...rows.map(row=>opts.stacked?keys.reduce((sum,k)=>sum+(row[k.key]||0),0):Math.max(...keys.map(k=>row[k.key]||0))));const max=Math.max(4,Math.ceil(largest/4)*4);const y=v=>t+ph*(1-v/max);for(let i=0;i<=4;i++){const v=max*i/4,yy=y(v);append(s,'line',{x1:l,x2:w-r,y1:yy,y2:yy,stroke:'currentColor',opacity:.12,'stroke-dasharray':'3 4'});label(s,l-7,yy+4,number(v),{'text-anchor':'end',opacity:.65});}if(!largest)label(s,400,110,'Нет событий за период',{'text-anchor':'middle',opacity:.7});const step=pw/Math.max(1,rows.length),x=i=>l+step*(i+.5);if(opts.stacked){rows.forEach((row,i)=>{let sum=0;keys.forEach(k=>{const v=row[k.key]||0;if(v){const bar=append(s,'rect',{x:x(i)-step*.32,y:y(sum+v),width:Math.max(.5,step*.64),height:ph*v/max,fill:k.color,rx:1});append(bar,'title',{},row.t+' '+k.label+': '+v);}sum+=v;});});}else{keys.forEach((k,i)=>{const pts=rows.map((row,j)=>x(j)+','+y(row[k.key]||0));if(!pts.length)return;if(i===0&&opts.area){append(s,'path',{d:'M'+pts.join(' L')+' L'+x(rows.length-1)+','+y(0)+' L'+x(0)+','+y(0)+' Z',fill:k.color,opacity:.13});}append(s,'polyline',{points:pts.join(' '),fill:'none',stroke:k.color,'stroke-width':2.5,'stroke-linejoin':'round'});if(pts.length===1)append(s,'circle',{cx:x(0),cy:y(rows[0][k.key]||0),r:3,fill:k.color});});}
  const indexes=[...new Set([0,Math.floor((rows.length-1)/4),Math.floor((rows.length-1)/2),Math.floor((rows.length-1)*.75),rows.length-1])].filter(i=>i>=0&&i<rows.length);indexes.forEach(i=>{const d=new Date(rows[i].t),o=opts.minute?{hour:'2-digit',minute:'2-digit'}:opts.hour?{day:'2-digit',month:'2-digit',hour:'2-digit'}:{day:'2-digit',month:'2-digit',timeZone:'UTC'};label(s,x(i),h-10,d.toLocaleString('ru-RU',o),{'text-anchor':i===0?'start':i===rows.length-1?'end':'middle',opacity:.7});});legend(host,keys.map(k=>({label:k.label,color:k.color})));}
  function mergeSeries(a,b,ak,bk){const map=new Map();a.forEach(r=>map.set(r.t,{t:r.t,[ak]:r.count??((r.high||0)+(r.medium||0)+(r.low||0))}));b.forEach(r=>map.set(r.t,{...(map.get(r.t)||{t:r.t}),[bk]:r.count??((r.high||0)+(r.medium||0)+(r.low||0))}));return [...map.values()].sort((x,y)=>x.t.localeCompare(y.t));}
  function padded(rows,start,end,bucket){const map=new Map(rows.map(r=>[new Date(r.t).getTime(),r])),d=new Date(start);d.setUTCSeconds(0,0);if(bucket!=='minute')d.setUTCMinutes(0);if(!['hour','minute'].includes(bucket))d.setUTCHours(0);if(bucket==='week')d.setUTCDate(d.getUTCDate()-((d.getUTCDay()+6)%7));if(bucket==='month')d.setUTCDate(1);const result=[];while(d<new Date(end)&&result.length<1500){result.push({t:d.toISOString(),...(map.get(d.getTime())||{})});if(bucket==='month')d.setUTCMonth(d.getUTCMonth()+1);else d.setTime(d.getTime()+({minute:60000,hour:3600000,day:86400000,week:604800000}[bucket]||86400000));}return result;}
  function minuteSeries(data){const end=new Date(data.updated);end.setUTCSeconds(0,0);end.setUTCMinutes(end.getUTCMinutes()+1);return padded(mergeSeries(data.traffic,data.incidents,'mail','incidents'),new Date(end.getTime()-60*60000),end,'minute');}
  function heat(host,rows){const s=chart(host,520,178,'Инциденты по дням недели и часам (UTC)');const max=Math.max(1,...rows.map(r=>r.count)),map=new Map(rows.map(r=>[r.day+':'+r.hour,r.count]));['Пн','Вт','Ср','Чт','Пт','Сб','Вс'].forEach((day,i)=>{label(s,27,19+i*21,day,{'text-anchor':'end',opacity:.7});for(let j=0;j<24;j++){const v=map.get((i+1)+':'+j)||0;const r=append(s,'rect',{x:35+j*19,y:5+i*21,width:16,height:17,rx:2,fill:'#6366f1',opacity:v?.15+.85*v/max:.07});append(r,'title',{},day+' '+String(j).padStart(2,'0')+':00 UTC — '+v);}});[0,6,12,18,23].forEach(i=>label(s,43+i*19,171,String(i).padStart(2,'0'),{'text-anchor':'middle',opacity:.7}));legend(host,[{label:'Интенсивность инцидентов (0 → '+max+')',color:'#6366f1'}]);}
  function categories(root,host,rows){const wrap=el('div','ui-table-scroll'),t=el('table','ui-data-table');const head=t.createTHead().insertRow();['Категория','Писем','Инцидентов'].forEach(n=>head.append(el('th','',n)));const body=t.createTBody();rows.forEach(r=>{const tr=body.insertRow(),a=el('a','',r.name);a.href=link(root,'/incidents/',{category:r.id,status:''});tr.insertCell().append(a);tr.insertCell().textContent=number(r.messages);tr.insertCell().textContent=number(r.count);});if(!rows.length){const c=body.insertRow().insertCell();c.colSpan=3;c.textContent='Нет действующих оснований за период';}wrap.append(t);host.replaceChildren(wrap);}
  function flow(host,data){const s=chart(host,900,365,'Прохождение почтового трафика');const f=data.flow,total=Math.max(1,f.total);const left=data.directions.map((r,i)=>({...r,label:directions[r.key],color:colors[r.key],y:44+i*84}));const right=[{label:'Без инцидентов',n:f.no_incident,c:'#4ade80'},{label:'LOW',n:f.low,c:colors.LOW},{label:'MEDIUM',n:f.medium,c:colors.MEDIUM},{label:'HIGH',n:f.high,c:colors.HIGH},{label:'В обработке / неполный',n:Math.max(0,f.total-f.analyzed),c:'#94a3b8'}];left.forEach(r=>{const d='M230 '+r.y+' C335 '+r.y+',320 182,407 182';append(s,'path',{d,stroke:r.color,'stroke-width':r.count?Math.max(2,52*r.count/total):1,opacity:r.count?.36:.12,fill:'none'});if(r.count)append(s,'path',{d,stroke:r.color,'stroke-width':2,class:'analytics-flow-pulse'});append(s,'rect',{x:218,y:r.y-18,width:7,height:36,rx:3,fill:r.color});label(s,205,r.y-4,r.label,{'text-anchor':'end',style:'font-size:16px'});label(s,205,r.y+15,number(r.count),{'text-anchor':'end',style:'font-size:15px;font-weight:650;fill:'+r.color});});right.forEach((r,i)=>{const y=35+i*72,d='M493 182 C580 182,575 '+y+',659 '+y;append(s,'path',{d,stroke:r.c,'stroke-width':r.n?Math.max(2,52*r.n/total):1,opacity:r.n?.35:.12,fill:'none'});if(r.n)append(s,'path',{d,stroke:r.c,'stroke-width':2,class:'analytics-flow-pulse'});append(s,'rect',{x:661,y:y-18,width:7,height:36,rx:3,fill:r.c});label(s,680,y-4,r.label,{style:'font-size:15px'});label(s,680,y+15,number(r.n),{style:'font-size:15px;font-weight:650;fill:'+r.c});});append(s,'rect',{x:393,y:119,width:114,height:126,rx:13,fill:'#1e293b',stroke:'#60a5fa','stroke-width':1.5});append(s,'path',{d:'M450 132l-16 7v14c0 12 16 20 16 20s16-8 16-20v-14z M442 151l6 6 11-13',stroke:'#60a5fa',fill:'none','stroke-width':2});label(s,450,198,'MICE',{'text-anchor':'middle',style:'font-size:22px;font-weight:700'});label(s,450,218,'DLP-анализ',{'text-anchor':'middle',opacity:.75});}
  function render(root,data){const f=data.flow;root.querySelectorAll('[data-chart]').forEach(host=>{switch(host.dataset.chart){
    case 'period':host.textContent='Период: '+new Date(data.start).toLocaleString('ru-RU')+' — '+new Date(data.end).toLocaleString('ru-RU');break;
    case 'kpis':kpis(host,[{label:'Получено писем',value:f.total,href:link(root,'/messages/')},{label:'Проанализировано',value:f.analyzed,href:link(root,'/messages/',{status:'ANALYZED'})},{label:'Инцидентов',value:data.total,href:link(root,'/incidents/',{status:''})},{label:'Доля писем с инцидентами',value:data.rate,suffix:'%',href:link(root,'/messages/',{incidents:'yes'})}]);break;
    case 'live-kpis':kpis(host,[{label:'Писем сегодня',value:f.total,color:'#93c5fd',icon:'mail'},{label:'Проверено',value:f.analyzed,color:colors.LOW,icon:'shield'},{label:'В обработке',value:f.pending,color:colors.MEDIUM,icon:'activity'},{label:'HIGH · обработанные письма',value:f.high,color:colors.HIGH,icon:'alert'}]);break;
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
    case 'flow':if(host.dataset.values!==JSON.stringify([f,data.directions])){flow(host,data);host.dataset.values=JSON.stringify([f,data.directions]);}break;
    case 'live-timeline':timeline(host,minuteSeries(data),[{key:'mail',label:'Почтовый трафик',color:'#60a5fa'},{key:'incidents',label:'Инциденты',color:colors.HIGH}],{area:true,minute:true});break;
    case 'events':{const previous=new Set(JSON.parse(host.dataset.events||'[]'));const keys=data.events.map(e=>e.id);host.replaceChildren(...data.events.map((e,i)=>{const d=el('div','analytics-event'+(previous.has(keys[i])?'':' new-event')),badge=el('b','',e.kind);badge.style.color=colors[e.kind]||'#93c5fd';const text=el('div');text.append(el('strong','',e.label),el('small','',e.detail));d.append(el('small','',new Date(e.time).toLocaleTimeString('ru-RU')),badge,text);return d;}));host.dataset.events=JSON.stringify(keys);if(!data.events.length)host.append(el('p','muted','За последние 60 минут новых событий нет'));break;}
  }});const stamp=root.querySelector('[data-live-time]');if(stamp)stamp.textContent='Обновлено: '+new Date(data.updated).toLocaleTimeString('ru-RU');}
  let poll=null;
  function initialize(){
    const root=document.querySelector('[data-analytics-root]');
    if(poll&&(!root||poll.root!==root)){clearInterval(poll.timer);poll.controller?.abort();poll=null;}
    if(!root||root.dataset.analyticsReady)return;
    root.dataset.analyticsReady='1';
    const data=JSON.parse(root.querySelector('#mice-analytics-data').textContent);
    render(root,data);
    root.querySelector('[data-print-report]')?.addEventListener('click',()=>window.print());
    if(root.dataset.tab!=='live')return;
    const screen=root.querySelector('[data-live-screen]'),status=root.querySelector('[data-live-status]');
    const fullscreen=root.querySelector('[data-live-fullscreen]');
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
    const state={root,timer:null,controller:null};poll=state;
    async function refresh(){
      if(!root.isConnected||document.hidden||state.controller)return;
      state.controller=new AbortController();
      const timeout=setTimeout(()=>state.controller?.abort(),12000);
      try{
        const res=await fetch(root.dataset.url+'?live_data=1',{credentials:'same-origin',cache:'no-store',signal:state.controller.signal});
        if(!res.ok||!res.headers.get('content-type')?.includes('application/json'))throw Error('snapshot');
        const next=await res.json();
        if(root.isConnected){render(root,next);status.textContent='● LIVE';status.classList.remove('stale');}
      }catch(e){if(root.isConnected){status.textContent='● Нет обновления';status.classList.add('stale');}}
      finally{clearTimeout(timeout);state.controller=null;}
    }
    state.timer=setInterval(refresh,5000);
  }
  document.addEventListener('DOMContentLoaded',initialize);document.addEventListener('htmx:afterSettle',initialize);
})();

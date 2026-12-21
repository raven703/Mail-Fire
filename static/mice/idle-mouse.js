(() => {
  const user = document.documentElement.dataset.uiUser;
  if (!user) return;
  const prefix = 'mice.options.' + user + '.';
  let timer, frame, canvas, pen, last = 0, hiddenUntil = 0, gnawUntil = 0;
  let mouse, goal, holes, enabled, delay;
  const point = () => ({x:40+Math.random()*(innerWidth-80), y:38+Math.random()*(innerHeight-76)});
  const distance = p => Math.hypot(p.x-mouse.x,p.y-mouse.y);
  function oval(x,y,w,h,color) {
    pen.beginPath();
    pen.ellipse(x,y,w,h,0,0,2*Math.PI);
    pen.fillStyle=color;
    pen.fill();
  }
  function drawMouse(now) {
    pen.save();
    pen.translate(mouse.x,mouse.y);
    pen.scale(mouse.facing,1);
    const step = Math.sin(now/48);
    pen.lineWidth=2;
    pen.strokeStyle='#dc869b';
    pen.beginPath();
    pen.moveTo(-12,1);
    pen.bezierCurveTo(-31,11,-23,-10,-34,-6+step*3);
    pen.stroke();
    for(const side of [-1,1]) oval(side*9+step*3,9,5,2,'#ee9aaa');
    oval(-3,0,16,11,'#4060a7');
    oval(0,4,12,6,'#acddfc');
    pen.translate(10,gnawUntil ? step*2 : -3);
    oval(0,0,12,10,'#557cc6');
    oval(-5,-9,7,7,'#4060a7');
    oval(-5,-9,4.5,4.5,'#ffb3c3');
    oval(6,4,8,5,'#dcf2ff');
    oval(5,-2,2.7,3.8,'#12244b');
    oval(6,-3,1,1,'white');
    oval(14,3,2.6,2.1,'#e76a91');
    pen.restore();
  }
  function tick(now) {
    const dt=Math.min(50,now-last);
    last=now;
    frame=requestAnimationFrame(tick);
    pen.clearRect(0,0,canvas.width,canvas.height);
    for(const hole of holes){
      const scale=Math.min(1,(now-hole.born)/650);
      oval(hole.x,hole.y,21*scale,13*scale,'#97accb');
      oval(hole.x,hole.y+1,19*scale,11*scale,'#172541');
    }
    if(now<hiddenUntil)return;
    if(hiddenUntil){
      hiddenUntil=0;
      goal=point();
    }
    const d=distance(goal);
    if(gnawUntil){
      if(now>=gnawUntil){gnawUntil=0;goal=point();}
    }else if(d<3){
      if(goal.born!==undefined){hiddenUntil=now+1800;return;}
      if(holes.length===4)holes.shift();
      holes.push({...goal,born:now});
      gnawUntil=now+750;
    }else{
      const k=Math.min(1,dt*(goal.born===undefined ? .085 : .36)/d);
      mouse.facing=goal.x>mouse.x?1:-1;
      mouse.x+=(goal.x-mouse.x)*k;
      mouse.y+=(goal.y-mouse.y)*k;
    }
    drawMouse(now);
  }
  function start() {
    timer=null;
    if(document.hidden||!enabled||canvas||innerWidth<100||innerHeight<100)return;
    canvas=document.createElement('canvas');
    canvas.width=innerWidth;
    canvas.height=innerHeight;
    canvas.setAttribute('aria-hidden','true');
    canvas.className='mice-idle';
    pen=canvas.getContext('2d');
    document.body.append(canvas);
    last=performance.now();
    mouse={...point(),facing:1};
    holes=[{...mouse,born:last-700}];
    goal=point();
    frame=requestAnimationFrame(tick);
  }
  function reset() {
    clearTimeout(timer);
    if(canvas){
      cancelAnimationFrame(frame);
      canvas.remove();
      canvas=null;
      gnawUntil=hiddenUntil=0;
    }
    if(enabled&&!document.hidden)timer=setTimeout(start,delay);
  }
  function configure(){
    try {
      enabled=localStorage.getItem(prefix+'mouse')==='1';
      delay=60000*Math.min(120,Math.max(1,Number(localStorage.getItem(prefix+'minutes'))||5));
    } catch (_) {enabled=false;}
    reset();
  }
  document.addEventListener('pointermove',e=>{
    if(!enabled)return;
    if(!canvas){reset();return;}
    if(!hiddenUntil && distance({x:e.clientX,y:e.clientY})<115){
      gnawUntil=0;
      goal=holes.reduce((a,b)=>distance(a)<distance(b)?a:b);
    }
  },{passive:true});
  for(const name of ['keydown','pointerdown','wheel','visibilitychange','mice:preferences']){
    document.addEventListener(name,name==='mice:preferences'?configure:reset,{capture:true,passive:true});
  }
  window.addEventListener('resize',reset);
  window.addEventListener('storage',e=>{if(e.key?.startsWith(prefix))configure();});
  configure();
})();

(() => {
  const user = document.documentElement.dataset.uiUser;
  if (!user) return;
  let timer, frame, canvas, pen, last, enabled, delay;
  let mouse, goal, holes, home, cheese, nextDrop, phase, since;
  const point = () => ({x:40+Math.random()*(innerWidth-80), y:38+Math.random()*(innerHeight-76)});
  const distance = p => Math.hypot(p.x-mouse.x,p.y-mouse.y);
  const reach = 25;
  function oval(x,y,w,h,color) {
    pen.beginPath();
    pen.ellipse(x,y,w,h,0,0,2*Math.PI);
    pen.fillStyle=color;
    pen.fill();
  }
  function newHole(now) {
    return {x:mouse.x, y:mouse.y, born:now, size:[.85, 1, 1.15][Math.floor(Math.random()*3)]};
  }
  function drawHole(hole, now) {
    const scale = hole.size * Math.min(1, (now-hole.born)/650);
    pen.save();
    pen.translate(hole.x, hole.y+11);
    pen.scale(scale, scale);
    // Short skirting board and a gnawed edge around the arched opening.
    pen.lineCap='round';
    pen.lineWidth=2;
    pen.strokeStyle='#9cb1ce';
    pen.beginPath();
    pen.moveTo(-26,-1);
    pen.lineTo(26,-1);
    pen.stroke();
    pen.beginPath();
    pen.moveTo(-17,0);
    pen.lineTo(-17,-12);
    pen.quadraticCurveTo(-17,-21,-10,-26);
    pen.quadraticCurveTo(-5,-22,-5,-28.3);
    pen.quadraticCurveTo(6,-32,14,-22);
    pen.quadraticCurveTo(10,-18,16.5,-17);
    pen.quadraticCurveTo(17,-15,17,-12);
    pen.lineTo(17,0);
    pen.fillStyle='#809abb';
    pen.fill();
    pen.beginPath();
    pen.arc(0,-12,14,Math.PI,2*Math.PI);
    pen.lineTo(14,0);
    pen.lineTo(-14,0);
    const shade=pen.createLinearGradient(0,-26,0,0);
    shade.addColorStop(0,'#101c36');
    shade.addColorStop(1,'#24395b');
    pen.fillStyle=shade;
    pen.fill();
    pen.restore();
  }
  function drawCheese(x,y,angle) {
    pen.save();
    pen.translate(x,y);
    pen.rotate(angle);
    // Half a wheel: flat cut face, round rind and an inset top.
    pen.beginPath();
    pen.moveTo(-10,-3);
    pen.lineTo(-10,4);
    pen.quadraticCurveTo(-3,6,6,7);
    pen.quadraticCurveTo(10,6,10,3);
    pen.lineTo(10,-4);
    pen.fillStyle='#ffb426';
    pen.fill();
    pen.beginPath();
    pen.moveTo(-10,-3);
    pen.bezierCurveTo(-7,-10,11,-7,10,-4);
    pen.quadraticCurveTo(10,-1,6,0);
    pen.closePath();
    pen.fillStyle='#ffdf55';
    pen.fill();
    for(const [cx,cy,r] of [[-4,-4,2],[3,-3,1.5],[-6,1,1.6],[0,2.5,2],[6,4,1]]){
      oval(cx,cy,r,cy<0?r*.55:r,'#dc7909');
    }
    pen.restore();
  }
  function drawMouse(now) {
    pen.save();
    const entering=phase==='enter';
    const progress=entering ? Math.min(1,(now-since)/480) : 0;
    if(entering){
      // The centre of the doorway occludes the nose, body and finally the tail.
      pen.translate(home.x,home.y+11);
      pen.scale(mouse.facing,1);
      pen.beginPath();
      pen.rect(-90,-45,90,50);
      pen.clip();
      const scale=1-progress*.38;
      pen.translate(-36+62*progress,-11*scale);
      pen.scale(scale,scale);
    }else{
      pen.translate(mouse.x,mouse.y);
      pen.scale(mouse.facing,1);
    }
    const step = phase==='notice' || phase==='grab' ? 0 : Math.sin(now/48);
    pen.lineWidth=2;
    pen.strokeStyle='#dc869b';
    pen.beginPath();
    pen.moveTo(-12,1);
    pen.bezierCurveTo(-31,11,-23,-10,-34,-6+step*3);
    pen.stroke();
    for(const side of [-1,1]) oval(side*9+step*3,9,5,2,'#ee9aaa');
    oval(-3,0,16,11,'#4060a7');
    oval(0,4,12,6,'#acddfc');
    pen.save();
    pen.translate(10,phase==='dig' ? step*2 : phase==='notice' ? -6 : -3);
    oval(0,0,12,10,'#557cc6');
    oval(-5,-9,7,7,'#4060a7');
    oval(-5,-9,4.5,4.5,'#ffb3c3');
    oval(6,4,8,5,'#dcf2ff');
    oval(5,-2,2.7,3.8,'#12244b');
    oval(6,-3,1,1,'white');
    oval(14,3,2.6,2.1,'#e76a91');
    pen.restore();
    if(cheese?.held){
      const lift=phase==='grab' ? Math.min(1,(now-since)/180) : 1;
      const y=7-lift*3+step*.8;
      // Keep the cheese in the paws through a change of direction.
      const turn=phase==='return' && cheese.side!==mouse.facing ? Math.min(1,(now-since)/180) : 1;
      const x=-reach*Math.cos(Math.PI*turn);
      drawCheese(x,y,step*.08);
      oval(x-9,y+1,3.5,2.3,'#ee9aaa');
    }
    pen.restore();
  }
  function change(state,now) {
    phase=state;
    since=now;
  }
  function move(dt,speed) {
    const d=distance(goal);
    const k=d ? Math.min(1,dt*speed/d) : 1;
    mouse.x+=(goal.x-mouse.x)*k;
    mouse.y+=(goal.y-mouse.y)*k;
    return k===1;
  }
  function drop(now) {
    // Prefer open space far enough from the mouse to give it a run-up.
    let p;
    for(let i=0;i<12;i++){
      p=point();
      if(distance(p)>100 && holes.every(h=>Math.hypot(h.x-p.x,h.y-p.y)>52))break;
    }
    mouse.facing=p.x<mouse.x ? -1 : 1;
    cheese={x:p.x,y:-10,floor:p.y+7,vy:0,bounces:0,held:false};
    goal={x:p.x-mouse.facing*reach,y:p.y};
    change('notice',now);
  }
  function fall(dt) {
    if(cheese.landed)return;
    const gravity=.0028;
    cheese.y+=cheese.vy*dt+gravity*dt*dt/2;
    cheese.vy+=gravity*dt;
    if(cheese.y>=cheese.floor){
      cheese.y=cheese.floor;
      cheese.vy=-Math.min(.24,cheese.vy*.28);
      if(++cheese.bounces===2)cheese.landed=true;
    }
  }
  function returnHome(now) {
    home=holes.reduce((a,b)=>distance(a)<distance(b)?a:b);
    mouse.facing=home.x>mouse.x ? 1 : -1;
    goal={x:home.x-mouse.facing*36,y:home.y};
    change('return',now);
  }
  function tick(now) {
    const dt=Math.min(50,now-last);
    last=now;
    frame=requestAnimationFrame(tick);
    pen.clearRect(0,0,canvas.width,canvas.height);
    for(const hole of holes)drawHole(hole,now);
    if(cheese && !cheese.held)fall(dt);
    const elapsed=now-since;
    switch(phase){
      case 'roam':
        if(now>=nextDrop)drop(now);
        else if(move(dt,.085)){
          if(holes.length===4)holes.shift();
          holes.push(newHole(now));
          change('dig',now);
        }
        break;
      case 'dig':
        if(elapsed>=750){goal=point();change('roam',now);}
        break;
      case 'notice':
        if(elapsed>=320)change('chase',now);
        break;
      case 'chase':
        if(move(dt,.36) && cheese.landed){
          cheese.held=true;
          cheese.side=mouse.facing;
          change('grab',now);
        }
        break;
      case 'grab':
        if(elapsed>=240)returnHome(now);
        break;
      case 'return':
        if(cheese && cheese.side!==mouse.facing && elapsed<180)break;
        if(move(dt,cheese ? .22 : .36))change('enter',now);
        break;
      case 'enter':
        if(elapsed>=480){
          mouse={x:home.x,y:home.y,facing:-mouse.facing};
          cheese=null;
          change('hidden',now);
        }
        break;
      case 'hidden':
        if(elapsed<1800)return;
        nextDrop=now+14000+Math.random()*14000;
        goal=point();
        change('roam',now);
        break;
    }
    if(phase==='hidden')return;
    if(phase==='roam' && Math.abs(goal.x-mouse.x)>1)mouse.facing=goal.x>mouse.x?1:-1;
    if(cheese && !cheese.held)drawCheese(cheese.x,cheese.y,cheese.landed ? 0 : .18*Math.sin(now/95));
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
    holes=[newHole(last-700)];
    nextDrop=last+5000+Math.random()*4000;
    change('roam',last);
    goal=point();
    frame=requestAnimationFrame(tick);
  }
  function reset() {
    clearTimeout(timer);
    if(canvas){
      cancelAnimationFrame(frame);
      canvas.remove();
      canvas=null;
      cheese=home=null;
    }
    if(enabled&&!document.hidden)timer=setTimeout(start,delay);
  }
  function configure(){
    try {
      enabled=window.micePreferences.get('mouse')==='1';
      delay=60000*Math.min(120,Math.max(1,Number(window.micePreferences.get('minutes'))||5));
    } catch (_) {enabled=false;}
    reset();
  }
  document.addEventListener('pointermove',e=>{
    if(!enabled)return;
    if(!canvas){reset();return;}
    if(['roam','dig','notice','chase','grab'].includes(phase)){
      if(!cheese?.held)cheese=null;
      returnHome(performance.now());
    }
  },{passive:true});
  for(const name of ['keydown','pointerdown','wheel','visibilitychange','mice:preferences']){
    document.addEventListener(name,name==='mice:preferences'?configure:reset,{capture:true,passive:true});
  }
  window.addEventListener('resize',reset);
  configure();
})();

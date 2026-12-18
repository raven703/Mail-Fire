const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(require('node:path').join(__dirname,'../static/mice/dialogs.js'),'utf8');
function setup() {
  const handlers = {}, notices = [];
  class Node {
    constructor(){this.dataset={};this.handlers={};this.children=[];this.style={};this.isConnected=true;}
    addEventListener(name,fn){this.handlers[name]=fn;}
    append(...nodes){this.children.push(...nodes);}
    setAttribute(){}
    hasAttribute(){return false;}
    querySelector(){return null;}
    querySelectorAll(){return [];}
    showModal(){this.open=true;}
    focus(){}
    close(value){this.open=false;this.returnValue=value;this.handlers.close?.();}
    remove(){this.isConnected=false;}
  }
  const dialog=new Node(), form=new Node(), body=new Node();
  body.append=node=>notices.push(node);
  dialog.querySelectorAll=s=>s==='form.editor-dialog-layout'?[form]:[];
  let submits=0;
  form.requestSubmit=submitter=>{
    const e={submitter,preventDefault(){this.cancelled=true;}};
    form.handlers.submit(e);
    if(!e.cancelled)submits++;
  };
  const document={body,activeElement:null,createElement:()=>new Node(),querySelectorAll:()=>[dialog],
    addEventListener:(k,fn)=>handlers[k]=fn};
  vm.runInNewContext(source,{document});
  handlers.DOMContentLoaded();
  const button={dataset:{confirm:'Delete?',confirmLabel:'Удалить'},value:'delete'};
  const click=()=>{
    const e={submitter:button,preventDefault(){this.cancelled=true;}};
    const done=form.handlers.submit(e);
    assert.equal(e.cancelled,true);
    return done;
  };
  return {dialog,notices,click,submits:()=>submits};
}
test('cancel is safe and repeated submits do not open duplicate confirmation',async()=>{
  const s=setup();
  const done=s.click(); await s.click();
  assert.equal(s.notices.length,1);
  const notice=s.notices[0];
  assert.equal(notice.className,'editor-dialog');
  assert.equal(notice.children[0].children[2].children[1].textContent,'Отмена');
  notice.close('no'); await done;
  assert.equal(s.submits(),0);
  assert.notEqual(s.dialog.dataset.busy,'true');
});
test('accepted confirmation submits original action once',async()=>{
  const s=setup();const done=s.click();
  const notice=s.notices[0];
  assert.equal(notice.children[0].children[2].children[0].textContent,'Удалить');
  notice.close('yes'); await done;
  assert.equal(s.submits(),1);
  assert.equal(s.dialog.dataset.busy,'true');
});

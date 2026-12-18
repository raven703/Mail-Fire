const assert = require("node:assert/strict");
const test = require("node:test");
const { preference, nextSort, sortedRows, historyData } = require("../static/mice/resource-monitoring.js");
const row = (name, data) => ({ dataset: { name, ...data } });
const names = rows => rows.map(item => item.dataset.name);

test("sort directions and invalid saved preferences", () => {
  assert.deepEqual(preference(null), { column: "name", direction: "asc" });
  assert.deepEqual(preference('{"column":"cpu","direction":"wrong"}'), { column: "name", direction: "asc" });
  let state = nextSort(preference(null), "cpu");
  assert.deepEqual(state, { column: "cpu", direction: "desc" });
  state = nextSort(state, "cpu");
  assert.equal(state.direction, "asc");
  assert.equal(nextSort(state, "state").direction, "asc");
  assert.deepEqual(preference(JSON.stringify(state)), state);
});
test("all numeric columns sort globally, preserve zero, put unknowns last in both directions", () => {
  for (const column of ["cpu", "ram", "ramPercent", "peak", "pids", "oom", "kill"]) {
    const rows = [row("web",{[column]:"9.5"}), row("missing",{[column]:""}), row("parser",{[column]:"100"}), row("db",{[column]:"0"}), row("beat",{[column]:"9.5"})];
    assert.deepEqual(names(sortedRows(rows,{column,direction:"desc"})), ["parser","beat","web","db","missing"]);
    assert.deepEqual(names(sortedRows(rows,{column,direction:"asc"})), ["db","beat","web","parser","missing"]);
    assert.equal(rows[0].dataset.name, "web");
  }
});
test("name and state sorts use the requested direction", () => {
  const rows = [row("web",{state:"Поступают замеры"}), row("db",{state:"Доступен"}), row("analysis",{state:"Доступен"})];
  assert.deepEqual(names(sortedRows(rows,{column:"name",direction:"desc"})), ["web","db","analysis"]);
  assert.deepEqual(names(sortedRows(rows,{column:"state",direction:"asc"})), ["analysis","db","web"]);
  assert.deepEqual(names(sortedRows(rows,{column:"state",direction:"desc"})), ["web","analysis","db"]);
});
test("history reflects time and missing samples without zero-fill; CPU above 100 and RAM units", () => {
  const rows = [row("x",{at:"50",cpu:"150",ram:"2097152"}), row("x",{at:"20",cpu:"",ram:""}), row("x",{at:"10",cpu:"0",ram:"0"})];
  const cpu = historyData(rows,"cpu");
  assert.equal(cpu.max,150);
  assert.equal(cpu.mean,75);
  assert.equal(cpu.dots.length,2);
  assert.equal(cpu.path.match(/M/g).length,2);
  assert.equal(historyData(rows,"ram").peak,2);
  assert.equal(historyData([row("x",{cpu:""})],"cpu"),null);
});

// Minimal DOM double for the delegated controls and replacement lifecycle.
// No browser, application services, or external dependencies are required.
test("inline history follows sorting and polling; navigation initializes a fresh table", () => {
  const fs = require("node:fs"), vm = require("node:vm");
  const handlers = {}, storage = new Map();
  let activeRoot, activeElement;
  class Element {
    constructor(tag, data = {}, id = "", classes = []) {
      this.tag=tag; this.dataset=data; this.id=id; this.children=[]; this.attrs={};
      this.classes=new Set(classes);
      this.classList={toggle:(name,on)=>on?this.classes.add(name):this.classes.delete(name)};
      this.open=false; this.hidden=false; this.scrollLeft=0; this.scrollTop=0;
    }
    get parentElement(){return this.parent;}
    get cells(){return this.children;}
    append(node){node.remove(); this.children.push(node); node.parent=this;}
    remove(){if(this.parent){this.parent.children.splice(this.parent.children.indexOf(this),1);this.parent=null;}}
    after(node){node.remove(); const parent=this.parent;parent.children.splice(parent.children.indexOf(this)+1,0,node);node.parent=parent;}
    matches(selector){
      if(selector.startsWith("#")) return this.id===selector.slice(1);
      if(selector.startsWith(".")) return this.classes.has(selector.slice(1));
      if(selector==="details.resource-item") return this.tag==="details"&&this.classes.has("resource-item");
      if(selector.startsWith("[data-")) {
        const name=selector.slice(6,-1).replace(/-([a-z])/g,(_,c)=>c.toUpperCase());
        return Object.hasOwn(this.dataset,name);
      }
      return this.tag===selector;
    }
    querySelectorAll(selector){
      return this.children.flatMap(child=>[...(child.matches(selector)?[child]:[]),...child.querySelectorAll(selector)]);
    }
    querySelector(selector){return this.querySelectorAll(selector)[0]||null;}
    closest(selector){return this.matches(selector)?this:this.parent?.closest(selector)||null;}
    contains(node){return node===this||this.children.some(child=>child.contains(node));}
    setAttribute(name,value){this.attrs[name]=String(value);}
    focus(){activeElement=this;}
  }
  function fixture(){
    const root=new Element("section"), scroll=new Element("div",{},"",["resource-table-scroll"]);
    const header=new Element("tr"), body=new Element("tbody",{resourceBody:""});
    const bank=new Element("div",{resourceHistoryBank:""}), help=new Element("details",{},"resource-help");
    root.append(help);root.append(scroll);scroll.append(header);scroll.append(body);root.append(bank);
    for(const column of ["name","state","cpu","ram","ramPercent","peak","pids","oom","kill"]){
      const th=new Element("th",{resourceColumn:column}), link=new Element("a",{resourceSort:column});
      link.append(new Element("span",{sortArrow:""}));th.append(link);header.append(th);
    }
    for(const [name,cpu] of [["web","80"],["analysis","1"],["db","9"]]){
      const row=new Element("tr",{resourceRow:"",name,cpu,state:"Доступен"});
      row.append(new Element("a",{resourceDiagnostic:""}));body.append(row);
      bank.append(new Element("details",{},"resource-"+name,["resource-item"]));
    }
    return root;
  }
  activeRoot=fixture(); activeElement=new Element("body");
  const doc={
    body:{addEventListener:(name,fn)=>handlers[name]=fn},
    querySelector:()=>activeRoot,
    getElementById:id=>activeRoot?.querySelector("#"+id),
    createElement:tag=>new Element(tag),
    get activeElement(){return activeElement;},
  };
  vm.runInNewContext(fs.readFileSync(require.resolve("../static/mice/resource-monitoring.js"),"utf8"),{
    document:doc, Intl, localStorage:{getItem:key=>storage.get(key),setItem:(key,value)=>storage.set(key,value)},
  });
  const click=target=>handlers.click({target,preventDefault(){}});
  const bodyOrder=root=>root.querySelector("[data-resource-body]").children.map(row=>row.dataset.name||"detail");
  assert.deepEqual(bodyOrder(activeRoot),["analysis","db","web"]);
  const web=activeRoot.querySelectorAll("[data-resource-row]").find(row=>row.dataset.name==="web");
  click(web.querySelector("[data-resource-diagnostic]"));
  assert.deepEqual(bodyOrder(activeRoot),["analysis","db","web","detail"]);
  assert.equal(web.querySelector("[data-resource-diagnostic]").attrs["aria-expanded"],"true");
  click(activeRoot.querySelectorAll("[data-resource-sort]").find(link=>link.dataset.resourceSort==="cpu"));
  assert.deepEqual(bodyOrder(activeRoot),["web","detail","db","analysis"]);
  const oldScroll=activeRoot.querySelector(".resource-table-scroll");
  oldScroll.scrollTop=77;oldScroll.scrollLeft=19;
  activeRoot.querySelector("#resource-help").open=true;
  activeElement=web.querySelector("[data-resource-diagnostic]");
  handlers["htmx:beforeSwap"]({detail:{target:{id:"monitor-live"}}});
  activeRoot=fixture();
  handlers["htmx:afterSwap"]({detail:{target:{id:"monitor-live"}}});
  assert.deepEqual(bodyOrder(activeRoot),["web","detail","db","analysis"]);
  assert.equal(activeRoot.querySelector(".resource-table-scroll").scrollTop,77);
  assert.equal(activeRoot.querySelector(".resource-table-scroll").scrollLeft,19);
  assert.equal(activeRoot.querySelector("#resource-help").open,true);
  assert.equal(activeElement.closest("[data-resource-row]").dataset.name,"web");
  activeRoot.querySelector("#resource-web").open=false;
  handlers.toggle({target:activeRoot.querySelector("#resource-web")});
  assert.deepEqual(bodyOrder(activeRoot),["web","db","analysis"]);
  activeRoot=null;
  handlers["htmx:afterSwap"]({detail:{target:{id:"mice-content"}}});
  activeRoot=fixture();
  handlers["htmx:afterSwap"]({detail:{target:{id:"mice-content"}}});
  assert.deepEqual(bodyOrder(activeRoot),["web","db","analysis"]);
  assert.equal(activeRoot.querySelector("[data-resource-history-bank]").hidden,true);
});

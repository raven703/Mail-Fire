const assert = require("node:assert/strict");
const test = require("node:test");
const vm = require("node:vm");
const fs = require("node:fs");
const code = fs.readFileSync(require.resolve("../static/mice/category-disclosures.js"), "utf8");

function group(name, open = true) {
  return {
    dataset: { categoryGroupDisclosure: name },
    open,
    matches: selector => selector === "details[data-category-group-disclosure]",
  };
}

function fixture(storage = new Map(), user = "operator", names = ["Персональные данные", "Финансы", ""], blocked = false) {
  const handlers = {}, windowHandlers = {};
  let writes = 0;
  let current;
  function replace(user, names, open = true) {
    const groups = names.map(name => group(name, open));
    current = {
      dataset: { workspaceUser: user },
      querySelectorAll: selector => selector === "details[data-category-group-disclosure]" ? groups : [],
      contains: node => groups.includes(node),
      groups,
    };
    return groups;
  }
  replace(user, names);
  vm.runInNewContext(code, {
    document: {
      getElementById: id => id === "mice-content" ? current : null,
      addEventListener: (name, handler) => { handlers[name] = handler; },
    },
    window: { addEventListener: (name, handler) => { windowHandlers[name] = handler; } },
    localStorage: {
      getItem: key => {
        if (blocked) throw Error("blocked");
        return storage.get(key) ?? null;
      },
      setItem: (key, value) => {
        if (blocked) throw Error("blocked");
        writes += 1;
        storage.set(key, value);
      },
    },
  });
  const toggle = (node, open) => {
    node.open = open;
    handlers.toggle({ target: node });
  };
  return { replace, handlers, windowHandlers, toggle, storage,
    groups: () => current.groups, writes: () => writes };
}

test("unseen groups keep the server default; only the chosen group is remembered", () => {
  const f = fixture();
  assert.deepEqual(f.groups().map(node => node.open), [true, true, true]);
  f.toggle(f.groups()[0], false);
  assert.equal(f.writes(), 1);
  assert.deepEqual(f.groups().map(node => node.open), [false, true, true]);
  const next = f.replace("operator", ["Финансы", "Персональные данные", ""]);
  f.handlers["htmx:afterSwap"]();
  assert.deepEqual(next.map(node => node.open), [true, false, true]);
  f.handlers.toggle({ target: next[1] }); // a queued restoration toggle
  assert.equal(f.writes(), 1);
});

test("filtering, editor navigation and reload preserve collapsed and expanded states", () => {
  const f = fixture();
  const original = f.groups();
  f.toggle(original[0], false);
  f.toggle(original[2], false);
  const filtered = f.replace("operator", ["Финансы"]);
  f.handlers["htmx:afterSwap"]();
  assert.equal(filtered[0].open, true);
  f.toggle(filtered[0], false);
  const back = f.replace("operator", ["", "Финансы", "Персональные данные"]);
  f.handlers["htmx:afterSwap"]();
  assert.deepEqual(back.map(node => node.open), [false, false, false]);
  f.toggle(back[2], true);
  const reloaded = fixture(f.storage);
  assert.deepEqual(reloaded.groups().map(node => node.open), [true, false, false]);
  // Events from an old detached disclosure cannot overwrite its preference.
  f.toggle(original[0], false);
  assert.equal(fixture(f.storage).groups()[0].open, true);
});

test("pending toggles are saved before DOM replacement or page navigation", () => {
  const f = fixture();
  f.groups()[0].open = false; // native toggle is queued, not delivered yet
  f.handlers["htmx:beforeSwap"]();
  const next = f.replace("operator", ["Персональные данные"]);
  f.handlers["htmx:afterSwap"]();
  assert.equal(next[0].open, false);
  next[0].open = true;
  f.windowHandlers.pagehide();
  assert.equal(fixture(f.storage).groups()[0].open, true);
});

test("operator preferences are isolated; new groups stay open", () => {
  const f = fixture();
  f.toggle(f.groups()[0], false);
  const other = f.replace("another-user", ["Персональные данные", "Новая группа"]);
  f.handlers["htmx:historyRestore"]();
  assert.deepEqual(other.map(node => node.open), [true, true]);
  const original = f.replace("operator", ["Новая группа", "Персональные данные"]);
  f.handlers["htmx:afterSwap"]();
  assert.deepEqual(original.map(node => node.open), [true, false]);
});

test("storage failure still preserves choices within HTMX navigation", () => {
  const f = fixture(new Map(), "operator", ["Финансы"], true);
  f.toggle(f.groups()[0], false);
  const next = f.replace("operator", ["Финансы"]);
  f.handlers["htmx:afterSwap"]();
  assert.equal(next[0].open, false);
  f.toggle(next[0], true);
  const restored = f.replace("operator", ["Финансы"]);
  f.handlers["htmx:historyRestore"]();
  assert.equal(restored[0].open, true);
});

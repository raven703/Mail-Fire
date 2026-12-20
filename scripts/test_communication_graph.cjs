const assert = require('node:assert/strict');
const {positions, free, dragged} = require('../static/mice/communication-graph.js');
for (let size = 1; size <= 50; size++) {
  const points = positions(size);
  assert.equal(points.length, size + 1);
  points.forEach(({x, y}, i) => assert.ok(free(points, i, x, y), 'collision at ' + size));
  assert.equal(free(points, 1, 0, 0), false);
  assert.equal(free(points, 1, 1000, 1000), true);
  if ([10, 20, 50].includes(size)) {
    const rings = new Set(points.slice(1).map(p => Math.round(Math.hypot(p.x, p.y))));
    assert.equal(rings.size, {10: 1, 20: 2, 50: 3}[size]);
  }
}
assert.equal(dragged(2, 3), false);
assert.equal(dragged(3, -4), true);
assert.equal(dragged(-6, 0), true);

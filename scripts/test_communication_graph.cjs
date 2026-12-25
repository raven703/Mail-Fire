const assert = require('node:assert/strict');
const {positions, free, dragged, edgeEndpoints, edgeMarkers} = require('../static/mice/communication-graph.js');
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

assert.deepEqual(edgeEndpoints({x:0,y:0},{x:280,y:0}), {x1:94,y1:0,x2:245,y2:0});
assert.deepEqual(edgeEndpoints({x:0,y:0},{x:0,y:-280}), {x1:0,y1:-94,x2:0,y2:-245});
assert.deepEqual(edgeEndpoints({x:10,y:20},{x:10,y:20}), {x1:10,y1:20,x2:10,y2:20});
assert.deepEqual(edgeMarkers({incoming:2,outgoing:0}, 'a'), {'marker-start':'url(#a)'});
assert.deepEqual(edgeMarkers({incoming:0,outgoing:4}, 'a'), {'marker-end':'url(#a)'});
assert.deepEqual(edgeMarkers({incoming:1,outgoing:5}, 'a'), {'marker-start':'url(#a)','marker-end':'url(#a)'});

import assert from 'node:assert/strict';
import test from 'node:test';
import { loadTs } from './load-ts.mjs';

const { routeWires } = loadTs(
  new URL('../../src/app/home/workflows/lib/route.ts', import.meta.url),
);

const card = (left, top, width = 240, height = 100) => ({
  left,
  right: left + width,
  top,
  bottom: top + height,
});

/** Corners as [x, y], to keep the expected routes short. */
const corners = (routes) =>
  Object.fromEntries(
    [...routes].map(([id, route]) => [
      id,
      {
        points: route.points.map(({ x, y }) => [x, y]),
        joints: route.joints.map(({ x, y }) => [x, y]),
        tee: route.tee && [route.tee.x, route.tee.y],
      },
    ]),
  );

test('lines keep their lanes, detours and joints', () => {
  // A variable read by three steps, one read by two, a card in the way and
  // lines that run side by side.
  const cards = [
    card(0, 0),
    card(0, 160),
    card(320, 80),
    card(0, 320),
    card(320, 320),
    card(160, 480),
  ];
  const wire = (id, net, from, out, to, into) => ({
    id,
    net,
    source: { x: cards[from].right, y: cards[from].top + out },
    target: { x: cards[to].left, y: cards[to].top + into },
    targetTop: cards[to].top,
  });
  const wires = [
    wire('a1', 'a', 0, 50, 2, 40),
    wire('a2', 'a', 0, 50, 3, 40),
    wire('a3', 'a', 0, 50, 5, 56),
    wire('b1', 'b', 1, 60, 4, 40),
    wire('b2', 'b', 1, 60, 5, 40),
    wire('c1', 'c', 2, 50, 5, 40),
    wire('d1', 'd', 3, 70, 4, 56),
  ];
  // Routes drawn before the router kept an index.
  assert.deepEqual(corners(routeWires(wires, cards)), {
    a1: {
      points: [
        [240, 50],
        [272, 50],
        [272, 120],
        [320, 120],
      ],
      joints: [[272, 120]],
      tee: [272, 120],
    },
    a2: {
      points: [
        [240, 50],
        [272, 50],
        [272, 304],
        [-16, 304],
        [-16, 360],
        [0, 360],
      ],
      joints: [[272, 304]],
      tee: [272, 304],
    },
    a3: {
      points: [
        [240, 50],
        [272, 50],
        [272, 448],
        [128, 448],
        [128, 536],
        [160, 536],
      ],
      joints: [
        [272, 120],
        [272, 304],
      ],
      tee: undefined,
    },
    b1: {
      points: [
        [240, 220],
        [264, 220],
        [264, 360],
        [320, 360],
      ],
      joints: [[264, 360]],
      tee: [264, 360],
    },
    b2: {
      points: [
        [240, 220],
        [264, 220],
        [264, 456],
        [136, 456],
        [136, 522],
        [160, 522],
      ],
      joints: [[264, 360]],
      tee: undefined,
    },
    c1: {
      points: [
        [560, 130],
        [576, 130],
        [576, 464],
        [144, 464],
        [144, 518],
        [160, 518],
      ],
      joints: [],
      tee: undefined,
    },
    d1: {
      points: [
        [240, 390],
        [256, 390],
        [256, 376],
        [320, 376],
      ],
      joints: [],
      tee: undefined,
    },
  });
});

/** The chain from #3631: each card's line runs into the card below it. */
function chain(size) {
  const cards = Array.from({ length: size + 1 }, (_, index) =>
    card(0, index * 140, 280, 100),
  );
  const wires = cards.slice(1).map((target, index) => ({
    id: `w${index}`,
    net: `n${index}`,
    source: { x: cards[index].right, y: cards[index].top + 50 },
    target: { x: target.left, y: target.top + 60 },
    targetTop: target.top,
  }));
  return { wires, cards };
}

test('routing grows about linearly with the flow', () => {
  const { wires, cards } = chain(800);
  assert.equal(routeWires(wires, cards).size, 800);
  // Sizes take turns and the best round counts, so other work evens out.
  const best = new Map([
    [400, Infinity],
    [800, Infinity],
  ]);
  for (let round = 0; round < 8; round += 1)
    for (const size of best.keys()) {
      const layout = chain(size);
      const started = performance.now();
      for (let run = 0; run < 5; run += 1)
        routeWires(layout.wires, layout.cards);
      best.set(size, Math.min(best.get(size), performance.now() - started));
    }
  const ratio = best.get(800) / best.get(400);
  // Twice the steps costs about twice the time; it was close to 4 times.
  assert.ok(ratio < 2.8, `800 steps cost ${ratio.toFixed(1)}x 400 steps`);
});

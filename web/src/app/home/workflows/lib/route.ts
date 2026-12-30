export interface Point {
  x: number;
  y: number;
}

export interface Box {
  left: number;
  right: number;
  top: number;
  bottom: number;
}

/** A variable line to draw. Lines of one `net` carry the same variable. */
export interface Wire {
  id: string;
  net: string;
  source: Point;
  target: Point;
  /** Top of the card the line enters. */
  targetTop: number;
}

export interface Route {
  points: Point[];
  /** Where lines of the same variable part. */
  joints: Point[];
  /** The corner where this line turns off a longer one. */
  tee?: Point;
}

/** Distance between two lines running side by side. */
export const LANE = 8;
const OUT = 16;
const CLOSE = 5;
const MARGIN = 8;
const TRIES = 6;
/** Height of a port lines can share. */
const PORT = 8;

type Segment = { net: string; at: number; from: number; to: number };

const overlap = (a: Segment, b: Segment, slack = 0) =>
  a.from < b.to + slack && b.from < a.to + slack;

const segment = (net: string, at: number, a: number, b: number): Segment => ({
  net,
  at,
  from: Math.min(a, b),
  to: Math.max(a, b),
});

/**
 * Cards sorted by their top edge, so that a line only checks the cards near
 * it rather than all of them. A card with a missing edge never blocks a line,
 * so it is left out.
 */
function cardIndex(cards: Box[]) {
  const byTop = cards
    .filter((box) =>
      [box.left, box.right, box.top, box.bottom].every(
        (edge) => !Number.isNaN(edge),
      ),
    )
    .sort((a, b) => a.top - b.top);
  const tallest = byTop.reduce(
    (most, box) => Math.max(most, box.bottom - box.top),
    0,
  );
  /** Whether a card that `skip` does not rule out lies across a and b. */
  return (a: Point, b: Point, skip: (box: Box) => boolean) => {
    const low = Math.min(a.y, b.y) - MARGIN - tallest;
    const high = Math.max(a.y, b.y) + MARGIN;
    let from = 0;
    let to = byTop.length;
    while (from < to) {
      const middle = (from + to) >> 1;
      if (byTop[middle].top < low) from = middle + 1;
      else to = middle;
    }
    for (let i = from; i < byTop.length && byTop[i].top < high; i += 1)
      if (!skip(byTop[i]) && crosses(a, b, byTop[i])) return true;
    return false;
  };
}

/** Length of the stretches a segment is filed under. */
const CELL = 64;
/** Segments longer than this many stretches are checked every time. */
const WIDEST = 32;

/**
 * Line segments filed by where they run and along which stretch, so that
 * checking a new one only looks at those close by instead of all of them.
 */
class Lanes {
  private rows = new Map<number, Map<number, Segment[]>>();
  private loose: Segment[] = [];
  private all: Segment[] = [];

  add(item: Segment) {
    this.all.push(item);
    const row = Math.floor(item.at / CLOSE);
    const first = Math.floor(item.from / CELL);
    const last = Math.floor(item.to / CELL);
    if (
      !Number.isFinite(row) ||
      !Number.isFinite(first) ||
      !Number.isFinite(last) ||
      last - first > WIDEST
    ) {
      this.loose.push(item);
      return;
    }
    let cells = this.rows.get(row);
    if (!cells) this.rows.set(row, (cells = new Map()));
    for (let cell = first; cell <= last; cell += 1) {
      const list = cells.get(cell);
      if (list) list.push(item);
      else cells.set(cell, [item]);
    }
  }

  /**
   * Whether `test` holds for a segment with `at` in [low, high] that shares
   * a point with [from, to]. Segments can be offered more than once.
   */
  some(
    low: number,
    high: number,
    from: number,
    to: number,
    test: (other: Segment) => boolean,
  ) {
    const top = Math.floor(low / CLOSE);
    const bottom = Math.floor(high / CLOSE);
    const first = Math.floor(from / CELL);
    const last = Math.floor(to / CELL);
    if (
      ![top, bottom, first, last].every(Number.isFinite) ||
      bottom - top > WIDEST ||
      last - first > WIDEST
    )
      return this.all.some(test);
    if (this.loose.some(test)) return true;
    for (let row = top; row <= bottom; row += 1) {
      const cells = this.rows.get(row);
      if (!cells) continue;
      for (let cell = first; cell <= last; cell += 1)
        if (cells.get(cell)?.some(test)) return true;
    }
    return false;
  }
}

function crosses(a: Point, b: Point, box: Box) {
  return (
    Math.max(a.x, b.x) > box.left - MARGIN &&
    Math.min(a.x, b.x) < box.right + MARGIN &&
    Math.max(a.y, b.y) > box.top - MARGIN &&
    Math.min(a.y, b.y) < box.bottom + MARGIN
  );
}

/** Variables of one field enter its port side by side. */
function fan(group: { wire: Wire }[], index: number) {
  const { y } = group[index].wire.target;
  const same = group.filter((item) => item.wire.target.y === y);
  const at = same.indexOf(group[index]);
  const step = Math.min(4, PORT / Math.max(1, same.length - 1));
  // The outermost line comes from the left last, so it enters lowest.
  return (at - (same.length - 1) / 2) * step;
}

/**
 * Corners of all variable lines at once, so that two variables never share a
 * stretch. A variable leaves to the right into one trunk; each line turns off
 * the trunk, crosses in the gap above its card and enters from the left. The
 * lines are nested like cables: what starts lower runs further in.
 */
export function routeWires(wires: Wire[], cards: Box[]): Map<string, Route> {
  const blocked = cardIndex(cards);
  // Right edges in order, to list the columns right of a source.
  const rights = cards
    .filter((box) => !Number.isNaN(box.right))
    .sort((a, b) => a.right - b.right);
  const byNet = new Map<string, Wire[]>();
  for (const wire of wires) {
    const lines = byNet.get(wire.net);
    if (lines) lines.push(wire);
    else byNet.set(wire.net, [wire]);
  }
  const nets = [...byNet].map(([net, lines]) => {
    const source = lines[0].source;
    // The card the variable comes from does not block it.
    const own = (box: Box) =>
      Math.abs(box.right - source.x) < 12 &&
      box.top <= source.y &&
      box.bottom >= source.y;
    const free = (a: Point, b: Point) => !blocked(a, b, own);
    // Where a trunk can run, left to right, built only as far as it is read.
    let first = 0;
    let to = rights.length;
    while (first < to) {
      const middle = (first + to) >> 1;
      if (rights[middle].right < source.x) first = middle + 1;
      else to = middle;
    }
    const columns = {
      *[Symbol.iterator]() {
        // Nothing compares as right of a missing source.
        if (Number.isNaN(source.x)) return;
        yield source.x;
        for (let i = first; i < rights.length; i += 1)
          if (!own(rights[i])) yield rights[i].right;
      },
    };
    const find = (test: (x: number) => boolean) => {
      for (const x of columns) if (test(x)) return x;
      return undefined;
    };
    const baseFor = (some: Wire[]) => {
      const ends = some.map((wire) => wire.targetTop - OUT);
      const top = Math.min(source.y, ...ends);
      const bottom = Math.max(source.y, ...ends);
      return find(
        (x) =>
          free({ x: x + OUT, y: top }, { x: x + OUT, y: bottom }) &&
          free({ x: source.x, y: source.y }, { x: x + OUT, y: source.y }),
      );
    };
    // One trunk for all lines; what it cannot reach makes a detour.
    let shared = lines;
    let base = baseFor(lines);
    if (base === undefined) {
      base = source.x;
      shared = lines.filter((wire) => baseFor([wire]) === source.x);
    }
    return { net, lines, shared, source, base, columns, free, trunk: 0 };
  });

  const vertical = new Lanes();
  const horizontal = new Lanes();
  const clash = (list: Lanes, item: Segment) =>
    list.some(
      item.at - CLOSE,
      item.at + CLOSE,
      item.from - 4,
      item.to + 4,
      (other) =>
        other.net !== item.net &&
        Math.abs(other.at - item.at) < CLOSE &&
        overlap(other, item, 4),
    );

  // Lower sources first: they get the inner lanes.
  for (const item of [...nets].sort(
    (a, b) => b.source.y - a.source.y || a.source.x - b.source.x,
  )) {
    const reach = item.shared.map((wire) => wire.targetTop - OUT);
    const span = (x: number) =>
      segment(
        item.net,
        x,
        Math.min(item.source.y, ...reach),
        Math.max(item.source.y, ...reach),
      );
    // Outside everything it runs beside, so it crosses none of it.
    const along = span(0);
    let x = item.base + OUT;
    vertical.some(
      item.base,
      item.base + OUT + LANE * TRIES,
      along.from,
      along.to,
      (other) => {
        if (
          other.at >= item.base &&
          other.at < item.base + OUT + LANE * TRIES &&
          overlap(other, along)
        )
          x = Math.max(x, other.at + LANE);
        return false;
      },
    );
    if (!item.free({ x, y: span(0).from }, { x, y: span(0).to }))
      x = item.base + OUT;
    item.trunk = x;
    vertical.add(span(x));
    horizontal.add(segment(item.net, item.source.y, item.source.x, x));
  }

  const routes = new Map<string, Route>();
  const turns = new Map<string, number>();
  const entering = new Map<
    string,
    { wire: Wire; net: (typeof nets)[number] }[]
  >();
  for (const net of nets)
    for (const wire of net.lines) {
      const key = `${wire.target.x},${wire.targetTop}`;
      const group = entering.get(key);
      if (group) group.push({ wire, net });
      else entering.set(key, [{ wire, net }]);
    }
  for (const group of entering.values()) {
    // Upper fields run further in, then variables from further out.
    group.sort(
      (a, b) => a.wire.target.y - b.wire.target.y || b.net.trunk - a.net.trunk,
    );
    group.forEach(({ wire, net }, index) => {
      const { source } = wire;
      const target = { x: wire.target.x, y: wire.target.y + fan(group, index) };
      const trunk = net.trunk;
      const start = [source, { x: trunk, y: source.y }];
      const straight = segment(net.net, target.y, trunk, target.x);
      if (
        target.x > trunk + LANE &&
        net.free({ x: trunk, y: source.y }, { x: trunk, y: target.y }) &&
        net.free(
          { x: trunk, y: target.y },
          { x: target.x - 12, y: target.y },
        ) &&
        !clash(horizontal, straight) &&
        !clash(vertical, segment(net.net, trunk, source.y, target.y))
      ) {
        // Nothing in between: straight into the field.
        horizontal.add(straight);
        vertical.add(segment(net.net, trunk, source.y, target.y));
        turns.set(wire.id, target.y);
        routes.set(wire.id, {
          points: [...start, { x: trunk, y: target.y }, target],
          joints: [],
        });
        return;
      }
      let gap = wire.targetTop - OUT - index * LANE;
      let left = target.x - OUT - index * LANE;
      // Sideways between two rows first, when the trunk is blocked below.
      let x = trunk;
      let bend: Point[] = [];
      if (!net.shared.includes(wire)) {
        const rows = cards
          .flatMap((box) => [box.bottom + OUT, box.top - OUT])
          .sort((a, b) => Math.abs(a - source.y) - Math.abs(b - source.y));
        search: for (const row of rows)
          for (const column of net.columns) {
            const side = column + OUT;
            if (
              net.free({ x: trunk, y: source.y }, { x: trunk, y: row }) &&
              net.free({ x: trunk, y: row }, { x: side, y: row }) &&
              net.free({ x: side, y: row }, { x: side, y: gap })
            ) {
              let y = row;
              x = side;
              for (let i = 0; i < TRIES; i += 1) {
                if (!clash(horizontal, segment(net.net, y, trunk, x))) break;
                y += row > source.y ? LANE : -LANE;
              }
              for (let i = 0; i < TRIES; i += 1) {
                if (!clash(vertical, segment(net.net, x, y, gap))) break;
                x += LANE;
              }
              vertical.add(segment(net.net, trunk, source.y, y));
              horizontal.add(segment(net.net, y, trunk, x));
              vertical.add(segment(net.net, x, y, gap));
              bend = [
                { x: trunk, y },
                { x, y },
              ];
              break search;
            }
          }
      }
      for (let i = 0; i < TRIES; i += 1) {
        if (!clash(horizontal, segment(net.net, gap, x, left))) break;
        gap -= LANE;
      }
      for (let i = 0; i < TRIES; i += 1) {
        if (!clash(vertical, segment(net.net, left, gap, target.y))) break;
        left -= LANE;
      }
      horizontal.add(segment(net.net, gap, x, left));
      horizontal.add(segment(net.net, target.y, left, target.x));
      vertical.add(segment(net.net, left, gap, target.y));
      turns.set(wire.id, bend.length ? bend[0].y : gap);
      routes.set(wire.id, {
        points: [
          ...start,
          ...bend,
          { x, y: gap },
          { x: left, y: gap },
          { x: left, y: target.y },
          target,
        ],
        joints: [],
      });
    });
  }

  // Dots where a variable splits; drawn with the line that goes furthest.
  for (const net of nets) {
    const along = [...net.lines].sort(
      (a, b) =>
        Math.abs(turns.get(a.id)! - net.source.y) -
        Math.abs(turns.get(b.id)! - net.source.y),
    );
    const last = along.pop();
    if (!last) continue;
    const joints = along.map((wire) => ({
      x: net.trunk,
      y: turns.get(wire.id)!,
    }));
    routes.get(last.id)!.joints = joints;
    along.forEach((wire, index) => {
      const route = routes.get(wire.id)!;
      route.joints = [joints[index]];
      route.tee = joints[index];
    });
  }
  return routes;
}

/** SVG path through the corners, rounded. */
export function roundedPath(
  points: Point[],
  radius = 10,
  sharp?: Point,
): string {
  const toward = (from: Point, to: Point, distance: number): Point => {
    const length = Math.hypot(to.x - from.x, to.y - from.y) || 1;
    const part = Math.min(distance, length / 2) / length;
    return {
      x: from.x + (to.x - from.x) * part,
      y: from.y + (to.y - from.y) * part,
    };
  };
  const [first, ...rest] = points;
  let path = `M${first.x},${first.y}`;
  rest.forEach((corner, index) => {
    const next = rest[index + 1];
    if (!next) {
      path += ` L${corner.x},${corner.y}`;
      return;
    }
    const bend = sharp?.x === corner.x && sharp?.y === corner.y ? 0 : radius;
    const before = toward(corner, points[index], bend);
    const after = toward(corner, next, bend);
    path += ` L${before.x},${before.y} Q${corner.x},${corner.y} ${after.x},${after.y}`;
  });
  return path;
}

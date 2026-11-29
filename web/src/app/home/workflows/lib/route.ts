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

const MARGIN = 10;

function hits(a: Point, b: Point, box: Box) {
  return (
    Math.max(a.x, b.x) > box.left - MARGIN &&
    Math.min(a.x, b.x) < box.right + MARGIN &&
    Math.max(a.y, b.y) > box.top - MARGIN &&
    Math.min(a.y, b.y) < box.bottom + MARGIN
  );
}

/**
 * Corners of a variable line whose source is not left of its target. It leaves
 * to the right, runs down the nearest channel clear of other cards, crosses in
 * the gap above the target card and enters the field from the left.
 */
export function gutterRoute(
  source: Point,
  target: Point,
  targetTop: number,
  lane = 0,
  cards: Box[] = [],
): Point[] {
  const near = source.x + 20 + lane * 6;
  const gap = targetTop - 16 - lane * 5;
  const left = target.x - 20 - lane * 6;
  // The source's own card ends where the line starts.
  const obstacles = cards.filter((box) => box.right + MARGIN > near);
  const clear = (x: number) =>
    !obstacles.some(
      (box) =>
        hits({ x, y: source.y }, { x, y: gap }, box) ||
        hits({ x: near, y: source.y }, { x, y: source.y }, box) ||
        hits({ x, y: gap }, { x: near, y: gap }, box),
    );
  const right =
    [near, ...obstacles.map((box) => box.right + 20 + lane * 6)]
      .filter((x) => x >= near)
      .sort((a, b) => a - b)
      .find(clear) ?? near;
  return [
    source,
    { x: right, y: source.y },
    { x: right, y: gap },
    { x: left, y: gap },
    { x: left, y: target.y },
    target,
  ];
}

/** SVG path through the corners, rounded. */
export function roundedPath(points: Point[], radius = 10): string {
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
    const before = toward(corner, points[index], radius);
    const after = toward(corner, next, radius);
    path += ` L${before.x},${before.y} Q${corner.x},${corner.y} ${after.x},${after.y}`;
  });
  return path;
}

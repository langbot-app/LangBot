/** Measure the cost of doubling a workflow, excluding fixture construction. */
export function measureGrowth(size, createInput, work) {
  function time(steps) {
    const input = createInput(steps);
    const start = performance.now();
    work(input);
    return performance.now() - start;
  }

  // Warm up both sizes before comparing them.
  for (let i = 0; i < 10; i += 1) {
    time(size);
    time(size * 2);
  }

  // A pause can dominate a single call. Keep the best of three locally,
  // so the two sizes are compared under similar load in each pair.
  function sample(steps) {
    return Math.min(time(steps), time(steps), time(steps));
  }

  // Alternate which size goes first. The median keeps one unusually fast
  // or slow pair from determining the result.
  const ratios = [];
  for (let i = 0; i < 27; i += 1) {
    const smallFirst = i % 2 === 0;
    const first = sample(smallFirst ? size : size * 2);
    const second = sample(smallFirst ? size * 2 : size);
    ratios.push(smallFirst ? second / first : first / second);
  }
  return ratios.sort((a, b) => a - b)[Math.floor(ratios.length / 2)];
}

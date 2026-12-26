/** A Runtime binding is scoped to a Workspace and names both the node and harness. */
export function lbctlTarget(env) {
  const runner = env.LANGBOT_LBCTL_RUNNER_ID || "";
  const target = {
    id: "lbctl-runtime",
    expected_runner_id: runner,
    pipeline_url: env.LANGBOT_LBCTL_PIPELINE_URL || "",
    pipeline_name: env.LANGBOT_LBCTL_PIPELINE_NAME || "",
  };
  if (!/^runtime:[A-Za-z0-9][A-Za-z0-9._-]{0,62}\/[A-Za-z0-9][A-Za-z0-9._-]{0,62}$/.test(runner)) {
    return { ...target, reason: "Set LANGBOT_LBCTL_RUNNER_ID to runtime:<node>/<harness>." };
  }
  if (!target.pipeline_url && !target.pipeline_name) {
    return { ...target, reason: "Set LANGBOT_LBCTL_PIPELINE_URL or LANGBOT_LBCTL_PIPELINE_NAME." };
  }
  return target;
}

export function checkRuntimeAvailability(target, metadata) {
  const name = "lbctl-runtime:available";
  if (target.reason) return { name, status: "blocked", reason: target.reason };
  if (!metadata || metadata.status >= 400 || (metadata.code ?? 0) !== 0 || !Array.isArray(metadata.options)) {
    return { name, status: "env_issue", reason: "Could not read the Workspace Runner catalog." };
  }
  return metadata.options.includes(target.expected_runner_id)
    ? { name, status: "pass" }
    : { name, status: "blocked", reason: "Selected Runtime is absent from the Workspace Runner catalog." };
}

// Correlate the Core access log with the selected runner's completed turns.
// A marker in the response alone could come from the model's own history.
export function checkRuntimeCallbacks(caseId, runner, log) {
  const expected = caseId === "lbctl-runtime-debug-chat"
    ? [["resources.list"], ["history.list"]]
    : [["skill.list", "skill.read"]];
  const calls = new Map();
  const turns = [];
  for (const line of log.split("\n")) {
    const request = line.match(/\[CORE\.HTTP\] access .* POST \/api\/v1\/runtimes\/runs\/([\w-]+)\/([\w.]+) \S+ 2\d\d\b/);
    if (request) {
      const [, id, operation] = request;
      if (!calls.has(id)) calls.set(id, []);
      calls.get(id).push(operation);
    }
    const timing = line.match(/\[CORE\.AGENT\] timed_runner_results .* agent_runner_timing run_id=([\w-]+) runner=(\S+) /);
    if (timing && timing[2] === runner) {
      turns.push({ run_id: timing[1], operations: calls.get(timing[1]) || [] });
    }
  }
  if (turns.length !== expected.length || new Set(turns.map((turn) => turn.run_id)).size !== expected.length) {
    return { status: "blocked", reason: "Cannot isolate the selected Runner's turns in the Core log.", turns };
  }
  for (const [index, sequence] of expected.entries()) {
    let previous = -1;
    for (const operation of sequence) {
      previous = turns[index].operations.indexOf(operation, previous + 1);
      if (previous < 0) {
        return { status: "fail", reason: `Turn ${index + 1} lacks a successful ${operation} in the expected order.`, turns };
      }
    }
  }
  return { status: "pass", turns };
}

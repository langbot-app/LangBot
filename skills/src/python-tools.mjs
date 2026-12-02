import { existsSync } from "node:fs";
import { join } from "node:path";

export function toolsPython(repoRoot, env = process.env) {
  const venvPython = join(repoRoot, ".venv", "bin", "python");
  return env.LANGBOT_PYTHON || (existsSync(venvPython) ? venvPython : "python3");
}

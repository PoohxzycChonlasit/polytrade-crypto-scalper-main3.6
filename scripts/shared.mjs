import { spawnSync } from "node:child_process";

const PYTHON_CANDIDATES = [
  ["py", ["-3.11"]],
  ["python", []]
];

export function resolvePythonCommand() {
  for (const [command, baseArgs] of PYTHON_CANDIDATES) {
    const probe = spawnSync(command, [...baseArgs, "--version"], {
      stdio: "ignore",
      shell: false
    });
    if (probe.status === 0) {
      return { command, baseArgs };
    }
  }

  throw new Error(
    "Python 3.11+ was not found. Install Python and ensure `py -3.11` or `python` is available on PATH."
  );
}

export function runCommand(command, args) {
  const result = spawnSync(command, args, {
    stdio: "inherit",
    shell: false
  });

  if (typeof result.status === "number" && result.status !== 0) {
    process.exit(result.status);
  }

  if (result.error) {
    throw result.error;
  }
}

export function runPythonScript(scriptPath, scriptArgs = []) {
  const python = resolvePythonCommand();
  runCommand(python.command, [...python.baseArgs, scriptPath, ...scriptArgs]);
}

export function runPythonModule(moduleName, moduleArgs = []) {
  const python = resolvePythonCommand();
  runCommand(python.command, [...python.baseArgs, "-m", moduleName, ...moduleArgs]);
}

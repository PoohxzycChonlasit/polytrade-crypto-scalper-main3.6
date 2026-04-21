import { runPythonModule } from "./shared.mjs";

runPythonModule("unittest", [
  "discover",
  "-s",
  "tests",
  "-p",
  "test_*.py",
  "-v"
]);

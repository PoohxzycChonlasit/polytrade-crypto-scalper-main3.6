import { runPythonModule } from "./shared.mjs";

runPythonModule("crypto_scalper.backtest", [
  "--sample-dashboard-data",
  "--dashboard-output",
  "runtime"
]);

runPythonModule("main", [
  "--mode",
  "dashboard"
]);

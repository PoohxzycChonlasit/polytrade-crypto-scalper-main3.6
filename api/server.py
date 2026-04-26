import os
import pandas as pd
import json
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from datetime import datetime
from pathlib import Path

app = FastAPI(title="PolyTrade Pro API")

# Enable CORS for Next.js frontend
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

BASE_DIR = Path(__file__).parent.parent
RUNTIME_DIR = BASE_DIR / "runtime"

def get_latest_scan_log():
    today = datetime.now().strftime("%Y-%m-%d")
    log_path = RUNTIME_DIR / "realtime_logs" / today / "scan_log.csv"
    if not log_path.exists():
        return None
    try:
        df = pd.read_csv(log_path)
        if df.empty:
            return None
        return df.iloc[-1].to_dict()
    except Exception:
        return None

def get_trade_history():
    trade_path = RUNTIME_DIR / "trades.csv"
    if not trade_path.exists():
        return []
    try:
        df = pd.read_csv(trade_path)
        return df.tail(50).to_dict(orient="records")
    except Exception:
        return []

@app.get("/api/status")
async def get_status():
    status_path = RUNTIME_DIR / "bot_status.json"
    latest_scan = get_latest_scan_log()
    
    if status_path.exists():
        try:
            with open(status_path, "r") as f:
                status = json.load(f)
                status["latest_scan"] = latest_scan
                status["server_status"] = "online"
                return status
        except Exception:
            pass

    # Fallback
    return {
        "bot_running": True,
        "mode": "polymarket-realtime",
        "timestamp": datetime.now().isoformat(),
        "latest_scan": latest_scan,
        "server_status": "online",
        "warning": "Live bot status unavailable (using log fallback)"
    }

@app.get("/api/trades")
async def get_trades():
    return get_trade_history()

@app.get("/api/performance")
async def get_performance():
    trade_path = RUNTIME_DIR / "trades.csv"
    if not trade_path.exists():
        return {"total_pnl": 0, "win_rate": 0}
    
    try:
        df = pd.read_csv(trade_path)
        if df.empty:
            return {"total_pnl": 0, "win_rate": 0}
        
        wins = len(df[df['pnl'] > 0])
        total = len(df)
        return {
            "total_pnl": float(df['pnl'].sum()),
            "win_rate": float(wins / total) if total > 0 else 0,
            "total_trades": total,
            "equity_curve": df['bankroll_after'].tolist()
        }
    except Exception:
        return {"error": "Failed to calculate performance"}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)

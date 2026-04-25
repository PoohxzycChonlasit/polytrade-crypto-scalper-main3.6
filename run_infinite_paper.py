import subprocess
import time
import os
import sys
import datetime
from pathlib import Path

def start_bot(log_file):
    env = os.environ.copy()
    env["ACCOUNT_BALANCE"] = "50"
    env["PAPER_TRADING"] = "True"
    env["TELEGRAM_NOTIFICATIONS"] = "True"
    env["PYTHONIOENCODING"] = "utf-8"
    
    process = subprocess.Popen(
        [sys.executable, "main.py", "--mode", "polymarket-realtime"],
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
        text=True
    )
    return process

def main():
    print("Starting Infinite Paper Trading (Starting Balance: $50)...")
    
    try:
        from utils.telegram_reporter import send_message_direct
        send_message_direct("🚀 <b>Start Infinite Paper Trading</b>\nStarting Balance: $50\nMode: Real-time Paper Trading\nWill run continuously and report every midnight.")
    except Exception as e:
        print(f"Failed to send start message: {e}")

    Path("runtime").mkdir(exist_ok=True)
    log_file = open("runtime/infinite_paper.log", "a", encoding="utf-8")
    
    process = start_bot(log_file)
    print(f"Bot started with PID: {process.pid}.")
    
    last_report_date = datetime.datetime.now().date()
    
    try:
        while True:
            # Check if process crashed
            if process.poll() is not None:
                print("Bot process terminated early. Restarting in 10 seconds...")
                time.sleep(10)
                process = start_bot(log_file)
                print(f"Bot restarted with PID: {process.pid}.")
            
            # Check if midnight crossed
            current_date = datetime.datetime.now().date()
            if current_date > last_report_date:
                print(f"Midnight crossed. Generating daily report for {last_report_date}...")
                try:
                    from utils.telegram_reporter import build_daily_message, send_message_direct
                    report_msg = build_daily_message(last_report_date.strftime("%Y-%m-%d"))
                    send_message_direct(report_msg)
                    last_report_date = current_date
                except Exception as e:
                    print(f"Failed to send daily summary: {e}")
            
            time.sleep(60)
            
    except KeyboardInterrupt:
        print("Interrupted by user.")
        
    print("Stopping the bot...")
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        
    log_file.close()
    
    # Send offline notification
    try:
        from utils.telegram_reporter import send_message_direct
        send_message_direct("🛑 <b>Infinite Paper Trading Stopped</b>\nBot has been taken offline.")
    except Exception as e:
        print(f"Failed to send stop message: {e}")
        
    print("Done.")

if __name__ == "__main__":
    main()

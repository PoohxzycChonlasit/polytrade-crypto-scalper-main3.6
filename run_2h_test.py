import subprocess
import time
import os
import sys

def main():
    print("Starting 2-hour Paper Trading Test...")
    
    # Override environment variables for the test
    env = os.environ.copy()
    env["ACCOUNT_BALANCE"] = "50"
    env["PAPER_TRADING"] = "True"
    env["TELEGRAM_NOTIFICATIONS"] = "True"
    env["PYTHONIOENCODING"] = "utf-8"
    
    # Send start notification
    try:
        from utils.telegram_reporter import send_message_direct
        send_message_direct("🚀 <b>Start 2-Hour Paper Trade Test</b>\nStarting Balance: $50\nMode: Real-time Paper Trading\nWill report back in 2 hours.")
    except Exception as e:
        print(f"Failed to send start message: {e}")

    # Write output to a log file for this specific run
    log_file = open("runtime/paper_2h_test.log", "w", encoding="utf-8")
    
    # Start the bot
    process = subprocess.Popen(
        [sys.executable, "main.py", "--mode", "polymarket-realtime"],
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
        text=True
    )
    
    
    print(f"Bot started with PID: {process.pid}. Waiting for 2 hours (7200 seconds)...")
    
    start_time = time.time()
    try:
        while time.time() - start_time < 7200:
            # Check if process crashed
            if process.poll() is not None:
                print("Bot process terminated early.")
                break
            
            # Read non-blocking if possible, or just wait
            time.sleep(60)
            print(f"Elapsed: {(time.time() - start_time) / 60:.1f} / 120 minutes...")
            
    except KeyboardInterrupt:
        print("Interrupted by user.")
        
    print("Time's up! Stopping the bot...")
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        
    log_file.close()
    
    # Send summary to Telegram
    print("Generating summary...")
    try:
        from utils.telegram_reporter import build_daily_message, send_message_direct
        send_message_direct("⏱️ <b>2-Hour Test Completed!</b>\nGenerating final report...")
        
        # Build the message directly and send it using direct sender
        # so we bypass the setup_logging notifier requirement
        import datetime
        date_str = datetime.datetime.now().strftime("%Y-%m-%d")
        report_msg = build_daily_message(date_str)
        send_message_direct(report_msg)
    except Exception as e:
        print(f"Failed to send summary: {e}")
        
    print("Done.")

if __name__ == "__main__":
    main()

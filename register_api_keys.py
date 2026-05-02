import os
import cloudscraper
from dotenv import load_dotenv
from py_clob_client.client import ClobClient
from py_clob_client.clob_types import ApiCreds

load_dotenv()

def register():
    pk = os.getenv("POLYMARKET_PRIVATE_KEY")
    if not pk:
        print("❌ ERROR: ไม่พบ POLYMARKET_PRIVATE_KEY ใน .env")
        return

    print("⏳ กำลังใช้เทคนิคพิเศษ (Cloudscraper) เพื่อข้ามการบล็อกของ Polymarket...")
    
    # Create a scraper instance
    scraper = cloudscraper.create_scraper()
    
    # Initialize client
    client = ClobClient(
        host="https://clob.polymarket.com",
        chain_id=137,
        key=pk,
        signature_type=0
    )

    # Monkey-patch the client's internal request session
    # This is the "Magic" part that bypasses 403
    client.session = scraper

    try:
        print("🔑 กำลังส่งคำขอสร้าง API Key... (อาจใช้เวลา 5-10 วินาที)")
        creds = client.create_api_key()
        
        print("\n" + "="*50)
        print("✅ สำเร็จแล้ว!!! คุณได้ API Keys มาแล้วครับ")
        print("="*50)
        print(f"POLYMARKET_API_KEY=\"{creds['apiKey']}\"")
        print(f"POLYMARKET_API_SECRET=\"{creds['secret']}\"")
        print(f"POLYMARKET_API_PASSPHRASE=\"{creds['passphrase']}\"")
        print("="*50)
        print("\n👉 นำ 3 บรรทัดนี้ไปใส่ใน .env แล้วเริ่มรันบอทเทรดจริงได้เลยครับ!")
        
    except Exception as e:
        print(f"\n❌ ยังคงเกิดข้อผิดพลาด: {e}")
        print("\nคำแนะนำสุดท้าย: กรุณาเปิด VPN ไปที่ 'สิงคโปร์' แล้วลองรันใหม่อีกรอบครับ")

if __name__ == "__main__":
    register()

from datetime import datetime, timezone, timedelta
import httpx
from app.config import settings
from app.db import supabase_admin

BREVO_API_URL = "https://api.brevo.com/v3/smtp/email"


def get_today_bd_date() -> str:
    # বাংলাদেশ সময় (UTC+6) অনুযায়ী আজকের তারিখ
    bd_now = datetime.now(timezone.utc) + timedelta(hours=6)
    return bd_now.strftime("%Y-%m-%d")


def get_today_email_count() -> int:
    today = get_today_bd_date()
    res = supabase_admin.table("brevo_daily_usage").select("sent_count").eq("usage_date", today).execute()
    if res.data:
        return res.data[0]["sent_count"]
    return 0


def increment_today_email_count():
    today = get_today_bd_date()
    current = get_today_email_count()
    if current == 0:
        res = supabase_admin.table("brevo_daily_usage").select("usage_date").eq("usage_date", today).execute()
        if not res.data:
            supabase_admin.table("brevo_daily_usage").insert({
                "usage_date": today,
                "sent_count": 1,
            }).execute()
            return
    supabase_admin.table("brevo_daily_usage").update({
        "sent_count": current + 1,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }).eq("usage_date", today).execute()


async def send_confirmation_email_via_brevo(to_email: str, full_name: str, confirm_url: str) -> tuple[bool, str]:
    """
    প্রতিদিন ২৯০টি ইমেইলের লিমিট চেক করে Brevo দিয়ে কনফার্মেশন লিংক পাঠায়।
    """
    today_count = get_today_email_count()
    if today_count >= settings.BREVO_DAILY_LIMIT:
        return False, "LIMIT_REACHED"

    if not settings.BREVO_API_KEY:
        return False, "Brevo API Key কনফিগার করা হয়নি।"

    html_body = f"""
    <div style="font-family: 'Segoe UI', Arial, sans-serif; max-width: 520px; margin: auto; padding: 28px; border: 1px solid #E2E8F0; border-radius: 16px; background: #FFFFFF;">
      <h2 style="color: #0F172A; margin-top: 0;">OpenProof অ্যাকাউন্ট যাচাই করুন</h2>
      <p style="color: #334155; font-size: 14px; line-height: 1.6;">
        হ্যালো <strong>{full_name}</strong>,<br/>
        <strong>openproof.site</strong>-এ সাইনআপ করার জন্য ধন্যবাদ! আপনার ইমেইল নিশ্চিত করতে নিচের বাটনে ক্লিক করুন:
      </p>
      <div style="text-align: center; margin: 26px 0;">
        <a href="{confirm_url}" style="background-color: #2563EB; color: #FFFFFF; padding: 12px 26px; border-radius: 10px; text-decoration: none; font-weight: bold; font-size: 14px; display: inline-block;">
          ইমেইল ভেরিফাই করুন
        </a>
      </div>
      <p style="color: #64748B; font-size: 12px;">
        বাটন কাজ না করলে এই লিংকটি ব্রাউজারে কপি করুন:<br/>
        <a href="{confirm_url}" style="color: #2563EB; word-break: break-all;">{confirm_url}</a>
      </p>
      <hr style="border: none; border-top: 1px solid #F1F5F9; margin: 20px 0;" />
      <p style="color: #94A3B8; font-size: 11px; margin: 0;">&copy; OpenProof (openproof.site)</p>
    </div>
    """

    payload = {
        "sender": {"name": settings.BREVO_SENDER_NAME, "email": settings.BREVO_SENDER_EMAIL},
        "to": [{"email": to_email, "name": full_name}],
        "subject": "OpenProof — আপনার ইমেইল নিশ্চিত করুন",
        "htmlContent": html_body,
    }

    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            BREVO_API_URL,
            json=payload,
            headers={
                "accept": "application/json",
                "api-key": settings.BREVO_API_KEY,
                "content-type": "application/json",
            },
        )
        if resp.status_code in (200, 201, 202):
            increment_today_email_count()
            return True, "SENT"
        return False, f"Brevo Error ({resp.status_code}): {resp.text}"

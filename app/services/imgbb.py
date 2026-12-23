import base64
from datetime import datetime, timezone
import httpx
from fastapi import UploadFile, HTTPException
from app.db import supabase_admin

IMGBB_UPLOAD_URL = "https://api.imgbb.com/1/upload"

async def upload_image_load_balanced(file: UploadFile) -> str:
    """
    Admin Panel থেকে Supabase-এ সংরক্ষিত active ImgBB API Key গুলো থেকে
    Least-Used (Load Balanced) পদ্ধতিতে Key নিয়ে ইমেজ আপলোড করে।
    কোনো Key ফেল করলে স্বয়ংক্রিয়ভাবে পরবর্তী active Key দিয়ে চেষ্টা করে।
    """
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="খালি ফাইল আপলোড করা যাবে না।")
    if len(content) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="ইমেজ সাইজ ৫ MB-এর কম হতে হবে।")

    # Least-used active keys fetch করা
    res = (
        supabase_admin.table("imgbb_keys")
        .select("*")
        .eq("is_active", True)
        .order("usage_count", desc=False)
        .execute()
    )
    keys = res.data or []
    if not keys:
        raise HTTPException(
            status_code=503,
            detail="কোনো সক্রিয় ImgBB API Key পাওয়া যায়নি। Admin Panel থেকে Key যোগ করুন।"
        )

    b64_image = base64.b64encode(content).decode("utf-8")
    last_error = "Unknown error"

    async with httpx.AsyncClient(timeout=20.0) as client:
        for key_row in keys:
            try:
                response = await client.post(
                    IMGBB_UPLOAD_URL,
                    data={"key": key_row["api_key"], "image": b64_image}
                )
                payload = response.json()
                if response.status_code == 200 and payload.get("success"):
                    image_url = payload["data"]["display_url"]
                    # Usage count আপডেট
                    supabase_admin.table("imgbb_keys").update({
                        "usage_count": key_row["usage_count"] + 1,
                        "last_used_at": datetime.now(timezone.utc).isoformat()
                    }).eq("id", key_row["id"]).execute()
                    return image_url
                else:
                    last_error = payload.get("error", {}).get("message", "Upload failed")
            except Exception as exc:
                last_error = str(exc)

            # Error count বাড়ানো
            supabase_admin.table("imgbb_keys").update({
                "error_count": key_row["error_count"] + 1
            }).eq("id", key_row["id"]).execute()

    raise HTTPException(status_code=502, detail=f"সব ImgBB Key ব্যর্থ হয়েছে: {last_error}")

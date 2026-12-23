from fastapi import Request, HTTPException
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from app.config import settings

serializer = URLSafeTimedSerializer(settings.SESSION_SECRET)
COOKIE_NAME = "tv_session"

def create_session_token(email: str, user_id: str) -> str:
    return serializer.dumps({"email": email.lower().strip(), "user_id": user_id})

def get_current_user(request: Request):
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        return None
    try:
        data = serializer.loads(token, max_age=60 * 60 * 24 * 7)  # 7 days
        data["is_admin"] = data.get("email") == settings.ADMIN_EMAIL.lower()
        return data
    except (BadSignature, SignatureExpired):
        return None

def require_user(request: Request):
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="অনুগ্রহ করে প্রথমে লগইন করুন।")
    return user

def require_admin(request: Request):
    user = get_current_user(request)
    if not user or not user.get("is_admin"):
        raise HTTPException(status_code=403, detail="শুধুমাত্র Admin (admin@gmail.com) প্রবেশ করতে পারবেন।")
    return user

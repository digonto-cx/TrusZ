import math
from typing import Optional
from urllib.parse import urlencode

import httpx
from fastapi import FastAPI, Request, Form, File, UploadFile, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.config import settings
from app.db import supabase_admin, supabase_auth
from app.auth import (
    COOKIE_NAME,
    create_session_token,
    create_email_verify_token,
    verify_email_token,
    get_current_user,
    require_user,
    require_admin,
)
from app.services.normalizer import VALID_CATEGORIES, normalize_identifier
from app.services.imgbb import upload_image_load_balanced
from app.services.brevo import get_today_email_count, send_confirmation_email_via_brevo

app = FastAPI(title="OpenProof")
app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="app/templates")


def base_context(request: Request, active_nav: str = "home", **kwargs):
    return {
        "request": request,
        "user": get_current_user(request),
        "active_nav": active_nav,
        "categories": VALID_CATEGORIES,
        **kwargs,
    }


def recalculate_entity_trust(entity_id: int):
    ent_res = supabase_admin.table("entities").select("*").eq("id", entity_id).single().execute()
    ent = ent_res.data
    if not ent:
        return
    up = ent["upvotes"]
    down = ent["downvotes"]
    rep = ent["report_count"]

    score = 50 + (up * 4) - (down * 5) - (rep * 10)
    score = max(0, min(100, score))

    if rep >= 2 or score < 35:
        status = "scam"
    elif score >= 70 and rep == 0:
        status = "trusted"
    elif down > up or rep == 1:
        status = "caution"
    else:
        status = "unverified"

    supabase_admin.table("entities").update({
        "trust_score": score,
        "status": status,
    }).eq("id", entity_id).execute()


# -------------------- 1. LANDING PAGE (/) --------------------
@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    recent_reports = (
        supabase_admin.table("reports")
        .select("*, entities(id, category, identifier, display_name, status, trust_score)")
        .eq("status", "approved")
        .order("created_at", desc=True)
        .limit(4)
        .execute()
    ).data or []

    trusted_entities = (
        supabase_admin.table("entities")
        .select("*")
        .eq("status", "trusted")
        .order("trust_score", desc=True)
        .limit(4)
        .execute()
    ).data or []

    featured_entity = trusted_entities[0] if trusted_entities else None

    return templates.TemplateResponse(
        "index.html",
        base_context(
            request,
            active_nav="home",
            recent_reports=recent_reports,
            trusted_entities=trusted_entities,
            featured_entity=featured_entity,
        ),
    )


# -------------------- 2. SEARCH PAGE (/search & /serch) --------------------
@app.get("/search", response_class=HTMLResponse)
@app.get("/serch", response_class=HTMLResponse)
async def search_page(
    request: Request,
    category: Optional[str] = "",
    q: Optional[str] = "",
):
    results = []
    searched = False
    clean_q = (q or "").strip()

    if clean_q:
        searched = True
        query = supabase_admin.table("entities").select("*")
        if category and category in VALID_CATEGORIES:
            norm = normalize_identifier(category, clean_q)
            query = query.eq("category", category).or_(
                f"identifier.ilike.%{norm}%,display_name.ilike.%{clean_q}%"
            )
        else:
            query = query.or_(
                f"identifier.ilike.%{clean_q}%,display_name.ilike.%{clean_q}%"
            )
        results = query.order("trust_score", desc=True).limit(30).execute().data or []
    elif category and category in VALID_CATEGORIES:
        results = (
            supabase_admin.table("entities")
            .select("*")
            .eq("category", category)
            .order("created_at", desc=True)
            .limit(18)
            .execute()
        ).data or []
    else:
        results = (
            supabase_admin.table("entities")
            .select("*")
            .order("created_at", desc=True)
            .limit(9)
            .execute()
        ).data or []

    nav_map = {
        "domain": "websites",
        "url": "websites",
        "telegram": "telegram",
        "bkash": "payments",
        "nagad": "payments",
        "rocket": "payments",
    }
    active_nav = nav_map.get(category, "search")

    return templates.TemplateResponse(
        "search.html",
        base_context(
            request,
            active_nav=active_nav,
            selected_category=category or "",
            q=clean_q,
            results=results,
            searched=searched,
        ),
    )


# -------------------- 3. ENTITY PROFILE (/search/<id>) --------------------
@app.get("/search/{entity_id}", response_class=HTMLResponse)
@app.get("/serch/{entity_id}", response_class=HTMLResponse)
async def entity_detail(request: Request, entity_id: int):
    ent_res = supabase_admin.table("entities").select("*").eq("id", entity_id).execute()
    if not ent_res.data:
        return templates.TemplateResponse(
            "search.html",
            base_context(request, active_nav="search", searched=True, results=[], q="", selected_category=""),
            status_code=404,
        )
    entity = ent_res.data[0]
    reviews = (
        supabase_admin.table("reviews")
        .select("*")
        .eq("entity_id", entity_id)
        .order("created_at", desc=True)
        .execute()
    ).data or []
    reports = (
        supabase_admin.table("reports")
        .select("*")
        .eq("entity_id", entity_id)
        .eq("status", "approved")
        .order("created_at", desc=True)
        .execute()
    ).data or []

    return templates.TemplateResponse(
        "detail.html",
        base_context(
            request,
            active_nav="search",
            entity=entity,
            reviews=reviews,
            reports=reports,
        ),
    )


@app.post("/api/entities/{entity_id}/vote")
async def vote_entity(request: Request, entity_id: int, vote_type: str = Form(...)):
    user = require_user(request)
    if vote_type not in ("up", "down"):
        raise HTTPException(status_code=400, detail="Invalid vote")

    existing = (
        supabase_admin.table("votes")
        .select("*")
        .eq("entity_id", entity_id)
        .eq("user_email", user["email"])
        .execute()
    ).data

    ent = supabase_admin.table("entities").select("*").eq("id", entity_id).single().execute().data
    up, down = ent["upvotes"], ent["downvotes"]

    if not existing:
        supabase_admin.table("votes").insert({
            "entity_id": entity_id,
            "user_email": user["email"],
            "vote_type": vote_type,
        }).execute()
        if vote_type == "up":
            up += 1
        else:
            down += 1
    elif existing[0]["vote_type"] != vote_type:
        supabase_admin.table("votes").update({"vote_type": vote_type}).eq("id", existing[0]["id"]).execute()
        if vote_type == "up":
            up += 1
            down = max(0, down - 1)
        else:
            down += 1
            up = max(0, up - 1)

    supabase_admin.table("entities").update({"upvotes": up, "downvotes": down}).eq("id", entity_id).execute()
    recalculate_entity_trust(entity_id)
    return RedirectResponse(url=f"/search/{entity_id}", status_code=303)


@app.post("/api/entities/{entity_id}/review")
async def add_review(
    request: Request,
    entity_id: int,
    rating_type: str = Form(...),
    comment: str = Form(...),
):
    user = require_user(request)
    supabase_admin.table("reviews").insert({
        "entity_id": entity_id,
        "user_email": user["email"],
        "rating_type": rating_type if rating_type in ("trust", "scam") else "trust",
        "comment": comment.strip(),
    }).execute()
    return RedirectResponse(url=f"/search/{entity_id}", status_code=303)


# -------------------- 4. TRENDING SCAM REPORTS (20 PER PAGE + PREV/NEXT) --------------------
@app.get("/reports", response_class=HTMLResponse)
async def reports_page(request: Request, page: int = 1):
    per_page = 20
    page = max(1, page)
    start = (page - 1) * per_page
    end = start + per_page - 1

    res = (
        supabase_admin.table("reports")
        .select("*, entities(id, category, identifier, display_name, status, trust_score)", count="exact")
        .eq("status", "approved")
        .order("trending_score", desc=True)
        .order("created_at", desc=True)
        .range(start, end)
        .execute()
    )
    total = res.count or 0
    total_pages = max(1, math.ceil(total / per_page))

    return templates.TemplateResponse(
        "reports.html",
        base_context(
            request,
            active_nav="reports",
            reports=res.data or [],
            page=page,
            total_pages=total_pages,
            has_prev=page > 1,
            has_next=page < total_pages,
        ),
    )


@app.post("/api/reports/create")
async def create_report(
    request: Request,
    category: str = Form(...),
    identifier: str = Form(...),
    display_name: str = Form(...),
    title: str = Form(...),
    scam_type: str = Form("অগ্রিম পেমেন্ট প্রতারণা"),
    amount_lost: float = Form(0),
    description: str = Form(...),
    proof_image: Optional[UploadFile] = File(None),
):
    user = require_user(request)
    if category not in VALID_CATEGORIES:
        raise HTTPException(status_code=400, detail="অবৈধ ক্যাটাগরি")

    norm_id = normalize_identifier(category, identifier)
    if not norm_id:
        raise HTTPException(status_code=400, detail="সঠিক তথ্য দিন")

    # ImgBB Load Balancer দিয়ে প্রমাণ আপলোড
    proof_url = None
    if proof_image and proof_image.filename:
        proof_url = await upload_image_load_balanced(proof_image)

    existing = (
        supabase_admin.table("entities")
        .select("*")
        .eq("category", category)
        .eq("identifier", norm_id)
        .execute()
    ).data

    if existing:
        entity_id = existing[0]["id"]
        new_count = existing[0]["report_count"] + 1
        supabase_admin.table("entities").update({"report_count": new_count}).eq("id", entity_id).execute()
    else:
        ent_insert = supabase_admin.table("entities").insert({
            "category": category,
            "identifier": norm_id,
            "display_name": display_name.strip() or norm_id,
            "report_count": 1,
            "trust_score": 40,
            "status": "caution",
        }).execute()
        entity_id = ent_insert.data[0]["id"]

    supabase_admin.table("reports").insert({
        "entity_id": entity_id,
        "reporter_email": user["email"],
        "title": title.strip(),
        "description": description.strip(),
        "scam_type": scam_type.strip(),
        "amount_lost": amount_lost,
        "proof_image_url": proof_url,
        "status": "approved",
        "trending_score": 10,
    }).execute()

    recalculate_entity_trust(entity_id)
    return RedirectResponse(url=f"/search/{entity_id}", status_code=303)


# -------------------- 5. OTHER NAVIGATION PAGES --------------------
@app.get("/trusted", response_class=HTMLResponse)
async def trusted_page(request: Request):
    return templates.TemplateResponse("trusted.html", base_context(request, active_nav="trusted"))


@app.get("/community", response_class=HTMLResponse)
async def community_page(request: Request):
    reviews = (
        supabase_admin.table("reviews")
        .select("*, entities(id, category, identifier, display_name)")
        .order("created_at", desc=True)
        .limit(30)
        .execute()
    ).data or []
    return templates.TemplateResponse("community.html", base_context(request, active_nav="community", reviews=reviews))


@app.get("/coming-soon", response_class=HTMLResponse)
async def coming_soon_page(request: Request):
    return templates.TemplateResponse("coming_soon.html", base_context(request, active_nav="coming_soon"))


@app.get("/about", response_class=HTMLResponse)
async def about_page(request: Request):
    return templates.TemplateResponse("about.html", base_context(request, active_nav="about"))


# -------------------- 6. AUTHENTICATION (Email/Pass + Brevo 290/day + Direct Google OAuth) --------------------
@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    return templates.TemplateResponse("auth.html", base_context(request, active_nav="auth", mode="login"))


@app.get("/register", response_class=HTMLResponse)
async def register_page(request: Request):
    return templates.TemplateResponse("auth.html", base_context(request, active_nav="auth", mode="register"))


@app.post("/auth/login")
async def login_submit(request: Request, email: str = Form(...), password: str = Form(...)):
    clean_email = email.lower().strip()
    try:
        res = supabase_auth.auth.sign_in_with_password({"email": clean_email, "password": password})
        full_name = (res.user.user_metadata or {}).get("full_name", clean_email.split("@")[0])
        token = create_session_token(res.user.email, res.user.id, full_name)
        resp = RedirectResponse(
            url="/admin" if res.user.email.lower() == settings.ADMIN_EMAIL.lower() else "/",
            status_code=303,
        )
        resp.set_cookie(COOKIE_NAME, token, httponly=True, samesite="lax", max_age=60 * 60 * 24 * 7)
        return resp
    except Exception as exc:
        err_msg = str(exc).lower()
        if "email not confirmed" in err_msg:
            msg = "আপনার ইমেইল এখনো যাচাই করা হয়নি। ইনবক্সের কনফার্মেশন লিংকে ক্লিক করুন অথবা Continue with Google ব্যবহার করুন।"
        else:
            msg = "ইমেইল বা পাসওয়ার্ড সঠিক নয়।"
        return templates.TemplateResponse(
            "auth.html",
            base_context(request, mode="login", error=msg),
            status_code=400,
        )


@app.post("/auth/register")
async def register_submit(
    request: Request,
    full_name: str = Form(...),
    email: str = Form(...),
    password: str = Form(...),
):
    clean_email = email.lower().strip()
    clean_name = full_name.strip()

    if len(password) < 6:
        return templates.TemplateResponse(
            "auth.html",
            base_context(request, mode="register", error="পাসওয়ার্ড কমপক্ষে ৬ অক্ষরের হতে হবে।"),
            status_code=400,
        )

    # প্রতিদিন ২৯০টি ইমেইল লিমিট চেক (ফ্রন্টএন্ডে সংখ্যা দেখাবে না)
    if get_today_email_count() >= settings.BREVO_DAILY_LIMIT:
        return templates.TemplateResponse(
            "auth.html",
            base_context(
                request,
                mode="register",
                limit_reached=True,
                error="দুঃখিত! আজকের ইমেইল সাইনআপ সেবা সাময়িকভাবে পূর্ণ হয়েছে। অনুগ্রহ করে নিচের 'Continue with Google' বাটনে ক্লিক করে লগইন/সাইনআপ করুন।",
            ),
            status_code=429,
        )

    existing = supabase_admin.table("profiles").select("*").eq("email", clean_email).execute().data
    if existing:
        if existing[0]["email_verified"]:
            return templates.TemplateResponse(
                "auth.html",
                base_context(request, mode="login", error="এই ইমেইল দিয়ে আগেই অ্যাকাউন্ট খোলা আছে। অনুগ্রহ করে লগইন করুন।"),
                status_code=400,
            )
        user_id = existing[0]["id"]
    else:
        try:
            created = supabase_admin.auth.admin.create_user({
                "email": clean_email,
                "password": password,
                "email_confirm": False,
                "user_metadata": {"full_name": clean_name},
            })
            user_id = str(created.user.id)
            supabase_admin.table("profiles").insert({
                "id": user_id,
                "email": clean_email,
                "full_name": clean_name,
                "provider": "email",
                "email_verified": False,
            }).execute()
        except Exception as exc:
            return templates.TemplateResponse(
                "auth.html",
                base_context(request, mode="register", error=f"অ্যাকাউন্ট তৈরি করা যায়নি: {exc}"),
                status_code=400,
            )

    v_token = create_email_verify_token(user_id, clean_email, clean_name)
    confirm_url = f"{settings.SITE_URL.rstrip('/')}/auth/verify-email?token={v_token}"
    sent, status_msg = await send_confirmation_email_via_brevo(clean_email, clean_name, confirm_url)

    if not sent:
        is_limit = status_msg == "LIMIT_REACHED"
        return templates.TemplateResponse(
            "auth.html",
            base_context(
                request,
                mode="register",
                limit_reached=is_limit,
                error="আজকের ইমেইল সাইনআপ লিমিট শেষ হয়েছে। অনুগ্রহ করে 'Continue with Google' দিয়ে লগইন করুন।" if is_limit else status_msg,
            ),
            status_code=429 if is_limit else 500,
        )

    return templates.TemplateResponse(
        "auth.html",
        base_context(request, mode="verify_notice", verify_email=clean_email),
    )


@app.get("/auth/verify-email", response_class=HTMLResponse)
async def verify_email_link(request: Request, token: str):
    data = verify_email_token(token)
    if not data:
        return templates.TemplateResponse(
            "auth.html",
            base_context(request, mode="login", error="ভেরিফিকেশন লিংকটির মেয়াদ শেষ বা অবৈধ। আবার চেষ্টা করুন।"),
            status_code=400,
        )

    user_id = data["user_id"]
    email = data["email"]
    name = data.get("name", email.split("@")[0])

    supabase_admin.auth.admin.update_user_by_id(user_id, {"email_confirm": True})
    supabase_admin.table("profiles").update({"email_verified": True}).eq("id", user_id).execute()

    session_tok = create_session_token(email, user_id, name)
    resp = RedirectResponse(url="/", status_code=303)
    resp.set_cookie(COOKIE_NAME, session_tok, httponly=True, samesite="lax", max_age=60 * 60 * 24 * 7)
    return resp


@app.get("/auth/google/login")
async def google_login(request: Request):
    if not settings.GOOGLE_CLIENT_ID:
        raise HTTPException(status_code=500, detail="GOOGLE_CLIENT_ID সেট করা হয়নি।")
    redirect_uri = f"{settings.SITE_URL.rstrip('/')}/auth/google/callback"
    params = urlencode({
        "client_id": settings.GOOGLE_CLIENT_ID,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "access_type": "online",
        "prompt": "select_account",
    })
    return RedirectResponse(url=f"https://accounts.google.com/o/oauth2/v2/auth?{params}", status_code=302)


@app.get("/auth/google/callback")
async def google_callback(request: Request, code: Optional[str] = None, error: Optional[str] = None):
    if error or not code:
        return RedirectResponse(url="/login", status_code=303)

    redirect_uri = f"{settings.SITE_URL.rstrip('/')}/auth/google/callback"
    async with httpx.AsyncClient(timeout=15.0) as client:
        token_res = await client.post(
            "https://oauth2.googleapis.com/token",
            data={
                "code": code,
                "client_id": settings.GOOGLE_CLIENT_ID,
                "client_secret": settings.GOOGLE_CLIENT_SECRET,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
        )
        token_data = token_res.json()
        access_token = token_data.get("access_token")
        if not access_token:
            return RedirectResponse(url="/login", status_code=303)

        user_res = await client.get(
            "https://www.googleapis.com/oauth2/v2/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        g_user = user_res.json()

    email = (g_user.get("email") or "").lower().strip()
    name = g_user.get("name") or email.split("@")[0]
    if not email:
        return RedirectResponse(url="/login", status_code=303)

    existing = supabase_admin.table("profiles").select("*").eq("email", email).execute().data
    if existing:
        user_id = existing[0]["id"]
        if not existing[0]["email_verified"]:
            supabase_admin.auth.admin.update_user_by_id(user_id, {"email_confirm": True})
            supabase_admin.table("profiles").update({"email_verified": True}).eq("id", user_id).execute()
    else:
        created = supabase_admin.auth.admin.create_user({
            "email": email,
            "email_confirm": True,
            "user_metadata": {"full_name": name, "provider": "google"},
        })
        user_id = str(created.user.id)
        supabase_admin.table("profiles").insert({
            "id": user_id,
            "email": email,
            "full_name": name,
            "provider": "google",
            "email_verified": True,
        }).execute()

    session_tok = create_session_token(email, user_id, name)
    resp = RedirectResponse(
        url="/admin" if email == settings.ADMIN_EMAIL.lower() else "/",
        status_code=303,
    )
    resp.set_cookie(COOKIE_NAME, session_tok, httponly=True, samesite="lax", max_age=60 * 60 * 24 * 7)
    return resp


@app.get("/logout")
async def logout():
    resp = RedirectResponse(url="/", status_code=303)
    resp.delete_cookie(COOKIE_NAME)
    return resp


# -------------------- 7. ADMIN PANEL (admin@gmail.com ONLY) --------------------
@app.get("/admin", response_class=HTMLResponse)
async def admin_panel(request: Request):
    user = get_current_user(request)
    if not user or not user.get("is_admin"):
        return RedirectResponse(url="/login", status_code=303)

    imgbb_keys = supabase_admin.table("imgbb_keys").select("*").order("id", desc=False).execute().data or []
    recent_reports = (
        supabase_admin.table("reports")
        .select("*, entities(id, identifier, category, status)")
        .order("created_at", desc=True)
        .limit(30)
        .execute()
    ).data or []
    entities = supabase_admin.table("entities").select("*").order("created_at", desc=True).limit(30).execute().data or []
    brevo_today_count = get_today_email_count()

    return templates.TemplateResponse(
        "admin.html",
        base_context(
            request,
            active_nav="admin",
            imgbb_keys=imgbb_keys,
            recent_reports=recent_reports,
            entities=entities,
            brevo_today_count=brevo_today_count,
            brevo_daily_limit=settings.BREVO_DAILY_LIMIT,
        ),
    )


@app.post("/admin/imgbb/add")
async def admin_add_imgbb_key(request: Request, label: str = Form(...), api_key: str = Form(...)):
    require_admin(request)
    supabase_admin.table("imgbb_keys").insert({
        "label": label.strip(),
        "api_key": api_key.strip(),
        "is_active": True,
    }).execute()
    return RedirectResponse(url="/admin", status_code=303)


@app.post("/admin/imgbb/{key_id}/toggle")
async def admin_toggle_imgbb_key(request: Request, key_id: int):
    require_admin(request)
    row = supabase_admin.table("imgbb_keys").select("is_active").eq("id", key_id).single().execute().data
    if row:
        supabase_admin.table("imgbb_keys").update({"is_active": not row["is_active"]}).eq("id", key_id).execute()
    return RedirectResponse(url="/admin", status_code=303)


@app.post("/admin/imgbb/{key_id}/delete")
async def admin_delete_imgbb_key(request: Request, key_id: int):
    require_admin(request)
    supabase_admin.table("imgbb_keys").delete().eq("id", key_id).execute()
    return RedirectResponse(url="/admin", status_code=303)


@app.post("/admin/entity/{entity_id}/status")
async def admin_update_entity_status(
    request: Request,
    entity_id: int,
    status: str = Form(...),
    trust_score: int = Form(...),
):
    require_admin(request)
    supabase_admin.table("entities").update({
        "status": status,
        "trust_score": max(0, min(100, trust_score)),
    }).eq("id", entity_id).execute()
    return RedirectResponse(url="/admin", status_code=303)


@app.post("/admin/report/{report_id}/status")
async def admin_update_report_status(request: Request, report_id: int, status: str = Form(...)):
    require_admin(request)
    supabase_admin.table("reports").update({"status": status}).eq("id", report_id).execute()
    return RedirectResponse(url="/admin", status_code=303)

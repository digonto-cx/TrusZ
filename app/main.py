import math
from typing import Optional
from fastapi import FastAPI, Request, Form, File, UploadFile, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.config import settings
from app.db import supabase_admin, supabase_auth
from app.auth import (
    COOKIE_NAME,
    create_session_token,
    get_current_user,
    require_user,
    require_admin,
)
from app.services.normalizer import VALID_CATEGORIES, normalize_identifier
from app.services.imgbb import upload_image_load_balanced

app = FastAPI(title="TrustVerify")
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
    # সরল ও স্বচ্ছ Trust Score Formula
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
        "status": status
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

    total_entities = supabase_admin.table("entities").select("id", count="exact").execute().count or 0
    total_reports = supabase_admin.table("reports").select("id", count="exact").execute().count or 0

    return templates.TemplateResponse(
        "index.html",
        base_context(
            request,
            active_nav="home",
            recent_reports=recent_reports,
            trusted_entities=trusted_entities,
            stats={"entities": total_entities, "reports": total_reports},
        ),
    )


# -------------------- 2. SEARCH PAGE (/search) --------------------
@app.get("/search", response_class=HTMLResponse)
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
            .limit(20)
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


# Vote & Review Endpoints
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
            "vote_type": vote_type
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
    scam_type: str = Form("Online Fraud"),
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

    # ImgBB Load Balancer দিয়ে ইমেজ আপলোড
    proof_url = None
    if proof_image and proof_image.filename:
        proof_url = await upload_image_load_balanced(proof_image)

    # Entity খোঁজা বা নতুন তৈরি করা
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
    items = (
        supabase_admin.table("entities")
        .select("*")
        .eq("status", "trusted")
        .order("trust_score", desc=True)
        .limit(40)
        .execute()
    ).data or []
    return templates.TemplateResponse("trusted.html", base_context(request, active_nav="trusted", items=items))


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


# -------------------- 6. AUTHENTICATION --------------------
@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    return templates.TemplateResponse("auth.html", base_context(request, active_nav="auth", mode="login"))


@app.get("/register", response_class=HTMLResponse)
async def register_page(request: Request):
    return templates.TemplateResponse("auth.html", base_context(request, active_nav="auth", mode="register"))


@app.post("/auth/login")
async def login_submit(request: Request, email: str = Form(...), password: str = Form(...)):
    try:
        res = supabase_auth.auth.sign_in_with_password({"email": email.strip(), "password": password})
        token = create_session_token(res.user.email, res.user.id)
        resp = RedirectResponse(url="/admin" if res.user.email.lower() == settings.ADMIN_EMAIL.lower() else "/", status_code=303)
        resp.set_cookie(COOKIE_NAME, token, httponly=True, samesite="lax", max_age=60 * 60 * 24 * 7)
        return resp
    except Exception:
        return templates.TemplateResponse(
            "auth.html",
            base_context(request, mode="login", error="ইমেইল বা পাসওয়ার্ড সঠিক নয়।"),
            status_code=400,
        )


@app.post("/auth/register")
async def register_submit(request: Request, email: str = Form(...), password: str = Form(...)):
    try:
        res = supabase_auth.auth.sign_up({"email": email.strip(), "password": password})
        if res.user:
            token = create_session_token(res.user.email, res.user.id)
            resp = RedirectResponse(url="/", status_code=303)
            resp.set_cookie(COOKIE_NAME, token, httponly=True, samesite="lax", max_age=60 * 60 * 24 * 7)
            return resp
    except Exception as exc:
        return templates.TemplateResponse(
            "auth.html",
            base_context(request, mode="register", error=f"রেজিস্ট্রেশন ব্যর্থ হয়েছে: {exc}"),
            status_code=400,
        )
    return RedirectResponse(url="/login", status_code=303)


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

    return templates.TemplateResponse(
        "admin.html",
        base_context(
            request,
            active_nav="admin",
            imgbb_keys=imgbb_keys,
            recent_reports=recent_reports,
            entities=entities,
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

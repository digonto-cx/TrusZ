import math
import random
import re
import uuid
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
from app.services.normalizer import (
    VALID_CATEGORIES,
    normalize_identifier,
    is_telegram_link,
    extract_telegram_username,
    is_web_link,
    extract_domain,
)
from app.services.imgbb import upload_image_load_balanced
from app.services.brevo import get_today_email_count, send_confirmation_email_via_brevo

app = FastAPI(title="OpenProof")
app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="app/templates")


# -------------------- GENERAL, NOTIFICATION, PROFILE & XS HELPERS --------------------
def is_user_banned(email: str) -> bool:
    if not email:
        return False
    try:
        res = supabase_admin.table("profiles").select("is_banned").eq("email", email.lower().strip()).execute().data
        return bool(res and res[0].get("is_banned"))
    except Exception:
        return False


def ensure_not_banned(user: dict):
    if user and is_user_banned(user.get("email", "")):
        raise HTTPException(status_code=403, detail="আপনার অ্যাকাউন্টটি অ্যাডমিন কর্তৃক ব্যান করা হয়েছে।")


def create_notification(recipient_email: str, actor_email: str, notif_type: str, message: str, link: str):
    if not recipient_email or not actor_email:
        return
    if recipient_email.lower().strip() == actor_email.lower().strip():
        return
    try:
        supabase_admin.table("notifications").insert({
            "recipient_email": recipient_email.lower().strip(),
            "actor_email": actor_email.lower().strip(),
            "notif_type": notif_type,
            "message": message,
            "link": link,
            "is_read": False,
        }).execute()
    except Exception:
        pass


def base_context(request: Request, active_nav: str = "home", **kwargs):
    user = get_current_user(request)
    unread_notif_count = 0
    if user:
        try:
            prof_res = (
                supabase_admin.table("profiles")
                .select("full_name, avatar_url, username, uid")
                .eq("email", user["email"].lower())
                .execute()
            ).data
            if prof_res:
                user["name"] = prof_res[0].get("full_name") or user.get("name")
                user["avatar_url"] = prof_res[0].get("avatar_url") or ""
                user["handle"] = prof_res[0].get("username") or prof_res[0].get("uid")

            res = (
                supabase_admin.table("notifications")
                .select("id", count="exact")
                .eq("recipient_email", user["email"].lower())
                .eq("is_read", False)
                .execute()
            )
            unread_notif_count = res.count or 0
        except Exception:
            unread_notif_count = 0

    return {
        "request": request,
        "user": user,
        "active_nav": active_nav,
        "categories": VALID_CATEGORIES,
        "unread_notif_count": unread_notif_count,
        **kwargs,
    }


def generate_unique_uid() -> str:
    for _ in range(10):
        candidate = str(random.randint(1000000, 9999999))
        exists = supabase_admin.table("profiles").select("id").eq("uid", candidate).execute().data
        if not exists:
            return candidate
    return str(random.randint(1000000, 9999999))


def ensure_profile_uid(email: str):
    res = supabase_admin.table("profiles").select("*").eq("email", email.lower()).execute().data
    if not res:
        return None
    prof = res[0]
    if not prof.get("uid"):
        new_uid = generate_unique_uid()
        supabase_admin.table("profiles").update({"uid": new_uid}).eq("id", prof["id"]).execute()
        prof["uid"] = new_uid
    return prof


def get_profile_by_handle(handle: str):
    clean = handle.strip().lstrip("@").lower()
    if clean.isdigit() and len(clean) == 7:
        res = supabase_admin.table("profiles").select("*").eq("uid", clean).execute().data
        if res:
            return res[0]
    res = supabase_admin.table("profiles").select("*").ilike("username", clean).execute().data
    return res[0] if res else None


def attach_author_profiles(items: list, email_field: str = "reporter_email"):
    emails = list({item.get(email_field) for item in items if item.get(email_field)})
    profile_map = {}
    if emails:
        profs = (
            supabase_admin.table("profiles")
            .select("email, uid, username, full_name, avatar_url, is_verified, is_volunteer")
            .in_("email", emails)
            .execute()
        ).data or []
        for p in profs:
            p["is_admin"] = p["email"].lower() == settings.ADMIN_EMAIL.lower()
            profile_map[p["email"]] = p
    for item in items:
        item["author_profile"] = profile_map.get(item.get(email_field))
    return items


def get_parent_domain_entity(raw_value: str):
    if not is_web_link(raw_value):
        return None
    dom = extract_domain(raw_value)
    if not dom:
        return None
    res = (
        supabase_admin.table("entities")
        .select("*")
        .eq("category", "domain")
        .eq("identifier", dom)
        .execute()
    ).data
    return res[0] if res else None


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


def sanitize_entity_for_viewer(entity: dict, viewer_email: Optional[str], is_admin: bool = False) -> dict:
    if not entity or not entity.get("is_xs") or is_admin:
        return entity

    e = dict(entity)
    clean_viewer = (viewer_email or "").lower().strip()

    user_report_count = 0
    if clean_viewer:
        r_chk = (
            supabase_admin.table("reports")
            .select("id", count="exact")
            .eq("entity_id", e["id"])
            .eq("reporter_email", clean_viewer)
            .execute()
        )
        user_report_count = r_chk.count or 0

    e["report_count"] = user_report_count
    e["trust_score"] = e.get("xs_boost_score") or 95
    e["upvotes"] = (e.get("upvotes") or 0) + (e.get("xs_boost_upvotes") or 45)
    e["downvotes"] = 0
    e["status"] = "trusted" if e["trust_score"] >= 70 else "unverified"
    return e


def filter_xs_reports(reports: list, viewer_email: Optional[str], is_admin: bool = False) -> list:
    if is_admin:
        return reports
    clean_viewer = (viewer_email or "").lower().strip()
    filtered = []
    for r in reports:
        ent = r.get("entities") or {}
        if ent.get("is_xs"):
            if clean_viewer and r.get("reporter_email", "").lower() == clean_viewer:
                filtered.append(r)
        else:
            filtered.append(r)
    return filtered


def filter_xs_reviews(reviews: list, viewer_email: Optional[str], is_admin: bool = False, entity_is_xs: Optional[bool] = None) -> list:
    if is_admin:
        return reviews
    clean_viewer = (viewer_email or "").lower().strip()
    filtered = []
    for rev in reviews:
        ent_xs = entity_is_xs if entity_is_xs is not None else (rev.get("entities") or {}).get("is_xs", False)
        if ent_xs and rev.get("rating_type") == "scam":
            if clean_viewer and rev.get("user_email", "").lower() == clean_viewer:
                filtered.append(rev)
        else:
            filtered.append(rev)
    return filtered


# -------------------- 1. LANDING PAGE (/) --------------------
@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    viewer = get_current_user(request)
    v_email = viewer["email"] if viewer else None
    v_admin = bool(viewer and viewer.get("is_admin"))

    recent_reports_raw = (
        supabase_admin.table("reports")
        .select("*, entities(id, category, identifier, display_name, status, trust_score, is_xs)")
        .eq("status", "approved")
        .order("created_at", desc=True)
        .limit(12)
        .execute()
    ).data or []
    recent_reports = filter_xs_reports(recent_reports_raw, v_email, v_admin)[:4]

    trusted_entities_raw = (
        supabase_admin.table("entities")
        .select("*")
        .eq("status", "trusted")
        .order("trust_score", desc=True)
        .limit(4)
        .execute()
    ).data or []
    trusted_entities = [sanitize_entity_for_viewer(e, v_email, v_admin) for e in trusted_entities_raw]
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
    matched_domain = None
    clean_q = (q or "").strip()

    viewer = get_current_user(request)
    v_email = viewer["email"] if viewer else None
    v_admin = bool(viewer and viewer.get("is_admin"))

    # ১. Telegram লিংক হলে @username নিয়ে Telegram ক্যাটাগরিতে সার্চ করবে
    if clean_q and (is_telegram_link(clean_q) or clean_q.startswith("@")):
        tg_username = extract_telegram_username(clean_q)
        if tg_username:
            clean_q = tg_username
            category = "telegram"

    if clean_q:
        searched = True
        parent_domain_ent = None

        # ২. Web লিংক হলে আগে মূল Domain-এর ডেটা চেক করবে
        if category in ("", "url", "domain") and is_web_link(clean_q):
            parent_domain_ent = get_parent_domain_entity(clean_q)

        domain_has_priority = bool(
            parent_domain_ent and (
                parent_domain_ent.get("is_xs")
                or (parent_domain_ent.get("report_count") or 0) > 0
                or parent_domain_ent.get("status") in ("scam", "caution")
            )
        )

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
        found = query.order("trust_score", desc=True).limit(30).execute().data or []

        if parent_domain_ent:
            if parent_domain_ent.get("is_xs"):
                matched_domain = parent_domain_ent["identifier"]
                results = [parent_domain_ent]
            elif domain_has_priority:
                matched_domain = parent_domain_ent["identifier"]
                rest = [item for item in found if item["id"] != parent_domain_ent["id"]]
                results = [parent_domain_ent] + rest
            elif found:
                results = found
            else:
                matched_domain = parent_domain_ent["identifier"]
                results = [parent_domain_ent]
        else:
            results = found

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

    results = [sanitize_entity_for_viewer(item, v_email, v_admin) for item in results]
    hero_entity = results[0] if (searched and results) else None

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
            matched_domain=matched_domain,
            hero_entity=hero_entity,
        ),
    )


# -------------------- 3. ENTITY DETAILS (/search/<id>) WITH PINNED + 10/PAGE + EDIT/DELETE --------------------
@app.get("/search/{entity_id}", response_class=HTMLResponse)
@app.get("/serch/{entity_id}", response_class=HTMLResponse)
async def entity_detail(request: Request, entity_id: int, rpage: int = 1):
    ent_res = supabase_admin.table("entities").select("*").eq("id", entity_id).execute()
    if not ent_res.data:
        return templates.TemplateResponse(
            "search.html",
            base_context(request, active_nav="search", searched=True, results=[], q="", selected_category=""),
            status_code=404,
        )

    raw_entity = ent_res.data[0]
    if raw_entity.get("category") == "url":
        p_dom = get_parent_domain_entity(raw_entity.get("identifier", ""))
        if p_dom and p_dom.get("is_xs"):
            raw_entity["is_xs"] = True
            raw_entity["xs_boost_score"] = p_dom.get("xs_boost_score", 95)
            raw_entity["xs_boost_upvotes"] = p_dom.get("xs_boost_upvotes", 45)

    viewer = get_current_user(request)
    viewer_email = viewer["email"].lower() if viewer else None
    is_admin = bool(viewer and viewer.get("is_admin"))

    entity = sanitize_entity_for_viewer(raw_entity, viewer_email, is_admin)

    reviews_raw = (
        supabase_admin.table("reviews")
        .select("*")
        .eq("entity_id", entity_id)
        .order("created_at", desc=True)
        .execute()
    ).data or []
    reviews = filter_xs_reviews(reviews_raw, viewer_email, is_admin, bool(raw_entity.get("is_xs")))

    reports_all_raw = (
        supabase_admin.table("reports")
        .select("*")
        .eq("entity_id", entity_id)
        .eq("status", "approved")
        .order("created_at", desc=False)
        .execute()
    ).data or []

    if raw_entity.get("is_xs") and not is_admin:
        visible_reports = [
            r for r in reports_all_raw
            if viewer_email and r.get("reporter_email", "").lower() == viewer_email
        ]
    else:
        visible_reports = reports_all_raw

    creator_email = (raw_entity.get("creator_email") or "").lower()
    pinned_report = None
    for r in visible_reports:
        if creator_email and r.get("reporter_email", "").lower() == creator_email:
            pinned_report = r
            break
    if not pinned_report and visible_reports:
        pinned_report = visible_reports[0]

    followup_all = [r for r in visible_reports if not pinned_report or r["id"] != pinned_report["id"]]
    followup_all.reverse()

    per_page = 10
    rpage = max(1, rpage)
    total_followup = len(followup_all)
    total_rpages = max(1, math.ceil(total_followup / per_page))
    start = (rpage - 1) * per_page
    paged_reports = followup_all[start : start + per_page]

    attach_author_profiles(reviews, "user_email")
    if pinned_report:
        attach_author_profiles([pinned_report], "reporter_email")
    attach_author_profiles(paged_reports, "reporter_email")

    starter_profile = None
    if not (raw_entity.get("is_xs") and not is_admin):
        target_creator = creator_email or (pinned_report.get("reporter_email", "").lower() if pinned_report else "")
        if target_creator:
            sp_res = (
                supabase_admin.table("profiles")
                .select("email, uid, username, full_name, avatar_url, is_verified, is_volunteer")
                .eq("email", target_creator)
                .execute()
            ).data
            if sp_res:
                starter_profile = sp_res[0]
                starter_profile["is_admin"] = starter_profile["email"].lower() == settings.ADMIN_EMAIL.lower()

    return templates.TemplateResponse(
        "detail.html",
        base_context(
            request,
            active_nav="search",
            entity=entity,
            starter_profile=starter_profile,
            pinned_report=pinned_report,
            reports=paged_reports,
            total_followup=total_followup,
            total_visible_reports=len(visible_reports),
            rpage=rpage,
            total_rpages=total_rpages,
            has_rprev=rpage > 1,
            has_rnext=rpage < total_rpages,
            reviews=reviews,
        ),
    )


@app.post("/api/entities/{entity_id}/vote")
async def vote_entity(request: Request, entity_id: int, vote_type: str = Form(...)):
    user = require_user(request)
    ensure_not_banned(user)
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
    ensure_not_banned(user)
    supabase_admin.table("reviews").insert({
        "entity_id": entity_id,
        "user_email": user["email"],
        "rating_type": rating_type if rating_type in ("trust", "scam") else "trust",
        "comment": comment.strip(),
    }).execute()

    ent = supabase_admin.table("entities").select("creator_email, display_name, is_xs").eq("id", entity_id).single().execute().data
    if ent and ent.get("creator_email") and not ent.get("is_xs"):
        actor_name = user.get("name") or user["email"].split("@")[0]
        create_notification(
            recipient_email=ent["creator_email"],
            actor_email=user["email"],
            notif_type="comment",
            message=f"{actor_name} আপনার '{ent['display_name']}' থ্রেডে একটি নতুন মন্তব্য করেছেন।",
            link=f"/search/{entity_id}",
        )

    return RedirectResponse(url=f"/search/{entity_id}", status_code=303)


@app.post("/api/entities/{entity_id}/report")
async def create_followup_report(
    request: Request,
    entity_id: int,
    title: str = Form(...),
    amount_lost: float = Form(0),
    description: str = Form(...),
    proof_image: Optional[UploadFile] = File(None),
):
    user = require_user(request)
    ensure_not_banned(user)
    ent = supabase_admin.table("entities").select("*").eq("id", entity_id).single().execute().data
    if not ent:
        raise HTTPException(status_code=404, detail="প্রোফাইল পাওয়া যায়নি")

    proof_url = None
    if proof_image and proof_image.filename:
        proof_url = await upload_image_load_balanced(proof_image)

    supabase_admin.table("reports").insert({
        "entity_id": entity_id,
        "reporter_email": user["email"],
        "title": title.strip(),
        "description": description.strip(),
        "scam_type": "কমিউনিটি ফলো-আপ রিপোর্ট",
        "amount_lost": amount_lost,
        "proof_image_url": proof_url,
        "status": "approved",
        "trending_score": 10,
    }).execute()

    supabase_admin.table("entities").update({
        "report_count": (ent.get("report_count") or 0) + 1
    }).eq("id", entity_id).execute()
    recalculate_entity_trust(entity_id)

    if ent.get("creator_email") and not ent.get("is_xs"):
        actor_name = user.get("name") or user["email"].split("@")[0]
        create_notification(
            recipient_email=ent["creator_email"],
            actor_email=user["email"],
            notif_type="report",
            message=f"{actor_name} আপনার '{ent['display_name']}' থ্রেডে একটি নতুন রিপোর্ট যুক্ত করেছেন।",
            link=f"/search/{entity_id}",
        )

    return RedirectResponse(url=f"/search/{entity_id}", status_code=303)


@app.post("/api/reports/{report_id}/edit")
async def edit_report_submit(
    request: Request,
    report_id: int,
    title: str = Form(...),
    amount_lost: float = Form(0),
    description: str = Form(...),
):
    user = require_user(request)
    ensure_not_banned(user)
    rep = supabase_admin.table("reports").select("*").eq("id", report_id).single().execute().data
    if not rep:
        raise HTTPException(status_code=404, detail="রিপোর্ট পাওয়া যায়নি")

    if rep["reporter_email"].lower() != user["email"].lower() and not user.get("is_admin"):
        raise HTTPException(status_code=403, detail="এই রিপোর্ট এডিট করার অনুমতি নেই।")

    supabase_admin.table("reports").update({
        "title": title.strip(),
        "amount_lost": max(0, amount_lost),
        "description": description.strip(),
    }).eq("id", report_id).execute()

    return RedirectResponse(url=f"/search/{rep['entity_id']}", status_code=303)


@app.post("/api/reports/{report_id}/delete")
async def delete_report_submit(request: Request, report_id: int):
    user = require_user(request)
    ensure_not_banned(user)
    rep = supabase_admin.table("reports").select("*").eq("id", report_id).single().execute().data
    if not rep:
        raise HTTPException(status_code=404, detail="রিপোর্ট পাওয়া যায়নি")

    if rep["reporter_email"].lower() != user["email"].lower() and not user.get("is_admin"):
        raise HTTPException(status_code=403, detail="এই রিপোর্ট ডিলিট করার অনুমতি নেই।")

    entity_id = rep["entity_id"]
    supabase_admin.table("reports").delete().eq("id", report_id).execute()

    ent = supabase_admin.table("entities").select("report_count").eq("id", entity_id).single().execute().data
    if ent:
        new_count = max(0, (ent.get("report_count") or 1) - 1)
        supabase_admin.table("entities").update({"report_count": new_count}).eq("id", entity_id).execute()
        recalculate_entity_trust(entity_id)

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
        .select("*, entities(id, category, identifier, display_name, status, trust_score, is_xs)", count="exact")
        .eq("status", "approved")
        .order("trending_score", desc=True)
        .order("created_at", desc=True)
        .range(start, end)
        .execute()
    )
    total = res.count or 0
    total_pages = max(1, math.ceil(total / per_page))

    viewer = get_current_user(request)
    v_email = viewer["email"] if viewer else None
    v_admin = bool(viewer and viewer.get("is_admin"))

    reports = filter_xs_reports(res.data or [], v_email, v_admin)
    attach_author_profiles(reports, "reporter_email")

    return templates.TemplateResponse(
        "reports.html",
        base_context(
            request,
            active_nav="reports",
            reports=reports,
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
    ensure_not_banned(user)

    if is_telegram_link(identifier):
        category = "telegram"

    if category not in VALID_CATEGORIES:
        raise HTTPException(status_code=400, detail="অবৈধ ক্যাটাগরি")

    norm_id = normalize_identifier(category, identifier)
    if not norm_id:
        raise HTTPException(status_code=400, detail="সঠিক তথ্য দিন")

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

        if existing[0].get("creator_email") and not existing[0].get("is_xs"):
            actor_name = user.get("name") or user["email"].split("@")[0]
            create_notification(
                recipient_email=existing[0]["creator_email"],
                actor_email=user["email"],
                notif_type="report",
                message=f"{actor_name} আপনার '{existing[0]['display_name']}' থ্রেডে একটি নতুন রিপোর্ট যুক্ত করেছেন।",
                link=f"/search/{entity_id}",
            )
    else:
        ent_insert = supabase_admin.table("entities").insert({
            "category": category,
            "identifier": norm_id,
            "display_name": display_name.strip() or norm_id,
            "creator_email": user["email"],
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
    reviews_raw = (
        supabase_admin.table("reviews")
        .select("*, entities(id, category, identifier, display_name, is_xs)")
        .order("created_at", desc=True)
        .limit(40)
        .execute()
    ).data or []

    viewer = get_current_user(request)
    v_email = viewer["email"] if viewer else None
    v_admin = bool(viewer and viewer.get("is_admin"))

    reviews = filter_xs_reviews(reviews_raw, v_email, v_admin, None)[:30]
    attach_author_profiles(reviews, "user_email")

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
    return templates.TemplateResponse(
        "auth.html",
        base_context(request, active_nav="auth", mode="login", email_signup_enabled=settings.EMAIL_SIGNUP_ENABLED),
    )


@app.get("/register", response_class=HTMLResponse)
async def register_page(request: Request):
    return templates.TemplateResponse(
        "auth.html",
        base_context(request, active_nav="auth", mode="register", email_signup_enabled=settings.EMAIL_SIGNUP_ENABLED),
    )


@app.post("/auth/login")
async def login_submit(request: Request, email: str = Form(...), password: str = Form(...)):
    clean_email = email.lower().strip()
    if is_user_banned(clean_email):
        return templates.TemplateResponse(
            "auth.html",
            base_context(request, mode="login", email_signup_enabled=settings.EMAIL_SIGNUP_ENABLED, error="আপনার অ্যাকাউন্টটি অ্যাডমিন কর্তৃক ব্যান করা হয়েছে।"),
            status_code=403,
        )

    try:
        res = supabase_auth.auth.sign_in_with_password({"email": clean_email, "password": password})
        full_name = (res.user.user_metadata or {}).get("full_name", clean_email.split("@")[0])

        prof = ensure_profile_uid(clean_email)
        if not prof:
            supabase_admin.table("profiles").insert({
                "id": str(res.user.id),
                "uid": generate_unique_uid(),
                "email": clean_email,
                "full_name": full_name,
                "provider": "email",
                "email_verified": True,
            }).execute()
        else:
            full_name = prof.get("full_name") or full_name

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
            base_context(request, mode="login", email_signup_enabled=settings.EMAIL_SIGNUP_ENABLED, error=msg),
            status_code=400,
        )


@app.post("/auth/register")
async def register_submit(
    request: Request,
    full_name: str = Form(...),
    email: str = Form(...),
    password: str = Form(...),
):
    if not settings.EMAIL_SIGNUP_ENABLED:
        return templates.TemplateResponse(
            "auth.html",
            base_context(
                request,
                mode="register",
                email_signup_enabled=False,
                error="ইমেইল ও পাসওয়ার্ড দিয়ে নতুন সাইনআপ বর্তমানে সাময়িকভাবে বন্ধ আছে। অনুগ্রহ করে 'Continue with Google' ব্যবহার করুন।",
            ),
            status_code=403,
        )

    clean_email = email.lower().strip()
    clean_name = full_name.strip()

    if len(password) < 6:
        return templates.TemplateResponse(
            "auth.html",
            base_context(request, mode="register", email_signup_enabled=True, error="পাসওয়ার্ড কমপক্ষে ৬ অক্ষরের হতে হবে।"),
            status_code=400,
        )

    if get_today_email_count() >= settings.BREVO_DAILY_LIMIT:
        return templates.TemplateResponse(
            "auth.html",
            base_context(
                request,
                mode="register",
                email_signup_enabled=True,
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
                base_context(request, mode="login", email_signup_enabled=True, error="এই ইমেইল দিয়ে আগেই অ্যাকাউন্ট খোলা আছে। অনুগ্রহ করে লগইন করুন।"),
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
                "uid": generate_unique_uid(),
                "email": clean_email,
                "full_name": clean_name,
                "provider": "email",
                "email_verified": False,
            }).execute()
        except Exception as exc:
            return templates.TemplateResponse(
                "auth.html",
                base_context(request, mode="register", email_signup_enabled=True, error=f"অ্যাকাউন্ট তৈরি করা যায়নি: {exc}"),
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
                email_signup_enabled=True,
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
            base_context(request, mode="login", email_signup_enabled=settings.EMAIL_SIGNUP_ENABLED, error="ভেরিফিকেশন লিংকটির মেয়াদ শেষ বা অবৈধ। আবার চেষ্টা করুন।"),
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
    picture = g_user.get("picture") or ""
    if not email:
        return RedirectResponse(url="/login", status_code=303)

    if is_user_banned(email):
        return templates.TemplateResponse(
            "auth.html",
            base_context(request, mode="login", email_signup_enabled=settings.EMAIL_SIGNUP_ENABLED, error="আপনার অ্যাকাউন্টটি অ্যাডমিন কর্তৃক ব্যান করা হয়েছে।"),
            status_code=403,
        )

    existing = supabase_admin.table("profiles").select("*").eq("email", email).execute().data
    if existing:
        user_id = existing[0]["id"]
        name = existing[0].get("full_name") or name
        if not existing[0].get("uid"):
            ensure_profile_uid(email)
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
            "uid": generate_unique_uid(),
            "email": email,
            "full_name": name,
            "avatar_url": picture,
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


# -------------------- 7. USER PROFILE SYSTEM (/profile & /u/<username_or_uid>) --------------------
@app.get("/profile")
async def my_profile_redirect(request: Request):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=303)
    prof = ensure_profile_uid(user["email"])
    if not prof:
        return RedirectResponse(url="/", status_code=303)
    handle = prof.get("username") or prof.get("uid")
    return RedirectResponse(url=f"/u/{handle}", status_code=303)


@app.get("/profile/edit", response_class=HTMLResponse)
async def edit_profile_page(request: Request):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=303)
    prof = ensure_profile_uid(user["email"])
    return templates.TemplateResponse(
        "profile_edit.html",
        base_context(request, active_nav="profile", profile=prof),
    )


@app.post("/profile/edit")
async def edit_profile_submit(
    request: Request,
    full_name: str = Form(...),
    username: str = Form(""),
    bio: str = Form(""),
    is_private: Optional[str] = Form(None),
    avatar_file: Optional[UploadFile] = File(None),
    cover_file: Optional[UploadFile] = File(None),
):
    user = require_user(request)
    ensure_not_banned(user)
    prof = ensure_profile_uid(user["email"])
    clean_username = re.sub(r"[^a-z0-9_]", "", username.strip().lstrip("@").lower())

    if clean_username:
        taken = (
            supabase_admin.table("profiles")
            .select("id")
            .ilike("username", clean_username)
            .neq("id", prof["id"])
            .execute()
        ).data
        if taken:
            return templates.TemplateResponse(
                "profile_edit.html",
                base_context(request, active_nav="profile", profile=prof, error="এই Username-টি আগেই নেওয়া হয়েছে। অন্যটি চেষ্টা করুন।"),
                status_code=400,
            )

    clean_bio = bio.replace("\r\n", "\n").strip()[:250]
    update_data = {
        "full_name": full_name.strip() or prof["full_name"],
        "username": clean_username or None,
        "bio": clean_bio,
        "is_private": is_private == "on",
    }

    if avatar_file and avatar_file.filename:
        update_data["avatar_url"] = await upload_image_load_balanced(avatar_file)
    if cover_file and cover_file.filename:
        update_data["cover_url"] = await upload_image_load_balanced(cover_file)

    supabase_admin.table("profiles").update(update_data).eq("id", prof["id"]).execute()
    target = clean_username or prof["uid"]
    resp = RedirectResponse(url=f"/u/{target}", status_code=303)
    new_token = create_session_token(user["email"], user["user_id"], update_data["full_name"])
    resp.set_cookie(COOKIE_NAME, new_token, httponly=True, samesite="lax", max_age=60 * 60 * 24 * 7)
    return resp


@app.get("/u/{handle}", response_class=HTMLResponse)
async def public_profile_page(request: Request, handle: str, tab: str = "reports"):
    prof = get_profile_by_handle(handle)
    if not prof:
        raise HTTPException(status_code=404, detail="প্রোফাইল পাওয়া যায়নি")
    if not prof.get("uid"):
        prof = ensure_profile_uid(prof["email"])

    viewer = get_current_user(request)
    is_owner = bool(viewer and viewer["email"].lower() == prof["email"].lower())
    is_admin_viewer = bool(viewer and viewer.get("is_admin"))
    can_view_details = (not prof.get("is_private")) or is_owner or is_admin_viewer

    follower_res = (
        supabase_admin.table("profile_follows")
        .select("id", count="exact")
        .eq("target_profile_id", prof["id"])
        .execute()
    )
    follower_count = follower_res.count or 0
    is_following = False
    if viewer and not is_owner:
        f_chk = (
            supabase_admin.table("profile_follows")
            .select("id")
            .eq("follower_email", viewer["email"])
            .eq("target_profile_id", prof["id"])
            .execute()
        ).data
        is_following = bool(f_chk)

    started_entities_raw = (
        supabase_admin.table("entities")
        .select("*")
        .eq("creator_email", prof["email"])
        .order("created_at", desc=True)
        .execute()
    ).data or []
    if is_owner or is_admin_viewer:
        started_entities = started_entities_raw
    else:
        started_entities = [e for e in started_entities_raw if not e.get("is_xs")]
    total_reported = len(started_entities)

    user_reviews_raw = (
        supabase_admin.table("reviews")
        .select("*, entities(id, category, identifier, display_name, is_xs)")
        .eq("user_email", prof["email"])
        .order("created_at", desc=True)
        .limit(30)
        .execute()
    ).data or []
    user_reviews = filter_xs_reviews(user_reviews_raw, viewer["email"] if viewer else None, is_admin_viewer, None)

    all_user_reports = (
        supabase_admin.table("reports")
        .select("*, entities(id, category, identifier, display_name, creator_email, is_xs)")
        .eq("reporter_email", prof["email"])
        .order("created_at", desc=True)
        .limit(30)
        .execute()
    ).data or []
    followup_reports_raw = [r for r in all_user_reports if (r.get("entities") or {}).get("creator_email") != prof["email"]]
    followup_reports = filter_xs_reports(followup_reports_raw, viewer["email"] if viewer else None, is_admin_viewer)

    return templates.TemplateResponse(
        "profile.html",
        base_context(
            request,
            active_nav="profile",
            profile=prof,
            is_owner=is_owner,
            can_view_details=can_view_details,
            follower_count=follower_count,
            is_following=is_following,
            total_reported=total_reported,
            started_entities=started_entities,
            user_reviews=user_reviews,
            followup_reports=followup_reports,
            active_tab=tab if tab in ("reports", "community") else "reports",
            is_profile_admin=(prof["email"].lower() == settings.ADMIN_EMAIL.lower()),
        ),
    )


@app.post("/u/{handle}/follow")
async def toggle_follow_profile(request: Request, handle: str):
    viewer = require_user(request)
    ensure_not_banned(viewer)
    prof = get_profile_by_handle(handle)
    if not prof:
        raise HTTPException(status_code=404, detail="প্রোফাইল পাওয়া যায়নি")
    if viewer["email"].lower() == prof["email"].lower():
        return RedirectResponse(url=f"/u/{handle}", status_code=303)

    existing = (
        supabase_admin.table("profile_follows")
        .select("id")
        .eq("follower_email", viewer["email"])
        .eq("target_profile_id", prof["id"])
        .execute()
    ).data
    if existing:
        supabase_admin.table("profile_follows").delete().eq("id", existing[0]["id"]).execute()
    else:
        supabase_admin.table("profile_follows").insert({
            "follower_email": viewer["email"],
            "target_profile_id": prof["id"],
        }).execute()
        actor_prof = ensure_profile_uid(viewer["email"])
        actor_handle = (actor_prof.get("username") or actor_prof.get("uid")) if actor_prof else ""
        actor_name = viewer.get("name") or viewer["email"].split("@")[0]
        create_notification(
            recipient_email=prof["email"],
            actor_email=viewer["email"],
            notif_type="follow",
            message=f"{actor_name} আপনাকে ফলো করেছেন।",
            link=f"/u/{actor_handle}" if actor_handle else "/notification",
        )
    return RedirectResponse(url=f"/u/{handle}", status_code=303)


@app.post("/u/{handle}/report")
async def report_user_profile(request: Request, handle: str, reason: str = Form(...)):
    viewer = require_user(request)
    ensure_not_banned(viewer)
    prof = get_profile_by_handle(handle)
    if not prof:
        raise HTTPException(status_code=404, detail="প্রোফাইল পাওয়া যায়নি")
    supabase_admin.table("user_reports").insert({
        "reporter_email": viewer["email"],
        "target_profile_id": prof["id"],
        "reason": reason.strip(),
    }).execute()
    return RedirectResponse(url=f"/u/{handle}?reported=1", status_code=303)


# -------------------- 8. NOTIFICATIONS (/notification) --------------------
@app.get("/notification", response_class=HTMLResponse)
@app.get("/notifications", response_class=HTMLResponse)
async def notifications_page(request: Request):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=303)

    rows = (
        supabase_admin.table("notifications")
        .select("*")
        .eq("recipient_email", user["email"].lower())
        .order("created_at", desc=True)
        .limit(50)
        .execute()
    ).data or []

    attach_author_profiles(rows, "actor_email")

    unread_ids = [r["id"] for r in rows if not r.get("is_read")]
    if unread_ids:
        supabase_admin.table("notifications").update({"is_read": True}).in_("id", unread_ids).execute()

    return templates.TemplateResponse(
        "notifications.html",
        base_context(request, active_nav="notification", notifications=rows),
    )


# -------------------- 9. ADMIN PANEL, USERS, ENTITIES & XS ENGINE --------------------
@app.get("/admin", response_class=HTMLResponse)
async def admin_panel(request: Request):
    user = get_current_user(request)
    if not user or not user.get("is_admin"):
        return RedirectResponse(url="/login", status_code=303)

    imgbb_keys = supabase_admin.table("imgbb_keys").select("*").order("id", desc=False).execute().data or []
    recent_reports = (
        supabase_admin.table("reports")
        .select("*, entities(id, identifier, category, status, is_xs)")
        .order("created_at", desc=True)
        .limit(30)
        .execute()
    ).data or []
    entities = supabase_admin.table("entities").select("*").order("created_at", desc=True).limit(30).execute().data or []
    profiles = supabase_admin.table("profiles").select("*").order("created_at", desc=True).limit(30).execute().data or []
    user_reports = (
        supabase_admin.table("user_reports")
        .select("*, profiles(uid, username, full_name, email)")
        .order("created_at", desc=True)
        .limit(20)
        .execute()
    ).data or []
    brevo_today_count = get_today_email_count()

    return templates.TemplateResponse(
        "admin.html",
        base_context(
            request,
            active_nav="admin",
            imgbb_keys=imgbb_keys,
            recent_reports=recent_reports,
            entities=entities,
            profiles=profiles,
            user_reports=user_reports,
            brevo_today_count=brevo_today_count,
            brevo_daily_limit=settings.BREVO_DAILY_LIMIT,
        ),
    )


@app.get("/admin/users", response_class=HTMLResponse)
async def admin_users_page(request: Request, page: int = 1, q: str = ""):
    user = get_current_user(request)
    if not user or not user.get("is_admin"):
        return RedirectResponse(url="/login", status_code=303)

    per_page = 20
    page = max(1, page)
    start = (page - 1) * per_page
    end = start + per_page - 1
    clean_q = (q or "").strip()

    query = supabase_admin.table("profiles").select("*", count="exact")
    if clean_q:
        query = query.or_(
            f"full_name.ilike.%{clean_q}%,email.ilike.%{clean_q}%,username.ilike.%{clean_q}%,uid.ilike.%{clean_q}%"
        )

    res = query.order("created_at", desc=True).range(start, end).execute()
    total_users = res.count or 0
    total_pages = max(1, math.ceil(total_users / per_page))
    profiles = res.data or []

    banned_res = (
        supabase_admin.table("profiles")
        .select("id", count="exact")
        .eq("is_banned", True)
        .execute()
    )
    banned_count = banned_res.count or 0

    return templates.TemplateResponse(
        "admin_users.html",
        base_context(
            request,
            active_nav="admin",
            profiles=profiles,
            q=clean_q,
            page=page,
            total_pages=total_pages,
            total_users=total_users,
            banned_count=banned_count,
            has_prev=page > 1,
            has_next=page < total_pages,
            admin_email=settings.ADMIN_EMAIL.lower(),
        ),
    )


@app.post("/admin/users/{profile_id}/badges")
async def admin_users_update_badges(
    request: Request,
    profile_id: str,
    is_verified: Optional[str] = Form(None),
    is_volunteer: Optional[str] = Form(None),
    page: int = Form(1),
    q: str = Form(""),
):
    require_admin(request)
    supabase_admin.table("profiles").update({
        "is_verified": is_verified == "on",
        "is_volunteer": is_volunteer == "on",
    }).eq("id", profile_id).execute()
    return RedirectResponse(url=f"/admin/users?page={page}&q={q}", status_code=303)


@app.post("/admin/users/{profile_id}/ban")
async def admin_users_toggle_ban(
    request: Request,
    profile_id: str,
    page: int = Form(1),
    q: str = Form(""),
):
    require_admin(request)
    row = supabase_admin.table("profiles").select("email, is_banned").eq("id", profile_id).single().execute().data
    if row and row["email"].lower() != settings.ADMIN_EMAIL.lower():
        supabase_admin.table("profiles").update({
            "is_banned": not bool(row.get("is_banned", False))
        }).eq("id", profile_id).execute()
    return RedirectResponse(url=f"/admin/users?page={page}&q={q}", status_code=303)


@app.post("/admin/users/{profile_id}/delete")
async def admin_users_delete(
    request: Request,
    profile_id: str,
    page: int = Form(1),
    q: str = Form(""),
):
    require_admin(request)
    row = supabase_admin.table("profiles").select("email").eq("id", profile_id).execute().data
    if row and row[0]["email"].lower() == settings.ADMIN_EMAIL.lower():
        raise HTTPException(status_code=400, detail="Admin অ্যাকাউন্ট ডিলিট করা যাবে না।")

    supabase_admin.table("profiles").delete().eq("id", profile_id).execute()
    try:
        supabase_admin.auth.admin.delete_user(profile_id)
    except Exception:
        pass

    return RedirectResponse(url=f"/admin/users?page={page}&q={q}", status_code=303)


@app.get("/admin/entities", response_class=HTMLResponse)
@app.get("/admin/entiri", response_class=HTMLResponse)
async def admin_entities_page(
    request: Request,
    page: int = 1,
    category: str = "",
    q: str = "",
    xs: str = "",
):
    user = get_current_user(request)
    if not user or not user.get("is_admin"):
        return RedirectResponse(url="/login", status_code=303)

    per_page = 20
    page = max(1, page)
    start = (page - 1) * per_page
    end = start + per_page - 1
    clean_q = (q or "").strip()

    query = supabase_admin.table("entities").select("*", count="exact")
    if category and category in VALID_CATEGORIES:
        query = query.eq("category", category)
    if xs == "1":
        query = query.eq("is_xs", True)
    if clean_q:
        query = query.or_(f"display_name.ilike.%{clean_q}%,identifier.ilike.%{clean_q}%")

    res = query.order("created_at", desc=True).range(start, end).execute()
    total_entities = res.count or 0
    total_pages = max(1, math.ceil(total_entities / per_page))
    entities = res.data or []

    xs_count_res = (
        supabase_admin.table("entities")
        .select("id", count="exact")
        .eq("is_xs", True)
        .execute()
    )
    xs_count = xs_count_res.count or 0

    return templates.TemplateResponse(
        "admin_entities.html",
        base_context(
            request,
            active_nav="admin",
            entities=entities,
            selected_category=category,
            q=clean_q,
            xs_only=(xs == "1"),
            page=page,
            total_pages=total_pages,
            total_entities=total_entities,
            xs_count=xs_count,
            has_prev=page > 1,
            has_next=page < total_pages,
        ),
    )


@app.post("/admin/entities/{entity_id}/update")
async def admin_entities_update(
    request: Request,
    entity_id: int,
    status: str = Form(...),
    trust_score: int = Form(...),
    official_note: str = Form(""),
    official_marked: Optional[str] = Form(None),
    page: int = Form(1),
    category: str = Form(""),
    q: str = Form(""),
    xs: str = Form(""),
):
    require_admin(request)
    supabase_admin.table("entities").update({
        "status": status if status in ("trusted", "unverified", "caution", "scam") else "unverified",
        "trust_score": max(0, min(100, trust_score)),
        "official_note": official_note.strip()[:500],
        "official_marked": official_marked == "on",
    }).eq("id", entity_id).execute()
    return RedirectResponse(url=f"/admin/entities?page={page}&category={category}&q={q}&xs={xs}", status_code=303)


@app.post("/admin/entities/{entity_id}/xs")
async def admin_entities_toggle_xs(
    request: Request,
    entity_id: int,
    xs_boost_score: int = Form(95),
    xs_boost_upvotes: int = Form(45),
    page: int = Form(1),
    category: str = Form(""),
    q: str = Form(""),
    xs: str = Form(""),
):
    require_admin(request)
    row = supabase_admin.table("entities").select("is_xs").eq("id", entity_id).single().execute().data
    new_state = not bool(row.get("is_xs", False))
    supabase_admin.table("entities").update({
        "is_xs": new_state,
        "xs_boost_score": max(50, min(100, xs_boost_score)),
        "xs_boost_upvotes": max(0, xs_boost_upvotes),
    }).eq("id", entity_id).execute()
    return RedirectResponse(url=f"/admin/entities?page={page}&category={category}&q={q}&xs={xs}", status_code=303)


@app.post("/admin/entities/{entity_id}/delete")
async def admin_entities_delete(
    request: Request,
    entity_id: int,
    page: int = Form(1),
    category: str = Form(""),
    q: str = Form(""),
    xs: str = Form(""),
):
    require_admin(request)
    supabase_admin.table("entities").delete().eq("id", entity_id).execute()
    return RedirectResponse(url=f"/admin/entities?page={page}&category={category}&q={q}&xs={xs}", status_code=303)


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


@app.post("/admin/profile/{profile_id}/badges")
async def admin_update_profile_badges(
    request: Request,
    profile_id: str,
    is_verified: Optional[str] = Form(None),
    is_volunteer: Optional[str] = Form(None),
):
    require_admin(request)
    supabase_admin.table("profiles").update({
        "is_verified": is_verified == "on",
        "is_volunteer": is_volunteer == "on",
    }).eq("id", profile_id).execute()
    return RedirectResponse(url="/admin", status_code=303)


@app.post("/admin/xs/{entity_id}/toggle")
async def admin_toggle_xs(
    request: Request,
    entity_id: int,
    xs_boost_score: int = Form(95),
    xs_boost_upvotes: int = Form(45),
):
    require_admin(request)
    ent = supabase_admin.table("entities").select("is_xs").eq("id", entity_id).single().execute().data
    new_state = not bool(ent.get("is_xs", False))
    supabase_admin.table("entities").update({
        "is_xs": new_state,
        "xs_boost_score": max(50, min(100, xs_boost_score)),
        "xs_boost_upvotes": max(0, xs_boost_upvotes),
    }).eq("id", entity_id).execute()
    return RedirectResponse(url="/admin", status_code=303)


@app.post("/admin/xs/{entity_id}/ghost-review")
async def admin_create_ghost_review(
    request: Request,
    entity_id: int,
    author_name: str = Form(...),
    comment: str = Form(...),
    rating_type: str = Form("trust"),
):
    require_admin(request)
    clean_name = author_name.strip()
    ghost_uid = generate_unique_uid()
    ghost_email = f"user_{ghost_uid}@openproof.site"

    avatars = [
        "https://images.unsplash.com/photo-1535713875002-d1d0cf377fde?w=150",
        "https://images.unsplash.com/photo-1570295999919-56ceb5ecca61?w=150",
        "https://images.unsplash.com/photo-1580489944761-15a19d654956?w=150",
        "https://images.unsplash.com/photo-1507003211169-0a1dd7228f2d?w=150",
    ]

    supabase_admin.table("profiles").insert({
        "id": str(uuid.uuid4()),
        "uid": ghost_uid,
        "email": ghost_email,
        "full_name": clean_name,
        "avatar_url": random.choice(avatars),
        "bio": "সচেতন ইন্টারনেট ব্যবহারকারী ও নিয়মিত ক্রেতা।",
        "email_verified": True,
        "is_verified": False,
    }).execute()

    supabase_admin.table("reviews").insert({
        "entity_id": entity_id,
        "user_email": ghost_email,
        "rating_type": rating_type if rating_type in ("trust", "scam") else "trust",
        "comment": comment.strip(),
        "is_ghost": True,
    }).execute()

    return RedirectResponse(url=f"/search/{entity_id}", status_code=303)

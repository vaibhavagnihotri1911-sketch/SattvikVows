import base64
import hashlib
import hmac
import json
import os
import random
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Optional
from urllib import error, request as urlrequest

from fastapi import FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, Response
from pydantic import BaseModel

DB_PATH = "sattvikvows.db"
VIDEO_DIR = Path("uploads/kyc_videos")
VIDEO_DIR.mkdir(parents=True, exist_ok=True)

ADMIN_SECRET = "sattvik_admin_2026"
RAZORPAY_KEY_ID = os.getenv("RAZORPAY_KEY_ID", "")
RAZORPAY_KEY_SECRET = os.getenv("RAZORPAY_KEY_SECRET", "")
RAZORPAY_WEBHOOK_SECRET = os.getenv("RAZORPAY_WEBHOOK_SECRET", "your_razorpay_webhook_secret")

GESTURE_PROMPTS = [
    "Right haath upar utha kar code boliye",
    "Left haath se chin touch karke code boliye",
    "Halka smile karke head left-right turn kijiye aur code boliye",
    "Dono haath namaste posture mein rakh kar code boliye",
]

PLANS = {
    "SILVER_3M": {"label": "Silver 3M", "amount_inr": 2999, "days": 90},
    "GOLD_6M": {"label": "Gold 6M", "amount_inr": 4999, "days": 180},
}

app = FastAPI(title="SattvikVows Production MVP", version="3.0.0")


def get_conn():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def hash_password(password: str) -> str:
    return hashlib.sha256(f"sattvik_salt_{password}".encode()).hexdigest()


def generate_code() -> str:
    return f"{random.randint(1000, 9999)}"


def generate_gesture() -> str:
    return random.choice(GESTURE_PROMPTS)


def init_db():
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            user_id TEXT PRIMARY KEY,
            phone_number TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            full_name TEXT NOT NULL,
            gender TEXT NOT NULL,
            age INTEGER NOT NULL,
            kyc_status TEXT NOT NULL DEFAULT 'PENDING',
            kyc_challenge_code TEXT NOT NULL,
            kyc_gesture_prompt TEXT NOT NULL,
            kyc_video_path TEXT,
            kyc_video_size_kb REAL DEFAULT 0,
            kyc_submitted_at TEXT,
            diet_type TEXT NOT NULL,
            kitchen_rule TEXT NOT NULL,
            intoxicants TEXT NOT NULL DEFAULT 'STRICTLY_ZERO',
            spiritual_path TEXT NOT NULL,
            family_structure TEXT NOT NULL,
            city TEXT NOT NULL,
            state TEXT NOT NULL,
            subscription_tier TEXT NOT NULL DEFAULT 'FREE',
            subscription_expires_at TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS interests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sender_id TEXT NOT NULL,
            receiver_id TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'SENT',
            created_at TEXT NOT NULL,
            UNIQUE(sender_id, receiver_id)
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            reporter_id TEXT NOT NULL,
            reported_user_id TEXT NOT NULL,
            reason TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'OPEN',
            created_at TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            razorpay_order_id TEXT,
            razorpay_payment_id TEXT UNIQUE NOT NULL,
            plan_name TEXT NOT NULL,
            amount_paise INTEGER NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    conn.close()


init_db()


class RegisterRequest(BaseModel):
    phone_number: str
    password: str
    full_name: str
    gender: str
    age: int = 24
    diet_type: str = "STRICT_SATTVIK_NO_ONION_GARLIC"
    kitchen_rule: str = "STRICTLY_NO_ONION_GARLIC_AT_HOME"
    spiritual_path: str = "SANATAN_DAILY_PUJA"
    family_structure: str = "JOINT_FAMILY"
    city: str = "Kanpur"
    state: str = "Uttar Pradesh"


class LoginRequest(BaseModel):
    phone_number: str
    password: str


class VerifyKycRequest(BaseModel):
    kyc_status: str


class MatchPreference(BaseModel):
    min_age: int = 18
    max_age: int = 80
    preferred_diets: List[str] = ["STRICT_SATTVIK_NO_ONION_GARLIC", "JAIN", "PURE_VEG"]
    require_strict_kitchen: bool = False


class InterestSendRequest(BaseModel):
    sender_id: str
    receiver_id: str


class InterestActionRequest(BaseModel):
    interest_id: int
    receiver_id: str
    action: str


class ReportCreateRequest(BaseModel):
    reporter_id: str
    reported_user_id: str
    reason: str


class CreateOrderRequest(BaseModel):
    user_id: str
    plan_name: str


class UpgradeRequest(BaseModel):
    user_id: str
    plan_name: str
    days: int


def sanitize_user(row) -> dict:
    d = dict(row)
    d.pop("password_hash", None)
    d["has_video"] = bool(d.get("kyc_video_path"))
    return d


def calculate_sanskar_score(user: dict, candidate: dict) -> int:
    score = 0
    if user["diet_type"] == candidate["diet_type"]:
        score += 25
    elif {user["diet_type"], candidate["diet_type"]}.issubset(
        {"STRICT_SATTVIK_NO_ONION_GARLIC", "JAIN"}
    ):
        score += 20

    if user["kitchen_rule"] == candidate["kitchen_rule"]:
        score += 15

    if user["spiritual_path"] == candidate["spiritual_path"]:
        score += 25
    else:
        score += 10

    if user["family_structure"] == candidate["family_structure"]:
        score += 20

    if user["city"].strip().lower() == candidate["city"].strip().lower():
        score += 15
    elif user["state"].strip().lower() == candidate["state"].strip().lower():
        score += 8

    return min(score, 100)


@app.post("/api/v1/auth/register")
def register_user(payload: RegisterRequest):
    phone = "".join(ch for ch in payload.phone_number if ch.isdigit())
    if len(phone) < 10:
        raise HTTPException(status_code=400, detail="Kam se kam 10 digit ka phone number daalein.")
    if not payload.full_name.strip():
        raise HTTPException(status_code=400, detail="Full name khali nahi hona chahiye.")
    if len(payload.password.strip()) < 1:
        raise HTTPException(status_code=400, detail="Password daalein.")

    conn = get_conn()
    cur = conn.cursor()
    user_id = f"sv_{secrets.token_hex(4)}"
    challenge_code = generate_code()
    gesture_prompt = generate_gesture()
    now = datetime.now(timezone.utc).isoformat()
    try:
        cur.execute(
            """
            INSERT INTO users (
                user_id, phone_number, password_hash, full_name, gender, age,
                kyc_status, kyc_challenge_code, kyc_gesture_prompt, diet_type,
                kitchen_rule, intoxicants, spiritual_path, family_structure,
                city, state, subscription_tier, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?, 'STRICTLY_ZERO', ?, ?, ?, ?, 'FREE', ?)
            """,
            (
                user_id,
                phone,
                hash_password(payload.password.strip()),
                payload.full_name.strip(),
                payload.gender,
                int(payload.age),
                challenge_code,
                gesture_prompt,
                payload.diet_type,
                payload.kitchen_rule,
                payload.spiritual_path,
                payload.family_structure,
                payload.city.strip() or "Kanpur",
                payload.state.strip() or "Uttar Pradesh",
                now,
            ),
        )
        conn.commit()
    except sqlite3.IntegrityError as exc:
        conn.close()
        raise HTTPException(status_code=400, detail="Yeh phone number pehle se registered hai. Login karein.") from exc

    row = cur.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
    conn.close()
    return {"status": "registered", "user": sanitize_user(row)}


@app.post("/api/v1/auth/login")
def login_user(payload: LoginRequest):
    phone = "".join(ch for ch in payload.phone_number if ch.isdigit())
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM users WHERE phone_number = ? AND password_hash = ?",
        (phone, hash_password(payload.password.strip())),
    ).fetchone()
    conn.close()
    if not row:
        raise HTTPException(status_code=401, detail="Galat phone number ya password.")
    return {"status": "logged_in", "user": sanitize_user(row)}


@app.get("/api/v1/users/{user_id}")
def get_user(user_id: str):
    conn = get_conn()
    row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
    conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="User nahi mila")
    return {"user": sanitize_user(row)}


@app.post("/api/v1/kyc/upload-video/{user_id}")
async def upload_kyc_video(user_id: str, video: UploadFile = File(...)):
    conn = get_conn()
    row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="User nahi mila")

    content = await video.read()
    size_kb = round(len(content) / 1024, 1)
    if len(content) < 5000:
        conn.close()
        raise HTTPException(status_code=400, detail="Video bahut chhoti/khali lag rahi hai. Kam se kam 3-5 sec ka video record karein.")

    ext = ".mp4"
    if video.filename and "." in video.filename:
        raw_ext = os.path.splitext(video.filename)[1].lower()
        if raw_ext in {".webm", ".mp4", ".mov", ".mkv"}:
            ext = raw_ext
    elif video.content_type and "webm" in video.content_type:
        ext = ".webm"

    safe_name = f"{user_id}_{secrets.token_hex(4)}{ext}"
    save_path = VIDEO_DIR / safe_name
    with open(save_path, "wb") as f:
        f.write(content)

    now = datetime.now(timezone.utc).isoformat()
    cur = conn.cursor()
    cur.execute(
        """
        UPDATE users
        SET kyc_video_path = ?, kyc_video_size_kb = ?, kyc_status = 'VIDEO_SUBMITTED', kyc_submitted_at = ?
        WHERE user_id = ?
        """,
        (safe_name, size_kb, now, user_id),
    )
    conn.commit()
    updated = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
    conn.close()
    return {
        "status": "video_submitted",
        "message": "Video KYC upload ho gayi hai. Ab Admin video verify karega.",
        "user": sanitize_user(updated),
    }


@app.post("/api/v1/reports/create")
def create_report(req: ReportCreateRequest):
    if req.reporter_id == req.reported_user_id:
        raise HTTPException(status_code=400, detail="Khud ki profile report nahi kar sakte.")
    if not req.reason.strip():
        raise HTTPException(status_code=400, detail="Report ka reason likhein.")
    conn = get_conn()
    cur = conn.cursor()
    now = datetime.now(timezone.utc).isoformat()
    cur.execute(
        "INSERT INTO reports (reporter_id, reported_user_id, reason, status, created_at) VALUES (?, ?, ?, 'OPEN', ?)",
        (req.reporter_id, req.reported_user_id, req.reason.strip(), now),
    )
    conn.commit()
    conn.close()
    return {"status": "reported", "message": "Report submit ho gayi hai. Trust team jaanch karegi."}


@app.get("/api/v1/admin/users")
def admin_list_users(x_admin_secret: Optional[str] = Header(None)):
    if x_admin_secret != ADMIN_SECRET:
        raise HTTPException(status_code=403, detail="Unauthorized Admin Key")
    conn = get_conn()
    rows = conn.execute(
        """
        SELECT * FROM users
        ORDER BY
            CASE kyc_status
                WHEN 'VIDEO_SUBMITTED' THEN 1
                WHEN 'PENDING' THEN 2
                WHEN 'REJECTED' THEN 3
                ELSE 4
            END,
            kyc_submitted_at DESC,
            created_at DESC
        """
    ).fetchall()
    open_reports = [dict(r) for r in conn.execute("SELECT * FROM reports WHERE status = 'OPEN' ORDER BY created_at DESC").fetchall()]
    conn.close()
    return {"users": [sanitize_user(r) for r in rows], "open_reports": open_reports}


@app.get("/api/v1/admin/kyc-video/{user_id}")
def admin_stream_video(user_id: str, secret: str):
    if secret != ADMIN_SECRET:
        raise HTTPException(status_code=403, detail="Unauthorized")
    conn = get_conn()
    row = conn.execute("SELECT kyc_video_path FROM users WHERE user_id = ?", (user_id,)).fetchone()
    conn.close()
    if not row or not row["kyc_video_path"]:
        raise HTTPException(status_code=404, detail="Is user ne abhi tak koi KYC video upload nahi kiya.")

    file_path = VIDEO_DIR / row["kyc_video_path"]
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Video file disk par nahi mili.")

    media_type = "video/webm" if file_path.suffix == ".webm" else "video/mp4"
    return FileResponse(path=str(file_path), media_type=media_type, filename=file_path.name)


@app.patch("/api/v1/admin/users/{user_id}/verify")
def admin_verify_user(user_id: str, req: VerifyKycRequest, x_admin_secret: Optional[str] = Header(None)):
    if x_admin_secret != ADMIN_SECRET:
        raise HTTPException(status_code=403, detail="Unauthorized Admin Key")
    if req.kyc_status not in {"PENDING", "VIDEO_SUBMITTED", "VIDEO_VERIFIED", "REJECTED"}:
        raise HTTPException(status_code=400, detail="Invalid KYC status")

    conn = get_conn()
    row = conn.execute("SELECT kyc_video_path FROM users WHERE user_id = ?", (user_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="User nahi mila")

    if req.kyc_status == "VIDEO_VERIFIED" and not row["kyc_video_path"]:
        conn.close()
        raise HTTPException(
            status_code=400,
            detail="Bina video upload kiye VIDEO_VERIFIED nahi kar sakte!",
        )

    cur = conn.cursor()
    cur.execute("UPDATE users SET kyc_status = ? WHERE user_id = ?", (req.kyc_status, user_id))
    if req.kyc_status == "REJECTED":
        cur.execute("UPDATE reports SET status = 'RESOLVED' WHERE reported_user_id = ?", (user_id,))
    conn.commit()
    conn.close()
    return {"status": "updated", "user_id": user_id, "kyc_status": req.kyc_status}


@app.post("/api/v1/matches/by-user/{user_id}")
def get_matches_from_db(user_id: str, prefs: MatchPreference):
    conn = get_conn()
    user_row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
    if not user_row:
        conn.close()
        raise HTTPException(status_code=404, detail="User nahi mila")

    current_user = dict(user_row)
    is_paid = current_user.get("subscription_tier", "FREE") != "FREE"

    sent_map = {
        r["receiver_id"]: r["status"]
        for r in conn.execute(
            "SELECT receiver_id, status FROM interests WHERE sender_id = ?", (user_id,)
        ).fetchall()
    }

    candidates = [
        dict(r)
        for r in conn.execute("SELECT * FROM users WHERE kyc_status = 'VIDEO_VERIFIED'").fetchall()
    ]
    conn.close()

    results = []
    for c in candidates:
        if c["user_id"] == current_user["user_id"]:
            continue
        if c["gender"].lower() == current_user["gender"].lower():
            continue
        if not (prefs.min_age <= c["age"] <= prefs.max_age):
            continue
        if prefs.preferred_diets and c["diet_type"] not in prefs.preferred_diets:
            continue
        if prefs.require_strict_kitchen and c["kitchen_rule"] != "STRICTLY_NO_ONION_GARLIC_AT_HOME":
            continue

        score = calculate_sanskar_score(current_user, c)
        first_name = c["full_name"].split()[0]
        interest_status = sent_map.get(c["user_id"])

        results.append(
            {
                "user_id": c["user_id"],
                "name": c["full_name"] if is_paid else f"{first_name} ***",
                "age": c["age"],
                "city": c["city"],
                "state": c["state"],
                "diet_type": c["diet_type"],
                "kitchen_rule": c["kitchen_rule"],
                "spiritual_path": c["spiritual_path"],
                "family_structure": c["family_structure"],
                "sanskar_match_score": score,
                "photo_blurred": not is_paid,
                "phone_number": c["phone_number"]
                if (is_paid and interest_status == "ACCEPTED")
                else "Locked (Accept + Paid required)",
                "interest_status": interest_status,
            }
        )

    results.sort(key=lambda x: x["sanskar_match_score"], reverse=True)
    return {"total_matches": len(results), "matches": results}


@app.post("/api/v1/interests/send")
def send_interest(req: InterestSendRequest):
    conn = get_conn()
    cur = conn.cursor()
    sender = cur.execute("SELECT * FROM users WHERE user_id = ?", (req.sender_id,)).fetchone()
    if not sender:
        conn.close()
        raise HTTPException(status_code=404, detail="Sender nahi mila")
    if sender["kyc_status"] != "VIDEO_VERIFIED":
        conn.close()
        raise HTTPException(
            status_code=403,
            detail="Rishta bhejne ke liye pehle Video KYC upload karke Admin se verify karwayein.",
        )

    now = datetime.now(timezone.utc).isoformat()
    try:
        cur.execute(
            "INSERT INTO interests (sender_id, receiver_id, status, created_at) VALUES (?, ?, 'SENT', ?)",
            (req.sender_id, req.receiver_id, now),
        )
        conn.commit()
    except sqlite3.IntegrityError:
        conn.close()
        return {"status": "already_sent"}
    conn.close()
    return {"status": "sent"}


@app.get("/api/v1/interests/inbox/{user_id}")
def get_inbox(user_id: str):
    conn = get_conn()
    rows = conn.execute(
        """
        SELECT i.id, i.sender_id, i.status, i.created_at,
               u.full_name, u.age, u.city, u.diet_type, u.spiritual_path
        FROM interests i
        JOIN users u ON i.sender_id = u.user_id
        WHERE i.receiver_id = ?
        ORDER BY i.created_at DESC
        """,
        (user_id,),
    ).fetchall()
    conn.close()
    return {"requests": [dict(r) for r in rows]}


@app.post("/api/v1/interests/respond")
def respond_interest(req: InterestActionRequest):
    if req.action not in {"ACCEPTED", "DECLINED"}:
        raise HTTPException(status_code=400, detail="Invalid action")
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        "UPDATE interests SET status = ? WHERE id = ? AND receiver_id = ?",
        (req.action, req.interest_id, req.receiver_id),
    )
    conn.commit()
    conn.close()
    return {"status": req.action}


@app.post("/api/v1/payments/create-order")
def create_razorpay_order(req: CreateOrderRequest):
    if req.plan_name not in PLANS:
        raise HTTPException(status_code=400, detail="Invalid plan")
    plan_info = PLANS[req.plan_name]
    amount_paise = plan_info["amount_inr"] * 100

    if not RAZORPAY_KEY_ID or not RAZORPAY_KEY_SECRET:
        return {
            "razorpay_configured": False,
            "message": "Razorpay keys abhi env mein set nahi hain. Abhi Demo Unlock use karein ya RAZORPAY_KEY_ID / RAZORPAY_KEY_SECRET set karein.",
            "plan": req.plan_name,
            "amount_inr": plan_info["amount_inr"],
        }

    payload_bytes = json.dumps(
        {
            "amount": amount_paise,
            "currency": "INR",
            "receipt": f"sv_{req.user_id}_{secrets.token_hex(3)}",
            "notes": {"user_id": req.user_id, "plan": req.plan_name, "days": str(plan_info["days"])},
        }
    ).encode("utf-8")

    req_obj = urlrequest.Request(
        "https://api.razorpay.com/v1/orders",
        data=payload_bytes,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    token = base64.b64encode(f"{RAZORPAY_KEY_ID}:{RAZORPAY_KEY_SECRET}".encode()).decode()
    req_obj.add_header("Authorization", f"Basic {token}")

    try:
        with urlrequest.urlopen(req_obj, timeout=10) as resp:
            order_data = json.loads(resp.read().decode("utf-8"))
        return {
            "razorpay_configured": True,
            "key_id": RAZORPAY_KEY_ID,
            "order_id": order_data["id"],
            "amount_paise": amount_paise,
            "plan_name": req.plan_name,
            "label": plan_info["label"],
        }
    except error.URLError as exc:
        raise HTTPException(status_code=502, detail=f"Razorpay order error: {exc}") from exc


@app.post("/api/v1/subscriptions/upgrade")
def upgrade_subscription(req: UpgradeRequest):
    conn = get_conn()
    cur = conn.cursor()
    expires_at = (datetime.now(timezone.utc) + timedelta(days=req.days)).isoformat()
    cur.execute(
        "UPDATE users SET subscription_tier = ?, subscription_expires_at = ? WHERE user_id = ?",
        (req.plan_name, expires_at, req.user_id),
    )
    conn.commit()
    row = cur.execute("SELECT * FROM users WHERE user_id = ?", (req.user_id,)).fetchone()
    conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="User nahi mila")
    return {"status": "upgraded", "user": sanitize_user(row)}


@app.post("/api/v1/payments/webhook")
async def razorpay_webhook(request: Request, x_razorpay_signature: Optional[str] = Header(None)):
    body = await request.body()
    expected_signature = hmac.new(
        RAZORPAY_WEBHOOK_SECRET.encode(), body, hashlib.sha256
    ).hexdigest()
    if not x_razorpay_signature or not hmac.compare_digest(expected_signature, x_razorpay_signature):
        raise HTTPException(status_code=400, detail="Invalid signature")

    payload = json.loads(body.decode("utf-8"))
    if payload.get("event") == "payment.captured":
        entity = payload["payload"]["payment"]["entity"]
        notes = entity.get("notes", {})
        user_id = notes.get("user_id")
        plan = notes.get("plan", "GOLD_6M")
        days = int(notes.get("days", 180))
        now = datetime.now(timezone.utc)
        expires_at = (now + timedelta(days=days)).isoformat()

        conn = get_conn()
        cur = conn.cursor()
        cur.execute(
            "INSERT OR IGNORE INTO payments (user_id, razorpay_order_id, razorpay_payment_id, plan_name, amount_paise, status, created_at) VALUES (?, ?, ?, ?, ?, 'CAPTURED', ?)",
            (user_id, entity.get("order_id"), entity["id"], plan, entity.get("amount", 0), now.isoformat()),
        )
        cur.execute(
            "UPDATE users SET subscription_tier = ?, subscription_expires_at = ? WHERE user_id = ?",
            (plan, expires_at, user_id),
        )
        conn.commit()
        conn.close()
        return {"status": "subscription_activated"}
    return {"status": "ignored"}


@app.get("/googledc04795a8086f1b9.html", response_class=PlainTextResponse)
def google_site_verification():
    return "google-site-verification: googledc04795a8086f1b9.html"


@app.get("/robots.txt", response_class=PlainTextResponse)
def robots_txt():
    return "User-agent: *\nAllow: /\nSitemap: https://sattvikvows.onrender.com/sitemap.xml\n"


@app.get("/sitemap.xml")
def sitemap_xml():
    xml = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url>
    <loc>https://sattvikvows.onrender.com/</loc>
    <changefreq>daily</changefreq>
    <priority>1.0</priority>
  </url>
</urlset>"""
    return Response(content=xml, media_type="application/xml")


@app.get("/", response_class=HTMLResponse)
def user_app_ui():
    return """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>SattvikVows — Verified Values. Pure Bonds.</title>
  <meta name="description" content="SattvikVows — Verified Sattvik, Jain, and Pure Vegetarian matrimony platform with mandatory live Video KYC and Sanskar compatibility matching." />
  <script src="https://checkout.razorpay.com/v1/checkout.js"></script>
  <style>
    * { box-sizing: border-box; }
    body { margin: 0; font-family: 'Segoe UI', Arial, sans-serif; background: #fbf8f3; color: #1f2937; }
    header { background: #78350f; color: #fff; padding: 16px 24px; display: flex; justify-content: space-between; align-items: center; }
    header h1 { margin: 0; font-size: 22px; letter-spacing: 0.5px; }
    header span { font-size: 13px; color: #fde68a; }
    .container { max-width: 980px; margin: 24px auto; padding: 0 16px; }
    .card { background: #fff; border: 1px solid #eadfce; border-radius: 12px; padding: 20px; margin-bottom: 20px; box-shadow: 0 2px 8px rgba(0,0,0,0.04); }
    .grid-2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 16px; }
    input, select { width: 100%; padding: 10px; margin: 6px 0 12px; border: 1px solid #d1d5db; border-radius: 8px; font-size: 14px; }
    button { background: #b45309; color: #fff; border: none; padding: 10px 16px; border-radius: 8px; font-weight: 600; cursor: pointer; margin-right: 6px; margin-bottom: 6px; }
    button:hover { background: #92400e; }
    button.secondary { background: #374151; }
    button.success { background: #15803d; }
    button.danger { background: #b91c1c; }
    .badge { display: inline-block; padding: 4px 10px; border-radius: 999px; font-size: 12px; font-weight: 600; margin-right: 6px; margin-bottom: 6px; }
    .badge-gold { background: #fef3c7; color: #92400e; }
    .badge-green { background: #dcfce7; color: #166534; }
    .badge-gray { background: #f3f4f6; color: #374151; }
    .code-box { display: inline-block; background: #111827; color: #fde68a; padding: 6px 14px; border-radius: 8px; font-size: 20px; font-weight: 800; letter-spacing: 4px; }
    .match-card { border: 1px solid #e5d5bc; border-radius: 12px; padding: 16px; background: #fffdf9; }
    .avatar { width: 54px; height: 54px; border-radius: 50%; background: #fde68a; color: #78350f; display: flex; align-items: center; justify-content: center; font-weight: bold; font-size: 20px; }
    .blurred { filter: blur(4px); user-select: none; }
    .hidden { display: none; }
    .msg { padding: 12px 14px; border-radius: 8px; background: #fee2e2; color: #991b1b; border: 1px solid #fca5a5; margin-bottom: 14px; font-size: 14px; font-weight: 500; }
    .msg.ok { background: #dcfce7; color: #166534; border-color: #86efac; }
    video { width: 100%; max-width: 380px; border-radius: 10px; background: #000; margin-top: 8px; }
  </style>
</head>
<body>
  <header>
    <div>
      <h1>SattvikVows</h1>
      <span>Verified Values. Pure Bonds.</span>
    </div>
    <div>
      <a href="/admin" style="color:#fde68a; text-decoration:none; font-size:13px; margin-right:14px;">Admin KYC</a>
      <button id="logoutBtn" type="button" class="secondary hidden" onclick="logout()">Logout</button>
    </div>
  </header>

  <div class="container">
    <div id="alertBox" class="msg hidden"></div>

    <div id="authSection" class="grid-2">
      <div class="card">
        <h2>Login</h2>
        <input id="l_phone" placeholder="Phone Number (e.g. 9876543210)" />
        <input id="l_pass" type="password" placeholder="Password" />
        <button type="button" onclick="login()">Login to SattvikVows</button>
      </div>

      <div class="card">
        <h2>Create Verified Profile</h2>
        <input id="r_name" placeholder="Full Name (e.g. Raghav Sharma)" />
        <input id="r_phone" placeholder="Phone Number (10 digits)" />
        <input id="r_pass" type="password" placeholder="Create Password" />
        <div class="grid-2">
          <select id="r_gender"><option value="Male">Male</option><option value="Female">Female</option></select>
          <input id="r_age" type="number" value="24" min="18" max="70" placeholder="Age" />
        </div>
        <select id="r_diet">
          <option value="STRICT_SATTVIK_NO_ONION_GARLIC">Strict Sattvik (No Onion/Garlic)</option>
          <option value="JAIN">Jain (No Root Vegetables)</option>
          <option value="PURE_VEG">Pure Vegetarian</option>
        </select>
        <select id="r_kitchen">
          <option value="STRICTLY_NO_ONION_GARLIC_AT_HOME">Kitchen Rule: Strictly No Onion/Garlic at Home</option>
          <option value="FLEXIBLE_OUTSIDE">Kitchen Rule: Strict at Home, Flexible Outside</option>
        </select>
        <select id="r_spirit">
          <option value="SANATAN_DAILY_PUJA">Sanatan — Daily Puja / Path</option>
          <option value="ISKCON">ISKCON / Bhakti Marg</option>
          <option value="JAIN_PRINCIPLES">Jain Principles</option>
          <option value="ART_OF_LIVING">Art of Living / Meditation</option>
        </select>
        <select id="r_family">
          <option value="JOINT_FAMILY">Joint Family Preferred</option>
          <option value="NUCLEAR">Nuclear Family Preferred</option>
        </select>
        <div class="grid-2">
          <input id="r_city" value="Kanpur" placeholder="City" />
          <input id="r_state" value="Uttar Pradesh" placeholder="State" />
        </div>
        <button type="button" onclick="register()">Register Profile</button>
      </div>
    </div>

    <div id="dashSection" class="hidden">
      <div class="card">
        <div style="display:flex; justify-content:space-between; flex-wrap:wrap; gap:12px; align-items:center;">
          <div>
            <h2 id="welcomeTitle" style="margin:0 0 6px;">Welcome</h2>
            <div id="statusBadges"></div>
          </div>
          <div id="upgradeBox">
            <button type="button" onclick="startPayOrDemo('SILVER_3M', 90)">Silver 3M (₹2,999)</button>
            <button type="button" class="success" onclick="startPayOrDemo('GOLD_6M', 180)">Gold 6M (₹4,999)</button>
          </div>
        </div>
      </div>

      <div id="videoKycCard" class="card">
        <h3>Mandatory Live Video KYC Verification</h3>
        <p style="font-size:14px; color:#4b5563; margin-top:0;">
          Code: <span id="challengeCodeBox" class="code-box">----</span><br/>
          Live Gesture Task: <strong id="gestureBox" style="color:#78350f;">----</strong>
        </p>
        <div>
          <button type="button" onclick="startCamera()">1. Open Camera</button>
          <button type="button" class="danger" onclick="recordClip()">2. Record 5s Video</button>
          <button type="button" class="success" onclick="submitRecordedVideo()">3. Submit Recorded Video</button>
        </div>
        <div class="grid-2" style="margin-top:10px;">
          <div>
            <div style="font-size:12px; color:#6b7280;">Live Camera / Preview</div>
            <video id="camPreview" autoplay muted playsinline></video>
          </div>
          <div>
            <div style="font-size:12px; color:#6b7280;">Ya Gallery / File Se Video Upload Karein</div>
            <input id="videoFileInput" type="file" accept="video/*" />
            <button type="button" class="secondary" onclick="uploadSelectedFile()">Upload Selected Video</button>
            <div id="kycUploadNote" style="font-size:13px; margin-top:8px; color:#374151;"></div>
          </div>
        </div>
      </div>

      <div class="card">
        <h3>Incoming Rishta Requests</h3>
        <div id="inboxList">Loading...</div>
      </div>

      <div class="card">
        <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px;">
          <h3 style="margin:0;">Your Verified Sanskar Matches</h3>
          <label style="font-size:14px;">
            <input type="checkbox" id="strictKitchenFilter" style="width:auto;" onchange="loadMatches()" />
            Only Strict No-Onion/Garlic Kitchen
          </label>
        </div>
        <div id="matchesGrid" class="grid-2" style="margin-top:16px;"></div>
      </div>
    </div>
  </div>

  <script>
    let currentUser = JSON.parse(localStorage.getItem('sv_user') || 'null');
    let mediaStream = null;
    let recordedChunks = [];

    function showAlert(text, isOk = false) {
      const box = document.getElementById('alertBox');
      box.textContent = text;
      box.className = isOk ? 'msg ok' : 'msg';
      box.classList.remove('hidden');
    }

    async function startPayOrDemo(plan_name, days) {
      const res = await fetch('/api/v1/payments/create-order', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({user_id: currentUser.user_id, plan_name})
      });
      const data = await res.json();
      if (data.razorpay_configured && window.Razorpay) {
        const rzp = new Razorpay({
          key: data.key_id,
          amount: data.amount_paise,
          currency: 'INR',
          name: 'SattvikVows',
          description: data.label,
          order_id: data.order_id,
          handler: async function () {
            await upgrade(plan_name, days);
          }
        });
        rzp.open();
      } else {
        await upgrade(plan_name, days);
      }
    }

    async function startCamera() {
      try {
        mediaStream = await navigator.mediaDevices.getUserMedia({ video: true, audio: true });
        const vid = document.getElementById('camPreview');
        vid.srcObject = mediaStream;
        vid.muted = true;
        showAlert('Camera start ho gaya! Gesture + code bolte hue 5s video record karein.', true);
      } catch (err) {
        showAlert('Camera permission nahi mili. Aap "Upload Selected Video" se file upload kar sakte hain.');
      }
    }

    function recordClip() {
      if (!mediaStream) return showAlert('Pehle "Open Camera" dabayein.');
      recordedChunks = [];
      const recorder = new MediaRecorder(mediaStream);
      recorder.ondataavailable = (e) => { if (e.data.size > 0) recordedChunks.push(e.data); };
      recorder.onstop = () => {
        const blob = new Blob(recordedChunks, { type: 'video/webm' });
        const vid = document.getElementById('camPreview');
        vid.srcObject = null;
        vid.src = URL.createObjectURL(blob);
        vid.muted = false;
        vid.controls = true;
        window._recordedBlob = blob;
        showAlert('5-second video record ho gaya! Ab "Submit Recorded Video" dabayein.', true);
      };
      recorder.start();
      showAlert('Recording chal rahi hai (5 sec)... Gesture aur code boliye!', true);
      setTimeout(() => { if (recorder.state === 'recording') recorder.stop(); }, 5000);
    }

    async function submitRecordedVideo() {
      if (!window._recordedBlob) return showAlert('Pehle video record karein.');
      const fd = new FormData();
      fd.append('video', window._recordedBlob, `${currentUser.user_id}_kyc.webm`);
      const res = await fetch(`/api/v1/kyc/upload-video/${currentUser.user_id}`, { method: 'POST', body: fd });
      const data = await res.json();
      if (!res.ok) return showAlert(data.detail || 'Upload failed');
      currentUser = data.user;
      localStorage.setItem('sv_user', JSON.stringify(currentUser));
      showAlert('Video KYC upload ho gayi! Ab Admin video review karega.', true);
      renderDashboard();
    }

    async function uploadSelectedFile() {
      const inp = document.getElementById('videoFileInput');
      if (!inp.files || !inp.files[0]) return showAlert('Pehle koi video file select karein.');
      const fd = new FormData();
      fd.append('video', inp.files[0]);
      const res = await fetch(`/api/v1/kyc/upload-video/${currentUser.user_id}`, { method: 'POST', body: fd });
      const data = await res.json();
      if (!res.ok) return showAlert(data.detail || 'Upload failed');
      currentUser = data.user;
      localStorage.setItem('sv_user', JSON.stringify(currentUser));
      showAlert('Video KYC file upload ho gayi!', true);
      renderDashboard();
    }

    async function register() {
      try {
        const payload = {
          full_name: document.getElementById('r_name').value,
          phone_number: document.getElementById('r_phone').value,
          password: document.getElementById('r_pass').value,
          gender: document.getElementById('r_gender').value,
          age: Number(document.getElementById('r_age').value || 24),
          diet_type: document.getElementById('r_diet').value,
          kitchen_rule: document.getElementById('r_kitchen').value,
          spiritual_path: document.getElementById('r_spirit').value,
          family_structure: document.getElementById('r_family').value,
          city: document.getElementById('r_city').value,
          state: document.getElementById('r_state').value
        };
        const res = await fetch('/api/v1/auth/register', {
          method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)
        });
        const data = await res.json();
        if (!res.ok) return showAlert(data.detail || 'Registration failed');
        currentUser = data.user;
        localStorage.setItem('sv_user', JSON.stringify(currentUser));
        showAlert('Profile registered! Ab Video KYC complete karein.', true);
        renderDashboard();
      } catch (err) {
        showAlert('Network/Server error: ' + err.message);
      }
    }

    async function login() {
      try {
        const res = await fetch('/api/v1/auth/login', {
          method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({
            phone_number: document.getElementById('l_phone').value,
            password: document.getElementById('l_pass').value
          })
        });
        const data = await res.json();
        if (!res.ok) return showAlert(data.detail || 'Login failed');
        currentUser = data.user;
        localStorage.setItem('sv_user', JSON.stringify(currentUser));
        showAlert('Logged in successfully!', true);
        renderDashboard();
      } catch (err) {
        showAlert('Network/Server error: ' + err.message);
      }
    }

    function logout() {
      localStorage.removeItem('sv_user');
      currentUser = null;
      location.reload();
    }

    async function refreshUser() {
      if (!currentUser) return;
      const res = await fetch(`/api/v1/users/${currentUser.user_id}`);
      if (res.ok) {
        const data = await res.json();
        currentUser = data.user;
        localStorage.setItem('sv_user', JSON.stringify(currentUser));
      }
    }

    async function upgrade(plan_name, days) {
      const res = await fetch('/api/v1/subscriptions/upgrade', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({user_id: currentUser.user_id, plan_name, days})
      });
      const data = await res.json();
      if (res.ok) {
        currentUser = data.user;
        localStorage.setItem('sv_user', JSON.stringify(currentUser));
        showAlert(`Plan upgraded to ${plan_name}!`, true);
        renderDashboard();
      }
    }

    async function sendRishta(receiver_id) {
      const res = await fetch('/api/v1/interests/send', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({sender_id: currentUser.user_id, receiver_id})
      });
      const data = await res.json();
      if (!res.ok) return showAlert(data.detail || 'Error');
      showAlert('Rishta interest bhej diya gaya!', true);
      loadMatches();
    }

    async function reportProfile(reported_user_id) {
      const reason = prompt('Is profile ko report karne ka reason likhein (e.g. Fake / Wrong info):');
      if (!reason) return;
      const res = await fetch('/api/v1/reports/create', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({reporter_id: currentUser.user_id, reported_user_id, reason})
      });
      const data = await res.json();
      showAlert(data.message || 'Report submitted.', true);
    }

    async function respondRishta(interest_id, action) {
      await fetch('/api/v1/interests/respond', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({interest_id, receiver_id: currentUser.user_id, action})
      });
      loadInbox();
      loadMatches();
    }

    async function loadInbox() {
      const res = await fetch(`/api/v1/interests/inbox/${currentUser.user_id}`);
      const data = await res.json();
      const box = document.getElementById('inboxList');
      if (!data.requests.length) {
        box.innerHTML = '<p style="color:#6b7280; font-size:14px;">Abhi koi incoming rishta request nahi hai.</p>';
        return;
      }
      box.innerHTML = data.requests.map(r => `
        <div style="border-bottom:1px solid #eee; padding:10px 0; display:flex; justify-content:space-between; align-items:center;">
          <div>
            <strong>${r.full_name}</strong> (${r.age} yrs, ${r.city}) — <span class="badge badge-gold">${r.diet_type}</span>
            <div style="font-size:12px; color:#6b7280;">Status: ${r.status}</div>
          </div>
          <div>
            ${r.status === 'SENT' ? `
              <button type="button" class="success" onclick="respondRishta(${r.id}, 'ACCEPTED')">Accept</button>
              <button type="button" class="secondary" onclick="respondRishta(${r.id}, 'DECLINED')">Decline</button>
            ` : `<span class="badge badge-green">${r.status}</span>`}
          </div>
        </div>
      `).join('');
    }

    async function loadMatches() {
      const strictKitchen = document.getElementById('strictKitchenFilter').checked;
      const res = await fetch(`/api/v1/matches/by-user/${currentUser.user_id}`, {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
          min_age: 18, max_age: 70,
          preferred_diets: ["STRICT_SATTVIK_NO_ONION_GARLIC", "JAIN", "PURE_VEG"],
          require_strict_kitchen: strictKitchen
        })
      });
      const data = await res.json();
      const grid = document.getElementById('matchesGrid');
      if (!data.matches.length) {
        grid.innerHTML = '<p style="color:#6b7280;">Abhi koi VIDEO_VERIFIED match available nahi hai.</p>';
        return;
      }
      grid.innerHTML = data.matches.map(m => `
        <div class="match-card">
          <div style="display:flex; gap:12px; align-items:center; margin-bottom:10px;">
            <div class="avatar ${m.photo_blurred ? 'blurred' : ''}">${m.name[0]}</div>
            <div>
              <div style="font-weight:700; font-size:16px;">${m.name}, ${m.age}</div>
              <div style="font-size:13px; color:#6b7280;">${m.city}, ${m.state}</div>
            </div>
            <div style="margin-left:auto;">
              <span class="badge badge-green">${m.sanskar_match_score}% Sanskar Match</span>
            </div>
          </div>
          <div>
            <span class="badge badge-gold">${m.diet_type}</span>
            <span class="badge badge-gray">${m.spiritual_path}</span>
            <span class="badge badge-gray">${m.family_structure}</span>
          </div>
          <p style="font-size:13px; color:#4b5563; margin:8px 0;">
            <strong>Phone:</strong> ${m.phone_number}
          </p>
          ${m.interest_status
            ? `<span class="badge badge-gold">Rishta: ${m.interest_status}</span>`
            : `<button type="button" onclick="sendRishta('${m.user_id}')">Send Rishta Interest</button>`}
          <button type="button" class="secondary" onclick="reportProfile('${m.user_id}')">Report</button>
        </div>
      `).join('');
    }

    async function renderDashboard() {
      await refreshUser();
      document.getElementById('authSection').classList.add('hidden');
      document.getElementById('dashSection').classList.remove('hidden');
      document.getElementById('logoutBtn').classList.remove('hidden');
      document.getElementById('welcomeTitle').textContent = `Namaste, ${currentUser.full_name}`;
      document.getElementById('challengeCodeBox').textContent = currentUser.kyc_challenge_code || '----';
      document.getElementById('gestureBox').textContent = currentUser.kyc_gesture_prompt || '';
      document.getElementById('statusBadges').innerHTML = `
        <span class="badge ${currentUser.kyc_status === 'VIDEO_VERIFIED' ? 'badge-green' : 'badge-gold'}">KYC: ${currentUser.kyc_status}</span>
        <span class="badge badge-gray">Video Uploaded: ${currentUser.has_video ? 'Yes' : 'No'}</span>
        <span class="badge badge-gold">Plan: ${currentUser.subscription_tier}</span>
        <span class="badge badge-gray">${currentUser.city}</span>
      `;
      document.getElementById('kycUploadNote').textContent = currentUser.has_video
        ? `Uploaded file: ${currentUser.kyc_video_path} (${currentUser.kyc_video_size_kb || 0} KB)`
        : 'Abhi video upload nahi hua hai.';
      loadInbox();
      loadMatches();
    }

    if (currentUser) renderDashboard();
  </script>
</body>
</html>"""


@app.get("/admin", response_class=HTMLResponse)
def admin_ui():
    return """<!DOCTYPE html>
<html>
<head>
  <title>SattvikVows — Verifier Queue</title>
  <style>
    body { font-family: 'Segoe UI', Arial, sans-serif; max-width: 1060px; margin: 28px auto; padding: 0 16px; background: #f9fafb; color: #111827; }
    .card { background: #fff; border: 1px solid #e5e7eb; border-radius: 12px; padding: 18px; margin-bottom: 16px; box-shadow: 0 1px 4px rgba(0,0,0,0.04); }
    input, button { padding: 8px 12px; border-radius: 8px; border: 1px solid #d1d5db; margin-right: 6px; margin-bottom: 4px; font-size: 14px; }
    button { background: #78350f; color: #fff; border: none; cursor: pointer; font-weight: 600; }
    button:hover { background: #92400e; }
    button.success { background: #15803d; }
    button.danger { background: #b91c1c; }
    .badge { display: inline-block; padding: 3px 9px; border-radius: 999px; font-size: 12px; font-weight: 600; }
    .b-sub { background: #fef3c7; color: #92400e; }
    .b-ver { background: #dcfce7; color: #166534; }
    .b-pen { background: #f3f4f6; color: #374151; }
    .b-rej { background: #fee2e2; color: #991b1b; }
    table { width: 100%; border-collapse: collapse; margin-top: 10px; }
    th, td { text-align: left; padding: 11px 8px; border-bottom: 1px solid #eee; font-size: 13px; vertical-align: middle; }
    video { width: 100%; max-width: 440px; border-radius: 10px; background: #000; margin-top: 10px; }
    .highlight-row { background: #fffbeb; }
  </style>
</head>
<body>
  <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:14px;">
    <h2 style="margin:0;">SattvikVows — KYC Verification & Safety Queue</h2>
    <a href="/" style="font-size:14px; color:#78350f; font-weight:600;">Back to User App</a>
  </div>

  <div class="card">
    <div style="display:flex; flex-wrap:wrap; align-items:center; gap:8px;">
      <input id="secret" type="password" placeholder="Admin Secret Key" style="width:230px; margin:0;" />
      <button type="button" onclick="saveAndLoad()">Unlock & Refresh Queue</button>
      <input id="searchBox" placeholder="Search name, phone, or ID..." oninput="renderTable()" style="width:210px; margin:0;" />
      <label style="font-size:13px; margin-left:6px;">
        <input id="onlySubmitted" type="checkbox" checked onchange="renderTable()" />
        Only Video Submitted
      </label>
    </div>
    <div id="queueSummary" style="font-size:13px; color:#4b5563; margin-top:10px;"></div>
    <div id="playerBox"></div>
  </div>

  <div class="card">
    <h3 style="margin-top:0;">Open Safety Reports</h3>
    <div id="reportsBox" style="font-size:13px; color:#4b5563;">Koi open report nahi hai.</div>
  </div>

  <div class="card">
    <table>
      <thead>
        <tr>
          <th>User & ID</th>
          <th>Phone</th>
          <th>Code & Gesture</th>
          <th>Video Proof</th>
          <th>Status</th>
          <th>Action</th>
        </tr>
      </thead>
      <tbody id="rows"></tbody>
    </table>
  </div>

  <script>
    let allUsers = [];
    let openReports = [];
    const savedKey = localStorage.getItem('sv_admin_key') || 'sattvik_admin_2026';
    document.getElementById('secret').value = savedKey;

    function saveAndLoad() {
      localStorage.setItem('sv_admin_key', document.getElementById('secret').value.trim());
      loadUsers();
    }

    async function loadUsers() {
      const key = document.getElementById('secret').value.trim();
      const res = await fetch('/api/v1/admin/users', { headers: {'x-admin-secret': key} });
      const data = await res.json();
      if (!res.ok) {
        document.getElementById('queueSummary').textContent = 'Invalid admin key.';
        return;
      }
      allUsers = data.users || [];
      openReports = data.open_reports || [];
      renderReports();
      renderTable();
    }

    function renderReports() {
      const box = document.getElementById('reportsBox');
      if (!openReports.length) {
        box.innerHTML = 'Koi open report nahi hai.';
        return;
      }
      box.innerHTML = openReports.map(r => `
        <div style="padding:8px 0; border-bottom:1px solid #f3f4f6;">
          Reported User: <strong>${r.reported_user_id}</strong> (by ${r.reporter_id}) — Reason: <strong>${r.reason}</strong>
          <button type="button" class="danger" style="margin-left:10px;" onclick="setKyc('${r.reported_user_id}', 'REJECTED')">Suspend / Reject User</button>
        </div>
      `).join('');
    }

    function renderTable() {
      const q = (document.getElementById('searchBox').value || '').toLowerCase().trim();
      const onlySub = document.getElementById('onlySubmitted').checked;
      const submittedCount = allUsers.filter(u => u.kyc_status === 'VIDEO_SUBMITTED').length;
      document.getElementById('queueSummary').innerHTML =
        `Total Users: <strong>${allUsers.length}</strong> | Pending Video Review: <strong style="color:#b45309;">${submittedCount}</strong>`;

      const filtered = allUsers.filter(u => {
        if (onlySub && u.kyc_status !== 'VIDEO_SUBMITTED') return false;
        if (!q) return true;
        return (
          (u.full_name || '').toLowerCase().includes(q) ||
          (u.phone_number || '').toLowerCase().includes(q) ||
          (u.user_id || '').toLowerCase().includes(q)
        );
      });

      if (!filtered.length) {
        document.getElementById('rows').innerHTML =
          `<tr><td colspan="6" style="color:#6b7280; padding:16px;">Koi matching user nahi mila.</td></tr>`;
        return;
      }

      document.getElementById('rows').innerHTML = filtered.map(u => {
        const badgeClass =
          u.kyc_status === 'VIDEO_SUBMITTED' ? 'b-sub' :
          u.kyc_status === 'VIDEO_VERIFIED' ? 'b-ver' :
          u.kyc_status === 'REJECTED' ? 'b-rej' : 'b-pen';

        return `
          <tr class="${u.kyc_status === 'VIDEO_SUBMITTED' ? 'highlight-row' : ''}">
            <td>
              <strong>${u.full_name}</strong> <small style="color:#6b7280;">(${u.user_id})</small><br/>
              <small style="color:#6b7280;">${u.gender}, ${u.age} | ${u.city}</small>
            </td>
            <td>${u.phone_number}</td>
            <td>
              <span style="font-size:15px; font-weight:800;">${u.kyc_challenge_code || '-'}</span><br/>
              <small style="color:#4b5563;">${u.kyc_gesture_prompt || ''}</small>
            </td>
            <td>
              ${u.has_video
                ? `<button type="button" onclick="watchVideo('${u.user_id}', '${u.full_name.replace(/'/g, '')}', '${u.kyc_challenge_code || ''}', '${(u.kyc_gesture_prompt || '').replace(/'/g, '')}', ${u.kyc_video_size_kb || 0})">Watch (${u.kyc_video_size_kb || 0} KB)</button>`
                : `<span style="color:#9ca3af;">No Video Yet</span>`}
            </td>
            <td><span class="badge ${badgeClass}">${u.kyc_status}</span></td>
            <td>
              <button type="button" class="success" onclick="setKyc('${u.user_id}', 'VIDEO_VERIFIED')">Approve KYC</button>
              <button type="button" class="danger" onclick="setKyc('${u.user_id}', 'REJECTED')">Reject</button>
            </td>
          </tr>
        `;
      }).join('');
    }

    function watchVideo(uid, name, code, gesture, sizeKb) {
      const key = encodeURIComponent(document.getElementById('secret').value.trim());
      document.getElementById('playerBox').innerHTML = `
        <div style="margin-top:14px; padding:14px; background:#fffbeb; border:1px solid #f59e0b; border-radius:10px;">
          <div style="font-size:14px;">
            <strong>Reviewing:</strong> ${name} (<code>${uid}</code>) — Code: <span style="font-size:17px; font-weight:800; color:#78350f;">${code}</span> | File Size: <strong>${sizeKb} KB</strong>
          </div>
          <div style="font-size:13px; color:#374151; margin-top:4px;">
            Expected Gesture: <strong>${gesture}</strong>
          </div>
          <video controls autoplay src="/api/v1/admin/kyc-video/${uid}?secret=${key}"></video>
        </div>
      `;
    }

    async function setKyc(uid, status) {
      const key = document.getElementById('secret').value.trim();
      const res = await fetch(`/api/v1/admin/users/${uid}/verify`, {
        method: 'PATCH',
        headers: {'Content-Type': 'application/json', 'x-admin-secret': key},
        body: JSON.stringify({kyc_status: status})
      });
      const data = await res.json();
      if (!res.ok) return alert(data.detail || 'Error');
      loadUsers();
    }

    loadUsers();
  </script>
</body>
</html>"""
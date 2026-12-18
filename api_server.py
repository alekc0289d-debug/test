"""eMaktab tekshirish + Test, Viktorina Arena, Shaxsiy Kabinet, Mafia & Ta'til API."""

import gc
import hashlib
import hmac
import json
import logging
import os
import random
import subprocess
import threading
import time
import uuid
from collections import Counter
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl

import requests
from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from firebase_admin import auth as fb_auth
from firebase_admin import firestore
from pydantic import BaseModel

from captcha_flow import process_answered
from config import settings
from crypto import decrypt
from daily_quiz_gen import get_daily_viktorina_pool, pick_questions_for_student
from emaktab import CaptchaRequired, LoginFailed, fetch_data, login
from firebase_client import (
    BatchWriter,
    check_login_exists,
    db,
    mark_error,
    read_credentials,
    save_captcha_to_queue,
    save_credentials,
    save_sync,
)
from mafia_routes import router as mafia_router
from quiet_hours import is_quiet_hours
from quiz_bank import ALL_VIKTORINA_QUESTIONS, QUIZ_TOPICS, TOPICS_BY_ID
from tatil_routes import router as tatil_router
from validators import clean_text, detect_gender, normalize_uz_phone

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("api")

QUIZ_PER_QUESTION_SEC = 30
QUIZ_QUESTIONS_COUNT = 20
VIOLATION_COOLDOWN_MIN = 10
LOBBY_WAIT_SEC = 30
MIN_VIKTORINA_PLAYERS = 5

AVATARS = {"🐺", "🦊", "🐧", "🦉", "🐻‍❄️", "🦌", "🐉", "🤖"}
GAME_MODES = {"gold", "hack", "blizzard"}
MODE_LABELS = {
    "gold": "🪙 Oltin Xazina (Gold Quest)",
    "hack": "💻 Kiber-Hujum (Crypto Hack)",
    "blizzard": "❄️ Qor Bo'roni (Blizzard Combo)",
}

QUEST_META = [
    {"id": "q1", "order": 1, "title": "👨‍👩‍👧 Oilaviy botga ulanish", "description": "O'zingiz va ota-onangiz botga ulangan va bloklamagan bo'lishi kerak.", "points": 15},
    {"id": "q2", "order": 2, "title": "📝 Ilk bilim testi (Mini App)", "description": "Himoyalangan Mini App testdan kamida 60% natija oling.", "points": 15},
    {"id": "q3", "order": 3, "title": "📐 Matematikadan 9+ ball", "description": "Algebra, Geometriya yoki Matematikadan 9 yoki 10 ball oling.", "points": 20},
    {"id": "q4", "order": 4, "title": "🤖 AI Yordamchi bilan suhbat", "description": "AI Yordamchiga kamida 1 ta dars savoli bering.", "points": 10},
    {"id": "q5", "order": 5, "title": "⚡ Guruh / Viktorina g'olibi", "description": "Viktorina Arenada savollarga to'g'ri javob bering.", "points": 15},
    {"id": "q6", "order": 6, "title": "🗣 Tilshunos (8+ ball)", "description": "Ingliz tili, Ona tili yoki Rus tilidan 8+ ball oling.", "points": 20},
    {"id": "q7", "order": 7, "title": "🎓 Test ustasi (3 ta fan)", "description": "Kamida 3 ta har xil fandan 70%+ natija ko'rsating.", "points": 25},
    {"id": "q8", "order": 8, "title": "📈 Barqaror o'quvchi", "description": "Kamida 10 ta kunlik baho va o'rtacha >= 7.5.", "points": 30},
    {"id": "q9", "order": 9, "title": "🏆 Sinf Top-5 ligiga kirish", "description": "Kompleks reytingda Top-5 ga kiring.", "points": 35},
    {"id": "q10", "order": 10, "title": "🔥 BSB / CHSB chempioni (80%+)", "description": "BSB yoki CHSB dan 80%+ natija oling.", "points": 40},
]


@asynccontextmanager
async def lifespan(_app):
    scheduler.start()
    log.info("Scheduler ishga tushdi — har soatda sync")
    yield
    scheduler.shutdown(wait=False)


app = FastAPI(title="Maktab API", lifespan=lifespan)

_origins = [o.strip() for o in settings.allowed_origins.split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins or ["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "X-Admin-Token", "Authorization", "X-Telegram-Init-Data"],
)
app.include_router(mafia_router)
app.include_router(tatil_router)

tasks = {}
_task_ts = {}
_TASK_TTL = 3600
_register_slots = threading.BoundedSemaphore(2)
_arena_lock = threading.Lock()

_SYNC_LOCK = threading.Lock()
_THREAD_LIMIT_WARN = 100
_THREAD_LIMIT_STOP = 140
_CHROME_CLEANUP_EVERY = 3

_student_cache: dict = {}
_STUDENT_CACHE_TTL = 600
_room_cache: dict = {}
_ROOM_CACHE_TTL = 3


def _thread_count() -> int:
    try:
        return threading.active_count()
    except Exception:
        return 0


def _cleanup_chrome():
    for proc_name in ("chromedriver", "chrome"):
        try:
            subprocess.run(["pkill", "-9", "-f", proc_name], timeout=5, capture_output=True)
        except Exception:
            pass
    try:
        gc.collect()
    except Exception:
        pass


def _invalidate_room_cache(room_id: str):
    if room_id:
        _room_cache.pop(room_id, None)


def _invalidate_student_cache(tg_id: int):
    if tg_id:
        _student_cache.pop(tg_id, None)


def _send_tg_notify(tg_id, text: str, protect: bool = True):
    if not tg_id or not settings.bot_token:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{settings.bot_token}/sendMessage",
            json={"chat_id": int(tg_id), "text": text, "parse_mode": "HTML", "protect_content": protect},
            timeout=6,
        )
    except Exception as e:
        log.warning("TG xabar yuborilmadi (%s): %s", tg_id, e)


def require_admin(x_admin_token: str = Header(default="")):
    expected = settings.api_admin_token
    if not expected:
        raise HTTPException(503, "API_ADMIN_TOKEN sozlanmagan")
    if not hmac.compare_digest(x_admin_token.encode(), expected.encode()):
        raise HTTPException(401, "Ruxsat yo'q")


def require_firebase_admin(authorization: str = Header(default="")):
    if not authorization.startswith("Bearer "):
        raise HTTPException(401, "Authorization Bearer token kerak")
    token = authorization.split(" ", 1)[1].strip()
    if not token:
        raise HTTPException(401, "Token bo'sh")
    client = db()
    try:
        decoded = fb_auth.verify_id_token(token)
    except Exception:
        raise HTTPException(401, "Sessiya muddati tugagan yoki token noto'g'ri")
    uid = decoded.get("uid")
    user_doc = client.collection("users").document(uid).get()
    if not user_doc.exists or user_doc.to_dict().get("role") != "admin":
        raise HTTPException(403, "Faqat administrator uchun ruxsat")
    return {"uid": uid, "email": decoded.get("email", "")}


def _try_admin_as_student(tg_id: int, tg_user: dict):
    client = db()
    ids_env = getattr(settings, "admin_telegram_ids", "") or os.getenv("ADMIN_TELEGRAM_IDS", "") or ""
    admin_ids = {int(c.strip()) for c in str(ids_env).split(",") if c.strip().isdigit()}
    if tg_id in admin_ids:
        first = tg_user.get("first_name") or "Admin"
        last = tg_user.get("last_name") or ""
        return {
            "id": f"admin_{tg_id}",
            "tgId": tg_id,
            "fullName": f"{first} {last}".strip() or "Admin",
            "classId": settings.class_id,
            "isAdmin": True,
        }
    for field in ("telegramId", "telegram_id", "tgId"):
        try:
            snap = list(client.collection("users").where(field, "==", tg_id).limit(1).stream())
        except Exception:
            snap = []
        if snap:
            u = snap[0].to_dict() or {}
            if u.get("role") == "admin":
                first = tg_user.get("first_name") or u.get("firstName") or "Admin"
                last = tg_user.get("last_name") or u.get("lastName") or ""
                return {
                    "id": f"admin_{tg_id}",
                    "tgId": tg_id,
                    "fullName": u.get("fullName") or f"{first} {last}".strip() or "Admin",
                    "classId": settings.class_id,
                    "isAdmin": True,
                }
    return None


def _verify_tg_init_data(x_telegram_init_data: str) -> tuple[int, dict]:
    if not settings.bot_token:
        raise HTTPException(503, "BOT_TOKEN serverda sozlanmagan")
    if not x_telegram_init_data:
        raise HTTPException(401, "Telegram initData kerak")
    try:
        pairs = dict(parse_qsl(x_telegram_init_data, strict_parsing=True))
    except Exception:
        raise HTTPException(401, "initData formati noto'g'ri")
    received_hash = pairs.pop("hash", "")
    if not received_hash:
        raise HTTPException(401, "initData hash yo'q")
    if time.time() - int(pairs.get("auth_date") or 0) > 86400:
        raise HTTPException(401, "Telegram sessiyasi eskirgan, botdan qayta oching")
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", settings.bot_token.encode(), hashlib.sha256).digest()
    computed_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(computed_hash, received_hash):
        raise HTTPException(401, "Telegram imzosi noto'g'ri")
    try:
        tg_user = json.loads(pairs.get("user") or "{}")
        return int(tg_user["id"]), tg_user
    except Exception:
        raise HTTPException(401, "Telegram foydalanuvchisi topilmadi")


def require_telegram_student(x_telegram_init_data: str = Header(default="")):
    tg_id, tg_user = _verify_tg_init_data(x_telegram_init_data)
    cached = _student_cache.get(tg_id)
    if cached and time.time() - cached[1] < _STUDENT_CACHE_TTL:
        return cached[0]

    client = db()
    snap = list(client.collection("students").where("tgId", "==", tg_id).limit(1).stream(timeout=30))
    if not snap:
        admin_st = _try_admin_as_student(tg_id, tg_user)
        if admin_st:
            _student_cache[tg_id] = (admin_st, time.time())
            return admin_st
        raise HTTPException(403, "Siz botda ro'yxatdan o'tmagansiz. Botda /start bosib telefon raqamingizni yuboring.")

    st = snap[0].to_dict()
    st["id"] = snap[0].id
    _student_cache[tg_id] = (st, time.time())
    return st


def require_telegram_viewer(x_telegram_init_data: str = Header(default="")):
    tg_id, tg_user = _verify_tg_init_data(x_telegram_init_data)
    client = db()

    snap = list(client.collection("students").where("tgId", "==", tg_id).limit(1).stream(timeout=30))
    if snap:
        st = snap[0].to_dict()
        st["id"] = snap[0].id
        return st, "student"

    psnap = list(client.collection("students").where("parentTgId", "==", tg_id).limit(1).stream(timeout=30))
    if psnap:
        st = psnap[0].to_dict()
        st["id"] = psnap[0].id
        return st, "parent"

    admin_st = _try_admin_as_student(tg_id, tg_user)
    if admin_st:
        return admin_st, "admin"

    raise HTTPException(403, "Siz tizimda topilmadingiz. Botda /start bosib raqamingizni yuboring.")


def _purge_tasks():
    now = time.time()
    for tid in [t for t, ts in _task_ts.items() if now - ts > _TASK_TTL]:
        tasks.pop(tid, None)
        _task_ts.pop(tid, None)


def _run_register(task_id, req):
    set_status(task_id, "queue", "Navbatda...", 1)
    with _register_slots:
        do_register(task_id, req)


class RegisterRequest(BaseModel):
    firstName: str = ""
    lastName: str = ""
    fullName: str = ""
    gender: str = ""
    login: str
    password: str
    phone: str
    motherPhone: str
    fatherPhone: str = ""
    consent: bool = False


class CredRevealRequest(BaseModel):
    reason: str


class QuizStartRequest(BaseModel):
    topic_id: str


class QuizViolationRequest(BaseModel):
    session_id: str
    reason: str


class QuizSubmitRequest(BaseModel):
    session_id: str
    answers: list[int]


class ViktorinaLobbyRequest(BaseModel):
    room_id: str = ""
    avatar: str = ""
    vote: str = ""
    ready: bool | None = None


class ViktorinaAnswerRequest(BaseModel):
    room_id: str
    q_index: int
    chosen: int
    elapsed_sec: float = 15.0


class ViktorinaActionRequest(BaseModel):
    room_id: str
    action_type: str
    choice: str


class ViktorinaViolationRequest(BaseModel):
    room_id: str
    reason: str


def set_status(task_id, step, message, progress, status="processing"):
    tasks[task_id] = {
        "status": status,
        "step": step,
        "message": message,
        "progress": progress,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def _check_cooldown(sid: str, now: datetime):
    if sid.startswith("admin_"):
        return
    try:
        doc = db().collection("quiz_results").document(sid).get(timeout=10)
    except Exception:
        return
    if doc.exists:
        cooldown_ts = doc.to_dict().get("cooldownUntil")
        if cooldown_ts and cooldown_ts > now:
            sec = int((cooldown_ts - now).total_seconds())
            mins, rem_s = sec // 60, sec % 60
            raise HTTPException(
                429,
                f"Qoidabuzarlik sababli vaqtincha bloklangan. {mins} daq {rem_s} soniyadan keyin urinib ko'ring.",
            )


def _record_violation(student: dict, ref_id: str, reason: str, kind: str):
    client = db()
    sid = student["id"]
    now = datetime.now(timezone.utc)
    if kind == "quiz_sessions":
        sref = client.collection("quiz_sessions").document(ref_id)
        snap = sref.get()
        if snap.exists and snap.to_dict().get("studentId") == sid:
            sref.set({"status": "violated", "violationReason": clean_text(reason)[:300], "endedAt": now}, merge=True)
    cooldown_until = now + timedelta(minutes=VIOLATION_COOLDOWN_MIN)
    client.collection("quiz_results").document(sid).set({"studentId": sid, "cooldownUntil": cooldown_until}, merge=True)
    client.collection("quiz_violations").add({
        "studentId": sid,
        "fullName": student.get("fullName", ""),
        "sessionId": ref_id,
        "type": kind,
        "reason": clean_text(reason)[:300],
        "timestamp": now,
    })
    _send_tg_notify(
        student.get("tgId"),
        f"🚨 <b>Nazorat buzildi!</b>\n\nSabab: {clean_text(reason)[:200]}\n"
        f"Urinish bekor qilindi (0 ball). {VIOLATION_COOLDOWN_MIN} daqiqadan keyin qayta urinib ko'rishingiz mumkin.",
        protect=True,
    )


# ============================================================
# RO'YXATDAN O'TISH
# ============================================================
def do_register(task_id, req: RegisterRequest):
    try:
        set_status(task_id, "check", "Login tekshirilmoqda...", 3)
        clean_login = req.login.strip()
        if check_login_exists(clean_login):
            set_status(task_id, "error", "Bu login allaqachon ro'yxatdan o'tgan.", 0, "error")
            return
        set_status(task_id, "login", "eMaktab'ga kirilmoqda...", 8)
        try:
            lr = login(clean_login, req.password)
            cookies = lr.cookies
            set_status(task_id, "login", "eMaktab'ga kirildi", 18)
        except CaptchaRequired:
            set_status(task_id, "error", "CAPTCHA chiqdi. Birozdan keyin qayta urinib ko'ring.", 0, "error")
            return
        except LoginFailed:
            set_status(task_id, "error", "eMaktab login yoki parol xato", 0, "error")
            return
        except Exception:
            set_status(task_id, "error", "Login vaqtida xatolik.", 0, "error")
            return

        def status_cb(msg, progress):
            set_status(task_id, "fetch", msg, progress)

        try:
            data = fetch_data(cookies, status_cb=status_cb)
        except Exception:
            set_status(task_id, "error", "eMaktab'dan ma'lumot olib bo'lmadi.", 0, "error")
            return

        student = data.get("student", {})
        grades = data.get("grades", [])
        schedule = data.get("schedule", [])
        subjects = data.get("subjects", [])
        homework_items = data.get("homework", [])
        subjects_count = data.get("subjectsCount", 0)

        person_id = student.get("personId") or f"manual_{task_id[:8]}"
        em_first = clean_text(student.get("firstName"))
        em_last = clean_text(student.get("lastName"))
        first_name = clean_text(req.firstName) or em_first
        last_name = clean_text(req.lastName) or em_last
        full_name = f"{first_name} {last_name}".strip() or clean_text(req.fullName) or "Noma'lum"
        gender = req.gender if req.gender in ("male", "female") else detect_gender(last_name or em_last)

        set_status(task_id, "save", "Firestore'ga saqlanmoqda...", 92)
        student_id = f"student_{uuid.uuid4().hex[:12]}"
        client = db()
        now = datetime.now(timezone.utc)
        save_credentials(student_id, clean_login, req.password, cookies)
        client.collection("students").document(student_id).set({
            "firstName": first_name,
            "lastName": last_name,
            "fullName": full_name,
            "gender": gender,
            "classId": settings.class_id,
            "phone": req.phone,
            "motherPhone": req.motherPhone,
            "fatherPhone": req.fatherPhone,
            "status": "active",
            "emaktab": {
                "personId": person_id,
                "userId": student.get("userId"),
                "firstName": em_first,
                "lastName": em_last,
                "schoolId": student.get("schoolId"),
                "groupId": student.get("groupId"),
            },
            "gradesCount": len(grades),
            "subjectsCount": subjects_count,
            "scheduleCount": len(schedule),
            "registeredAt": now,
            "createdAt": now,
            "updatedAt": now,
        })
        batch = BatchWriter(client)
        for g in grades:
            emaktab_id = g.get("emaktabId")
            if emaktab_id:
                batch.set(
                    client.collection("grades").document(f"{student_id}_{emaktab_id}"),
                    {"studentId": student_id, **g, "source": "emaktab", "syncedAt": now, "createdAt": now},
                )
        batch.flush()
        if subjects:
            b2 = BatchWriter(client)
            for s in subjects:
                if s.get("id"):
                    b2.set(
                        client.collection("subjects").document(f"{student_id}_{s['id']}"),
                        {
                            "studentId": student_id,
                            "classId": settings.class_id,
                            "subjectId": s["id"],
                            "name": s["name"],
                            "source": "emaktab",
                            "syncedAt": now,
                        },
                    )
            b2.flush()
        if schedule:
            b3 = BatchWriter(client)
            for lesson in schedule:
                b3.set(
                    client.collection("schedule").document(),
                    {"studentId": student_id, "classId": settings.class_id, **lesson, "source": "emaktab", "syncedAt": now},
                )
            b3.flush()
        if homework_items:
            b4 = BatchWriter(client)
            for hw in homework_items:
                subj = (hw.get("subject") or "").strip()
                task = (hw.get("task") or "").strip()
                date_str = hw.get("date") or datetime.now(TASHKENT_TZ).strftime("%Y-%m-%d")
                if not task:
                    continue
                hw_hash = hashlib.sha1(f"{settings.class_id}|{subj}|{task}|{date_str}".lower().encode()).hexdigest()[:16]
                b4.set(
                    client.collection("homework").document(f"em_{hw_hash}"),
                    {"classId": settings.class_id, "subject": subj, "task": task, "date": date_str, "source": "emaktab", "syncedAt": now},
                    merge=True,
                )
            b4.flush()

        client.collection("emaktab_queue").document(student_id).set({
            "studentId": student_id, "priority": 10, "nextAttempt": now, "attempts": 0, "errorMessage": "",
        })
        client.collection("emaktab_sync_log").add({
            "studentId": student_id, "status": "success", "method": "register",
            "gradesCount": len(grades), "scheduleCount": len(schedule), "homeworkCount": len(homework_items), "timestamp": now,
        })
        set_status(task_id, "done", f"{full_name} muvaffaqiyatli qo'shildi!", 100, "done")
    except Exception:
        log.exception("[%s] Register xato", task_id[:8])
        set_status(task_id, "error", "Kutilmagan xatolik yuz berdi.", 0, "error")


# ============================================================
# AUTO-SYNC
# ============================================================
def sync_all_students(force: bool = False):
    if not force and is_quiet_hours():
        return
    if not _SYNC_LOCK.acquire(blocking=False):
        log.warning("Sync allaqachon ishlamoqda, o'tkazib yuborildi")
        return

    try:
        _cleanup_chrome()
        if _thread_count() > _THREAD_LIMIT_STOP:
            return
        client = db()
        try:
            student_docs = list(client.collection("students").stream(timeout=120))
        except Exception:
            return

        for idx, sdoc in enumerate(student_docs):
            sid = sdoc.id
            creds = None
            if idx > 0 and idx % _CHROME_CLEANUP_EVERY == 0:
                _cleanup_chrome()
            if _thread_count() > _THREAD_LIMIT_STOP:
                break
            try:
                creds = read_credentials(sid)
                if creds.get("status") == "captcha_required":
                    continue
                cookies = json.loads(decrypt(creds["cookiesEncrypted"])) if creds.get("cookiesEncrypted") else []
                method = "cookie"
                try:
                    result = fetch_data(cookies)
                except LoginFailed:
                    pwd = decrypt(creds["passwordEncrypted"])
                    lr = login(creds["login"], pwd)
                    cookies, method = lr.cookies, "login"
                    result = fetch_data(cookies)
                    save_credentials(sid, creds["login"], pwd, cookies)
                save_sync(sid, result, method)
            except CaptchaRequired as ce:
                try:
                    save_captcha_to_queue(
                        sid, ce.captcha_image or "", ce.cookies or [], ce.hidden_fields or {},
                        ce.login or (creds or {}).get("login", ""),
                        ce.password or decrypt((creds or {}).get("passwordEncrypted", "")),
                        ce.captcha_input_selector,
                    )
                    mark_error(sid, "captcha_required", str(ce))
                except Exception:
                    pass
            except Exception as e:
                log.error("[%s] Sync xato: %s", sid[:12], e)
            finally:
                try:
                    gc.collect()
                except Exception:
                    pass
    finally:
        _cleanup_chrome()
        _SYNC_LOCK.release()


def _process_captcha_answers():
    if is_quiet_hours() or _thread_count() > _THREAD_LIMIT_STOP:
        return
    if not _SYNC_LOCK.acquire(blocking=False):
        return
    try:
        from main import sync_one
        process_answered(sync_one)
    except Exception as e:
        log.warning("Captcha answers xato: %s", e)
    finally:
        try:
            gc.collect()
        except Exception:
            pass
        _SYNC_LOCK.release()


TASHKENT_TZ = timezone(timedelta(hours=5))
scheduler = BackgroundScheduler(timezone=TASHKENT_TZ)
scheduler.add_job(sync_all_students, "cron", hour="*", minute=0, id="hourly_sync", max_instances=1, coalesce=True, misfire_grace_time=300)
scheduler.add_job(_process_captcha_answers, "interval", minutes=10, id="captcha_answers", max_instances=1, coalesce=True, misfire_grace_time=120)


@app.get("/")
def root():
    return {"status": "ok", "message": "Maktab API ishlayapti", "threads": _thread_count()}


@app.post("/api/register")
def register_start(req: RegisterRequest):
    clean_login = req.login.strip()
    first_name, last_name, full_name = clean_text(req.firstName), clean_text(req.lastName), clean_text(req.fullName)
    if not req.consent:
        raise HTTPException(400, "Foydalanish va oylik to'lov shartlariga rozilik bering")
    if not clean_login or not req.password:
        raise HTTPException(400, "Login va parol majburiy")
    if not ((first_name and last_name) or full_name):
        raise HTTPException(400, "Ism va familiya majburiy")
    phone = normalize_uz_phone(req.phone)
    mother_phone = normalize_uz_phone(req.motherPhone)
    if not phone or not mother_phone:
        raise HTTPException(400, "To'g'ri O'zbekiston raqamini kiriting")
    if phone == mother_phone:
        raise HTTPException(400, "O'quvchi va onaning raqami bir xil bo'lmasin")
    father_phone = ""
    if req.fatherPhone and req.fatherPhone.strip():
        father_phone = normalize_uz_phone(req.fatherPhone)
        if not father_phone:
            raise HTTPException(400, "Otaning raqami noto'g'ri")
    nreq = RegisterRequest(
        firstName=first_name, lastName=last_name, fullName=full_name or f"{first_name} {last_name}".strip(),
        gender=req.gender, login=clean_login, password=req.password,
        phone=phone, motherPhone=mother_phone, fatherPhone=father_phone, consent=req.consent,
    )
    _purge_tasks()
    tid = uuid.uuid4().hex
    _task_ts[tid] = time.time()
    tasks[tid] = {"status": "processing", "step": "start", "message": "Boshlanmoqda...", "progress": 0}
    threading.Thread(target=_run_register, args=(tid, nreq), daemon=True).start()
    return {"task_id": tid}


@app.get("/api/register/status/{task_id}")
def register_status(task_id: str):
    if task_id not in tasks:
        raise HTTPException(404, "Task topilmadi")
    return tasks[task_id]


@app.post("/api/admin/student-creds/{student_id}")
def reveal_student_creds(student_id: str, body: CredRevealRequest, admin=Depends(require_firebase_admin)):
    reason = clean_text(body.reason)
    if len(reason) < 5:
        raise HTTPException(400, "Sabab kamida 5 ta belgidan iborat bo'lishi kerak")
    try:
        creds = read_credentials(student_id)
        password = decrypt(creds["passwordEncrypted"])
    except KeyError:
        raise HTTPException(404, "Ma'lumot topilmadi")
    except Exception:
        raise HTTPException(500, "Deshifrlash xatosi")
    db().collection("admin_audit_log").add({
        "action": "reveal_emaktab_creds", "studentId": student_id,
        "adminUid": admin["uid"], "adminEmail": admin["email"], "reason": reason,
        "timestamp": datetime.now(timezone.utc),
    })
    return {"login": creds.get("login", ""), "password": password}


# ============================================================
# O'QUVCHI & OTA-ONA SHAXSIY KABINETI (/api/student/profile)
# ============================================================
def _calc_student_rating_row(grades: list, quest_data: dict, quiz_pts: float) -> dict:
    daily_scores, bsb_pcts, chsb_pcts = [], [], []
    for g in grades:
        s = g.get("score")
        if not isinstance(s, (int, float)) or isinstance(s, bool):
            continue
        mt = str(g.get("markType") or "").upper()
        if "BSB" in mt:
            bsb_pcts.append(float(s) * 10.0 if (not g.get("isPercent") and s <= 10) else float(s))
        elif "CHSB" in mt:
            chsb_pcts.append(float(s) * 10.0 if (not g.get("isPercent") and s <= 10) else float(s))
        elif not g.get("isPercent") and s <= 10:
            daily_scores.append(float(s))

    avg = round(sum(daily_scores) / len(daily_scores), 2) if daily_scores else 0
    bsb_avg = round(sum(bsb_pcts) / len(bsb_pcts), 1) if bsb_pcts else 0
    chsb_avg = round(sum(chsb_pcts) / len(chsb_pcts), 1) if chsb_pcts else 0

    daily_pts = round(avg * 10, 1)
    bsb_pts = round(bsb_avg * 0.5, 1)
    chsb_pts = round(chsb_avg * 0.7, 1)
    quest_pts = round(float((quest_data or {}).get("totalPoints") or 0), 1)
    quiz_pts = round(float(quiz_pts), 1)
    total = round(daily_pts + bsb_pts + chsb_pts + quest_pts + quiz_pts, 1)

    return {
        "avg": avg,
        "dailyPoints": daily_pts,
        "bsbPoints": bsb_pts,
        "chsbPoints": chsb_pts,
        "questPoints": quest_pts,
        "quizPoints": quiz_pts,
        "totalPoints": total,
    }


@app.get("/api/student/profile")
def student_profile(viewer=Depends(require_telegram_viewer)):
    st, viewer_role = viewer
    sid = st["id"]
    class_id = st.get("classId") or settings.class_id
    client = db()
    month_str = datetime.now(TASHKENT_TZ).strftime("%Y-%m")

    all_students = [{"id": d.id, **d.to_dict()} for d in client.collection("students").where("classId", "==", class_id).stream(timeout=30)]
    all_grades = [d.to_dict() for d in client.collection("grades").stream(timeout=30)]
    quest_map = {d.id: d.to_dict() for d in client.collection("student_quests").stream(timeout=30)}
    quiz_map = {}
    for d in client.collection("quiz_results").stream(timeout=30):
        best = (d.to_dict() or {}).get("bestByTopic") or {}
        quiz_map[d.id] = sum(float(v.get("points") or 0) for v in best.values())

    grades_by_student = {}
    for g in all_grades:
        grades_by_student.setdefault(g.get("studentId"), []).append(g)

    ranking = []
    for sdoc in all_students:
        ssid = sdoc["id"]
        row = _calc_student_rating_row(grades_by_student.get(ssid, []), quest_map.get(ssid, {}), quiz_map.get(ssid, 0.0))
        ranking.append({"id": ssid, **row})
    ranking.sort(key=lambda x: (-x["totalPoints"], -x["avg"]))

    my_rank = next((i + 1 for i, r in enumerate(ranking) if r["id"] == sid), None)
    my_rating = next((r for r in ranking if r["id"] == sid), None) or _calc_student_rating_row(
        grades_by_student.get(sid, []), quest_map.get(sid, {}), quiz_map.get(sid, 0.0)
    )

    my_grades = sorted(
        grades_by_student.get(sid, []),
        key=lambda x: (x.get("date") or "", x.get("emaktabId") or ""),
        reverse=True,
    )
    subj_map = {}
    recent_grades = []
    for g in my_grades:
        s = g.get("score")
        mt = str(g.get("markType") or "")
        if isinstance(s, (int, float)) and not g.get("isPercent") and s <= 10 and "BSB" not in mt.upper() and "CHSB" not in mt.upper():
            subj_map.setdefault(g.get("subject") or "Fan", []).append(float(s))
        if len(recent_grades) < 20:
            if s is None:
                disp = g.get("rawValue") or "—"
            elif g.get("isPercent") and g.get("maxValue"):
                disp = f"{g.get('rawValue')}/{g.get('maxValue')} ({s}%)"
            else:
                disp = f"{s}/10"
            recent_grades.append({
                "subject": g.get("subject") or "—",
                "date": g.get("date") or "—",
                "markType": mt or "Kunlik",
                "display": disp,
            })

    subjects_avg = sorted(
        [{"subject": k, "avg": round(sum(v) / len(v), 2)} for k, v in subj_map.items()],
        key=lambda x: -x["avg"],
    )

    q_state = quest_map.get(sid) or {}
    q_comp = q_state.get("completed") or {}
    q_broken = set(q_state.get("broken") or [])
    active_id = next((q["id"] for q in QUEST_META if q["id"] in q_broken), None)
    if not active_id:
        active_id = next((q["id"] for q in QUEST_META if q["id"] not in q_comp), None)

    quest_items = []
    for q in QUEST_META:
        qid = q["id"]
        st_name = "broken" if qid in q_broken else ("completed" if qid in q_comp else ("active" if qid == active_id else "locked"))
        quest_items.append({**q, "state": st_name})

    sched_docs = [d.to_dict() for d in client.collection("schedule").where("classId", "==", class_id).stream(timeout=20)]
    seen_sched, schedule_items = set(), []
    for l in sched_docs:
        key = (l.get("dayOfWeek"), l.get("lessonNumber"), l.get("subject"), l.get("teacher"), l.get("startTime"))
        if key not in seen_sched:
            seen_sched.add(key)
            schedule_items.append({
                "dayOfWeek": l.get("dayOfWeek") or "Dushanba",
                "lessonNumber": int(l.get("lessonNumber") or 0),
                "subject": l.get("subject") or "—",
                "teacher": l.get("teacher") or "",
                "startTime": l.get("startTime") or "",
                "endTime": l.get("endTime") or "",
                "room": l.get("room") or "",
            })

    hw_docs = [d.to_dict() for d in client.collection("homework").where("classId", "==", class_id).stream(timeout=20)]
    hw_docs.sort(key=lambda x: x.get("date") or "", reverse=True)
    homework = [{"subject": h.get("subject", "—"), "task": h.get("task", "—"), "date": h.get("date", "—"), "source": h.get("source", "admin")} for h in hw_docs[:15]]

    att_docs = [d.to_dict() for d in client.collection("attendance").where("studentId", "==", sid).stream(timeout=20)]
    att_docs.sort(key=lambda x: x.get("date") or "", reverse=True)
    att_summary = {"present": 0, "absent": 0, "late": 0, "excused": 0}
    for a in att_docs:
        if a.get("status") in att_summary:
            att_summary[a["status"]] += 1

    cfg_doc = client.collection("settings").document("general").get(timeout=10)
    cfg = cfg_doc.to_dict() if cfg_doc.exists else {}
    monthly_fee = int(cfg.get("monthlyFee") or 2000)
    server_cost = int(cfg.get("serverCost") or 0)

    pay_docs = [d.to_dict() for d in client.collection("payments").where("month", "==", month_str).stream(timeout=20)]
    paid_sids = {p.get("studentId") for p in pay_docs if p.get("paid")}
    collected = sum(int(p.get("amount") or monthly_fee) for p in pay_docs if p.get("paid"))

    return {
        "student": {"id": sid, "fullName": st.get("fullName", "O'quvchi"), "classId": class_id, "gender": st.get("gender", "")},
        "viewerRole": viewer_role,
        "rating": my_rating,
        "rank": my_rank,
        "totalStudents": len(all_students),
        "subjectsAvg": subjects_avg,
        "recentGrades": recent_grades,
        "schedule": schedule_items,
        "quests": {
            "completedCount": len(q_comp),
            "totalCount": len(QUEST_META),
            "totalPoints": int(q_state.get("totalPoints") or 0),
            "items": quest_items,
        },
        "homework": homework,
        "attendance": {
            "summary": att_summary,
            "records": [{"date": a.get("date", "—"), "status": a.get("status", "—")} for a in att_docs[:20]],
        },
        "payment": {"month": month_str, "paid": sid in paid_sids, "amount": monthly_fee},
        "treasury": {
            "paidCount": len(paid_sids),
            "totalStudents": len(all_students),
            "collectedAmount": collected,
            "serverCost": server_cost,
            "prizeFund": max(0, collected - server_cost),
        },
    }


# ============================================================
# SHAXSIY HIMOYALANGAN TESTLAR
# ============================================================
@app.get("/api/quiz/topics")
def quiz_topics(student=Depends(require_telegram_student)):
    try:
        doc = db().collection("quiz_results").document(student["id"]).get(timeout=10)
    except Exception:
        doc = None
    best = (doc.to_dict() if doc and doc.exists else {}).get("bestByTopic") or {}
    return {
        "fullName": student.get("fullName", "O'quvchi"),
        "bestByTopic": best,
        "topics": [
            {"id": t["id"], "icon": t["icon"], "title": t["title"], "max_points": t["max_points"], "count": QUIZ_QUESTIONS_COUNT}
            for t in QUIZ_TOPICS
        ],
    }


@app.post("/api/quiz/start")
def quiz_start(body: QuizStartRequest, student=Depends(require_telegram_student)):
    topic = TOPICS_BY_ID.get(body.topic_id)
    if not topic:
        raise HTTPException(404, "Fan topilmadi")
    now = datetime.now(timezone.utc)
    _check_cooldown(student["id"], now)

    selected_questions = pick_questions_for_student(student["id"], body.topic_id, count=QUIZ_QUESTIONS_COUNT)
    if not selected_questions:
        raw_questions = list(topic["questions"])
        random.shuffle(raw_questions)
        selected_questions = raw_questions[:QUIZ_QUESTIONS_COUNT]

    client_questions, answer_key = [], []
    for out_idx, q_item in enumerate(selected_questions):
        opt_indices = list(range(len(q_item["options"])))
        random.shuffle(opt_indices)
        client_questions.append({"index": out_idx, "q": q_item["q"], "options": [q_item["options"][i] for i in opt_indices]})
        answer_key.append({"correct": opt_indices.index(q_item["correct"]), "explain": q_item["explain"]})

    session_id = uuid.uuid4().hex
    db().collection("quiz_sessions").document(session_id).set({
        "studentId": student["id"], "tgId": student.get("tgId"), "fullName": student.get("fullName", ""),
        "topicId": topic["id"], "topicTitle": topic["title"], "maxPoints": topic["max_points"],
        "answerKey": answer_key, "status": "active", "startedAt": now,
        "maxSeconds": len(client_questions) * QUIZ_PER_QUESTION_SEC + 30,
    })
    return {
        "session_id": session_id, "topic_title": f"{topic['icon']} {topic['title']}",
        "per_question_sec": QUIZ_PER_QUESTION_SEC, "questions": client_questions,
    }


@app.post("/api/quiz/violation")
def quiz_violation(body: QuizViolationRequest, student=Depends(require_telegram_student)):
    _record_violation(student, body.session_id, body.reason, "quiz_sessions")
    return {"status": "recorded"}


@app.post("/api/quiz/submit")
def quiz_submit(body: QuizSubmitRequest, student=Depends(require_telegram_student)):
    client = db()
    sid = student["id"]
    now = datetime.now(timezone.utc)
    sref = client.collection("quiz_sessions").document(body.session_id)
    snap = sref.get(timeout=10)
    if not snap.exists:
        raise HTTPException(404, "Sessiya topilmadi")
    sdata = snap.to_dict()
    if sdata.get("studentId") != sid or sdata.get("status") != "active":
        raise HTTPException(400, "Sessiya yopilgan")
    started_at = sdata.get("startedAt")
    if started_at and (now - started_at).total_seconds() > float(sdata.get("maxSeconds") or 630):
        sref.set({"status": "expired", "endedAt": now}, merge=True)
        raise HTTPException(400, "Vaqt tugadi!")
    answer_key = sdata.get("answerKey") or []
    user_answers = body.answers or []
    correct_cnt, details = 0, []
    for i, key in enumerate(answer_key):
        is_ok = (user_answers[i] if i < len(user_answers) else -1) == key["correct"]
        if is_ok:
            correct_cnt += 1
        details.append({"is_correct": is_ok, "explain": key["explain"]})
    total_q = max(len(answer_key), 1)
    percent = round(correct_cnt / total_q * 100)
    points = round(correct_cnt / total_q * float(sdata.get("maxPoints") or 20), 1)
    sref.set({"status": "submitted", "correct": correct_cnt, "percent": percent, "points": points, "endedAt": now}, merge=True)

    rref = client.collection("quiz_results").document(sid)
    rsnap = rref.get(timeout=10)
    existing = rsnap.to_dict() if rsnap.exists else {}
    best_map = dict(existing.get("bestByTopic") or {})
    tid = sdata["topicId"]
    if points >= float((best_map.get(tid) or {}).get("points") or 0):
        best_map[tid] = {"percent": percent, "points": points, "correct": correct_cnt, "total": total_q, "mode": "miniapp", "updatedAt": now.isoformat()}
    rref.set({"studentId": sid, "mode": "miniapp", "bestByTopic": best_map, "attemptsCount": int(existing.get("attemptsCount") or 0) + 1, "updatedAt": now}, merge=True)
    _send_tg_notify(
        student.get("tgId"),
        f"🔒 <b>{sdata.get('topicTitle')} — Natija</b>\n✅ To'g'ri: <b>{correct_cnt}/{total_q}</b> ({percent}%)\n💰 Ball: <b>+{points}</b>",
        protect=True,
    )
    return {"topic_title": sdata.get("topicTitle"), "correct": correct_cnt, "total": total_q, "percent": percent, "points": points, "details": details, "bestByTopic": best_map}


# ============================================================
# VIKTORINA ARENA
# ============================================================
def _build_viktorina_room(now: datetime) -> tuple[str, dict]:
    sampled = get_daily_viktorina_pool(count=QUIZ_QUESTIONS_COUNT) or random.sample(ALL_VIKTORINA_QUESTIONS, min(QUIZ_QUESTIONS_COUNT, len(ALL_VIKTORINA_QUESTIONS)))
    questions, answer_key = [], []
    for idx, q in enumerate(sampled):
        perm = list(range(len(q["options"])))
        random.shuffle(perm)
        questions.append({"index": idx, "subject": q["subject"], "q": q["q"], "options": [q["options"][i] for i in perm]})
        answer_key.append({"correct": perm.index(q["correct"]), "explain": q["explain"]})
    room_id = f"arena_{uuid.uuid4().hex[:10]}"
    room_data = {
        "classId": settings.class_id, "status": "lobby", "mode": "", "forceStart": False,
        "createdAt": now, "startsAt": now + timedelta(seconds=LOBBY_WAIT_SEC),
        "expiresAt": now + timedelta(minutes=25),
        "questions": questions, "answerKey": answer_key, "players": {}, "events": [], "groupReported": False,
    }
    db().collection("viktorina_rooms").document(room_id).set(room_data)
    return room_id, room_data


def _get_or_create_active_room(room_id: str = "") -> tuple[str, dict]:
    if room_id:
        cached = _room_cache.get(room_id)
        if cached and time.time() - cached[1] < _ROOM_CACHE_TTL:
            return room_id, dict(cached[0])
    client = db()
    now = datetime.now(timezone.utc)
    if room_id:
        doc = client.collection("viktorina_rooms").document(room_id).get(timeout=10)
        if doc.exists:
            d = doc.to_dict()
            _room_cache[doc.id] = (d, time.time())
            return doc.id, d
    active = list(client.collection("viktorina_rooms").where("classId", "==", settings.class_id).order_by("createdAt", direction=firestore.Query.DESCENDING).limit(1).stream(timeout=15))
    if active:
        d = active[0].to_dict()
        exp = d.get("expiresAt")
        if d.get("status") in ("lobby", "playing") and (not exp or exp > now):
            _room_cache[active[0].id] = (d, time.time())
            return active[0].id, d
    rid, rdata = _build_viktorina_room(now)
    _room_cache[rid] = (rdata, time.time())
    return rid, rdata


def _maybe_start_room(room_id: str, rdata: dict) -> dict:
    now = datetime.now(timezone.utc)
    if rdata.get("status") != "lobby":
        return rdata
    players = rdata.get("players") or {}
    force = bool(rdata.get("forceStart"))
    starts_at = rdata.get("startsAt")
    all_ready = len(players) >= 2 and all(bool(p.get("ready")) for p in players.values())
    if players and all(p.get("isAdmin") for p in players.values()):
        force = True
    if not force and not all_ready:
        if len(players) < MIN_VIKTORINA_PLAYERS:
            if not starts_at or now >= starts_at:
                new_starts_at = now + timedelta(seconds=LOBBY_WAIT_SEC)
                db().collection("viktorina_rooms").document(room_id).set({"startsAt": new_starts_at}, merge=True)
                rdata["startsAt"] = new_starts_at
                _invalidate_room_cache(room_id)
            return rdata
        if starts_at and now < starts_at:
            return rdata
    votes = Counter(p.get("vote") for p in players.values() if p.get("vote") in GAME_MODES)
    chosen_mode = random.choice([m for m, c in votes.items() if c == votes.most_common(1)[0][1]]) if votes else "gold"
    upd = {"status": "playing", "mode": chosen_mode, "startedPlayingAt": now}
    db().collection("viktorina_rooms").document(room_id).set(upd, merge=True)
    rdata.update(upd)
    _invalidate_room_cache(room_id)
    return rdata


def _arena_leaderboard(players: dict) -> list:
    rows = [
        {"id": sid, "name": p.get("name", "—"), "avatar": p.get("avatar", "🐺"), "score": int(p.get("score") or 0), "correctCount": int(p.get("correctCount") or 0), "qIndex": int(p.get("qIndex") or 0), "finished": bool(p.get("finished"))}
        for sid, p in (players or {}).items() if not p.get("violated")
    ]
    rows.sort(key=lambda x: (-x["score"], -x["correctCount"], x["name"]))
    return rows


def _maybe_send_group_podium(room_id: str, rdata: dict):
    if rdata.get("groupReported"):
        return
    players = rdata.get("players") or {}
    active_players = [p for p in players.values() if not p.get("violated") and not p.get("isAdmin")]
    if not active_players or not all(p.get("finished") for p in active_players):
        return
    sdoc = db().collection("settings").document("general").get(timeout=10)
    gid = (sdoc.to_dict() if sdoc.exists else {}).get("classGroupId")
    db().collection("viktorina_rooms").document(room_id).set({"groupReported": True, "status": "finished", "finishedAt": datetime.now(timezone.utc)}, merge=True)
    _invalidate_room_cache(room_id)
    if not gid:
        return
    lb = _arena_leaderboard(players)
    medals = ["🥇", "🥈", "🥉"]
    lines = ["🏆 <b>Viktorina Arena yakunlandi!</b>", f"🎮 Rejim: <b>{MODE_LABELS.get(rdata.get('mode'), 'Arena')}</b>\n"]
    for i, r in enumerate(lb[:10]):
        lines.append(f"{medals[i] if i < 3 else f'{i + 1}.'} {r['avatar']} {r['name']} — <b>{r['score']} ball</b> ({r['correctCount']}/{QUIZ_QUESTIONS_COUNT})")
    _send_tg_notify(gid, "\n".join(lines), protect=False)


def _upsert_player(players: dict, sid: str, student: dict, body: ViktorinaLobbyRequest, status: str) -> dict:
    existing = players.get(sid)
    avatar = body.avatar if body.avatar in AVATARS else (existing or {}).get("avatar") or "🐺"
    vote = body.vote if body.vote in GAME_MODES else (existing or {}).get("vote") or "gold"
    if existing:
        existing["avatar"] = avatar
        existing["isAdmin"] = bool(student.get("isAdmin"))
        if status == "lobby":
            existing["vote"] = vote
            if body.ready is not None:
                existing["ready"] = bool(body.ready)
        players[sid] = existing
    else:
        players[sid] = {
            "name": student.get("fullName", "O'quvchi"), "avatar": avatar, "vote": vote,
            "ready": bool(body.ready) if body.ready is not None else False,
            "score": 0, "streak": 0, "qIndex": 0, "correctCount": 0,
            "finished": False, "violated": False, "pendingAction": None, "isAdmin": bool(student.get("isAdmin")),
        }
    return players


@app.post("/api/viktorina/join")
def viktorina_join(body: ViktorinaLobbyRequest, student=Depends(require_telegram_student)):
    now = datetime.now(timezone.utc)
    _check_cooldown(student["id"], now)
    with _arena_lock:
        room_id, rdata = _get_or_create_active_room(body.room_id)
        players = _upsert_player(dict(rdata.get("players") or {}), student["id"], student, body, rdata.get("status", "lobby"))
        rdata["players"] = players
        db().collection("viktorina_rooms").document(room_id).set({"players": players}, merge=True)
        _invalidate_room_cache(room_id)
        rdata = _maybe_start_room(room_id, rdata)
    return {"room_id": room_id, "status": rdata["status"]}


@app.post("/api/viktorina/restart")
def viktorina_restart(body: ViktorinaLobbyRequest, student=Depends(require_telegram_student)):
    now = datetime.now(timezone.utc)
    _check_cooldown(student["id"], now)
    with _arena_lock:
        if body.room_id:
            try:
                ref = db().collection("viktorina_rooms").document(body.room_id)
                if ref.get(timeout=10).exists:
                    ref.set({"status": "finished", "finishedAt": now}, merge=True)
                _invalidate_room_cache(body.room_id)
            except Exception:
                pass
        room_id, rdata = _get_or_create_active_room("")
        players = _upsert_player(dict(rdata.get("players") or {}), student["id"], student, body, rdata.get("status", "lobby"))
        rdata["players"] = players
        db().collection("viktorina_rooms").document(room_id).set({"players": players}, merge=True)
        _invalidate_room_cache(room_id)
        rdata = _maybe_start_room(room_id, rdata)
    return {"room_id": room_id, "status": rdata.get("status", "lobby")}


@app.get("/api/viktorina/state")
def viktorina_state(room_id: str = "", student=Depends(require_telegram_student)):
    now = datetime.now(timezone.utc)
    with _arena_lock:
        room_id, rdata = _get_or_create_active_room(room_id)
        rdata = _maybe_start_room(room_id, rdata)
        _room_cache[room_id] = (dict(rdata), time.time())
    sid = student["id"]
    players = rdata.get("players") or {}
    me = players.get(sid)
    starts_at = rdata.get("startsAt")
    wait_left = max(0, int((starts_at - now).total_seconds())) if starts_at else 0
    votes_count = Counter(p.get("vote") for p in players.values() if p.get("vote") in GAME_MODES)
    lobby_players = [{"id": k, "name": v.get("name"), "avatar": v.get("avatar"), "vote": v.get("vote"), "ready": bool(v.get("ready"))} for k, v in players.items()]
    q_idx = int((me or {}).get("qIndex") or 0)
    questions = rdata.get("questions") or []
    current_q = questions[q_idx] if (rdata.get("status") == "playing" and me and not me.get("finished") and q_idx < len(questions)) else None
    return {
        "room_id": room_id, "status": rdata.get("status"), "mode": rdata.get("mode"), "mode_label": MODE_LABELS.get(rdata.get("mode"), ""),
        "min_players": MIN_VIKTORINA_PLAYERS, "wait_seconds_left": wait_left,
        "ready_count": sum(1 for p in players.values() if p.get("ready")),
        "per_question_sec": QUIZ_PER_QUESTION_SEC, "total_questions": len(questions),
        "votes": {"gold": votes_count.get("gold", 0), "hack": votes_count.get("hack", 0), "blizzard": votes_count.get("blizzard", 0)},
        "lobby_players": lobby_players, "leaderboard": _arena_leaderboard(players),
        "events": (rdata.get("events") or [])[-6:], "me": me, "question": current_q,
    }


@app.post("/api/viktorina/answer")
def viktorina_answer(body: ViktorinaAnswerRequest, student=Depends(require_telegram_student)):
    now = datetime.now(timezone.utc)
    sid = student["id"]
    _check_cooldown(sid, now)
    with _arena_lock:
        ref = db().collection("viktorina_rooms").document(body.room_id)
        snap = ref.get(timeout=10)
        if not snap.exists:
            raise HTTPException(404, "Xona topilmadi")
        rdata = _maybe_start_room(body.room_id, snap.to_dict())
        if rdata.get("status") != "playing":
            raise HTTPException(400, "Viktorina hali boshlanmagan")
        players = dict(rdata.get("players") or {})
        me = players.get(sid)
        if not me or me.get("violated") or me.get("finished"):
            raise HTTPException(400, "Sizning o'yiningiz yakunlangan")
        if body.q_index != int(me.get("qIndex") or 0):
            raise HTTPException(400, "Savol tartibi mos emas")
        key = (rdata.get("answerKey") or [])[body.q_index]
        is_ok = body.chosen == key["correct"]
        events = list(rdata.get("events") or [])
        mode = rdata.get("mode") or "gold"
        me["qIndex"] = body.q_index + 1
        finished_now = me["qIndex"] >= len(rdata.get("questions") or [])
        me["finished"] = finished_now
        gained, action_required, targets = 0, None, []
        if is_ok:
            me["streak"] = int(me.get("streak") or 0) + 1
            me["correctCount"] = int(me.get("correctCount") or 0) + 1
            speed_bonus = max(0, round((QUIZ_PER_QUESTION_SEC - min(max(body.elapsed_sec, 0), QUIZ_PER_QUESTION_SEC)) * 2))
            if mode == "blizzard":
                mult = 1.0 + min(me["streak"] - 1, 5) * 0.25
                gained = round((100 + speed_bonus) * mult)
                me["score"] = int(me.get("score") or 0) + gained
                if me["streak"] >= 3:
                    events.append(f"🔥 {me['avatar']} {me['name']} — {me['streak']}x Combo (+{gained})!")
            elif mode == "gold":
                gained = 50 + speed_bonus
                me["score"] = int(me.get("score") or 0) + gained
                me["pendingAction"] = "chest"
                action_required = "chest"
            else:
                gained = 70 + speed_bonus
                me["score"] = int(me.get("score") or 0) + gained
                targets = sorted(
                    [{"id": pid, "name": p["name"], "avatar": p.get("avatar", "🐺"), "score": int(p.get("score") or 0)}
                     for pid, p in players.items() if pid != sid and int(p.get("score") or 0) > 0 and not p.get("violated")],
                    key=lambda x: -x["score"],
                )[:4]
                me["pendingAction"] = "hack"
                action_required = "hack"
        else:
            me["streak"] = 0
        players[sid] = me
        ref.set({"players": players, "events": events[-15:]}, merge=True)
        _invalidate_room_cache(body.room_id)
        if finished_now and not action_required:
            if not student.get("isAdmin"):
                db().collection("students").document(sid).set({"groupQuizCorrect": firestore.Increment(int(me["correctCount"]))}, merge=True)
            _maybe_send_group_podium(body.room_id, {**rdata, "players": players})
    return {
        "is_correct": is_ok, "explain": key["explain"], "gained": gained,
        "score": me["score"], "streak": me["streak"],
        "action_required": action_required, "targets": targets, "finished": me["finished"],
    }


@app.post("/api/viktorina/action")
def viktorina_action(body: ViktorinaActionRequest, student=Depends(require_telegram_student)):
    sid = student["id"]
    with _arena_lock:
        ref = db().collection("viktorina_rooms").document(body.room_id)
        snap = ref.get(timeout=10)
        if not snap.exists:
            raise HTTPException(404, "Xona topilmadi")
        rdata = snap.to_dict()
        players = dict(rdata.get("players") or {})
        me = players.get(sid)
        if not me or me.get("pendingAction") != body.action_type:
            raise HTTPException(400, "Faol amal yo'q")
        events = list(rdata.get("events") or [])
        cur_score = int(me.get("score") or 0)
        message = ""
        if body.action_type == "chest":
            picked = random.choice(["gold_150", "gold_300", "double", "steal", "bomb"])
            if picked == "gold_150":
                me["score"] = cur_score + 150; message = "🪙 Sandiqdan +150 Oltin chiqdi!"
            elif picked == "gold_300":
                me["score"] = cur_score + 300; message = "💎 Jackpot! Sandiqdan +300 Oltin chiqdi!"
            elif picked == "double":
                bonus = max(100, round(cur_score * 0.5)); me["score"] = cur_score + bonus
                message = f"⚡ Xazina kuchaydi! +{bonus} ball!"
            elif picked == "steal":
                others = [(pid, p) for pid, p in players.items() if pid != sid and int(p.get("score") or 0) > 20]
                if others:
                    tid, tp = max(others, key=lambda kv: int(kv[1].get("score") or 0))
                    stolen = max(20, round(int(tp["score"]) * 0.2))
                    tp["score"] = int(tp["score"]) - stolen
                    me["score"] = cur_score + stolen
                    players[tid] = tp
                    message = f"🏴‍☠️ {tp['name']}dan {stolen} oltin o'g'irladingiz!"
                    events.append(f"🪙 {me['avatar']} {me['name']} -> {tp['name']}dan {stolen} oltin oldi!")
                else:
                    me["score"] = cur_score + 120; message = "🪙 +120 Oltin topdingiz!"
            else:
                lost = round(cur_score * 0.15); me["score"] = max(0, cur_score - lost)
                message = f"💣 Kichik tuzoq! -{lost} oltin yo'qotdingiz."
        elif body.action_type == "hack":
            if body.choice != "safe" and body.choice in players and body.choice != sid:
                tp = players[body.choice]
                tscore = int(tp.get("score") or 0)
                stolen = min(tscore, max(40, round(tscore * 0.22)))
                tp["score"] = max(0, tscore - stolen)
                me["score"] = cur_score + stolen
                players[body.choice] = tp
                message = f"💻 {tp['name']} tizimidan {stolen} ball hack qilindi!"
                events.append(f"💻 {me['avatar']} {me['name']} {tp['name']}dan {stolen} ball hack qildi!")
            else:
                me["score"] = cur_score + 80; message = "🛡️ Xavfsiz server! +80 ball qo'shildi."
        me["pendingAction"] = None
        players[sid] = me
        ref.set({"players": players, "events": events[-15:]}, merge=True)
        _invalidate_room_cache(body.room_id)
        if me.get("finished"):
            if not student.get("isAdmin"):
                db().collection("students").document(sid).set({"groupQuizCorrect": firestore.Increment(int(me.get("correctCount") or 0))}, merge=True)
            _maybe_send_group_podium(body.room_id, {**rdata, "players": players})
    return {"message": message, "score": me["score"], "finished": me.get("finished")}


@app.post("/api/viktorina/violation")
def viktorina_violation(body: ViktorinaViolationRequest, student=Depends(require_telegram_student)):
    sid = student["id"]
    with _arena_lock:
        ref = db().collection("viktorina_rooms").document(body.room_id)
        snap = ref.get(timeout=10)
        if snap.exists:
            rdata = snap.to_dict()
            players = dict(rdata.get("players") or {})
            if sid in players:
                players[sid]["violated"] = True; players[sid]["score"] = 0; players[sid]["finished"] = True
                ref.set({"players": players}, merge=True)
                _invalidate_room_cache(body.room_id)
    _record_violation(student, body.room_id, body.reason, "viktorina_rooms")
    return {"status": "recorded"}


@app.post("/api/viktorina/force-start", dependencies=[Depends(require_admin)])
def viktorina_force_start():
    now = datetime.now(timezone.utc)
    with _arena_lock:
        room_id, rdata = _get_or_create_active_room("")
        if rdata.get("status") == "lobby":
            rdata["startsAt"] = now; rdata["forceStart"] = True
            db().collection("viktorina_rooms").document(room_id).set({"startsAt": now, "forceStart": True}, merge=True)
            _invalidate_room_cache(room_id)
            rdata = _maybe_start_room(room_id, rdata)
    return {"room_id": room_id, "status": rdata["status"], "mode": rdata.get("mode")}


@app.post("/api/sync-now", dependencies=[Depends(require_admin)])
def sync_now():
    threading.Thread(target=sync_all_students, kwargs={"force": True}, daemon=True).start()
    return {"status": "started", "message": "Sync boshlandi."}


@app.post("/api/cleanup-orphans", dependencies=[Depends(require_admin)])
def cleanup_orphans():
    client = db()
    student_ids = {s.id for s in client.collection("students").stream(timeout=120)}
    deleted, w = 0, BatchWriter(client)
    for coll in ("grades", "schedule", "subjects", "student_quests", "quiz_results"):
        for g in client.collection(coll).stream(timeout=120):
            sid = g.to_dict().get("studentId") or g.id
            if sid and sid not in student_ids:
                w.delete(g.reference); deleted += 1
    w.flush()
    return {"deleted": deleted}


@app.post("/api/admin/cleanup-chrome", dependencies=[Depends(require_admin)])
def cleanup_chrome_endpoint():
    before = _thread_count()
    _cleanup_chrome()
    after = _thread_count()
    return {"before": before, "after": after, "freed": before - after}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=os.getenv("HOST", "0.0.0.0"), port=int(os.getenv("PORT", "8000")))

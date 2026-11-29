"""eMaktab tekshirish + Himoyalangan Mini App Test API — FastAPI."""

import hashlib
import hmac
import json
import logging
import os
import random
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl

import requests
from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from firebase_admin import auth as fb_auth
from pydantic import BaseModel

from captcha_flow import process_answered
from config import settings
from crypto import decrypt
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
from quiet_hours import is_quiet_hours
from quiz_bank import QUIZ_TOPICS, TOPICS_BY_ID
from validators import clean_text, detect_gender, normalize_uz_phone

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("api")


@asynccontextmanager
async def lifespan(_app):
    scheduler.start()
    log.info("Scheduler ishga tushdi — har soatda sync")
    yield
    scheduler.shutdown(wait=False)


app = FastAPI(title="Maktab API", lifespan=lifespan)

_origins = [o.strip() for o in settings.allowed_origins.split(",") if o.strip()]
if "*" in _origins:
    log.warning("ALLOWED_ORIGINS=* — productionda aniq domen bering!")

app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins or ["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=[
        "Content-Type",
        "X-Admin-Token",
        "Authorization",
        "X-Telegram-Init-Data",
    ],
)

tasks = {}
_task_ts = {}
_TASK_TTL = 3600
_register_slots = threading.BoundedSemaphore(2)


def _send_tg_notify(tg_id: int | None, text: str, protect: bool = True):
    if not tg_id or not settings.bot_token:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{settings.bot_token}/sendMessage",
            json={
                "chat_id": int(tg_id),
                "text": text,
                "parse_mode": "HTML",
                "protect_content": protect,
            },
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
    except Exception as e:
        log.warning("Firebase token xato: %s", e)
        raise HTTPException(401, "Sessiya muddati tugagan yoki token noto'g'ri")

    uid = decoded.get("uid")
    if not uid:
        raise HTTPException(401, "UID topilmadi")

    user_doc = client.collection("users").document(uid).get()
    if not user_doc.exists or user_doc.to_dict().get("role") != "admin":
        raise HTTPException(403, "Faqat administrator uchun ruxsat")

    return {"uid": uid, "email": decoded.get("email", "")}


def require_telegram_student(x_telegram_init_data: str = Header(default="")):
    """Telegram Mini App initData imzosini tekshirib o'quvchini qaytaradi."""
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

    auth_date = int(pairs.get("auth_date") or 0)
    if time.time() - auth_date > 86400:
        raise HTTPException(401, "Telegram sessiyasi eskirgan, botdan qayta oching")

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(
        b"WebAppData", settings.bot_token.encode(), hashlib.sha256
    ).digest()
    computed_hash = hmac.new(
        secret_key, data_check_string.encode(), hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(computed_hash, received_hash):
        raise HTTPException(401, "Telegram imzosi noto'g'ri")

    try:
        tg_user = json.loads(pairs.get("user") or "{}")
        tg_id = int(tg_user["id"])
    except Exception:
        raise HTTPException(401, "Telegram foydalanuvchisi topilmadi")

    client = db()
    snap = list(
        client.collection("students").where("tgId", "==", tg_id).limit(1).stream()
    )
    if not snap:
        raise HTTPException(
            403,
            "Siz botda ro'yxatdan o'tmagansiz. Botda /start bosib telefon raqamingizni yuboring.",
        )

    st = snap[0].to_dict()
    st["id"] = snap[0].id
    return st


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


def set_status(task_id, step, message, progress, status="processing"):
    tasks[task_id] = {
        "status": status,
        "step": step,
        "message": message,
        "progress": progress,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    log.info("[%s] %s - %s", task_id[:8], step, message)


# ============================================================
# RO'YXATDAN O'TISH (24/7)
# ============================================================
def do_register(task_id, req: RegisterRequest):
    try:
        set_status(task_id, "check", "Login tekshirilmoqda...", 3)
        clean_login = req.login.strip()

        if check_login_exists(clean_login):
            set_status(
                task_id,
                "error",
                "Bu login allaqachon ro'yxatdan o'tgan. "
                "Har bir o'quvchi faqat bir marta ro'yxatdan o'tishi mumkin.",
                0,
                "error",
            )
            return

        set_status(task_id, "login", "eMaktab'ga kirilmoqda...", 8)

        try:
            lr = login(clean_login, req.password)
            cookies = lr.cookies
            set_status(task_id, "login", "eMaktab'ga kirildi", 18)
        except CaptchaRequired:
            set_status(
                task_id,
                "error",
                "CAPTCHA chiqdi. Iltimos, birozdan keyin qayta urinib ko'ring.",
                0,
                "error",
            )
            return
        except LoginFailed:
            set_status(task_id, "error", "eMaktab login yoki parol xato", 0, "error")
            return
        except Exception as e:
            log.error("[%s] Login xato: %s", task_id[:8], e)
            set_status(
                task_id,
                "error",
                "Login vaqtida xatolik. Keyinroq urinib ko'ring.",
                0,
                "error",
            )
            return

        def status_cb(msg, progress):
            set_status(task_id, "fetch", msg, progress)

        try:
            data = fetch_data(cookies, status_cb=status_cb)
        except Exception as e:
            log.error("[%s] Fetch xato: %s", task_id[:8], e)
            set_status(
                task_id,
                "error",
                "eMaktab'dan ma'lumot olib bo'lmadi. Keyinroq urinib ko'ring.",
                0,
                "error",
            )
            return

        student = data.get("student", {})
        grades = data.get("grades", [])
        schedule = data.get("schedule", [])
        subjects = data.get("subjects", [])
        subjects_count = data.get("subjectsCount", 0)

        person_id = student.get("personId") or f"manual_{task_id[:8]}"
        em_first = clean_text(student.get("firstName"))
        em_last = clean_text(student.get("lastName"))
        req_first = clean_text(req.firstName)
        req_last = clean_text(req.lastName)

        first_name = req_first or em_first
        last_name = req_last or em_last

        if first_name and last_name:
            full_name = f"{first_name} {last_name}".strip()
        elif req.fullName.strip():
            full_name = clean_text(req.fullName)
            parts = full_name.split(" ", 1)
            first_name = first_name or parts[0]
            last_name = last_name or (parts[1] if len(parts) > 1 else "")
        else:
            full_name = first_name or last_name or "Noma'lum"

        gender = (
            req.gender
            if req.gender in ("male", "female")
            else detect_gender(last_name or em_last)
        )

        set_status(task_id, "save", "Firestore'ga saqlanmoqda...", 92)

        try:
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
                if not emaktab_id:
                    continue
                doc_id = f"{student_id}_{emaktab_id}"
                batch.set(
                    client.collection("grades").document(doc_id),
                    {
                        "studentId": student_id,
                        **g,
                        "source": "emaktab",
                        "syncedAt": now,
                        "createdAt": now,
                    },
                )
            batch.flush()

            if subjects:
                batch2 = BatchWriter(client)
                for s in subjects:
                    if not s.get("id"):
                        continue
                    sid_doc = f"{student_id}_{s['id']}"
                    batch2.set(
                        client.collection("subjects").document(sid_doc),
                        {
                            "studentId": student_id,
                            "classId": settings.class_id,
                            "subjectId": s["id"],
                            "name": s["name"],
                            "source": "emaktab",
                            "syncedAt": now,
                        },
                    )
                batch2.flush()

            if schedule:
                batch3 = BatchWriter(client)
                for lesson in schedule:
                    batch3.set(
                        client.collection("schedule").document(),
                        {
                            "studentId": student_id,
                            "classId": settings.class_id,
                            **lesson,
                            "source": "emaktab",
                            "syncedAt": now,
                        },
                    )
                batch3.flush()

            client.collection("emaktab_queue").document(student_id).set({
                "studentId": student_id,
                "priority": 10,
                "nextAttempt": now,
                "lastAttempt": None,
                "attempts": 0,
                "lastResult": None,
                "errorMessage": "",
            })

            client.collection("emaktab_sync_log").add({
                "studentId": student_id,
                "status": "success",
                "method": "register",
                "gradesCount": len(grades),
                "scheduleCount": len(schedule),
                "timestamp": now,
            })
        except Exception as e:
            log.error("[%s] Firestore xato: %s", task_id[:8], e)
            set_status(task_id, "error", "Saqlashda xatolik yuz berdi.", 0, "error")
            return

        set_status(
            task_id,
            "done",
            f"{full_name} muvaffaqiyatli qo'shildi! "
            f"({len(grades)} ta baho, {subjects_count} ta fan)",
            100,
            "done",
        )
        tasks[task_id]["result"] = {
            "student_id": student_id,
            "student": {
                "fullName": full_name,
                "gender": gender,
                "classId": settings.class_id,
                "personId": person_id,
            },
            "gradesCount": len(grades),
            "subjectsCount": subjects_count,
            "scheduleCount": len(schedule),
        }

    except Exception:
        log.exception("[%s] Kutilmagan xato", task_id[:8])
        set_status(task_id, "error", "Kutilmagan xatolik yuz berdi.", 0, "error")


# ============================================================
# AUTO-SYNC
# ============================================================
def sync_all_students(force: bool = False):
    if not force and is_quiet_hours():
        return

    try:
        client = db()
        students_snap = list(client.collection("students").stream())
        for sdoc in students_snap:
            sid = sdoc.id
            try:
                creds = read_credentials(sid)
                if creds.get("status") == "captcha_required":
                    continue
                cookies = (
                    json.loads(decrypt(creds["cookiesEncrypted"]))
                    if creds.get("cookiesEncrypted")
                    else []
                )
                method = "cookie"
                try:
                    result = fetch_data(cookies)
                except LoginFailed:
                    plain_pwd = decrypt(creds["passwordEncrypted"])
                    lr = login(creds["login"], plain_pwd)
                    cookies = lr.cookies
                    method = "login"
                    result = fetch_data(cookies)
                    save_credentials(sid, creds["login"], plain_pwd, cookies)

                save_sync(sid, result, method)
            except CaptchaRequired as ce:
                try:
                    save_captcha_to_queue(
                        sid,
                        ce.captcha_image or "",
                        ce.cookies or [],
                        ce.hidden_fields or {},
                        ce.login or creds["login"],
                        ce.password or decrypt(creds["passwordEncrypted"]),
                        ce.captcha_input_selector,
                    )
                    mark_error(sid, "captcha_required", str(ce))
                except Exception:
                    log.exception("[%s] captcha navbatga saqlanmadi", sid[:12])
            except Exception as e:
                log.error("[%s] Xato: %s", sid[:12], e)
    except Exception:
        log.exception("Auto-sync xato")


def _process_captcha_answers():
    if is_quiet_hours():
        return
    from main import sync_one
    process_answered(sync_one)


TASHKENT_TZ = timezone(timedelta(hours=5))
scheduler = BackgroundScheduler(timezone=TASHKENT_TZ)
scheduler.add_job(sync_all_students, "cron", hour="*", minute=0, id="hourly_sync", max_instances=1, coalesce=True)
scheduler.add_job(_process_captcha_answers, "interval", minutes=3, id="captcha_answers", max_instances=1, coalesce=True)


# ============================================================
# ROUTES — UMUMIY VA ADMIN
# ============================================================
@app.get("/")
def root():
    return {"status": "ok", "message": "Maktab API ishlayapti"}


@app.post("/api/register")
def register_start(req: RegisterRequest):
    clean_login = req.login.strip()
    first_name = clean_text(req.firstName)
    last_name = clean_text(req.lastName)
    full_name = clean_text(req.fullName)

    if not req.consent:
        raise HTTPException(400, "Foydalanish va oylik to'lov shartlariga rozilik bering")
    if not clean_login or not req.password:
        raise HTTPException(400, "Login va parol majburiy")
    if not ((first_name and last_name) or full_name):
        raise HTTPException(400, "Ism va familiya majburiy")

    phone = normalize_uz_phone(req.phone)
    if not phone:
        raise HTTPException(400, "O'quvchining telefon raqami noto'g'ri (+998 90 123 45 67)")
    mother_phone = normalize_uz_phone(req.motherPhone)
    if not mother_phone:
        raise HTTPException(400, "Onaning telefon raqami noto'g'ri")
    if phone == mother_phone:
        raise HTTPException(400, "O'quvchi va onaning telefon raqami bir xil bo'lishi mumkin emas")

    father_phone = ""
    if req.fatherPhone and req.fatherPhone.strip():
        father_phone = normalize_uz_phone(req.fatherPhone)
        if not father_phone:
            raise HTTPException(400, "Otaning telefon raqami noto'g'ri formatda")

    normalized_req = RegisterRequest(
        firstName=first_name,
        lastName=last_name,
        fullName=full_name or f"{first_name} {last_name}".strip(),
        gender=req.gender,
        login=clean_login,
        password=req.password,
        phone=phone,
        motherPhone=mother_phone,
        fatherPhone=father_phone,
        consent=req.consent,
    )

    _purge_tasks()
    task_id = uuid.uuid4().hex
    _task_ts[task_id] = time.time()
    tasks[task_id] = {"status": "processing", "step": "start", "message": "Boshlanmoqda...", "progress": 0}

    thread = threading.Thread(target=_run_register, args=(task_id, normalized_req))
    thread.daemon = True
    thread.start()
    return {"task_id": task_id}


@app.get("/api/register/status/{task_id}")
def register_status(task_id: str):
    if task_id not in tasks:
        raise HTTPException(404, "Task topilmadi")
    return tasks[task_id]


@app.post("/api/admin/student-creds/{student_id}")
def reveal_student_creds(
    student_id: str,
    body: CredRevealRequest,
    admin=Depends(require_firebase_admin),
):
    reason = clean_text(body.reason)
    if len(reason) < 5:
        raise HTTPException(400, "Sabab kamida 5 ta belgidan iborat bo'lishi kerak")

    try:
        creds = read_credentials(student_id)
    except KeyError:
        raise HTTPException(404, "Bu o'quvchi uchun eMaktab ma'lumotlari topilmadi")

    try:
        password = decrypt(creds["passwordEncrypted"])
    except Exception:
        raise HTTPException(500, "Parolni deshifrlashda xatolik")

    db().collection("admin_audit_log").add({
        "action": "reveal_emaktab_creds",
        "studentId": student_id,
        "adminUid": admin["uid"],
        "adminEmail": admin["email"],
        "reason": reason,
        "timestamp": datetime.now(timezone.utc),
    })
    return {"login": creds.get("login", ""), "password": password}


# ============================================================
# ROUTES — HIMOYALANGAN MINI APP TESTLAR
# ============================================================
@app.get("/api/quiz/topics")
def quiz_topics(student=Depends(require_telegram_student)):
    doc = db().collection("quiz_results").document(student["id"]).get()
    data = doc.to_dict() if doc.exists else {}
    best = data.get("bestByTopic") or {}
    return {
        "fullName": student.get("fullName", "O'quvchi"),
        "bestByTopic": best,
        "topics": [
            {
                "id": t["id"],
                "icon": t["icon"],
                "title": t["title"],
                "max_points": t["max_points"],
                "count": len(t["questions"]),
            }
            for t in QUIZ_TOPICS
        ],
    }


@app.post("/api/quiz/start")
def quiz_start(body: QuizStartRequest, student=Depends(require_telegram_student)):
    topic = TOPICS_BY_ID.get(body.topic_id)
    if not topic:
        raise HTTPException(404, "Fan topilmadi")

    client = db()
    sid = student["id"]
    now = datetime.now(timezone.utc)

    qres_doc = client.collection("quiz_results").document(sid).get()
    if qres_doc.exists:
        cooldown_ts = qres_doc.to_dict().get("cooldownUntil")
        if cooldown_ts and cooldown_ts > now:
            sec = int((cooldown_ts - now).total_seconds())
            raise HTTPException(
                429,
                f"Qoidabuzarlik sababli test vaqtincha bloklangan. {sec} soniyadan keyin urinib ko'ring.",
            )

    # Har safar savollar va variantlarni aralashtirish (AI / yodlab olishga qarshi)
    raw_questions = topic["questions"]
    q_order = list(range(len(raw_questions)))
    random.shuffle(q_order)

    client_questions = []
    answer_key = []

    for out_idx, orig_q_idx in enumerate(q_order):
        q_item = raw_questions[orig_q_idx]
        opt_indices = list(range(len(q_item["options"])))
        random.shuffle(opt_indices)

        shuffled_opts = [q_item["options"][i] for i in opt_indices]
        new_correct = opt_indices.index(q_item["correct"])

        client_questions.append({
            "index": out_idx,
            "q": q_item["q"],
            "options": shuffled_opts,
        })
        answer_key.append({
            "orig_q_idx": orig_q_idx,
            "correct": new_correct,
            "explain": q_item["explain"],
        })

    per_question_sec = 20
    max_seconds = len(client_questions) * per_question_sec + 15
    session_id = uuid.uuid4().hex

    client.collection("quiz_sessions").document(session_id).set({
        "studentId": sid,
        "tgId": student.get("tgId"),
        "fullName": student.get("fullName", ""),
        "topicId": topic["id"],
        "topicTitle": topic["title"],
        "maxPoints": topic["max_points"],
        "answerKey": answer_key,
        "status": "active",
        "startedAt": now,
        "maxSeconds": max_seconds,
    })

    return {
        "session_id": session_id,
        "topic_id": topic["id"],
        "topic_title": f"{topic['icon']} {topic['title']}",
        "per_question_sec": per_question_sec,
        "questions": client_questions,
    }


@app.post("/api/quiz/violation")
def quiz_violation(body: QuizViolationRequest, student=Depends(require_telegram_student)):
    client = db()
    sid = student["id"]
    now = datetime.now(timezone.utc)
    sref = client.collection("quiz_sessions").document(body.session_id)
    snap = sref.get()
    if snap.exists:
        sdata = snap.to_dict()
        if sdata.get("studentId") == sid and sdata.get("status") == "active":
            sref.set({
                "status": "violated",
                "violationReason": clean_text(body.reason)[:300],
                "endedAt": now,
            }, merge=True)

    # 3 daqiqalik cheklov + audit
    cooldown_until = now + timedelta(minutes=3)
    client.collection("quiz_results").document(sid).set(
        {"studentId": sid, "cooldownUntil": cooldown_until},
        merge=True,
    )
    client.collection("quiz_violations").add({
        "studentId": sid,
        "fullName": student.get("fullName", ""),
        "sessionId": body.session_id,
        "reason": clean_text(body.reason)[:300],
        "timestamp": now,
    })

    _send_tg_notify(
        student.get("tgId"),
        f"🚨 <b>Test nazorati buzildi!</b>\n\n"
        f"Sabab: {clean_text(body.reason)[:200]}\n"
        "Urinish bekor qilindi (0 ball). 3 daqiqadan keyin qayta urinib ko'rishingiz mumkin.",
        protect=True,
    )
    return {"status": "recorded"}


@app.post("/api/quiz/submit")
def quiz_submit(body: QuizSubmitRequest, student=Depends(require_telegram_student)):
    client = db()
    sid = student["id"]
    now = datetime.now(timezone.utc)
    sref = client.collection("quiz_sessions").document(body.session_id)
    snap = sref.get()
    if not snap.exists:
        raise HTTPException(404, "Test sessiyasi topilmadi")

    sdata = snap.to_dict()
    if sdata.get("studentId") != sid:
        raise HTTPException(403, "Ruxsat yo'q")
    if sdata.get("status") != "active":
        raise HTTPException(400, "Ushbu test urinishi allaqachon yakunlangan yoki bekor qilingan")

    started_at = sdata.get("startedAt")
    elapsed = (now - started_at).total_seconds() if started_at else 0
    if elapsed > float(sdata.get("maxSeconds") or 120):
        sref.set({"status": "expired", "endedAt": now}, merge=True)
        raise HTTPException(400, "Ajratilgan vaqt tugadi! Test bekor qilindi.")

    answer_key = sdata.get("answerKey") or []
    user_answers = body.answers or []
    correct_cnt = 0
    details = []

    for i, key in enumerate(answer_key):
        chosen = user_answers[i] if i < len(user_answers) else -1
        is_ok = chosen == key["correct"]
        if is_ok:
            correct_cnt += 1
        details.append({"is_correct": is_ok, "explain": key["explain"]})

    total_q = max(len(answer_key), 1)
    percent = round(correct_cnt / total_q * 100)
    points = round(correct_cnt / total_q * float(sdata.get("maxPoints") or 20), 1)

    sref.set({
        "status": "submitted",
        "correct": correct_cnt,
        "percent": percent,
        "points": points,
        "endedAt": now,
    }, merge=True)

    topic_id = sdata["topicId"]
    rref = client.collection("quiz_results").document(sid)
    rsnap = rref.get()
    existing = rsnap.to_dict() if rsnap.exists else {}
    best_map = dict(existing.get("bestByTopic") or {})
    prev = best_map.get(topic_id) or {}
    if points >= float(prev.get("points") or 0):
        best_map[topic_id] = {
            "percent": percent,
            "points": points,
            "correct": correct_cnt,
            "total": total_q,
            "mode": "miniapp",
            "updatedAt": now.isoformat(),
        }

    rref.set({
        "studentId": sid,
        "mode": "miniapp",
        "bestByTopic": best_map,
        "attemptsCount": int(existing.get("attemptsCount") or 0) + 1,
        "updatedAt": now,
    }, merge=True)

    _send_tg_notify(
        student.get("tgId"),
        f"🔒 <b>{sdata.get('topicTitle')} — Test natijasi</b>\n\n"
        f"✅ To'g'ri: <b>{correct_cnt}/{total_q}</b> ({percent}%)\n"
        f"💰 Ball: <b>+{points}</b>\n"
        "💡 Topshiriqlarni tekshirish uchun «🎯 Topshiriqlar» ni bosing.",
        protect=True,
    )

    return {
        "topic_title": sdata.get("topicTitle"),
        "correct": correct_cnt,
        "total": total_q,
        "percent": percent,
        "points": points,
        "details": details,
        "bestByTopic": best_map,
    }


@app.post("/api/sync-now", dependencies=[Depends(require_admin)])
def sync_now():
    thread = threading.Thread(target=sync_all_students, kwargs={"force": True})
    thread.daemon = True
    thread.start()
    return {"status": "started", "message": "Sync boshlandi. Log'ni kuzatib turing."}


@app.post("/api/cleanup-orphans", dependencies=[Depends(require_admin)])
def cleanup_orphans():
    client = db()
    students_snap = list(client.collection("students").stream())
    student_ids = {s.id for s in students_snap}

    deleted = 0
    w = BatchWriter(client)
    for coll_name in ("grades", "schedule", "subjects", "student_quests", "quiz_results"):
        for g in client.collection(coll_name).stream():
            sid = g.to_dict().get("studentId") or g.id
            if sid and sid not in student_ids:
                w.delete(g.reference)
                deleted += 1
    w.flush()
    return {"deleted": deleted}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host=os.getenv("HOST", "0.0.0.0"),
        port=int(os.getenv("PORT", "8000")),
    )

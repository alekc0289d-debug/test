"""eMaktab tekshirish API — FastAPI."""

import hmac
import json
import logging
import os
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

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
    allow_headers=["Content-Type", "X-Admin-Token", "Authorization"],
)

tasks = {}
_task_ts = {}
_TASK_TTL = 3600  # soniya
_register_slots = threading.BoundedSemaphore(2)


def require_admin(x_admin_token: str = Header(default="")):
    expected = settings.api_admin_token
    if not expected:
        raise HTTPException(503, "API_ADMIN_TOKEN sozlanmagan")
    if not hmac.compare_digest(x_admin_token.encode(), expected.encode()):
        raise HTTPException(401, "Ruxsat yo'q")


def require_firebase_admin(authorization: str = Header(default="")):
    """Brauzerdagi admin sessiyasini Firebase ID Token orqali xavfsiz tekshirish."""
    if not authorization.startswith("Bearer "):
        raise HTTPException(401, "Authorization Bearer token kerak")
    token = authorization.split(" ", 1)[1].strip()
    if not token:
        raise HTTPException(401, "Token bo'sh")

    client = db()
    try:
        decoded = fb_auth.verify_id_token(token)
    except Exception as e:
        log.warning("Firebase token tekshiruvi xato: %s", e)
        raise HTTPException(401, "Sessiya muddati tugagan yoki token noto'g'ri")

    uid = decoded.get("uid")
    if not uid:
        raise HTTPException(401, "UID topilmadi")

    user_doc = client.collection("users").document(uid).get()
    if not user_doc.exists or user_doc.to_dict().get("role") != "admin":
        raise HTTPException(403, "Faqat administrator uchun ruxsat")

    return {"uid": uid, "email": decoded.get("email", "")}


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
# RO'YXATDAN O'TISH (24/7 — tungi taqiqsiz)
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
            log.info("[%s] Login muvaffaqiyatli", task_id[:8])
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
            set_status(
                task_id,
                "error",
                "eMaktab login yoki parol xato",
                0,
                "error",
            )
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

        log.info(
            "[%s] Student: %s",
            task_id[:8],
            json.dumps(student, ensure_ascii=False),
        )
        log.info(
            "[%s] Grades: %s ta, Fanlar: %s, Jadval: %s",
            task_id[:8],
            len(grades),
            subjects_count,
            len(schedule),
        )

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

            log.info(
                "[%s] SAQLANDI: %s (%s) - %s baho, %s fan, %s dars",
                task_id[:8],
                student_id,
                full_name,
                len(grades),
                subjects_count,
                len(schedule),
            )

        except Exception as e:
            log.error("[%s] Firestore xato: %s", task_id[:8], e)
            set_status(
                task_id,
                "error",
                "Saqlashda xatolik yuz berdi.",
                0,
                "error",
            )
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
# AUTO-SYNC — har soatda
# ============================================================
def sync_all_students(force: bool = False):
    if not force and is_quiet_hours():
        log.info(
            "AUTO-SYNC o'tkazib yuborildi — tungi tanaffus (%02d:00-%02d:00)",
            settings.quiet_start_hour,
            settings.quiet_end_hour,
        )
        return

    log.info("=" * 60)
    log.info("AUTO-SYNC boshlandi")
    log.info("=" * 60)

    try:
        client = db()
        students_snap = list(client.collection("students").stream())

        if not students_snap:
            log.info("O'quvchilar yo'q")
            return

        log.info("%s ta o'quvchi topildi", len(students_snap))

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
                    log.info("[%s] Cookie tugagan, login...", sid[:12])
                    plain_pwd = decrypt(creds["passwordEncrypted"])
                    lr = login(creds["login"], plain_pwd)
                    cookies = lr.cookies
                    method = "login"
                    result = fetch_data(cookies)
                    save_credentials(sid, creds["login"], plain_pwd, cookies)

                new_count = save_sync(sid, result, method)
                subjects = result.get("subjects", [])

                log.info(
                    "[%s] OK: %s yangi baho, %s fan, %s dars",
                    sid[:12],
                    new_count,
                    len(subjects),
                    len(result.get("schedule", [])),
                )
            except CaptchaRequired as ce:
                log.warning("[%s] CAPTCHA kerak", sid[:12])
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
scheduler.add_job(
    sync_all_students,
    "cron",
    hour="*",
    minute=0,
    id="hourly_sync",
    max_instances=1,
    coalesce=True,
)
scheduler.add_job(
    _process_captcha_answers,
    "interval",
    minutes=3,
    id="captcha_answers",
    max_instances=1,
    coalesce=True,
)


# ============================================================
# ROUTES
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
    tasks[task_id] = {
        "status": "processing",
        "step": "start",
        "message": "Boshlanmoqda...",
        "progress": 0,
    }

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
    """
    Admin panelda o'quvchining eMaktab login-parolini favqulodda ko'rish.
    Har bir so'rov Firebase ID Token bilan tekshiriladi va audit-logga yoziladi.
    """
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
    log.warning(
        "AUDIT: Admin %s (%s) o'quvchi %s parolini ko'rdi. Sabab: %s",
        admin["email"],
        admin["uid"],
        student_id,
        reason,
    )

    return {
        "login": creds.get("login", ""),
        "password": password,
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

    log.info("Cleanup: %s ta orphan o'chirildi", deleted)
    return {"deleted": deleted}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host=os.getenv("HOST", "0.0.0.0"),
        port=int(os.getenv("PORT", "8000")),
    )

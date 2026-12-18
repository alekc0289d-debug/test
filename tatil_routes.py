"""Qishki Ta'til o'yinlari API — guruhga spam qilmasdan shaxsiy rekord va sovg'alar."""

import hashlib
import hmac
import json
import os
import random
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel

from config import settings
from firebase_client import db

router = APIRouter(prefix="/api/tatil", tags=["tatil"])
TASHKENT_TZ = timezone(timedelta(hours=5))

WORDS_BANK = [
    {"id": "w1", "word": "ALGEBRA", "hint": "Matematika bo'limi (tenglamalar fani)"},
    {"id": "w2", "word": "FIZIKA", "hint": "Tabiat qonunlari va tok kuchi fani"},
    {"id": "w3", "word": "QORBOBO", "hint": "Qishki bayram qahramoni"},
    {"id": "w4", "word": "TARIX", "hint": "O'tmish va buyuk ajdodlar haqidagi fan"},
    {"id": "w5", "word": "KOMPYUTER", "hint": "Informatika darsidagi asosiy qurilma"},
    {"id": "w6", "word": "GEOMETRIYA", "hint": "Uchburchak va doiralar haqidagi fan"},
    {"id": "w7", "word": "SAMARQAND", "hint": "Mirzo Ulug'bek rasadxonasi joylashgan shahar"},
    {"id": "w8", "word": "KITOB", "hint": "Bilim manbai"},
    {"id": "w9", "word": "CHANA", "hint": "Qorda uchiladigan qishki vosita"},
    {"id": "w10", "word": "PYTHON", "hint": "Mashhur dasturlash tili"},
    {"id": "w11", "word": "ATLAS", "hint": "Geografiya xaritalar to'plami"},
    {"id": "w12", "word": "YULDUZ", "hint": "Tungi osmonda porlaydi"},
]

RIDDLES_BANK = [
    {"id": "r1", "q": "Qishda oq ko'ylak kiyadi, bahorda yig'lab eriydi. U nima?", "options": ["Qor", "Bulut", "Shamol", "Tosh"], "correct": 0},
    {"id": "r2", "q": "O'zi suvda yashaydi, lekin suv tegsa erib ketadi. Nima?", "options": ["Baliq", "Muz", "Qayiq", "Qum"], "correct": 1},
    {"id": "r3", "q": "1 kg paxta og'irmi yoki 1 kg temirmi?", "options": ["Temir", "Paxta", "Ikkalasi teng", "Bilmayman"], "correct": 2},
    {"id": "r4", "q": "Soat 12:00 da yomg'ir yog'sa, 72 soatdan keyin quyosh chiqishi mumkinmi?", "options": ["Ha, kunduzi bo'ladi", "Yo'q, tun bo'ladi", "Ertalab bo'ladi", "Peshin bo'ladi"], "correct": 1},
    {"id": "r5", "q": "Qaysi oyda 28 kun bor?", "options": ["Faqat fevralda", "Hech birida", "Hamma oyda", "Dekabrda"], "correct": 2},
    {"id": "r6", "q": "Yuguradi — oyog'i yo'q, uvlaydi — og'zi yo'q. Nima?", "options": ["Daryo", "Qishki shamol", "Mashina", "Qush"], "correct": 1},
    {"id": "r7", "q": "3 ta sham yonib turgan edi. 1 tasini o'chirib qo'yishdi. Nechta sham qoldi?", "options": ["3 ta", "2 ta", "1 ta", "0 ta"], "correct": 2},
    {"id": "r8", "q": "Qo'lsiz, oyoqsiz derazaga rasm chizadi. U nima?", "options": ["Yomg'ir", "Ayoz (Sovuq)", "Quyosh", "Barg"], "correct": 1},
]

WINTER_WISHES = [
    "❄️ Ajoyib! Ta'tilingiz maroqli va bilimga boy o'tsin!",
    "☃️ Zo'r! Har kuni bitta yangi narsa o'rganish — g'alaba kaliti!",
    "🔥 Barakalla! Yangi chorakka kuchli tayyor bo'lib qaytasiz!",
    "🌟 A'lo kayfiyat va qishki omad hamrohingiz bo'lsin!",
]


def _require_student_or_admin(x_telegram_init_data: str = Header(default="")):
    if not settings.bot_token:
        raise HTTPException(503, "BOT_TOKEN sozlanmagan")
    if not x_telegram_init_data:
        raise HTTPException(401, "initData kerak")
    try:
        pairs = dict(parse_qsl(x_telegram_init_data, strict_parsing=True))
    except Exception:
        raise HTTPException(401, "initData noto'g'ri")
    received_hash = pairs.pop("hash", "")
    if not received_hash or time.time() - int(pairs.get("auth_date") or 0) > 86400:
        raise HTTPException(401, "Sessiya eskirgan")

    dcs = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", settings.bot_token.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest(), received_hash):
        raise HTTPException(401, "Imzo noto'g'ri")

    tg_user = json.loads(pairs.get("user") or "{}")
    tg_id = int(tg_user["id"])

    client = db()
    snap = list(client.collection("students").where("tgId", "==", tg_id).limit(1).stream(timeout=15))
    if snap:
        st = snap[0].to_dict()
        st["id"] = snap[0].id
        return st

    # Admin test uchun ruxsat
    ids_env = os.getenv("ADMIN_TELEGRAM_IDS", "")
    if str(tg_id) in {x.strip() for x in ids_env.split(",") if x.strip()}:
        return {"id": f"admin_{tg_id}", "fullName": tg_user.get("first_name") or "Admin", "classId": settings.class_id}

    raise HTTPException(403, "Botda ro'yxatdan o'tgan o'quvchilar uchun (/start)")


class TatilScoreReq(BaseModel):
    game: str  # math | word | riddle
    score: int = 0
    item_id: str = ""
    answer: int = -1


@router.get("/state")
def tatil_state(student=Depends(_require_student_or_admin)):
    client = db()
    sid = student["id"]
    class_id = student.get("classId") or settings.class_id
    today_str = datetime.now(TASHKENT_TZ).strftime("%Y-%m-%d")

    doc = client.collection("tatil_stats").document(sid).get(timeout=10)
    data = doc.to_dict() if doc.exists else {}

    lb_docs = list(client.collection("tatil_stats").where("classId", "==", class_id).stream(timeout=15))
    leaderboard = [
        {
            "id": d.id,
            "name": (d.to_dict() or {}).get("fullName", "O'quvchi"),
            "points": int((d.to_dict() or {}).get("totalPoints") or 0),
            "streak": int((d.to_dict() or {}).get("streak") or 0),
            "bestMath": int((d.to_dict() or {}).get("bestMath") or 0),
        }
        for d in lb_docs
    ]
    leaderboard.sort(key=lambda x: (-x["points"], -x["streak"], -x["bestMath"]))

    return {
        "fullName": student.get("fullName", "O'quvchi"),
        "totalPoints": int(data.get("totalPoints") or 0),
        "streak": int(data.get("streak") or 0),
        "bestMath": int(data.get("bestMath") or 0),
        "todayClaimed": data.get("lastDailyDate") == today_str,
        "solvedWords": data.get("solvedWords") or [],
        "solvedRiddles": data.get("solvedRiddles") or [],
        "words": WORDS_BANK,
        "riddles": [
            {"id": r["id"], "q": r["q"], "options": r["options"]}
            for r in RIDDLES_BANK
        ],
        "leaderboard": leaderboard[:15],
    }


@router.post("/daily-box")
def tatil_daily_box(student=Depends(_require_student_or_admin)):
    client = db()
    sid = student["id"]
    now_tz = datetime.now(TASHKENT_TZ)
    today_str = now_tz.strftime("%Y-%m-%d")
    yesterday_str = (now_tz - timedelta(days=1)).strftime("%Y-%m-%d")

    ref = client.collection("tatil_stats").document(sid)
    snap = ref.get(timeout=10)
    data = snap.to_dict() if snap.exists else {}

    if data.get("lastDailyDate") == today_str:
        raise HTTPException(400, "Bugungi muzli sovg'ani allaqachon ochgansiz! Ertaga keling.")

    prev_streak = int(data.get("streak") or 0)
    new_streak = (prev_streak + 1) if data.get("lastDailyDate") == yesterday_str else 1
    base_pts = random.choice([10, 15, 20, 25])
    bonus = min(10, (new_streak - 1) * 2)
    gained = base_pts + bonus

    new_total = int(data.get("totalPoints") or 0) + gained
    ref.set({
        "studentId": sid,
        "fullName": student.get("fullName", "O'quvchi"),
        "classId": student.get("classId") or settings.class_id,
        "totalPoints": new_total,
        "streak": new_streak,
        "lastDailyDate": today_str,
        "updatedAt": datetime.now(timezone.utc),
    }, merge=True)

    return {
        "gained": gained,
        "streak": new_streak,
        "totalPoints": new_total,
        "wish": random.choice(WINTER_WISHES),
    }


@router.post("/score")
def tatil_score(body: TatilScoreReq, student=Depends(_require_student_or_admin)):
    client = db()
    sid = student["id"]
    ref = client.collection("tatil_stats").document(sid)
    snap = ref.get(timeout=10)
    data = snap.to_dict() if snap.exists else {}
    total_pts = int(data.get("totalPoints") or 0)
    gained = 0
    correct = True
    message = ""

    if body.game == "math":
        sc = max(0, min(500, int(body.score)))
        best = int(data.get("bestMath") or 0)
        gained = min(25, max(1, sc // 10)) if sc > 0 else 0
        total_pts += gained
        ref.set({
            "studentId": sid,
            "fullName": student.get("fullName", "O'quvchi"),
            "classId": student.get("classId") or settings.class_id,
            "bestMath": max(best, sc),
            "totalPoints": total_pts,
            "updatedAt": datetime.now(timezone.utc),
        }, merge=True)
        message = f"🔢 Natija: {sc} ochko (+{gained} Ta'til balli)!"

    elif body.game == "word":
        solved = list(data.get("solvedWords") or [])
        if body.item_id not in solved:
            solved.append(body.item_id)
            gained = 10
            total_pts += gained
            ref.set({
                "studentId": sid,
                "fullName": student.get("fullName", "O'quvchi"),
                "classId": student.get("classId") or settings.class_id,
                "solvedWords": solved,
                "totalPoints": total_pts,
                "updatedAt": datetime.now(timezone.utc),
            }, merge=True)
            message = "🔤 To'g'ri topdingiz! +10 Ta'til balli"
        else:
            message = "Bu so'z avval topilgan ✅"

    elif body.game == "riddle":
        r_item = next((r for r in RIDDLES_BANK if r["id"] == body.item_id), None)
        if not r_item:
            raise HTTPException(404, "Topishmoq topilmadi")
        correct = body.answer == r_item["correct"]
        solved = list(data.get("solvedRiddles") or [])
        if correct and body.item_id not in solved:
            solved.append(body.item_id)
            gained = 15
            total_pts += gained
            ref.set({
                "studentId": sid,
                "fullName": student.get("fullName", "O'quvchi"),
                "classId": student.get("classId") or settings.class_id,
                "solvedRiddles": solved,
                "totalPoints": total_pts,
                "updatedAt": datetime.now(timezone.utc),
            }, merge=True)
            message = "🧩 Zo'r! To'g'ri javob (+15 Ta'til balli)!"
        elif correct:
            message = "✅ To'g'ri javob!"
        else:
            message = "❌ Noto'g'ri, yana urinib ko'ring!"

    return {"correct": correct, "gained": gained, "totalPoints": total_pts, "message": message}

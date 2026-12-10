"""Har kuni AI (Groq) orqali yangi test savollari yaratish va takrorlanmas tanlash."""

import hashlib
import json
import logging
import os
import random
import re
import threading
from datetime import datetime, timedelta, timezone

import requests

from firebase_client import db
from quiz_bank import ALL_VIKTORINA_QUESTIONS, QUIZ_TOPICS, TOPICS_BY_ID

log = logging.getLogger("daily_quiz")

TASHKENT_TZ = timezone(timedelta(hours=5))
_GEN_LOCK = threading.Lock()


def _q_hash(q_text: str) -> str:
    return hashlib.sha1(q_text.strip().lower().encode()).hexdigest()[:12]


def _extract_json(text: str):
    cleaned = text.strip()
    m = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned)
    if m:
        cleaned = m.group(1).strip()
    return json.loads(cleaned)


def _validate_questions(raw_list) -> list[dict]:
    if isinstance(raw_list, dict):
        raw_list = raw_list.get("questions") or []
    if not isinstance(raw_list, list):
        return []

    valid = []
    seen_q = set()
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        q = str(item.get("q") or "").strip()
        opts = item.get("options")
        correct = item.get("correct")
        explain = str(item.get("explain") or "").strip()

        if not q or len(q) < 8 or q.lower() in seen_q:
            continue
        if not isinstance(opts, list) or len(opts) != 4:
            continue
        opts = [str(o).strip() for o in opts]
        if any(not o for o in opts) or len(set(opts)) < 4:
            continue
        if not isinstance(correct, int) or isinstance(correct, bool) or not (0 <= correct <= 3):
            continue
        if not explain:
            explain = f"To'g'ri javob: {opts[correct]}"

        seen_q.add(q.lower())
        valid.append({
            "q": q,
            "options": opts,
            "correct": correct,
            "explain": explain,
        })
    return valid


def _generate_via_groq(topic_title: str, count: int = 15) -> list[dict]:
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        return []

    model = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
    lang_note = (
        "Savollar ingliz tili grammatikasi/leksikasi bo'yicha ingliz tilida, izoh (explain) o'zbek tilida bo'lsin."
        if "ingliz" in topic_title.lower()
        else "Barcha savollar, variantlar va izohlar sof o'zbek tilida (lotin yozuvida) bo'lsin."
    )

    prompt = (
        f"Maktabning 9-sinf o'quvchilari uchun «{topic_title}» fanidan {count} ta yangi, "
        f"ilmiy jihatdan 100% to'g'ri test savoli tuz.\n{lang_note}\n"
        "Javobni FAQAT toza JSON massivi ko'rinishida ber, boshqa matn yozma:\n"
        '[{"q": "Savol matni?", "options": ["A", "B", "C", "D"], "correct": 0, "explain": "Qisqa tushuntirish"}]'
    )

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": "Sen 9-sinf darsliklari bo'yicha professional test tuzuvchisan. Faqat valid JSON qaytar."},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.8,
        "max_tokens": 3500,
    }
    if "gpt-oss" in model:
        payload["reasoning_effort"] = "low"

    try:
        resp = requests.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json=payload,
            timeout=35,
        )
        if resp.status_code != 200:
            log.warning("Groq test gen status %s: %s", resp.status_code, resp.text[:200])
            return []
        content = resp.json()["choices"][0]["message"]["content"]
        return _validate_questions(_extract_json(content))
    except Exception as e:
        log.warning("Groq test gen xato (%s): %s", topic_title, e)
        return []


def get_daily_pool_for_topic(topic_id: str) -> list[dict]:
    """Shu kunning AI savollari + asosiy baza savollarini birlashtirib qaytaradi."""
    topic = TOPICS_BY_ID.get(topic_id)
    if not topic:
        return []

    base_questions = list(topic["questions"])
    today_str = datetime.now(TASHKENT_TZ).strftime("%Y-%m-%d")
    doc_id = f"{today_str}_{topic_id}"
    client = db()

    ai_questions = []
    try:
        ref = client.collection("daily_ai_bank").document(doc_id)
        snap = ref.get()
        if snap.exists:
            ai_questions = snap.to_dict().get("questions") or []
        elif os.getenv("GROQ_API_KEY", "").strip():
            with _GEN_LOCK:
                snap = ref.get()
                if snap.exists:
                    ai_questions = snap.to_dict().get("questions") or []
                else:
                    ai_questions = _generate_via_groq(topic["title"], count=15)
                    if ai_questions:
                        ref.set({
                            "date": today_str,
                            "topicId": topic_id,
                            "questions": ai_questions,
                            "createdAt": datetime.now(timezone.utc),
                        })
    except Exception as e:
        log.warning("daily_ai_bank xato (%s): %s", doc_id, e)

    merged = []
    seen = set()
    for q in ai_questions + base_questions:
        h = _q_hash(q["q"])
        if h not in seen:
            seen.add(h)
            merged.append({**q, "qhash": h})
    return merged


def pick_questions_for_student(student_id: str, topic_id: str, count: int = 20) -> list[dict]:
    """O'quvchi ilgari ko'rmagan savollarni birinchi o'rinda tanlaydi."""
    pool = get_daily_pool_for_topic(topic_id)
    if not pool:
        return []

    client = db()
    seen_hashes = set()
    try:
        doc = client.collection("quiz_results").document(student_id).get()
        if doc.exists:
            seen_map = (doc.to_dict() or {}).get("seenByTopic") or {}
            seen_hashes = set(seen_map.get(topic_id) or [])
    except Exception:
        pass

    unseen = [q for q in pool if q["qhash"] not in seen_hashes]
    seen_old = [q for q in pool if q["qhash"] in seen_hashes]
    random.shuffle(unseen)
    random.shuffle(seen_old)

    chosen = (unseen + seen_old)[:count]
    random.shuffle(chosen)

    new_seen = list(seen_hashes | {q["qhash"] for q in chosen})
    if len(new_seen) >= len(pool):
        new_seen = [q["qhash"] for q in chosen]

    try:
        client.collection("quiz_results").document(student_id).set(
            {"seenByTopic": {topic_id: new_seen[-100:]}},
            merge=True,
        )
    except Exception:
        pass

    return chosen


def get_daily_viktorina_pool(count: int = 20) -> list[dict]:
    """Viktorina Arena uchun bugungi AI savollar + baza savollaridan aralash tanlaydi."""
    pool = []
    for t in QUIZ_TOPICS:
        for q in get_daily_pool_for_topic(t["id"]):
            pool.append({
                "subject": f"{t['icon']} {t['title']}",
                "q": q["q"],
                "options": q["options"],
                "correct": q["correct"],
                "explain": q["explain"],
            })
    if not pool:
        pool = list(ALL_VIKTORINA_QUESTIONS)
    return random.sample(pool, min(count, len(pool)))

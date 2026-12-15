"""Qishki Mafia API yo'llari — ro'yxatdan o'tish majburiy emas."""

import hashlib
import hmac
import json
import logging
import os
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import parse_qsl

import requests
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel

from config import settings
from firebase_client import db
from mafia_engine import (
    MAFIA_AVATARS,
    MAFIA_LOCK,
    ROLE_INFO,
    _check_winner,
    _make_player,
    _promote_don_if_needed,
    _save_room,
    _start_next_night,
    add_bots_to_room,
    create_room,
    find_group_room,
    get_room,
    remove_bots_from_room,
    remove_player_from_room,
    sanitize_state_for_user,
    start_game,
    tick_room,
    touch_player,
)
from validators import clean_text

log = logging.getLogger("mafia_api")
router = APIRouter(prefix="/api/mafia", tags=["mafia"])

_BOT_USERNAME_CACHE: str = ""
_REACT_COOLDOWN: dict[str, float] = {}


def _get_bot_username() -> str:
    global _BOT_USERNAME_CACHE
    if _BOT_USERNAME_CACHE:
        return _BOT_USERNAME_CACHE
    env_un = os.getenv("BOT_USERNAME", "").strip().lstrip("@")
    if env_un:
        _BOT_USERNAME_CACHE = env_un
        return _BOT_USERNAME_CACHE
    if settings.bot_token:
        try:
            r = requests.get(f"https://api.telegram.org/bot{settings.bot_token}/getMe", timeout=5)
            if r.status_code == 200:
                _BOT_USERNAME_CACHE = r.json().get("result", {}).get("username", "")
        except Exception:
            pass
    return _BOT_USERNAME_CACHE


def require_telegram_any_user(x_telegram_init_data: str = Header(default="")):
    if not settings.bot_token:
        raise HTTPException(503, "BOT_TOKEN serverda sozlanmagan")
    if not x_telegram_init_data:
        raise HTTPException(401, "Telegram orqali oching (initData kerak)")
    try:
        pairs = dict(parse_qsl(x_telegram_init_data, strict_parsing=True))
    except Exception:
        raise HTTPException(401, "initData formati noto'g'ri")
    received_hash = pairs.pop("hash", "")
    if not received_hash:
        raise HTTPException(401, "initData hash yo'q")
    if time.time() - int(pairs.get("auth_date") or 0) > 86400:
        raise HTTPException(401, "Sessiya eskirgan, botdan qayta oching")
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", settings.bot_token.encode(), hashlib.sha256).digest()
    computed_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(computed_hash, received_hash):
        raise HTTPException(401, "Telegram imzosi noto'g'ri")
    try:
        tg_user = json.loads(pairs.get("user") or "{}")
        tg_id = int(tg_user["id"])
    except Exception:
        raise HTTPException(401, "Foydalanuvchi aniqlanmadi")

    tg_name = " ".join(
        p for p in (tg_user.get("first_name"), tg_user.get("last_name")) if p
    ).strip() or tg_user.get("username") or f"O'yinchi_{str(tg_id)[-4:]}"

    display_name = tg_name
    try:
        snap = list(db().collection("students").where("tgId", "==", tg_id).limit(1).stream(timeout=8))
        if snap:
            display_name = (snap[0].to_dict() or {}).get("fullName") or tg_name
    except Exception:
        pass
    return {"id": str(tg_id), "tgId": tg_id, "name": clean_text(display_name)[:28]}


def _check_not_class_group(group_chat_id: str):
    if not group_chat_id:
        return
    try:
        cfg = db().collection("settings").document("general").get(timeout=8)
        if cfg.exists:
            class_gid = str((cfg.to_dict() or {}).get("classGroupId") or "").strip()
            if class_gid and str(group_chat_id).strip() == class_gid:
                raise HTTPException(
                    403,
                    "Mafia o'yini rasmiy sinf guruhida taqiqlangan! Boshqa guruhda yoki shaxsiy xonada o'ynang.",
                )
    except HTTPException:
        raise
    except Exception:
        pass


def _maybe_report_group_end(room_id: str, rdata: dict):
    gid = rdata.get("groupChatId")
    if rdata.get("status") != "finished" or not gid or rdata.get("groupReported"):
        return
    rdata["groupReported"] = True
    _save_room(room_id, rdata)

    winner_map = {
        "town": "🔵 Tinch aholi g'alaba qozondi!",
        "mafia": "🔴 Mafiya shaharchani egalladi!",
        "maniak": "🟣 Qishki Maniak yolg'iz g'olib chiqdi!",
    }
    players = list((rdata.get("players") or {}).values())
    players.sort(key=lambda p: (-int(p.get("mvpVotes") or 0), not bool(p.get("alive"))))
    lines = [
        f"🎭 <b>Qishki Mafia ({room_id}) yakunlandi!</b>",
        f"🏆 <b>{winner_map.get(rdata.get('winner'), 'O‘yin tugadi')}</b>\n",
    ]
    for p in players:
        rtitle = ROLE_INFO.get(p.get("role", ""), {}).get("title", p.get("role", ""))
        st_icon = "✨" if p.get("alive") else "💀"
        mvp_str = f" · ⭐️ {p['mvpVotes']}" if p.get("mvpVotes") else ""
        lines.append(f"{st_icon} {p.get('avatar')} <b>{p.get('name')}</b> — {rtitle}{mvp_str}")

    if settings.bot_token:
        try:
            requests.post(
                f"https://api.telegram.org/bot{settings.bot_token}/sendMessage",
                json={"chat_id": int(gid), "text": "\n".join(lines), "parse_mode": "HTML"},
                timeout=6,
            )
        except Exception as e:
            log.warning("Mafia natijasi guruhga yuborilmadi: %s", e)


class MafiaCreateReq(BaseModel):
    name: str = ""
    avatar: str = "🐺"
    group_chat_id: str = ""


class MafiaJoinReq(BaseModel):
    room_id: str = ""
    group_chat_id: str = ""
    name: str = ""
    avatar: str = ""
    ready: bool | None = None


class MafiaSettingsReq(BaseModel):
    room_id: str
    nightSec: int = 35
    discussSec: int = 45
    voteSec: int = 25
    clues: bool = True
    events: bool = True


class MafiaNightActionReq(BaseModel):
    room_id: str
    kind: str = "action"
    target: str = ""
    targets: list[str] = []


class MafiaChatReq(BaseModel):
    room_id: str
    channel: str = "public"
    text: str


class MafiaReactReq(BaseModel):
    room_id: str
    emoji: str
    label: str = ""


class MafiaTargetReq(BaseModel):
    room_id: str
    target: str = ""


class MafiaLynchReq(BaseModel):
    room_id: str
    choice: str


class MafiaRoomReq(BaseModel):
    room_id: str


@router.post("/create")
def mafia_create(body: MafiaCreateReq, user=Depends(require_telegram_any_user)):
    _check_not_class_group(body.group_chat_id)
    nick = clean_text(body.name) or user["name"]
    avatar = body.avatar if body.avatar in MAFIA_AVATARS else "🐺"

    with MAFIA_LOCK:
        if body.group_chat_id:
            existing_id, existing_data = find_group_room(body.group_chat_id)
            if existing_id:
                touch_player(existing_id, user["id"])
                players = existing_data["players"]
                if user["id"] not in players and existing_data.get("status") == "lobby":
                    players[user["id"]] = _make_player(user["id"], nick, avatar, is_host=len(players) == 0)
                    _save_room(existing_id, existing_data)
                return {"roomId": existing_id}

        rid, _ = create_room(user["id"], nick, avatar, body.group_chat_id)
        return {"roomId": rid}


@router.post("/join")
def mafia_join(body: MafiaJoinReq, user=Depends(require_telegram_any_user)):
    _check_not_class_group(body.group_chat_id)
    nick = clean_text(body.name) or user["name"]

    with MAFIA_LOCK:
        rid = body.room_id.strip().upper()
        rdata = get_room(rid) if rid else None

        if not rdata and body.group_chat_id:
            found_id, found_data = find_group_room(body.group_chat_id)
            if found_id:
                rid, rdata = found_id, found_data
            else:
                rid, rdata = create_room(user["id"], nick, body.avatar or "🐺", body.group_chat_id)
                return {"roomId": rid}

        if not rdata or rdata.get("status") == "closed":
            raise HTTPException(404, "Bunday faol Mafia xonasi topilmadi")

        uid = user["id"]
        touch_player(rid, uid)
        rdata = tick_room(rid, rdata)
        if rdata.get("status") == "closed":
            rid, _ = create_room(uid, nick, body.avatar or "🐺", body.group_chat_id)
            return {"roomId": rid}

        players = rdata["players"]
        if uid in players:
            if body.name.strip():
                players[uid]["name"] = nick[:24]
            if body.avatar in MAFIA_AVATARS:
                players[uid]["avatar"] = body.avatar
            if body.ready is not None and rdata.get("status") == "lobby":
                players[uid]["ready"] = bool(body.ready)
        else:
            if rdata.get("status") != "lobby":
                raise HTTPException(400, "O'yin allaqachon boshlangan, keyingisini kuting")
            if len(players) >= 16:
                raise HTTPException(400, "Xona to'lgan (maks. 16 o'yinchi)")
            players[uid] = _make_player(uid, nick, body.avatar or "🐺", is_host=len(players) == 0)
            if body.ready is not None:
                players[uid]["ready"] = bool(body.ready)
            if len(players) == 1:
                rdata["hostId"] = uid

        _save_room(rid, rdata)
        return {"roomId": rid}


@router.post("/leave")
def mafia_leave(body: MafiaRoomReq, user=Depends(require_telegram_any_user)):
    with MAFIA_LOCK:
        remove_player_from_room(body.room_id, user["id"])
    return {"status": "left"}


@router.post("/bots/fill")
def mafia_bots_fill(body: MafiaRoomReq, user=Depends(require_telegram_any_user)):
    with MAFIA_LOCK:
        try:
            rdata = add_bots_to_room(body.room_id, user["id"], target_count=6)
            return {"count": len(rdata["players"])}
        except KeyError as e:
            raise HTTPException(404, str(e))
        except PermissionError as e:
            raise HTTPException(403, str(e))
        except ValueError as e:
            raise HTTPException(400, str(e))


@router.post("/bots/clear")
def mafia_bots_clear(body: MafiaRoomReq, user=Depends(require_telegram_any_user)):
    with MAFIA_LOCK:
        try:
            rdata = remove_bots_from_room(body.room_id, user["id"])
            return {"count": len(rdata["players"])}
        except KeyError as e:
            raise HTTPException(404, str(e))
        except PermissionError as e:
            raise HTTPException(403, str(e))
        except ValueError as e:
            raise HTTPException(400, str(e))


@router.get("/state")
def mafia_state(room_id: str, user=Depends(require_telegram_any_user)):
    with MAFIA_LOCK:
        rid = room_id.strip().upper()
        rdata = get_room(rid)
        if not rdata or rdata.get("status") == "closed":
            raise HTTPException(404, "Xona yopilgan yoki topilmadi")
        if user["id"] in (rdata.get("players") or {}):
            touch_player(rid, user["id"])
        rdata = tick_room(rid, rdata)
        _maybe_report_group_end(rid, rdata)
        state = sanitize_state_for_user(rdata, user["id"])
        state["botUsername"] = _get_bot_username()
        return state


@router.post("/start")
def mafia_start(body: MafiaRoomReq, user=Depends(require_telegram_any_user)):
    try:
        rdata = start_game(body.room_id.strip().upper(), user["id"])
        return {"status": rdata["status"]}
    except KeyError as e:
        raise HTTPException(404, str(e))
    except PermissionError as e:
        raise HTTPException(403, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/settings")
def mafia_settings(body: MafiaSettingsReq, user=Depends(require_telegram_any_user)):
    with MAFIA_LOCK:
        rid = body.room_id.strip().upper()
        rdata = get_room(rid)
        if not rdata:
            raise HTTPException(404, "Xona topilmadi")
        if rdata.get("hostId") != user["id"]:
            raise HTTPException(403, "Faqat xona egasi sozlay oladi")
        if rdata.get("status") != "lobby":
            raise HTTPException(400, "Sozlamalarni faqat lobbyda o'zgartirish mumkin")
        rdata["settings"] = {
            "nightSec": max(20, min(90, body.nightSec)),
            "discussSec": max(20, min(120, body.discussSec)),
            "voteSec": max(15, min(60, body.voteSec)),
            "clues": body.clues,
            "events": body.events,
        }
        _save_room(rid, rdata)
        return {"status": "ok"}


@router.post("/night-action")
def mafia_night_action(body: MafiaNightActionReq, user=Depends(require_telegram_any_user)):
    with MAFIA_LOCK:
        rid = body.room_id.strip().upper()
        touch_player(rid, user["id"])
        rdata = get_room(rid)
        if not rdata:
            raise HTTPException(404, "Xona topilmadi")
        rdata = tick_room(rid, rdata)
        if rdata.get("status") != "night":
            raise HTTPException(400, "Hozir tun emas")
        uid = user["id"]
        me = rdata["players"].get(uid)
        if not me or not me.get("alive"):
            raise HTTPException(403, "Siz harakat qila olmaysiz")
        if me.get("role") not in ("don", "mafia", "komissar", "doktor", "saboteur", "lookout", "maniak"):
            raise HTTPException(400, "Sizning tungi rolingiz yo'q")

        rdata.setdefault("nightActions", {})[uid] = {
            "kind": body.kind,
            "target": body.target,
            "targets": body.targets[:2],
        }
        rdata = tick_room(rid, rdata)
        _save_room(rid, rdata)
        return {"status": rdata["status"]}


@router.post("/night-guess")
def mafia_night_guess(body: MafiaTargetReq, user=Depends(require_telegram_any_user)):
    with MAFIA_LOCK:
        rid = body.room_id.strip().upper()
        touch_player(rid, user["id"])
        rdata = get_room(rid)
        if not rdata or rdata.get("status") != "night":
            raise HTTPException(400, "Faqat tunda")
        if user["id"] not in rdata["players"]:
            raise HTTPException(403, "Xonada emassiz")
        rdata.setdefault("nightGuesses", {})[user["id"]] = body.target
        _save_room(rid, rdata)
        return {"status": "ok"}


@router.post("/react")
def mafia_react(body: MafiaReactReq, user=Depends(require_telegram_any_user)):
    uid = user["id"]
    now_ts = time.time()
    if now_ts - _REACT_COOLDOWN.get(uid, 0) < 0.8:
        raise HTTPException(429, "Biroz sekinroq")
    _REACT_COOLDOWN[uid] = now_ts

    emoji = (body.emoji or "").strip()[:8]
    if not emoji:
        raise HTTPException(400, "Emoji bo'sh")

    with MAFIA_LOCK:
        rid = body.room_id.strip().upper()
        touch_player(rid, uid)
        rdata = get_room(rid)
        if not rdata:
            raise HTTPException(404, "Xona topilmadi")
        me = rdata["players"].get(uid)
        if not me:
            raise HTTPException(403, "Xonada emassiz")

        rx = {
            "id": uuid.uuid4().hex[:10],
            "senderId": uid,
            "name": me["name"],
            "avatar": me["avatar"],
            "emoji": emoji,
            "label": clean_text(body.label)[:20],
        }
        rdata.setdefault("reactions", []).append(rx)
        rdata["reactions"] = rdata["reactions"][-15:]
        _save_room(rid, rdata)
        return {"reaction": rx}


@router.post("/chat")
def mafia_chat(body: MafiaChatReq, user=Depends(require_telegram_any_user)):
    txt = clean_text(body.text)[:240]
    if not txt:
        raise HTTPException(400, "Matn bo'sh")

    with MAFIA_LOCK:
        rid = body.room_id.strip().upper()
        uid = user["id"]
        touch_player(rid, uid)
        rdata = get_room(rid)
        if not rdata:
            raise HTTPException(404, "Xona topilmadi")
        me = rdata["players"].get(uid)
        if not me:
            raise HTTPException(403, "Xonada emassiz")

        st = rdata.get("status")
        ch = body.channel
        if ch == "mafia":
            if st != "night" or not me.get("alive") or me.get("role") not in ("don", "mafia"):
                raise HTTPException(403, "Mafiya chatiga ruxsat yo'q")
        elif ch == "ghost":
            if me.get("alive"):
                raise HTTPException(403, "Faqat arvohlar uchun")
        else:
            ch = "public"
            if not me.get("alive") and st != "finished":
                raise HTTPException(403, "O'lganlar umumiy chatga yoza olmaydi (Arvoh chatidan foydalaning)")
            if st == "night":
                raise HTTPException(400, "Tunda umumiy chat yopiq")

        rdata.setdefault("chat", []).append({
            "id": f"{int(time.time() * 1000)}_{uid[-4:]}",
            "senderId": uid,
            "name": me["name"],
            "avatar": me["avatar"],
            "channel": ch,
            "text": txt,
        })
        rdata["chat"] = rdata["chat"][-60:]
        _save_room(rid, rdata)
        return {"status": "ok"}


@router.post("/suspect")
def mafia_suspect(body: MafiaTargetReq, user=Depends(require_telegram_any_user)):
    with MAFIA_LOCK:
        rid = body.room_id.strip().upper()
        touch_player(rid, user["id"])
        rdata = get_room(rid)
        if not rdata or rdata.get("status") != "day_discuss":
            raise HTTPException(400, "Faqat muhokama paytida")
        me = rdata["players"].get(user["id"])
        if not me or not me.get("alive"):
            raise HTTPException(403, "Ruxsat yo'q")
        me["suspectTarget"] = body.target or None
        _save_room(rid, rdata)
        return {"status": "ok"}


@router.post("/skip-discuss")
def mafia_skip_discuss(body: MafiaRoomReq, user=Depends(require_telegram_any_user)):
    with MAFIA_LOCK:
        rid = body.room_id.strip().upper()
        rdata = get_room(rid)
        if not rdata or rdata.get("status") != "day_discuss":
            raise HTTPException(400, "Hozir muhokama emas")
        if rdata.get("hostId") != user["id"]:
            raise HTTPException(403, "Faqat xona egasi o'tkazib yubora oladi")
        rdata["phaseEndsAt"] = datetime.now(timezone.utc)
        rdata = tick_room(rid, rdata)
        return {"status": rdata["status"]}


@router.post("/vote")
def mafia_vote(body: MafiaTargetReq, user=Depends(require_telegram_any_user)):
    with MAFIA_LOCK:
        rid = body.room_id.strip().upper()
        touch_player(rid, user["id"])
        rdata = get_room(rid)
        if not rdata:
            raise HTTPException(404, "Xona topilmadi")
        rdata = tick_room(rid, rdata)
        if rdata.get("status") != "day_vote":
            raise HTTPException(400, "Ovoz berish vaqti emas")
        uid = user["id"]
        me = rdata["players"].get(uid)
        if not me or not me.get("alive"):
            raise HTTPException(403, "O'lganlar ovoz bera olmaydi")
        tgt = body.target or "skip"
        if tgt != "skip" and (tgt not in rdata["players"] or not rdata["players"][tgt].get("alive")):
            raise HTTPException(400, "Noto'g'ri nishon")
        rdata.setdefault("dayVotes", {})[uid] = tgt
        rdata = tick_room(rid, rdata)
        _save_room(rid, rdata)
        return {"status": rdata["status"]}


@router.post("/lynch-vote")
def mafia_lynch_vote(body: MafiaLynchReq, user=Depends(require_telegram_any_user)):
    with MAFIA_LOCK:
        rid = body.room_id.strip().upper()
        touch_player(rid, user["id"])
        rdata = get_room(rid)
        if not rdata:
            raise HTTPException(404, "Xona topilmadi")
        rdata = tick_room(rid, rdata)
        if rdata.get("status") != "lynch_confirm":
            raise HTTPException(400, "Hukm vaqti emas")
        uid = user["id"]
        me = rdata["players"].get(uid)
        if not me or not me.get("alive") or uid == rdata.get("lynchCandidate"):
            raise HTTPException(403, "Siz ovoz bera olmaysiz")
        rdata.setdefault("lynchVotes", {})[uid] = "yes" if body.choice == "yes" else "no"
        rdata = tick_room(rid, rdata)
        _maybe_report_group_end(rid, rdata)
        _save_room(rid, rdata)
        return {"status": rdata["status"]}


@router.post("/avenger-shot")
def mafia_avenger_shot(body: MafiaTargetReq, user=Depends(require_telegram_any_user)):
    with MAFIA_LOCK:
        rid = body.room_id.strip().upper()
        rdata = get_room(rid)
        if not rdata or rdata.get("status") != "avenger_shot":
            raise HTTPException(400, "Qasos olish vaqti emas")
        if rdata.get("avengerPending") != user["id"]:
            raise HTTPException(403, "Siz Qasoskor emassiz")
        players = rdata["players"]
        tgt = body.target
        if tgt in players and players[tgt].get("alive"):
            players[tgt]["alive"] = False
            _promote_don_if_needed(players)
            rdata.setdefault("clues", []).append(f"💣 Qasoskor o'zi bilan {players[tgt]['name']} ni olib ketdi!")

        rdata["avengerPending"] = None
        winner = _check_winner(players)
        if winner:
            rdata["status"] = "finished"
            rdata["winner"] = winner
            rdata["phaseEndsAt"] = None
        else:
            _start_next_night(rdata, datetime.now(timezone.utc))
        _maybe_report_group_end(rid, rdata)
        _save_room(rid, rdata)
        return {"status": rdata["status"]}


@router.post("/mvp")
def mafia_mvp(body: MafiaTargetReq, user=Depends(require_telegram_any_user)):
    with MAFIA_LOCK:
        rid = body.room_id.strip().upper()
        rdata = get_room(rid)
        if not rdata or rdata.get("status") != "finished":
            raise HTTPException(400, "O'yin hali tugamagan")
        uid = user["id"]
        players = rdata["players"]
        if uid not in players or body.target not in players or body.target == uid:
            raise HTTPException(400, "Noto'g'ri tanlov")
        prev = players[uid].get("mvpVote")
        if prev and prev in players:
            players[prev]["mvpVotes"] = max(0, int(players[prev].get("mvpVotes") or 0) - 1)
        players[uid]["mvpVote"] = body.target
        players[body.target]["mvpVotes"] = int(players[body.target].get("mvpVotes") or 0) + 1
        _save_room(rid, rdata)
        return {"status": "ok"}


@router.post("/restart")
def mafia_restart(body: MafiaRoomReq, user=Depends(require_telegram_any_user)):
    with MAFIA_LOCK:
        rid = body.room_id.strip().upper()
        touch_player(rid, user["id"])
        rdata = get_room(rid)
        if not rdata:
            raise HTTPException(404, "Xona topilmadi")
        if rdata.get("status") != "finished":
            raise HTTPException(400, "O'yin hali tugamagan")
        for p in rdata["players"].values():
            p["role"] = ""
            p["alive"] = True
            p["donShieldUsed"] = False
            p["bulletUsed"] = False
            p["lastSelfHealRound"] = -10
            p["suspectTarget"] = None
            p["mvpVote"] = None
            p["mvpVotes"] = 0
            p["ready"] = bool(p.get("isHost") or p.get("isBot"))
        rdata.update({
            "status": "lobby",
            "round": 0,
            "phaseEndsAt": None,
            "storyText": "🔄 Yangi raund! Tayyorgarlik ko'ring.",
            "nightActions": {},
            "nightGuesses": {},
            "dayVotes": {},
            "lynchCandidate": None,
            "lynchVotes": {},
            "avengerPending": None,
            "lastMorning": None,
            "clues": [],
            "chat": [],
            "reactions": [],
            "privateLogs": {},
            "botKnownMafia": {},
            "winner": None,
            "groupReported": False,
        })
        _save_room(rid, rdata)
        return {"status": "lobby"}

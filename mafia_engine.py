"""
Qishki Mafia: Sirli Shaharcha — O'yin dvigateli.

Xususiyatlari:
- Ro'yxatdan o'tmagan istalgan Telegram foydalanuvchi o'ynay oladi.
- Rollar: Don, Mafiya, Komissar (tekshiruv + 1 ta maxsus o'q), Doktor,
  Chalg'ituvchi, Qasoskor, Qishki Maniak, Tinch aholi.
- 'Muzli Iz' tonggi dalillar tizimi, Qishki hodisalar, Mafiya maxfiy chati,
  2 bosqichli Adolatli Sud, Arvohlar (o'lganlar) rejimi va MVP.
"""

import logging
import random
import threading
import time
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone

from firebase_client import db

log = logging.getLogger("mafia")

MAFIA_LOCK = threading.Lock()
_ROOM_CACHE: dict[str, tuple[dict, float]] = {}
_CACHE_TTL = 2.0

MAFIA_AVATARS = {"🐺", "🦊", "🦉", "🐻‍❄️", "🦅", "🐈‍⬛", "🦁", "🎭", "🎩", "🧙‍♂️"}

ROLE_INFO = {
    "don": {
        "title": "🎩 Don (Mafiya Boshlig'i)",
        "team": "mafia",
        "desc": "Mafiya sardori. Tunda nishonni tanlaysiz. Komissar ilk tekshiruvida sizni 'Tinch' deb ko'radi.",
    },
    "mafia": {
        "title": "🕶️ Mafiya",
        "team": "mafia",
        "desc": "Don bilan maxfiy tun chatida maslahatlashib, shaharchani qo'lga oling.",
    },
    "komissar": {
        "title": "🕵️ Komissar (Sherif)",
        "team": "town",
        "desc": "Har tunda 1 kishini tekshirasiz yoki o'yin davomida 1 marta maxsus o'q bilan otasiz.",
    },
    "doktor": {
        "title": "🩺 Doktor",
        "team": "town",
        "desc": "Har tunda 1 kishini (o'zingizni ketma-ket 2 marta emas) o'limdan saqlab qolasiz.",
    },
    "saboteur": {
        "title": "💃 Chalg'ituvchi",
        "team": "town",
        "desc": "Tunda 1 kishini chalg'itasiz — u o'sha tun o'z qobiliyatini ishlata olmaydi.",
    },
    "avenger": {
        "title": "💣 Qasoskor",
        "team": "town",
        "desc": "Agar kunduzi sudda osilsangiz, ketayotib 1 gumondorni o'zingiz bilan olib ketasiz!",
    },
    "maniak": {
        "title": "🎭 Qishki Maniak",
        "team": "maniak",
        "desc": "Yolg'iz ovchisiz! Har tunda alohida 1 kishini yo'q qilasiz. Oxirigacha yolg'iz qolsangiz — g'alaba!",
    },
    "town": {
        "title": "🧑‍🌾 Tinch aholi",
        "team": "town",
        "desc": "Dalillarni tahlil qiling, muhokama qiling va ovoz berishda mafiyani fosh eting!",
    },
}

WINTER_EVENTS = [
    {"id": "normal", "title": "❄️ Sokin qish tuni", "desc": "Maxsus hodisasiz oddiy tun."},
    {"id": "blizzard", "title": "🌨 Qor bo'roni", "desc": "Kunduzgi ovoz berishda kim kimga ovoz bergani yashirin bo'ladi!"},
    {"id": "full_moon", "title": "🌕 To'lin oy", "desc": "Doktor bu tun 1 ta qo'shimcha odamni ham davolay oladi (2 kishi)!"},
    {"id": "aurora", "title": "🌌 Shimoliy yog'du", "desc": "Komissar bu tun 2 kishini tekshira oladi!"},
]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _save_room(room_id: str, rdata: dict):
    rdata["updatedAt"] = _now()
    _ROOM_CACHE[room_id] = (rdata, time.time())
    db().collection("mafia_rooms").document(room_id).set(rdata)


def get_room(room_id: str) -> dict | None:
    rid = room_id.strip().upper()
    cached = _ROOM_CACHE.get(rid)
    if cached and time.time() - cached[1] < _CACHE_TTL:
        return dict(cached[0])
    doc = db().collection("mafia_rooms").document(rid).get(timeout=10)
    if not doc.exists:
        return None
    d = doc.to_dict()
    _ROOM_CACHE[rid] = (d, time.time())
    return d


def find_group_room(group_chat_id: str) -> tuple[str, dict] | tuple[None, None]:
    snap = list(
        db().collection("mafia_rooms")
        .where("groupChatId", "==", str(group_chat_id))
        .where("status", "in", ["lobby", "role_reveal", "night", "day_discuss", "day_vote", "lynch_confirm", "avenger_shot"])
        .limit(1)
        .stream(timeout=10)
    )
    if snap:
        d = snap[0].to_dict()
        _ROOM_CACHE[snap[0].id] = (d, time.time())
        return snap[0].id, d
    return None, None


def create_room(host_id: str, host_name: str, host_avatar: str, group_chat_id: str = "") -> tuple[str, dict]:
    now = _now()
    code = f"MF{random.randint(1000, 9999)}"
    while db().collection("mafia_rooms").document(code).get().exists:
        code = f"MF{random.randint(1000, 9999)}"

    avatar = host_avatar if host_avatar in MAFIA_AVATARS else "🐺"
    rdata = {
        "roomId": code,
        "groupChatId": str(group_chat_id or ""),
        "hostId": host_id,
        "status": "lobby",
        "round": 0,
        "phaseEndsAt": None,
        "settings": {"nightSec": 35, "discussSec": 45, "voteSec": 25, "clues": True, "events": True},
        "event": WINTER_EVENTS[0],
        "players": {
            host_id: {
                "id": host_id,
                "name": host_name[:28],
                "avatar": avatar,
                "role": "",
                "alive": True,
                "ready": True,
                "isHost": True,
                "donShieldUsed": False,
                "bulletUsed": False,
                "lastSelfHealRound": -10,
                "suspectTarget": None,
                "mvpVote": None,
                "mvpVotes": 0,
            }
        },
        "nightActions": {},
        "dayVotes": {},
        "lynchCandidate": None,
        "lynchVotes": {},
        "avengerPending": None,
        "lastMorning": None,
        "clues": [],
        "chat": [],
        "privateLogs": {},
        "winner": None,
        "groupReported": False,
        "createdAt": now,
        "updatedAt": now,
    }
    _save_room(code, rdata)
    return code, rdata


def _assign_roles(player_ids: list[str]) -> dict[str, str]:
    n = len(player_ids)
    shuffled = list(player_ids)
    random.shuffle(shuffled)

    if n <= 4:
        roles = ["don", "komissar", "doktor", "town"]
    elif n == 5:
        roles = ["don", "mafia", "komissar", "doktor", "town"]
    elif n == 6:
        roles = ["don", "mafia", "komissar", "doktor", "saboteur", "town"]
    elif n == 7:
        roles = ["don", "mafia", "komissar", "doktor", "saboteur", "avenger", "town"]
    else:
        roles = ["don", "mafia", "komissar", "doktor", "saboteur", "avenger", "maniak"]
        if n >= 10:
            roles.append("mafia")
        if n >= 13:
            roles.append("mafia")
        while len(roles) < n:
            roles.append("town")

    random.shuffle(roles)
    return dict(zip(shuffled, roles[:n]))


def _generate_clue(players: dict) -> str:
    killers = [
        p for p in players.values()
        if p.get("alive") and p.get("role") in ("don", "mafia", "maniak")
    ]
    if not killers:
        return ""
    k = random.choice(killers)
    name = (k.get("name") or "").strip()
    avatar = k.get("avatar") or "🐺"

    clues_pool = []
    animals = {"🐺", "🦊", "🦉", "🐻‍❄️", "🦅", "🐈‍⬛", "🦁"}
    if avatar in animals:
        clues_pool.append("🔎 Muzli Iz: Jinoyatchining personaji yovvoyi jonzotlardan biri!")
    else:
        clues_pool.append("🔎 Muzli Iz: Jinoyatchining personaji hayvon emas!")

    letters = [c for c in name if c.isalpha()]
    if letters:
        first_ch = letters[0].lower()
        vowels = set("aeiouo'аеёиоуыэюя")
        if first_ch in vowels:
            clues_pool.append("🔎 Muzli Iz: Jinoyatchi ismining bosh harfi unli tovushdan boshlanadi.")
        else:
            clues_pool.append("🔎 Muzli Iz: Jinoyatchi ismining bosh harfi undosh tovushdan boshlanadi.")
        parity = "juft" if len(letters) % 2 == 0 else "toq"
        clues_pool.append(f"🔎 Muzli Iz: Jinoyatchi ismidagi harflar soni {parity}!")

    return random.choice(clues_pool) if clues_pool else ""


def _check_winner(players: dict) -> str | None:
    alive = [p for p in players.values() if p.get("alive")]
    mafia_cnt = sum(1 for p in alive if p.get("role") in ("don", "mafia"))
    maniak_cnt = sum(1 for p in alive if p.get("role") == "maniak")
    town_cnt = len(alive) - mafia_cnt - maniak_cnt

    if mafia_cnt == 0 and maniak_cnt == 0:
        return "town"
    if maniak_cnt > 0 and len(alive) <= 2 and mafia_cnt == 0:
        return "maniak"
    if maniak_cnt > 0 and len(alive) == 1:
        return "maniak"
    if mafia_cnt >= (town_cnt + maniak_cnt) and maniak_cnt == 0:
        return "mafia"
    return None


def _promote_don_if_needed(players: dict):
    alive_mafia = [p for p in players.values() if p.get("alive") and p.get("role") in ("don", "mafia")]
    if alive_mafia and not any(p.get("role") == "don" for p in alive_mafia):
        alive_mafia[0]["role"] = "don"


def _add_private_log(rdata: dict, pid: str, text: str):
    logs = rdata.setdefault("privateLogs", {})
    arr = logs.setdefault(pid, [])
    arr.append(text)
    logs[pid] = arr[-15:]


def _resolve_night(rdata: dict):
    players = rdata["players"]
    actions = rdata.get("nightActions") or {}
    rnd = int(rdata.get("round") or 1)
    event_id = (rdata.get("event") or {}).get("id", "normal")

    # 1. Sabotajchi (Chalg'ituvchi)
    blocked_ids = set()
    for actor_id, act in actions.items():
        actor = players.get(actor_id)
        if actor and actor.get("alive") and actor.get("role") == "saboteur":
            tgt = act.get("target")
            if tgt and tgt in players and players[tgt].get("alive"):
                blocked_ids.add(tgt)
                _add_private_log(rdata, tgt, f"💃 {rnd}-tun: Sizni chalg'itishdi! Bu tun harakatingiz o'tmadi.")

    # 2. Doktor himoyasi
    healed_ids = set()
    for actor_id, act in actions.items():
        actor = players.get(actor_id)
        if not actor or not actor.get("alive") or actor.get("role") != "doktor":
            continue
        if actor_id in blocked_ids:
            continue
        targets = act.get("targets") or ([act["target"]] if act.get("target") else [])
        max_heal = 2 if event_id == "full_moon" else 1
        for tgt in targets[:max_heal]:
            if tgt == actor_id and actor.get("lastSelfHealRound") == rnd - 1:
                continue
            if tgt in players and players[tgt].get("alive"):
                healed_ids.add(tgt)
                if tgt == actor_id:
                    actor["lastSelfHealRound"] = rnd

    # 3. Komissar tekshiruvi / maxsus o'q
    komissar_kills = set()
    for actor_id, act in actions.items():
        actor = players.get(actor_id)
        if not actor or not actor.get("alive") or actor.get("role") != "komissar":
            continue
        if actor_id in blocked_ids:
            continue
        if act.get("kind") == "shoot" and not actor.get("bulletUsed"):
            tgt = act.get("target")
            if tgt in players and players[tgt].get("alive"):
                actor["bulletUsed"] = True
                komissar_kills.add(tgt)
        else:
            targets = act.get("targets") or ([act["target"]] if act.get("target") else [])
            max_chk = 2 if event_id == "aurora" else 1
            for tgt in targets[:max_chk]:
                tp = players.get(tgt)
                if not tp:
                    continue
                role = tp.get("role")
                if role == "don" and not tp.get("donShieldUsed"):
                    tp["donShieldUsed"] = True
                    res_txt = "🔵 Tinch aholi"
                elif role in ("don", "mafia"):
                    res_txt = "🔴 Mafiya!"
                elif role == "maniak":
                    res_txt = "🟣 Maniak!"
                else:
                    res_txt = "🔵 Tinch aholi"
                _add_private_log(rdata, actor_id, f"🕵️ {rnd}-tun tekshiruvi: {tp['name']} — {res_txt}")

    # 4. Mafiya hujumi (Don ustuvor)
    mafia_target = None
    don_id = next((pid for pid, p in players.items() if p.get("alive") and p.get("role") == "don"), None)
    if don_id and don_id not in blocked_ids and don_id in actions:
        mafia_target = actions[don_id].get("target")
    else:
        maf_votes = [
            actions[pid].get("target")
            for pid, p in players.items()
            if p.get("alive") and p.get("role") == "mafia" and pid not in blocked_ids and pid in actions
        ]
        maf_votes = [v for v in maf_votes if v]
        if maf_votes:
            mafia_target = Counter(maf_votes).most_common(1)[0][0]

    # 5. Maniak hujumi
    maniak_target = None
    for actor_id, act in actions.items():
        actor = players.get(actor_id)
        if actor and actor.get("alive") and actor.get("role") == "maniak" and actor_id not in blocked_ids:
            maniak_target = act.get("target")

    # 6. O'limlarni hisoblash
    potential_kills = set(komissar_kills)
    if mafia_target:
        potential_kills.add(mafia_target)
    if maniak_target:
        potential_kills.add(maniak_target)

    saved = [players[pid]["name"] for pid in potential_kills if pid in healed_ids and pid in players]
    killed = []
    for pid in potential_kills:
        if pid in healed_ids or pid not in players or not players[pid].get("alive"):
            continue
        players[pid]["alive"] = False
        killed.append({"id": pid, "name": players[pid]["name"], "avatar": players[pid]["avatar"], "role": players[pid]["role"]})

    _promote_don_if_needed(players)

    clue = ""
    if killed and (rdata.get("settings") or {}).get("clues", True):
        clue = _generate_clue(players)
        if clue:
            rdata.setdefault("clues", []).append(f"{rnd}-tong: {clue}")

    rdata["lastMorning"] = {
        "round": rnd,
        "killed": killed,
        "savedCount": len(saved),
        "clue": clue,
    }
    rdata["nightActions"] = {}
    rdata["dayVotes"] = {}
    rdata["lynchCandidate"] = None
    rdata["lynchVotes"] = {}
    for p in players.values():
        p["suspectTarget"] = None

    winner = _check_winner(players)
    if winner:
        rdata["status"] = "finished"
        rdata["winner"] = winner
        rdata["phaseEndsAt"] = None
    else:
        sec = int((rdata.get("settings") or {}).get("discussSec") or 45)
        rdata["status"] = "day_discuss"
        rdata["phaseEndsAt"] = _now() + timedelta(seconds=sec)


def _all_night_roles_submitted(rdata: dict) -> bool:
    players = rdata["players"]
    actions = rdata.get("nightActions") or {}
    has_don_act = any(
        p.get("alive") and p.get("role") == "don" and pid in actions
        for pid, p in players.items()
    )
    for pid, p in players.items():
        if not p.get("alive"):
            continue
        role = p.get("role")
        if role in ("komissar", "doktor", "saboteur", "maniak") and pid not in actions:
            return False
        if role == "don" and pid not in actions:
            return False
        if role == "mafia" and not has_don_act and pid not in actions:
            return False
    return True


def tick_room(room_id: str, rdata: dict) -> dict:
    """Muddati tugagan fazalarni avtomatik keyingisiga o'tkazadi."""
    now = _now()
    st = rdata.get("status")
    ends_at = rdata.get("phaseEndsAt")
    players = rdata.get("players") or {}
    cfg = rdata.get("settings") or {}

    if st in ("lobby", "finished") or not ends_at:
        return rdata

    # Tezkor o'tish: barcha tun rollari tayyor bo'lsa yoki barcha tiriklar ovoz bergan bo'lsa
    early_night = st == "night" and _all_night_roles_submitted(rdata)
    alive_ids = [pid for pid, p in players.items() if p.get("alive")]
    early_vote = st == "day_vote" and len(rdata.get("dayVotes") or {}) >= len(alive_ids) and len(alive_ids) > 0
    early_lynch = (
        st == "lynch_confirm"
        and len(rdata.get("lynchVotes") or {}) >= max(len(alive_ids) - 1, 1)
    )

    if now < ends_at and not (early_night or early_vote or early_lynch):
        return rdata

    if st == "role_reveal":
        rdata["status"] = "night"
        rdata["round"] = 1
        rdata["nightActions"] = {}
        rdata["phaseEndsAt"] = now + timedelta(seconds=int(cfg.get("nightSec") or 35))
    elif st == "night":
        _resolve_night(rdata)
    elif st == "day_discuss":
        rdata["status"] = "day_vote"
        rdata["dayVotes"] = {}
        rdata["phaseEndsAt"] = now + timedelta(seconds=int(cfg.get("voteSec") or 25))
    elif st == "day_vote":
        votes = list((rdata.get("dayVotes") or {}).values())
        non_skip = [v for v in votes if v and v != "skip" and v in players and players[v].get("alive")]
        skip_cnt = sum(1 for v in votes if v == "skip")
        chosen = None
        if non_skip:
            top = Counter(non_skip).most_common(2)
            if top[0][1] > skip_cnt and (len(top) == 1 or top[0][1] > top[1][1]):
                chosen = top[0][0]
        if chosen:
            rdata["lynchCandidate"] = chosen
            rdata["lynchVotes"] = {}
            rdata["status"] = "lynch_confirm"
            rdata["phaseEndsAt"] = now + timedelta(seconds=12)
        else:
            _start_next_night(rdata, now)
    elif st == "lynch_confirm":
        cid = rdata.get("lynchCandidate")
        lvotes = rdata.get("lynchVotes") or {}
        yes_cnt = sum(1 for v in lvotes.values() if v == "yes")
        no_cnt = sum(1 for v in lvotes.values() if v == "no")
        if cid and cid in players and yes_cnt > no_cnt:
            players[cid]["alive"] = False
            was_avenger = players[cid].get("role") == "avenger"
            _promote_don_if_needed(players)
            rdata.setdefault("clues", []).append(f"⚖️ Sud hukmi: {players[cid]['name']} shaharchadan chetlatildi.")
            if was_avenger and not _check_winner(players):
                rdata["status"] = "avenger_shot"
                rdata["avengerPending"] = cid
                rdata["phaseEndsAt"] = now + timedelta(seconds=12)
            else:
                winner = _check_winner(players)
                if winner:
                    rdata["status"] = "finished"
                    rdata["winner"] = winner
                    rdata["phaseEndsAt"] = None
                else:
                    _start_next_night(rdata, now)
        else:
            rdata.setdefault("clues", []).append("⚖️ Shaharcha gumondorga rahm qildi — hech kim chetlatilmadi.")
            _start_next_night(rdata, now)
    elif st == "avenger_shot":
        rdata["avengerPending"] = None
        winner = _check_winner(players)
        if winner:
            rdata["status"] = "finished"
            rdata["winner"] = winner
            rdata["phaseEndsAt"] = None
        else:
            _start_next_night(rdata, now)

    _save_room(room_id, rdata)
    return rdata


def _start_next_night(rdata: dict, now: datetime):
    cfg = rdata.get("settings") or {}
    rnd = int(rdata.get("round") or 1) + 1
    rdata["round"] = rnd
    rdata["status"] = "night"
    rdata["nightActions"] = {}
    rdata["lynchCandidate"] = None
    rdata["lynchVotes"] = {}
    if cfg.get("events", True) and rnd >= 2 and random.random() < 0.45:
        rdata["event"] = random.choice(WINTER_EVENTS[1:])
    else:
        rdata["event"] = WINTER_EVENTS[0]
    rdata["phaseEndsAt"] = now + timedelta(seconds=int(cfg.get("nightSec") or 35))


def start_game(room_id: str, requester_id: str) -> dict:
    with MAFIA_LOCK:
        rdata = get_room(room_id)
        if not rdata:
            raise KeyError("Xona topilmadi")
        if rdata.get("status") != "lobby":
            raise ValueError("O'yin allaqachon boshlangan")
        players = rdata["players"]
        if len(players) < 4:
            raise ValueError("O'yin uchun kamida 4 kishi kerak")
        all_ready = all(p.get("ready") for p in players.values())
        if requester_id != rdata.get("hostId") and not all_ready:
            raise PermissionError("Faqat xona egasi yoki hamma tayyor bo'lganda boshlanadi")

        role_map = _assign_roles(list(players.keys()))
        for pid, rname in role_map.items():
            players[pid]["role"] = rname
            players[pid]["alive"] = True

        rdata["status"] = "role_reveal"
        rdata["round"] = 0
        rdata["phaseEndsAt"] = _now() + timedelta(seconds=7)
        _save_room(room_id, rdata)
        return rdata


def sanitize_state_for_user(rdata: dict, viewer_id: str) -> dict:
    now = _now()
    players = rdata.get("players") or {}
    me = players.get(viewer_id)
    status = rdata.get("status")
    my_role = (me or {}).get("role", "")
    is_ghost = bool(me and not me.get("alive"))
    is_finished = status == "finished"
    is_mafia = my_role in ("don", "mafia")

    ends_at = rdata.get("phaseEndsAt")
    sec_left = max(0, int((ends_at - now).total_seconds())) if ends_at else 0

    visible_players = []
    for pid, p in players.items():
        show_role = is_finished or is_ghost or pid == viewer_id or (is_mafia and p.get("role") in ("don", "mafia"))
        visible_players.append({
            "id": pid,
            "name": p.get("name"),
            "avatar": p.get("avatar"),
            "alive": bool(p.get("alive", True)),
            "ready": bool(p.get("ready")),
            "isHost": bool(p.get("isHost")),
            "role": p.get("role") if show_role else "",
            "roleTitle": ROLE_INFO[p["role"]]["title"] if (show_role and p.get("role") in ROLE_INFO) else "",
            "suspectTarget": p.get("suspectTarget"),
            "mvpVotes": int(p.get("mvpVotes") or 0),
        })

    # Chat filtrlash: mafia va ghost chatlari maxfiy!
    visible_chat = []
    for msg in (rdata.get("chat") or [])[-40:]:
        ch = msg.get("channel", "public")
        if ch == "public":
            visible_chat.append(msg)
        elif ch == "mafia" and (is_mafia or is_ghost or is_finished):
            visible_chat.append(msg)
        elif ch == "ghost" and (is_ghost or is_finished):
            visible_chat.append(msg)

    event_id = (rdata.get("event") or {}).get("id")
    hide_votes = status == "day_vote" and event_id == "blizzard" and not is_ghost

    return {
        "roomId": rdata.get("roomId"),
        "status": status,
        "round": rdata.get("round", 0),
        "secondsLeft": sec_left,
        "event": rdata.get("event"),
        "settings": rdata.get("settings"),
        "me": {
            **(me or {}),
            "roleInfo": ROLE_INFO.get(my_role) if my_role else None,
            "nightSubmitted": viewer_id in (rdata.get("nightActions") or {}),
            "votedTarget": (rdata.get("dayVotes") or {}).get(viewer_id),
            "lynchChoice": (rdata.get("lynchVotes") or {}).get(viewer_id),
        } if me else None,
        "players": visible_players,
        "lastMorning": rdata.get("lastMorning"),
        "clues": (rdata.get("clues") or [])[-6:],
        "chat": visible_chat,
        "privateLogs": (rdata.get("privateLogs") or {}).get(viewer_id, []),
        "dayVotes": {} if hide_votes else (rdata.get("dayVotes") or {}),
        "lynchCandidate": rdata.get("lynchCandidate"),
        "lynchVotes": rdata.get("lynchVotes") or {},
        "avengerPending": rdata.get("avengerPending"),
        "winner": rdata.get("winner"),
    }

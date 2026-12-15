"""
Qishki Mafia: Sirli Shaharcha — Mukammal O'yin Dvigateli.

- Ro'yxatdan o'tish shart emas.
- 10 ta rol: Don, Mafiya, Komissar, Doktor, Chalg'ituvchi, Qasoskor,
  Kuzatuvchi (Lookout), Mer (x2 ovoz), Maniak, Tinch aholi.
- Aqlli AI Bot o'yinchilar (1-3 kishi bo'lganda ham o'ynash uchun).
- Heartbeat va darhol chiqish (xona osilib qolmaydi).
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

_HEARTBEAT: dict[str, dict[str, float]] = {}
LOBBY_STALE_SEC = 14.0
GAME_AFK_SEC = 45.0
GAME_DROP_SEC = 100.0

MAFIA_AVATARS = {"🐺", "🦊", "🦉", "🐻‍❄️", "🦅", "🐈‍⬛", "🦁", "🎭", "🎩", "🧙‍♂️"}
BOT_NAMES = [
    ("Alisher", "🦊"), ("Madina", "🦉"), ("Jasur", "🐻‍❄️"),
    ("Laylo", "🐈‍⬛"), ("Sardor", "🦅"), ("Dilnoza", "🎭"),
    ("Bobur", "🦁"), ("Nilufar", "🧙‍♂️"),
]

ROLE_INFO = {
    "don": {"title": "🎩 Don (Mafiya Boshlig'i)", "team": "mafia", "desc": "Mafiya sardori. Tunda nishon tanlaysiz. Komissar ilk tekshiruvda sizni Tinch deb ko'radi."},
    "mafia": {"title": "🕶️ Mafiya", "team": "mafia", "desc": "Don bilan maxfiy tun chatida maslahatlashib, shaharchani egallang."},
    "komissar": {"title": "🕵️ Komissar", "team": "town", "desc": "Har tunda 1 kishini tekshirasiz YOKI o'yinda 1 marta maxsus o'q otasiz."},
    "doktor": {"title": "🩺 Doktor", "team": "town", "desc": "Har tunda 1 kishini o'limdan saqlab qolasiz (o'zingizni ketma-ket 2 marta emas)."},
    "saboteur": {"title": "💃 Chalg'ituvchi", "team": "town", "desc": "Tunda 1 kishini chalg'itasiz — u o'sha tun qobiliyatini ishlata olmaydi."},
    "lookout": {"title": "👁️ Kuzatuvchi", "team": "town", "desc": "Tunda 1 kishining uyini poylab, unga kimlar kelganini ko'rasiz!"},
    "avenger": {"title": "💣 Qasoskor", "team": "town", "desc": "Sudda osilsangiz, ketayotib 1 gumondorni o'zingiz bilan olib ketasiz!"},
    "mayor": {"title": "🎖️ Mer", "team": "town", "desc": "Shaharcha hokimi: kunduzgi ovoz berishda ovozingiz 2 ta ovozga (x2) teng!"},
    "maniak": {"title": "🎭 Qishki Maniak", "team": "maniak", "desc": "Yolg'iz ovchi! Har tunda 1 kishini yo'q qilasiz. Oxirigacha yolg'iz qolsangiz yutasiz!"},
    "town": {"title": "🧑‍🌾 Tinch aholi", "team": "town", "desc": "Dalil, Kuzatuvchi va muhokama orqali mafiyani fosh eting!"},
}

WINTER_EVENTS = [
    {"id": "normal", "title": "❄️ Sokin qish tuni", "desc": "Maxsus hodisasiz oddiy tun."},
    {"id": "blizzard", "title": "🌨 Qor bo'roni", "desc": "Kunduzgi ovoz berishda kim kimga ovoz bergani yashirin!"},
    {"id": "full_moon", "title": "🌕 To'lin oy", "desc": "Doktor bu tun 2 kishini himoya qila oladi!"},
    {"id": "aurora", "title": "🌌 Shimoliy yog'du", "desc": "Komissar bu tun 2 kishini tekshira oladi!"},
]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def touch_player(room_id: str, player_id: str):
    rid = room_id.strip().upper()
    _HEARTBEAT.setdefault(rid, {})[player_id] = time.time()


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


def _make_player(pid: str, name: str, avatar: str, is_host: bool = False, is_bot: bool = False) -> dict:
    return {
        "id": pid,
        "name": name[:24],
        "avatar": avatar if avatar in MAFIA_AVATARS else "🐺",
        "role": "",
        "alive": True,
        "ready": is_host or is_bot,
        "isHost": is_host,
        "isBot": is_bot,
        "donShieldUsed": False,
        "bulletUsed": False,
        "lastSelfHealRound": -10,
        "suspectTarget": None,
        "mvpVote": None,
        "mvpVotes": 0,
    }


def create_room(host_id: str, host_name: str, host_avatar: str, group_chat_id: str = "") -> tuple[str, dict]:
    now = _now()
    code = f"MF{random.randint(1000, 9999)}"
    while db().collection("mafia_rooms").document(code).get().exists:
        code = f"MF{random.randint(1000, 9999)}"

    rdata = {
        "roomId": code,
        "groupChatId": str(group_chat_id or ""),
        "hostId": host_id,
        "status": "lobby",
        "round": 0,
        "phaseEndsAt": None,
        "settings": {"nightSec": 35, "discussSec": 45, "voteSec": 25, "clues": True, "events": True},
        "event": WINTER_EVENTS[0],
        "storyText": "❄️ Yangi o'yin xonasi ochildi! Do'stlarni yoki AI botlarni qo'shing.",
        "players": {host_id: _make_player(host_id, host_name, host_avatar, is_host=True)},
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
        "createdAt": now,
        "updatedAt": now,
    }
    touch_player(code, host_id)
    _save_room(code, rdata)
    return code, rdata


def add_bots_to_room(room_id: str, requester_id: str, target_count: int = 6) -> dict:
    rid = room_id.strip().upper()
    rdata = get_room(rid)
    if not rdata:
        raise KeyError("Xona topilmadi")
    if rdata.get("hostId") != requester_id:
        raise PermissionError("Faqat xona egasi bot qo'sha oladi")
    if rdata.get("status") != "lobby":
        raise ValueError("Faqat lobbyda bot qo'shish mumkin")

    players = rdata["players"]
    used_names = {p["name"] for p in players.values()}
    available = [(f"{n} (AI)", av) for n, av in BOT_NAMES if f"{n} (AI)" not in used_names]
    random.shuffle(available)

    while len(players) < min(max(target_count, len(players) + 1), 10) and available:
        bname, bav = available.pop(0)
        bid = f"bot_{uuid.uuid4().hex[:6]}"
        players[bid] = _make_player(bid, bname, bav, is_host=False, is_bot=True)

    rdata["storyText"] = f"🤖 Xonada hozir {len(players)} ta ishtirokchi bor!"
    _save_room(rid, rdata)
    return rdata


def remove_bots_from_room(room_id: str, requester_id: str) -> dict:
    rid = room_id.strip().upper()
    rdata = get_room(rid)
    if not rdata:
        raise KeyError("Xona topilmadi")
    if rdata.get("hostId") != requester_id:
        raise PermissionError("Faqat xona egasi o'chira oladi")
    if rdata.get("status") != "lobby":
        raise ValueError("O'yin boshlangan")

    players = rdata["players"]
    for pid in [k for k, v in players.items() if v.get("isBot")]:
        players.pop(pid, None)
    _save_room(rid, rdata)
    return rdata


def _reassign_host(rdata: dict):
    players = rdata.get("players") or {}
    humans = [pid for pid, p in players.items() if not p.get("isBot")]
    if not humans:
        rdata["hostId"] = ""
        return
    cur_host = rdata.get("hostId")
    if cur_host in humans:
        for pid, p in players.items():
            p["isHost"] = pid == cur_host
        return
    new_host = humans[0]
    rdata["hostId"] = new_host
    for pid, p in players.items():
        p["isHost"] = pid == new_host
    players[new_host]["ready"] = True


def remove_player_from_room(room_id: str, player_id: str) -> dict | None:
    rid = room_id.strip().upper()
    rdata = get_room(rid)
    if not rdata:
        return None
    players = rdata.get("players") or {}
    if player_id not in players:
        return rdata

    _HEARTBEAT.get(rid, {}).pop(player_id, None)
    st = rdata.get("status")

    if st in ("lobby", "finished"):
        players.pop(player_id, None)
        humans = [p for p in players.values() if not p.get("isBot")]
        if not humans:
            rdata["status"] = "closed"
            rdata["players"] = {}
            rdata["hostId"] = ""
        else:
            _reassign_host(rdata)
    else:
        p = players[player_id]
        if p.get("alive"):
            p["alive"] = False
            _promote_don_if_needed(players)
            rdata.setdefault("clues", []).append(f"🏃 {p['name']} o'yindan chiqib ketdi.")
            humans_alive = [x for x in players.values() if not x.get("isBot") and x.get("alive")]
            if not any(not x.get("isBot") for x in players.values()):
                rdata["status"] = "closed"
            else:
                winner = _check_winner(players)
                if winner or not humans_alive:
                    rdata["status"] = "finished" if winner else rdata["status"]
                    if winner:
                        rdata["winner"] = winner
                        rdata["phaseEndsAt"] = None

    _save_room(rid, rdata)
    return rdata


def _prune_stale_players(room_id: str, rdata: dict) -> bool:
    now_ts = time.time()
    hb = _HEARTBEAT.setdefault(room_id, {})
    players = rdata.get("players") or {}
    st = rdata.get("status")
    changed = False

    for pid, p in players.items():
        if not p.get("isBot") and pid not in hb:
            hb[pid] = now_ts

    if st == "lobby":
        stale = [
            pid for pid, p in list(players.items())
            if not p.get("isBot") and now_ts - hb.get(pid, now_ts) > LOBBY_STALE_SEC
        ]
        for pid in stale:
            players.pop(pid, None)
            hb.pop(pid, None)
            changed = True
        if changed:
            humans = [p for p in players.values() if not p.get("isBot")]
            if not humans:
                rdata["status"] = "closed"
                rdata["players"] = {}
                rdata["hostId"] = ""
            else:
                _reassign_host(rdata)
    elif st not in ("finished", "closed"):
        for pid, p in list(players.items()):
            if p.get("isBot"):
                continue
            idle = now_ts - hb.get(pid, now_ts)
            if p.get("alive") and idle > GAME_DROP_SEC:
                p["alive"] = False
                _promote_don_if_needed(players)
                rdata.setdefault("clues", []).append(f"💨 {p['name']} aloqani yo'qotib chiqib ketdi.")
                changed = True
                winner = _check_winner(players)
                if winner:
                    rdata["status"] = "finished"
                    rdata["winner"] = winner
                    rdata["phaseEndsAt"] = None
    return changed


def _assign_roles(player_ids: list[str]) -> dict[str, str]:
    n = len(player_ids)
    shuffled = list(player_ids)
    random.shuffle(shuffled)

    if n <= 4:
        roles = ["don", "komissar", "doktor", "town"]
    elif n == 5:
        roles = ["don", "mafia", "komissar", "doktor", "mayor"]
    elif n == 6:
        roles = ["don", "mafia", "komissar", "doktor", "saboteur", "mayor"]
    elif n == 7:
        roles = ["don", "mafia", "komissar", "doktor", "saboteur", "avenger", "lookout"]
    elif n == 8:
        roles = ["don", "mafia", "komissar", "doktor", "saboteur", "avenger", "lookout", "maniak"]
    else:
        roles = ["don", "mafia", "komissar", "doktor", "saboteur", "avenger", "lookout", "maniak", "mayor"]
        if n >= 10:
            roles.append("mafia")
        if n >= 13:
            roles.append("mafia")
        while len(roles) < n:
            roles.append("town")

    random.shuffle(roles)
    return dict(zip(shuffled, roles[:n]))


def _generate_clue(players: dict) -> str:
    killers = [p for p in players.values() if p.get("alive") and p.get("role") in ("don", "mafia", "maniak")]
    if not killers:
        return ""
    k = random.choice(killers)
    name = (k.get("name") or "").replace(" (AI)", "").strip()
    avatar = k.get("avatar") or "🐺"

    clues_pool = []
    animals = {"🐺", "🦊", "🦉", "🐻‍❄️", "🦅", "🐈‍⬛", "🦁"}
    clues_pool.append(
        "🔎 Muzli Iz: Jinoyatchining personaji yovvoyi jonzotlardan biri!"
        if avatar in animals
        else "🔎 Muzli Iz: Jinoyatchining personaji hayvon emas!"
    )
    letters = [c for c in name if c.isalpha()]
    if letters:
        first_ch = letters[0].lower()
        vowels = set("aeiouo'аеёиоуыэюя")
        clues_pool.append(
            "🔎 Muzli Iz: Jinoyatchi ismining bosh harfi unli harf!"
            if first_ch in vowels
            else "🔎 Muzli Iz: Jinoyatchi ismining bosh harfi undosh harf!"
        )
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


def _fill_bot_night_actions(rdata: dict):
    players = rdata["players"]
    actions = rdata.setdefault("nightActions", {})
    alive_ids = [pid for pid, p in players.items() if p.get("alive")]
    if len(alive_ids) < 2:
        return

    known_mafia = rdata.get("botKnownMafia") or {}
    for pid, p in players.items():
        if not p.get("isBot") or not p.get("alive") or pid in actions:
            continue
        role = p.get("role")
        others = [x for x in alive_ids if x != pid]
        if role in ("don", "mafia"):
            non_maf = [x for x in others if players[x].get("role") not in ("don", "mafia")]
            if non_maf:
                actions[pid] = {"kind": "action", "target": random.choice(non_maf), "targets": []}
        elif role == "komissar":
            suspects = [x for x in known_mafia.get(pid, []) if x in others]
            if suspects and not p.get("bulletUsed"):
                actions[pid] = {"kind": "shoot", "target": suspects[0], "targets": []}
            else:
                actions[pid] = {"kind": "check", "target": random.choice(others), "targets": [random.choice(others)]}
        elif role == "doktor":
            cand = [x for x in alive_ids if not (x == pid and p.get("lastSelfHealRound") == rdata.get("round", 1) - 1)]
            tgt = random.choice(cand or alive_ids)
            actions[pid] = {"kind": "action", "target": tgt, "targets": [tgt]}
        elif role in ("saboteur", "lookout", "maniak"):
            actions[pid] = {"kind": "action", "target": random.choice(others), "targets": []}


def _seed_bot_day_chat(rdata: dict):
    players = rdata["players"]
    alive_bots = [p for p in players.values() if p.get("isBot") and p.get("alive")]
    alive_humans = [p for p in players.values() if not p.get("isBot") and p.get("alive")]
    if not alive_bots or not alive_humans:
        return
    sample_bots = random.sample(alive_bots, min(2, len(alive_bots)))
    clue = (rdata.get("lastMorning") or {}).get("clue") or ""
    phrases = [
        "Hmm, kechasi kim jim o'tirgan bo'lsa o'sha shubhali 🤔",
        "Men tinch aholiman, dalilga qarab ovoz beraylik!",
        "Bugun kimdir o'zini g'alati tutyapti 👀",
        f"Dalilga qaranglar: {clue}" if clue else "Komissar tekshirgan bo'lsa ishora bersin!",
    ]
    for b in sample_bots:
        rdata.setdefault("chat", []).append({
            "id": f"b_{uuid.uuid4().hex[:8]}",
            "senderId": b["id"],
            "name": b["name"],
            "avatar": b["avatar"],
            "channel": "public",
            "text": random.choice(phrases),
        })
    rdata["chat"] = rdata["chat"][-60:]


def _fill_bot_day_votes(rdata: dict):
    players = rdata["players"]
    votes = rdata.setdefault("dayVotes", {})
    alive_ids = [pid for pid, p in players.items() if p.get("alive")]
    known_mafia = rdata.get("botKnownMafia") or {}

    for pid, p in players.items():
        if not p.get("isBot") or not p.get("alive") or pid in votes:
            continue
        others = [x for x in alive_ids if x != pid]
        if not others:
            continue
        if p.get("role") in ("don", "mafia"):
            cand = [x for x in others if players[x].get("role") not in ("don", "mafia")]
            votes[pid] = random.choice(cand or others)
        elif p.get("role") == "komissar":
            found = [x for x in known_mafia.get(pid, []) if x in others]
            votes[pid] = found[0] if found else random.choice(others + ["skip"])
        else:
            votes[pid] = random.choice(others + ["skip"])


def _fill_bot_lynch_votes(rdata: dict):
    players = rdata["players"]
    lvotes = rdata.setdefault("lynchVotes", {})
    cid = rdata.get("lynchCandidate")
    if not cid or cid not in players:
        return
    c_is_mafia = players[cid].get("role") in ("don", "mafia")

    for pid, p in players.items():
        if not p.get("isBot") or not p.get("alive") or pid == cid or pid in lvotes:
            continue
        if p.get("role") in ("don", "mafia"):
            lvotes[pid] = "no" if c_is_mafia else "yes"
        else:
            lvotes[pid] = random.choice(["yes", "yes", "no"])


def _resolve_night(rdata: dict):
    _fill_bot_night_actions(rdata)
    players = rdata["players"]
    actions = rdata.get("nightActions") or {}
    guesses = rdata.get("nightGuesses") or {}
    rnd = int(rdata.get("round") or 1)
    event_id = (rdata.get("event") or {}).get("id", "normal")

    blocked_ids = set()
    visits: dict[str, list[str]] = {}

    for actor_id, act in actions.items():
        actor = players.get(actor_id)
        if actor and actor.get("alive") and actor.get("role") == "saboteur":
            tgt = act.get("target")
            if tgt and tgt in players and players[tgt].get("alive"):
                blocked_ids.add(tgt)
                visits.setdefault(tgt, []).append(actor_id)
                _add_private_log(rdata, tgt, f"💃 {rnd}-tun: Sizni chalg'itishdi! Harakatingiz o'tmadi.")

    healed_ids = set()
    for actor_id, act in actions.items():
        actor = players.get(actor_id)
        if not actor or not actor.get("alive") or actor.get("role") != "doktor" or actor_id in blocked_ids:
            continue
        targets = act.get("targets") or ([act["target"]] if act.get("target") else [])
        max_heal = 2 if event_id == "full_moon" else 1
        for tgt in targets[:max_heal]:
            if tgt == actor_id and actor.get("lastSelfHealRound") == rnd - 1:
                continue
            if tgt in players and players[tgt].get("alive"):
                healed_ids.add(tgt)
                if tgt != actor_id:
                    visits.setdefault(tgt, []).append(actor_id)
                if tgt == actor_id:
                    actor["lastSelfHealRound"] = rnd

    komissar_kills = set()
    for actor_id, act in actions.items():
        actor = players.get(actor_id)
        if not actor or not actor.get("alive") or actor.get("role") != "komissar" or actor_id in blocked_ids:
            continue
        if act.get("kind") == "shoot" and not actor.get("bulletUsed"):
            tgt = act.get("target")
            if tgt in players and players[tgt].get("alive"):
                actor["bulletUsed"] = True
                komissar_kills.add(tgt)
                visits.setdefault(tgt, []).append(actor_id)
        else:
            targets = act.get("targets") or ([act["target"]] if act.get("target") else [])
            max_chk = 2 if event_id == "aurora" else 1
            for tgt in targets[:max_chk]:
                tp = players.get(tgt)
                if not tp:
                    continue
                visits.setdefault(tgt, []).append(actor_id)
                role = tp.get("role")
                if role == "don" and not tp.get("donShieldUsed"):
                    tp["donShieldUsed"] = True
                    res_txt = "🔵 Tinch aholi"
                elif role in ("don", "mafia"):
                    res_txt = "🔴 Mafiya!"
                    rdata.setdefault("botKnownMafia", {}).setdefault(actor_id, []).append(tgt)
                elif role == "maniak":
                    res_txt = "🟣 Maniak!"
                    rdata.setdefault("botKnownMafia", {}).setdefault(actor_id, []).append(tgt)
                else:
                    res_txt = "🔵 Tinch aholi"
                _add_private_log(rdata, actor_id, f"🕵️ {rnd}-tun tekshiruvi: {tp['name']} — {res_txt}")

    mafia_target = None
    mafia_visitor = None
    don_id = next((pid for pid, p in players.items() if p.get("alive") and p.get("role") == "don"), None)
    if don_id and don_id not in blocked_ids and don_id in actions:
        mafia_target = actions[don_id].get("target")
        mafia_visitor = don_id
    else:
        for pid, p in players.items():
            if p.get("alive") and p.get("role") == "mafia" and pid not in blocked_ids and pid in actions:
                mafia_target = actions[pid].get("target")
                mafia_visitor = pid
                break
    if mafia_target and mafia_visitor:
        visits.setdefault(mafia_target, []).append(mafia_visitor)

    maniak_target = None
    for actor_id, act in actions.items():
        actor = players.get(actor_id)
        if actor and actor.get("alive") and actor.get("role") == "maniak" and actor_id not in blocked_ids:
            maniak_target = act.get("target")
            if maniak_target:
                visits.setdefault(maniak_target, []).append(actor_id)

    # Kuzatuvchi (Lookout) — uyga kim kelganini ko'radi!
    for actor_id, act in actions.items():
        actor = players.get(actor_id)
        if not actor or not actor.get("alive") or actor.get("role") != "lookout" or actor_id in blocked_ids:
            continue
        tgt = act.get("target")
        if tgt and tgt in players:
            v_names = [players[v]["name"] for v in visits.get(tgt, []) if v != actor_id and v in players]
            v_str = ", ".join(dict.fromkeys(v_names)) if v_names else "hech kim kelmadi"
            _add_private_log(rdata, actor_id, f"👁️ {rnd}-tun kuzatuvi ({players[tgt]['name']}): {v_str}")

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

    lucky_guessers = [players[pid]["name"] for pid, gt in guesses.items() if gt in potential_kills and pid in players]
    _promote_don_if_needed(players)

    clue = ""
    if killed and (rdata.get("settings") or {}).get("clues", True):
        clue = _generate_clue(players)
        if clue:
            rdata.setdefault("clues", []).append(f"{rnd}-tong: {clue}")

    if killed:
        names = ", ".join(k["name"] for k in killed)
        story = f"☀️ {rnd}-tong otib, shaharcha dahshatga tushdi: {names} halok bo'ldi!"
    elif saved:
        story = f"☀️ {rnd}-tong otdi! 🩺 Doktor mo'jiza ko'rsatdi — hech kim o'lmadi!"
    else:
        story = f"☀️ {rnd}-tong tinch otdi — hamma tirik!"

    rdata["storyText"] = story
    rdata["lastMorning"] = {
        "round": rnd,
        "killed": killed,
        "savedCount": len(saved),
        "clue": clue,
        "luckyGuessers": lucky_guessers[:5],
    }
    rdata["nightActions"] = {}
    rdata["nightGuesses"] = {}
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
        rdata["storyText"] = "🏆 O'yin yakunlandi!"
    else:
        sec = int((rdata.get("settings") or {}).get("discussSec") or 45)
        rdata["status"] = "day_discuss"
        rdata["phaseEndsAt"] = _now() + timedelta(seconds=sec)
        _seed_bot_day_chat(rdata)


def _is_active_online(room_id: str, pid: str, p: dict) -> bool:
    if p.get("isBot"):
        return False  # Botlarni kutmaymiz, ular o'zi avtomatik yuradi
    hb = _HEARTBEAT.get(room_id, {})
    return (time.time() - hb.get(pid, time.time())) <= GAME_AFK_SEC


def _all_night_roles_submitted(room_id: str, rdata: dict) -> bool:
    players = rdata["players"]
    actions = rdata.get("nightActions") or {}
    has_don_act = any(p.get("alive") and p.get("role") == "don" and pid in actions for pid, p in players.items())
    for pid, p in players.items():
        if not p.get("alive") or not _is_active_online(room_id, pid, p):
            continue
        role = p.get("role")
        if role in ("komissar", "doktor", "saboteur", "lookout", "maniak") and pid not in actions:
            return False
        if role == "don" and pid not in actions:
            return False
        if role == "mafia" and not has_don_act and pid not in actions:
            return False
    return True


def tick_room(room_id: str, rdata: dict) -> dict:
    changed = _prune_stale_players(room_id, rdata)
    now = _now()
    st = rdata.get("status")
    ends_at = rdata.get("phaseEndsAt")
    players = rdata.get("players") or {}
    cfg = rdata.get("settings") or {}

    if st in ("lobby", "finished", "closed") or not ends_at:
        if changed:
            _save_room(room_id, rdata)
        return rdata

    early_night = st == "night" and _all_night_roles_submitted(room_id, rdata)
    online_humans = [pid for pid, p in players.items() if p.get("alive") and _is_active_online(room_id, pid, p)]
    early_vote = st == "day_vote" and len([pid for pid in online_humans if pid in (rdata.get("dayVotes") or {})]) >= len(online_humans) and len(online_humans) > 0
    early_lynch = st == "lynch_confirm" and len([pid for pid in online_humans if pid != rdata.get("lynchCandidate") and pid in (rdata.get("lynchVotes") or {})]) >= max(len([p for p in online_humans if p != rdata.get("lynchCandidate")]), 1)

    if now < ends_at and not (early_night or early_vote or early_lynch):
        if changed:
            _save_room(room_id, rdata)
        return rdata

    if st == "role_reveal":
        rdata["status"] = "night"
        rdata["round"] = 1
        rdata["nightActions"] = {}
        rdata["nightGuesses"] = {}
        rdata["storyText"] = "🌙 1-tun tushdi. Shaharcha uyquda — tungi rollar harakatda!"
        rdata["phaseEndsAt"] = now + timedelta(seconds=int(cfg.get("nightSec") or 35))
    elif st == "night":
        _resolve_night(rdata)
    elif st == "day_discuss":
        rdata["status"] = "day_vote"
        rdata["dayVotes"] = {}
        rdata["storyText"] = "⚖️ Muhokama tugadi! Endi gumondorga ovoz bering."
        rdata["phaseEndsAt"] = now + timedelta(seconds=int(cfg.get("voteSec") or 25))
    elif st == "day_vote":
        _fill_bot_day_votes(rdata)
        raw_votes = rdata.get("dayVotes") or {}
        tally: Counter = Counter()
        skip_cnt = 0
        for voter_id, tgt in raw_votes.items():
            voter = players.get(voter_id)
            if not voter or not voter.get("alive"):
                continue
            weight = 2 if voter.get("role") == "mayor" else 1
            if tgt == "skip":
                skip_cnt += weight
            elif tgt in players and players[tgt].get("alive"):
                tally[tgt] += weight

        chosen = None
        if tally:
            top = tally.most_common(2)
            if top[0][1] > skip_cnt and (len(top) == 1 or top[0][1] > top[1][1]):
                chosen = top[0][0]
        if chosen:
            rdata["lynchCandidate"] = chosen
            rdata["lynchVotes"] = {}
            rdata["status"] = "lynch_confirm"
            rdata["storyText"] = f"⚖️ {players[chosen]['name']} sud minbariga chiqarildi!"
            rdata["phaseEndsAt"] = now + timedelta(seconds=12)
        else:
            rdata.setdefault("clues", []).append("⚖️ Ovozlar teng keldi — hech kim sudga chiqarilmadi.")
            _start_next_night(rdata, now)
    elif st == "lynch_confirm":
        _fill_bot_lynch_votes(rdata)
        cid = rdata.get("lynchCandidate")
        lvotes = rdata.get("lynchVotes") or {}
        yes_cnt = sum(1 for v in lvotes.values() if v == "yes")
        no_cnt = sum(1 for v in lvotes.values() if v == "no")
        if cid and cid in players and yes_cnt > no_cnt:
            players[cid]["alive"] = False
            was_avenger = players[cid].get("role") == "avenger"
            _promote_don_if_needed(players)
            rdata.setdefault("clues", []).append(f"⚖️ Sud hukmi: {players[cid]['name']} chetlatildi ({ROLE_INFO.get(players[cid]['role'], {}).get('title', '')}).")
            if was_avenger and not _check_winner(players) and not players[cid].get("isBot"):
                rdata["status"] = "avenger_shot"
                rdata["avengerPending"] = cid
                rdata["storyText"] = f"💣 {players[cid]['name']} Qasoskor edi! Oxirgi o'qini tanlamoqda..."
                rdata["phaseEndsAt"] = now + timedelta(seconds=12)
            else:
                winner = _check_winner(players)
                if winner:
                    rdata["status"] = "finished"
                    rdata["winner"] = winner
                    rdata["phaseEndsAt"] = None
                    rdata["storyText"] = "🏆 O'yin yakunlandi!"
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
    rdata["nightGuesses"] = {}
    rdata["lynchCandidate"] = None
    rdata["lynchVotes"] = {}
    if cfg.get("events", True) and rnd >= 2 and random.random() < 0.45:
        rdata["event"] = random.choice(WINTER_EVENTS[1:])
    else:
        rdata["event"] = WINTER_EVENTS[0]
    rdata["storyText"] = f"🌙 {rnd}-tun tushdi. {rdata['event']['title']}!"
    rdata["phaseEndsAt"] = now + timedelta(seconds=int(cfg.get("nightSec") or 35))


def start_game(room_id: str, requester_id: str) -> dict:
    with MAFIA_LOCK:
        rdata = get_room(room_id)
        if not rdata:
            raise KeyError("Xona topilmadi")
        _prune_stale_players(room_id, rdata)
        if rdata.get("status") != "lobby":
            raise ValueError("O'yin allaqachon boshlangan")
        players = rdata["players"]
        if len(players) < 4:
            raise ValueError("Kamida 4 kishi kerak (xohlasangiz «🤖 +AI Bot» qo'shing!)")
        all_ready = all(p.get("ready") for p in players.values())
        if requester_id != rdata.get("hostId") and not all_ready:
            raise PermissionError("Faqat xona egasi yoki hamma tayyor bo'lganda boshlanadi")

        role_map = _assign_roles(list(players.keys()))
        for pid, rname in role_map.items():
            players[pid]["role"] = rname
            players[pid]["alive"] = True

        rdata["status"] = "role_reveal"
        rdata["round"] = 0
        rdata["storyText"] = "🎰 Rollar taqsimlanmoqda..."
        rdata["phaseEndsAt"] = _now() + timedelta(seconds=8)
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
            "isBot": bool(p.get("isBot")),
            "role": p.get("role") if show_role else "",
            "roleTitle": ROLE_INFO[p["role"]]["title"] if (show_role and p.get("role") in ROLE_INFO) else "",
            "suspectTarget": p.get("suspectTarget"),
            "mvpVotes": int(p.get("mvpVotes") or 0),
        })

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
        "storyText": rdata.get("storyText", ""),
        "settings": rdata.get("settings"),
        "me": {
            **(me or {}),
            "roleInfo": ROLE_INFO.get(my_role) if my_role else None,
            "nightSubmitted": viewer_id in (rdata.get("nightActions") or {}),
            "nightGuess": (rdata.get("nightGuesses") or {}).get(viewer_id),
            "votedTarget": (rdata.get("dayVotes") or {}).get(viewer_id),
            "lynchChoice": (rdata.get("lynchVotes") or {}).get(viewer_id),
        } if me else None,
        "players": visible_players,
        "lastMorning": rdata.get("lastMorning"),
        "clues": (rdata.get("clues") or [])[-6:],
        "chat": visible_chat,
        "reactions": (rdata.get("reactions") or [])[-14:],
        "privateLogs": (rdata.get("privateLogs") or {}).get(viewer_id, []),
        "dayVotes": {} if hide_votes else (rdata.get("dayVotes") or {}),
        "lynchCandidate": rdata.get("lynchCandidate"),
        "lynchVotes": rdata.get("lynchVotes") or {},
        "avengerPending": rdata.get("avengerPending"),
        "winner": rdata.get("winner"),
      }

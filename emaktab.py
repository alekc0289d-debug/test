import base64 as _b64
import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from bs4 import BeautifulSoup
from selenium import webdriver
from selenium.common.exceptions import TimeoutException
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from captcha_solver import solve_captcha
from config import settings

log = logging.getLogger(__name__)

TASHKENT_TZ = timezone(timedelta(hours=5))


class CaptchaRequired(RuntimeError):
    def __init__(
        self,
        msg,
        captcha_image=None,
        cookies=None,
        hidden_fields=None,
        login=None,
        password=None,
        captcha_input_selector=None,
    ):
        super().__init__(msg)
        self.captcha_image = captcha_image
        self.cookies = cookies or []
        self.hidden_fields = hidden_fields or {}
        self.login = login
        self.password = password
        self.captcha_input_selector = captcha_input_selector


class LoginFailed(RuntimeError):
    pass


@dataclass
class LoginResult:
    cookies: list
    method: str


def _kill_tree(pid: int):
    import signal

    children: dict = {}
    try:
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            try:
                with open(f"/proc/{name}/stat") as f:
                    stat = f.read()
                ppid = int(stat.rsplit(")", 1)[1].split()[1])
                children.setdefault(ppid, []).append(int(name))
            except Exception:
                continue
    except Exception:
        pass

    order, stack = [], [pid]
    while stack:
        p = stack.pop()
        order.append(p)
        stack.extend(children.get(p, []))
    for p in reversed(order):
        try:
            os.kill(p, signal.SIGKILL)
        except Exception:
            pass


_CHROME_SLOTS = threading.BoundedSemaphore(int(os.getenv("MAX_CHROME", "2")))
_CHROME_MAX_SECONDS = int(os.getenv("CHROME_MAX_SECONDS", "420"))
_CHROME_WAIT = int(os.getenv("CHROME_WAIT_SECONDS", "240"))
_PAGE_LOAD_TIMEOUT = int(os.getenv("PAGE_LOAD_TIMEOUT", "90"))


def create_driver():
    o = Options()
    if settings.headless:
        o.add_argument("--headless=new")
    o.add_argument("--no-sandbox")
    o.add_argument("--disable-dev-shm-usage")
    o.add_argument("--disable-gpu")
    o.add_argument("--window-size=1440,1000")
    o.add_argument(
        "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 Chrome/125.0.0.0 Safari/537.36"
    )
    chrome_bin = os.getenv("CHROME_BIN")
    if chrome_bin:
        o.binary_location = chrome_bin

    if not _CHROME_SLOTS.acquire(timeout=_CHROME_WAIT):
        raise RuntimeError(
            "Chrome band (navbat uzoq davom etdi) — keyinroq urinib ko'ring"
        )

    drv = None
    try:
        last = None
        for attempt in (1, 2):
            try:
                drv = webdriver.Chrome(options=o)
                break
            except Exception as e:
                last = e
                log.warning("Chrome ishga tushmadi (urinish %s/2): %s", attempt, e)
                time.sleep(2)
        if drv is None:
            raise last
        drv.set_page_load_timeout(_PAGE_LOAD_TIMEOUT)
        drv.set_script_timeout(30)
    except BaseException:
        if drv is not None:
            try:
                drv.quit()
            except Exception:
                pass
        _CHROME_SLOTS.release()
        raise

    _orig_quit = drv.quit
    _released = threading.Event()
    _rel_lock = threading.Lock()

    def _release_once():
        with _rel_lock:
            if _released.is_set():
                return
            _released.set()
        _CHROME_SLOTS.release()

    def _watchdog_fire():
        log.error(
            "Chrome seansi %s soniyadan oshdi — majburan to'xtatilmoqda",
            _CHROME_MAX_SECONDS,
        )
        try:
            _kill_tree(drv.service.process.pid)
        except Exception as e:
            log.warning("watchdog: jarayonni to'xtatib bo'lmadi: %s", e)
        _release_once()

    _timer = threading.Timer(_CHROME_MAX_SECONDS, _watchdog_fire)
    _timer.daemon = True
    _timer.start()

    def _quit_and_release():
        _timer.cancel()
        try:
            _orig_quit()
        except Exception as e:
            log.debug("quit() xatosi (e'tiborsiz): %s", e)
        finally:
            _release_once()

    drv.quit = _quit_and_release
    return drv


def _hc(d):
    try:
        imgs = d.find_elements(
            By.CSS_SELECTOR, 'img[id*="captcha"], img[src*="captcha"]'
        )
        return any(
            i.is_displayed() and i.size.get("height", 0) > 0 for i in imgs
        )
    except Exception:
        return False


def _grab_captcha(d):
    try:
        img = d.find_element(
            By.CSS_SELECTOR, 'img[id*="captcha"], img[src*="captcha"]'
        )
        return _b64.b64encode(img.screenshot_as_png).decode()
    except Exception:
        return None


def _grab_hidden(d):
    hf = {}
    try:
        for el in d.find_elements(By.CSS_SELECTOR, 'form input[type="hidden"]'):
            n = el.get_attribute("name")
            if n:
                hf[n] = el.get_attribute("value") or ""
    except Exception:
        pass
    return hf


def _slow(el, v):
    for c in v:
        el.send_keys(c)
        time.sleep(0.1)


def login(login, password, driver=None):
    own = driver is None
    d = driver or create_driver()
    try:
        d.get(settings.emaktab_login_url)
        WebDriverWait(d, 20).until(
            EC.presence_of_element_located((By.NAME, "login"))
        )

        hf = _grab_hidden(d)
        _slow(d.find_element(By.NAME, "login"), login)
        _slow(d.find_element(By.NAME, "password"), password)

        if _hc(d):
            log.info("CAPTCHA")
            cb64 = _grab_captcha(d)
            sol = None
            submitted = False
            if cb64:
                try:
                    sol = solve_captcha(_b64.b64decode(cb64))
                except Exception:
                    pass

            if sol:
                log.info("dddd: %s", sol)
                try:
                    inp = d.find_element(
                        By.CSS_SELECTOR,
                        'input[name="Captcha.Input"], '
                        'input[id*="captcha"], input[name="captcha"]',
                    )
                    inp.clear()
                    inp.send_keys(sol)
                    d.find_element(
                        By.CSS_SELECTOR,
                        'button[type="submit"], input[type="submit"]',
                    ).click()
                    submitted = True
                    WebDriverWait(d, 30).until(
                        lambda x: "login.emaktab.uz" not in x.current_url
                    )
                    return LoginResult(d.get_cookies(), "login")
                except Exception:
                    pass

            if submitted:
                try:
                    if _hc(d):
                        cb64 = _grab_captcha(d) or cb64
                        hf = _grab_hidden(d) or hf
                except Exception:
                    pass

            if not settings.headless:
                print("=" * 60)
                print("CAPTCHA QOLDA - Brauzerda kiriting va ENTER bosing")
                print("=" * 60)
                input(">>> ENTER: ")
                if "login.emaktab.uz" not in d.current_url:
                    return LoginResult(d.get_cookies(), "login")
                try:
                    WebDriverWait(d, 30).until(
                        lambda x: "login.emaktab.uz" not in x.current_url
                    )
                    return LoginResult(d.get_cookies(), "login")
                except TimeoutException:
                    pass

            raise CaptchaRequired(
                "Captcha",
                captcha_image=cb64,
                cookies=d.get_cookies(),
                hidden_fields=hf,
                login=login,
                password=password,
                captcha_input_selector='input[name="Captcha.Input"]',
            )

        d.find_element(
            By.CSS_SELECTOR, 'button[type="submit"], input[type="submit"]'
        ).click()
        WebDriverWait(d, 30).until(
            lambda x: "login.emaktab.uz" not in x.current_url
        )
        return LoginResult(d.get_cookies(), "login")

    except TimeoutException as e:
        if _hc(d):
            raise CaptchaRequired("Captcha xato") from e
        raise LoginFailed("Login timeout") from e
    finally:
        if own:
            d.quit()


def _ex(h, m):
    p = h.find(m)
    if p < 0:
        raise ValueError("State yoq")
    s = h.find("{", p)
    if s < 0:
        raise ValueError("JSON yoq")
    dep, ins, esc = 0, False, False
    for i in range(s, len(h)):
        c = h[i]
        if ins:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                ins = False
        elif c == '"':
            ins = True
        elif c == "{":
            dep += 1
        elif c == "}":
            dep -= 1
            if dep == 0:
                return json.loads(h[s:i + 1])
    raise ValueError("Yopilmagan")


def _d(ts):
    try:
        if isinstance(ts, str) and re.match(r"^\d{4}-\d{2}-\d{2}", ts.strip()):
            date_str = ts.strip()[:10]
            dt = datetime.fromisoformat(date_str)
        else:
            dt = datetime.fromtimestamp(int(ts), tz=TASHKENT_TZ)
            date_str = dt.date().isoformat()
        days = [
            "Dushanba", "Seshanba", "Chorshanba",
            "Payshanba", "Juma", "Shanba", "Yakshanba",
        ]
        return date_str, days[dt.weekday()]
    except Exception:
        return None, None


def _sc(raw, mx):
    raw = str(raw).strip()
    if raw.upper() in {"OZ", "Н", "НБ", "НБА", ""}:
        return None, None, False
    if "/" in raw:
        p = raw.split("/", 1)
        try:
            n, dn = float(p[0]), float(p[1])
            if dn > 0:
                return round(n / dn * 100), dn, True
        except Exception:
            return None, None, False
    try:
        s = float(raw) if "." in raw else int(raw)
    except ValueError:
        return None, None, False
    m = None
    if mx is not None:
        try:
            m = float(mx) if "." in str(mx) else int(mx)
        except Exception:
            m = None
    p = bool(m and m > 10)
    return (round(s / m * 100), m, True) if p else (s, m, False)


def _extract_hw_from_state_dict(st: dict) -> list[dict]:
    items = []
    if not isinstance(st, dict):
        return items

    candidates = []
    for key in ("userHomeworks", "homeworks", "homework", "homeworkTasks", "tasks"):
        val = st.get(key)
        if isinstance(val, list):
            candidates.extend(val)
        elif isinstance(val, dict):
            for sub_key in ("items", "homeworks", "tasks", "list", "children"):
                sub = val.get(sub_key)
                if isinstance(sub, list):
                    candidates.extend(sub)

    for c in (st.get("userMarks") or {}).get("children") or []:
        if isinstance(c, dict):
            for key in ("homeworks", "tasks", "homework"):
                if isinstance(c.get(key), list):
                    candidates.extend(c[key])

    for entry in candidates:
        if not isinstance(entry, dict):
            continue
        # Bola obyekti ichida homeworks bo'lsa
        if isinstance(entry.get("homeworks"), list):
            for hw in entry["homeworks"]:
                if isinstance(hw, dict):
                    candidates.append(hw)
            continue

        task_txt = (
            entry.get("text")
            or entry.get("task")
            or entry.get("description")
            or entry.get("workText")
            or entry.get("homework")
            or ""
        )
        if not isinstance(task_txt, str) or len(task_txt.strip()) < 2:
            continue

        subj_obj = entry.get("subject")
        subj = (
            subj_obj.get("name")
            if isinstance(subj_obj, dict)
            else (entry.get("subjectName") or entry.get("subject") or "Fan")
        )
        raw_date = (
            entry.get("targetDate")
            or entry.get("date")
            or entry.get("lessonDate")
            or entry.get("dueDate")
        )
        date_str, _ = _d(raw_date)
        items.append({
            "subject": str(subj).strip(),
            "task": task_txt.strip(),
            "date": date_str or datetime.now(TASHKENT_TZ).strftime("%Y-%m-%d"),
        })

    return items


def parse_state(html):
    st = _ex(html, "__USER__START__PAGE__INITIAL__STATE__")
    ctx = st.get("userContextInfo", {})
    ch = st.get("userMarks", {}).get("children", [])
    gs = []
    subjects_map = {}

    for c in ch:
        for mk in c.get("marks", []):
            sb = mk.get("subject", {})
            subject_name = sb.get("name", "N/A")
            subject_id = sb.get("id")
            if subject_id:
                subjects_map[subject_id] = {
                    "id": subject_id,
                    "name": subject_name,
                }

            date_str, day_name = _d(mk.get("lessonDate") or mk.get("date"))
            mark_type = mk.get("shortMarkTypeText") or mk.get("markTypeText")
            is_final = bool(mk.get("isFinal"))

            for it in mk.get("marks", []):
                raw = it.get("value", "")
                s, m, p = _sc(raw, it.get("maxValue"))
                gs.append({
                    "emaktabId": it.get("id"),
                    "subject": subject_name,
                    "subjectId": subject_id,
                    "score": s,
                    "rawValue": str(raw),
                    "maxValue": m,
                    "isPercent": p,
                    "date": date_str,
                    "dayOfWeek": day_name,
                    "markType": mark_type,
                    "isFinal": is_final,
                    "mood": it.get("mood"),
                })

    for key in ("subjects", "userSubjects", "subjectList", "allSubjects"):
        raw_subjects = st.get(key)
        if isinstance(raw_subjects, list):
            for s in raw_subjects:
                if isinstance(s, dict):
                    sid = s.get("id")
                    sname = s.get("name")
                    if sid and sname:
                        subjects_map[sid] = {"id": sid, "name": sname}

    return {
        "student": {
            "personId": ctx.get("personId"),
            "userId": ctx.get("userId"),
            "firstName": ctx.get("firstName"),
            "lastName": ctx.get("lastName"),
            "schoolId": ctx.get("schoolId"),
            "groupId": ctx.get("groupId"),
        },
        "grades": gs,
        "subjects": list(subjects_map.values()),
        "subjectsCount": len(subjects_map),
        "homework": _extract_hw_from_state_dict(st),
    }


DAY_NAMES = {
    "dushanba": "Dushanba", "душанба": "Dushanba", "понедельник": "Dushanba",
    "seshanba": "Seshanba", "сешанба": "Seshanba", "вторник": "Seshanba",
    "chorshanba": "Chorshanba", "чоршанба": "Chorshanba", "среда": "Chorshanba",
    "payshanba": "Payshanba", "пайшанба": "Payshanba", "четверг": "Payshanba",
    "juma": "Juma", "жума": "Juma", "пятница": "Juma",
    "shanba": "Shanba", "шанба": "Shanba", "суббота": "Shanba",
    "yakshanba": "Yakshanba", "якшанба": "Yakshanba", "воскресенье": "Yakshanba",
}


def _parse_time(text):
    tm = re.search(r"(\d{1,2}:\d{2})\s*[-–—]\s*(\d{1,2}:\d{2})", text)
    if tm:
        return tm.group(1), tm.group(2)
    tm = re.search(r"(\d{1,2}:\d{2})", text)
    if tm:
        return tm.group(1), None
    return None, None


def _parse_lesson_cell(text):
    if not text or len(text.strip()) < 2:
        return None
    parts = [p.strip() for p in text.split("\n") if p.strip()]
    if not parts:
        return None

    subject, teacher, start_time, end_time, room = None, None, None, None, None
    for p in parts:
        st, et = _parse_time(p)
        if st:
            start_time, end_time = st, et
            continue
        if "xona" in p.lower() or "каб" in p.lower():
            room = p
            continue
        if subject is None:
            subject = p
        elif teacher is None:
            teacher = p

    if not subject:
        return None

    return {
        "subject": subject,
        "teacher": teacher,
        "startTime": start_time,
        "endTime": end_time,
        "room": room,
    }


def parse_timetable(html):
    lessons = []
    for marker in (
        "__USER__START__PAGE__INITIAL__STATE__",
        "__INITIAL_STATE__",
        "__NUXT__",
    ):
        if marker in html:
            try:
                st = _ex(html, marker)
                tt = (
                    st.get("timetable")
                    or st.get("schedule")
                    or (st.get("data") or {}).get("timetable")
                    or []
                )
                if isinstance(tt, dict):
                    days = tt.get("days") or tt.get("week") or []
                    for day in days:
                        if not isinstance(day, dict):
                            continue
                        day_name = day.get("dayName") or day.get("name")
                        for i, l in enumerate(day.get("lessons", [])):
                            subj = l.get("subject") or {}
                            tchr = l.get("teacher") or {}
                            rm = l.get("room") or {}
                            lessons.append({
                                "dayOfWeek": day_name,
                                "lessonNumber": l.get("number") or (i + 1),
                                "startTime": l.get("startTime") or l.get("time"),
                                "endTime": l.get("endTime"),
                                "subject": subj.get("name") if isinstance(subj, dict) else l.get("subjectName"),
                                "subjectId": subj.get("id") if isinstance(subj, dict) else None,
                                "teacher": tchr.get("fullName") if isinstance(tchr, dict) else l.get("teacherName"),
                                "room": rm.get("name") if isinstance(rm, dict) else l.get("roomName"),
                            })
                if lessons:
                    return lessons
            except Exception:
                pass

    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception:
        return lessons

    for table in soup.find_all("table"):
        header_cells = table.find_all("th")
        day_names = [DAY_NAMES[th.get_text(strip=True).lower()] for th in header_cells if th.get_text(strip=True).lower() in DAY_NAMES]
        if len(day_names) < 2:
            first_row = table.find("tr")
            if first_row:
                day_names = [
                    DAY_NAMES[c.get_text(strip=True).lower()]
                    for c in first_row.find_all(["td", "th"])
                    if c.get_text(strip=True).lower() in DAY_NAMES
                ]
        if len(day_names) < 2:
            continue

        for row in table.find_all("tr"):
            cells = row.find_all("td")
            if len(cells) < 2:
                continue
            num_match = re.search(r"\d+", cells[0].get_text(strip=True))
            if not num_match:
                continue
            num = int(num_match.group())
            for i, cell in enumerate(cells[1:]):
                if i >= len(day_names):
                    break
                parsed = _parse_lesson_cell(cell.get_text("\n", strip=True))
                if parsed:
                    lessons.append({"dayOfWeek": day_names[i], "lessonNumber": num, **parsed})

    return lessons


def parse_homework(html: str) -> list[dict]:
    """eMaktab uy vazifalari sahifasidan JSON yoki HTML ko'rinishidagi vazifalarni o'qish."""
    items = []
    if not html:
        return items

    for marker in ("__USER__START__PAGE__INITIAL__STATE__", "__INITIAL_STATE__", "__NUXT__"):
        if marker in html:
            try:
                st = _ex(html, marker)
                found = _extract_hw_from_state_dict(st)
                if found:
                    items.extend(found)
            except Exception:
                pass

    if items:
        return items

    try:
        soup = BeautifulSoup(html, "html.parser")
        today_iso = datetime.now(TASHKENT_TZ).strftime("%Y-%m-%d")

        # Jadval ko'rinishidagi uy vazifasi
        for tr in soup.find_all("tr"):
            tds = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
            if len(tds) >= 2 and len(tds[1]) >= 4:
                subj = tds[0]
                task = tds[1]
                date_str = today_iso
                for cell in tds:
                    m_iso = re.search(r"(\d{4}-\d{2}-\d{2})", cell)
                    m_dot = re.search(r"(\d{2})\.(\d{2})\.(\d{4})", cell)
                    if m_iso:
                        date_str = m_iso.group(1)
                        break
                    if m_dot:
                        date_str = f"{m_dot.group(3)}-{m_dot.group(2)}-{m_dot.group(1)}"
                        break
                if len(subj) <= 60 and "uy vazifasi" not in subj.lower():
                    items.append({"subject": subj, "task": task, "date": date_str})

        # Kartochka ko'rinishidagi uy vazifasi
        if not items:
            for card in soup.find_all(["div", "article", "li"], class_=re.compile(r"homework|task|assignment", re.I)):
                lines = [ln.strip() for ln in card.get_text("\n", strip=True).split("\n") if ln.strip()]
                if len(lines) >= 2:
                    items.append({
                        "subject": lines[0][:60],
                        "task": " ".join(lines[1:4])[:600],
                        "date": today_iso,
                    })
    except Exception as e:
        log.warning("parse_homework HTML xato: %s", e)

    return items


def fetch_data(cookies, driver=None, status_cb=None):
    own = driver is None
    d = driver or create_driver()

    def log_step(msg, progress):
        log.info(msg)
        if status_cb:
            try:
                status_cb(msg, progress)
            except Exception:
                pass

    try:
        log_step("Asosiy sahifa ochilmoqda...", 12)
        d.get(settings.emaktab_home_url)
        time.sleep(2)

        log_step("Cookie'lar qo'shilmoqda...", 18)
        for c in cookies:
            try:
                d.add_cookie({
                    k: c[k]
                    for k in ("name", "value", "domain", "path", "expiry")
                    if k in c
                })
            except Exception:
                pass

        log_step("Cookie bilan qayta yuklash...", 22)
        d.get(settings.emaktab_home_url)
        time.sleep(3)

        if "login.emaktab.uz" in d.current_url:
            raise LoginFailed("Cookie tugagan")

        log_step("📔 Kundalik yuklanmoqda...", 30)
        d.get(f"{settings.emaktab_home_url.rstrip('/')}/userfeed")
        time.sleep(3)

        log_step("📊 Baholar yuklanmoqda...", 45)
        d.get(f"{settings.emaktab_home_url.rstrip('/')}/marks")
        time.sleep(3)

        log_step("📅 Jadval yuklanmoqda...", 60)
        d.get("https://schools.emaktab.uz/v2/children/timetable")
        time.sleep(5)
        try:
            WebDriverWait(d, 20).until(lambda x: len(x.page_source) > 15000)
        except Exception:
            pass
        time.sleep(3)
        timetable_html = d.page_source

        # Uy vazifalari sahifasini xavfsiz olish
        homework_html = ""
        try:
            log_step("📚 Uy vazifalari yuklanmoqda...", 70)
            d.get("https://schools.emaktab.uz/v2/children/homework")
            time.sleep(4)
            homework_html = d.page_source
        except Exception as e:
            log.warning("Homework sahifasini ochib bo'lmadi: %s", e)

        if settings.debug_html:
            try:
                os.makedirs("debug", exist_ok=True)
                with open("debug/timetable.html", "w", encoding="utf-8") as f:
                    f.write(timetable_html)
                if homework_html:
                    with open("debug/homework.html", "w", encoding="utf-8") as f:
                        f.write(homework_html)
            except Exception:
                pass

        log_step("🏠 Asosiy sahifa (JSON)...", 78)
        d.get(settings.emaktab_home_url)
        time.sleep(3)

        log_step("📊 Ma'lumotlar tahlil qilinmoqda...", 85)
        result = parse_state(d.page_source)

        try:
            result["schedule"] = parse_timetable(timetable_html)
        except Exception as e:
            log.warning("Jadval parse xato: %s", e)
            result["schedule"] = []

        # Uy vazifalarini birlashtirish va dublikatlarni tozalash
        hw_merged = []
        hw_seen = set()
        for hw in (result.get("homework") or []) + parse_homework(homework_html):
            key = (
                (hw.get("subject") or "").strip().lower(),
                (hw.get("task") or "").strip().lower(),
                hw.get("date") or "",
            )
            if key not in hw_seen and key[1]:
                hw_seen.add(key)
                hw_merged.append(hw)
        result["homework"] = hw_merged

        log_step(
            f"✅ {len(result.get('grades', []))} baho, "
            f"{len(result.get('schedule', []))} dars, "
            f"{len(hw_merged)} vazifa",
            90,
        )
        return result

    finally:
        if own:
            d.quit()


def login_with_captcha_answer(
    login_name,
    password,
    answer,
    cookies,
    hidden_fields=None,
    input_selector=None,
):
    d = create_driver()
    try:
        d.get(settings.emaktab_login_url)
        for c in cookies or []:
            try:
                d.add_cookie({
                    k: c[k]
                    for k in ("name", "value", "domain", "path", "expiry")
                    if k in c
                })
            except Exception:
                pass
        d.get(settings.emaktab_login_url)
        WebDriverWait(d, 20).until(
            EC.presence_of_element_located((By.NAME, "login"))
        )

        for name, value in (hidden_fields or {}).items():
            d.execute_script(
                "var e=document.querySelector("
                "'input[type=\"hidden\"][name=\"'+arguments[0]+'\"]');"
                "if(e){e.value=arguments[1];}",
                name,
                value,
            )

        _slow(d.find_element(By.NAME, "login"), login_name)
        _slow(d.find_element(By.NAME, "password"), password)

        inp = d.find_element(
            By.CSS_SELECTOR, input_selector or 'input[name="Captcha.Input"]'
        )
        inp.clear()
        inp.send_keys(answer)
        d.find_element(
            By.CSS_SELECTOR, 'button[type="submit"], input[type="submit"]'
        ).click()

        WebDriverWait(d, 30).until(
            lambda x: "login.emaktab.uz" not in x.current_url
        )
        return LoginResult(d.get_cookies(), "captcha")
    except TimeoutException as e:
        raise LoginFailed("Captcha javobi noto'g'ri yoki muddati o'tgan") from e
    finally:
        d.quit()

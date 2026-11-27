"""O'zbekiston telefon raqami va ism-familiya tekshiruvlari."""

import re

UZ_OPERATOR_CODES = {
    "20", "33", "50", "55", "77", "88",
    "90", "91", "93", "94", "95", "97", "98", "99",
}


def clean_text(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"\s+", " ", value.strip())


def normalize_uz_phone(raw: str | None) -> str | None:
    """
    Kiritilgan raqamni trim qilib tekshiradi.
    To'g'ri bo'lsa '+998XXXXXXXXX' qaytaradi, noto'g'ri bo'lsa None.
    """
    if not raw:
        return None
    cleaned = raw.strip()
    digits = re.sub(r"\D", "", cleaned)

    if len(digits) == 9:
        full = "998" + digits
    elif len(digits) == 12 and digits.startswith("998"):
        full = digits
    else:
        return None

    op = full[3:5]
    if op not in UZ_OPERATOR_CODES:
        return None

    return "+" + full


def detect_gender(last_name: str | None) -> str:
    """
    Familiya oxiriga qarab jinsni aniqlash:
    - a / а / qizi -> 'female'
    - v / в / o'g'li / ogli -> 'male'
    """
    ln = clean_text(last_name).lower()
    if not ln:
        return ""
    if ln.endswith(("a", "а", "qizi")):
        return "female"
    if ln.endswith(("v", "в", "o'g'li", "ogli")):
        return "male"
    return ""

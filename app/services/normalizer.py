import re
from urllib.parse import urlparse

VALID_CATEGORIES = {
    "domain": "Website Domain",
    "url": "Website Link / URL",
    "telegram": "Telegram Channel",
    "bkash": "bKash Number",
    "nagad": "Nagad Number",
    "rocket": "Rocket Number",
}

TELEGRAM_HOST_RE = re.compile(
    r"^(https?://)?(www\.)?(t\.me|telegram\.me|telegram\.dog)/",
    re.IGNORECASE,
)


def is_telegram_link(raw_value: str) -> bool:
    return bool(TELEGRAM_HOST_RE.match((raw_value or "").strip()))


def extract_telegram_username(raw_value: str) -> str:
    val = (raw_value or "").strip()
    if not val:
        return ""
    # http(s)://(www.)t.me/ বা telegram.me/ অংশ বাদ দেওয়া
    val = TELEGRAM_HOST_RE.sub("", val)
    val = val.split("?")[0].split("#")[0].strip("/")
    # t.me/s/channel হলে s/ বাদ দেওয়া
    if val.lower().startswith("s/"):
        val = val[2:]
    # t.me/channel/123 হলে শুধু channel অংশ নেওয়া
    handle = val.split("/")[0].strip().lstrip("@").lower()
    if not handle:
        return ""
    # ইনভাইট লিংক (+abc...) না হলে @ যোগ করা
    return handle if handle.startswith("+") else f"@{handle}"


def normalize_identifier(category: str, raw_value: str) -> str:
    val = (raw_value or "").strip()
    if not val:
        return ""

    if category == "domain":
        if "://" not in val:
            val = "http://" + val
        parsed = urlparse(val)
        host = (parsed.netloc or parsed.path).lower()
        host = host.split(":")[0]
        if host.startswith("www."):
            host = host[4:]
        return host.strip("/")

    elif category == "url":
        val = val.lower().strip("/")
        if not val.startswith(("http://", "https://")):
            val = "https://" + val
        return val

    elif category == "telegram":
        return extract_telegram_username(val)

    elif category in ("bkash", "nagad", "rocket"):
        digits = re.sub(r"\D", "", val)
        if digits.startswith("880"):
            digits = "0" + digits[3:]
        elif digits.startswith("88") and len(digits) == 13:
            digits = digits[2:]
        return digits

    return val.lower()

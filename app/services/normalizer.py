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

DOMAIN_RE = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$", re.IGNORECASE)


def is_telegram_link(raw_value: str) -> bool:
    return bool(TELEGRAM_HOST_RE.match((raw_value or "").strip()))


def extract_telegram_username(raw_value: str) -> str:
    val = (raw_value or "").strip()
    if not val:
        return ""
    val = TELEGRAM_HOST_RE.sub("", val)
    val = val.split("?")[0].split("#")[0].strip("/")
    if val.lower().startswith("s/"):
        val = val[2:]
    handle = val.split("/")[0].strip().lstrip("@")
    if not handle:
        return ""
    # Telegram invite link (+AbCd) case-sensitive থাকে; সাধারণ username lowercase হবে
    if handle.startswith("+"):
        return handle
    return f"@{handle.lower()}"


def is_web_link(raw_value: str) -> bool:
    val = (raw_value or "").strip().lower()
    if not val or is_telegram_link(val) or val.startswith("@"):
        return False
    if val.startswith(("http://", "https://", "www.")):
        return True
    if "/" in val and "." in val.split("/")[0]:
        return True
    return bool(DOMAIN_RE.match(val))


def extract_domain(raw_value: str) -> str:
    val = (raw_value or "").strip()
    if not val:
        return ""
    if "://" not in val:
        val = "http://" + val
    parsed = urlparse(val)
    host = (parsed.netloc or parsed.path.split("/")[0]).lower()
    host = host.split(":")[0].strip("/")
    if host.startswith("www."):
        host = host[4:]
    return host


def normalize_identifier(category: str, raw_value: str) -> str:
    val = (raw_value or "").strip()
    if not val:
        return ""

    if category == "domain":
        return extract_domain(val)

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

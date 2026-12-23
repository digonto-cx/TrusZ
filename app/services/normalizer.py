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
        val = val.lower()
        val = re.sub(r"^https?://(t\.me|telegram\.me)/", "", val)
        val = val.lstrip("@").split("?")[0].strip("/")
        return f"@{val}" if val else ""

    elif category in ("bkash", "nagad", "rocket"):
        digits = re.sub(r"\D", "", val)
        if digits.startswith("880"):
            digits = "0" + digits[3:]
        elif digits.startswith("88") and len(digits) == 13:
            digits = digits[2:]
        return digits

    return val.lower()

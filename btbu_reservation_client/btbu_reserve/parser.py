"""Import credentials locally from browser request copies without executing them."""
import json
import re
from dataclasses import dataclass
from urllib.parse import urlsplit


@dataclass
class ParsedCredentials:
    token: str = ""
    cookie: str = ""
    student_id: int = 0
    device_id: int = 0
    base_url: str = ""
    raw_source_kind: str = ""


def parse_credential_text(raw: str) -> ParsedCredentials:
    if not raw or not raw.strip():
        raise ValueError("导入内容不能为空")
    text = raw.strip()
    kind = ("powershell" if re.search(r"Invoke-(?:WebRequest|RestMethod)|\$headers|WebRequestSession", text, re.I)
            else "curl_cmd" if "curl" in text.lower() and ("^" in text or "cmd" in text.lower())
            else "curl" if "curl" in text.lower()
            else "json" if text.startswith("{") else "headers")
    result = ParsedCredentials(raw_source_kind=kind)

    def cookie(value):
        match = re.search(r"(?:^|;\s*)ic-cookie\s*=\s*([^;\r\n]+)", value, re.I)
        return "ic-cookie=" + match.group(1).strip() if match else value.strip()

    def number(value):
        try:
            return int(value or 0)
        except (ValueError, TypeError):
            return 0

    def apply(data):
        if not isinstance(data, dict):
            return
        for key, value in data.items():
            lowered = key.lower()
            if lowered == "token" and isinstance(value, str):
                result.token = value.strip()
            elif lowered in ("cookie", "ic-cookie") and isinstance(value, str):
                result.cookie = cookie(value)
                if lowered == "ic-cookie" and "=" not in result.cookie:
                    result.cookie = "ic-cookie=" + result.cookie
            elif lowered in ("appaccno", "student_id"):
                result.student_id = number(value)
            elif lowered == "resvmember" and isinstance(value, list) and value and not result.student_id:
                result.student_id = number(value[0])
            elif lowered == "device_id":
                result.device_id = number(value)
            elif lowered == "resvdev" and isinstance(value, list) and value:
                result.device_id = number(value[0])
            elif lowered == "base_url" and isinstance(value, str):
                result.base_url = value.rstrip("/")
            elif isinstance(value, dict):
                apply(value)

    # Browser cmd copies escape JSON quotes as \^\" or ^\" and line breaks as ^.
    normalized = text.replace('\\^"', '"').replace('^"', '"').replace('`"', '"')
    normalized = re.sub(r"\^\s*\r?\n|`\s*\r?\n|\\\r?\n", " ", normalized)
    try:
        apply(json.loads(normalized))
    except (ValueError, TypeError):
        pass
    # Decode each JSON object embedded in cURL data or PowerShell bodies.
    decoder = json.JSONDecoder()
    for variant in (normalized, normalized.replace('\\"', '"').replace('""', '"')):
        for match in re.finditer(r"\{", variant):
            try:
                payload, _ = decoder.raw_decode(variant[match.start():])
                apply(payload)
            except ValueError:
                pass
    # Header arguments: quoted cURL flags, raw HTTP lines, PS hashtable lines.
    for match in re.finditer(r'''(?:-H|--header)\s+(['"])(.*?)\1''', normalized, re.I | re.S):
        header = match.group(2)
        if ":" in header:
            name, value = header.split(":", 1)
            apply({name.strip(): value.strip()})
    for match in re.finditer(r'''(?im)^\s*(token|cookie|ic-cookie)\s*:\s*([^\r\n]+)''', normalized):
        apply({match.group(1): match.group(2).strip()})
    for match in re.finditer(r'''(?:-b|--cookie)\s+(['"])(.*?)\1''', normalized, re.I | re.S):
        result.cookie = cookie(match.group(2))
    for match in re.finditer(r'''["']?(token|cookie|ic-cookie)["']?\s*=\s*(['"])(.*?)\2''', normalized, re.I):
        apply({match.group(1): match.group(3)})
    for match in re.finditer(r'''\.Add\(\s*(['"])(token|cookie|ic-cookie)\1\s*,\s*(['"])(.*?)\3\s*\)''', normalized, re.I):
        apply({match.group(2): match.group(4)})
    # PowerShell WebSession.Cookies.Add((New-Object System.Net.Cookie(...))).
    match = re.search(r'''(?:System\.Net\.Cookie|Net\.Cookie)\s*\(?\s*['"]ic-cookie['"]\s*,\s*['"]([^'"]+)''', normalized, re.I)
    if match:
        result.cookie = "ic-cookie=" + match.group(1)
    url = re.search(r"https?://[^\s'\"<>]+", normalized)
    if url and not result.base_url:
        parts = urlsplit(url.group())
        result.base_url = f"{parts.scheme}://{parts.netloc}"
    if not result.base_url:
        host = re.search(r"(?im)^Host:\s*([^\s\r\n]+)", normalized)
        if host:
            result.base_url = "http://" + host.group(1)
    if not any((result.token, result.cookie, result.student_id, result.device_id, result.base_url)):
        raise ValueError("未能提取凭据或预约参数")
    return result

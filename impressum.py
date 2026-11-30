"""Website Impressum discovery, text reduction and DeepSeek JSON extraction."""
import json
import os
import re
import time
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

USER_AGENT = ("Mozilla/5.0 (compatible; CompanyImpressumResearch/1.0; "
              "+https://example.com/bot)")
REQUEST_TIMEOUT = 25
MAX_TEXT_CHARS = 8000
TAIL_MARGIN = 400

HEAD_ANCHORS = re.compile(
    r"impressum|angaben\s+gem[aä][ßs]\s*§?\s*5\s*(?:tmg|ddg)|anbieter|diensteanbieter",
    re.IGNORECASE,
)
LEGAL_SIGNALS = [
    re.compile(r"\+49\s*[\d\s()/.-]{5,}|0049\s*[\d\s()/.-]{5,}"),
    re.compile(r"\bDE\s?\d{9}\b", re.IGNORECASE),
    re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", re.IGNORECASE),
    re.compile(r"\bHR[BA]\s?\d+|Registergericht|Amtsgericht", re.IGNORECASE),
    re.compile(r"Verantwortlich|Vertreten\s+durch|Gesch[aä]ftsf[uü]hrer|Inhaltlich\s+verantwortlich", re.IGNORECASE),
]
BOILERPLATE = re.compile(
    r"datenschutz|cookie|cookies|\bmen[uü]\b|\bhome\b|\bkontakt\b|\bshop\b|\bagb\b|"
    r"widerruf|versand|zahlung|newsletter|©\s*20\d{2}|all rights reserved|impressum$",
    re.IGNORECASE,
)
SYSTEM_PROMPT = '''You extract legally required company information (Impressum / Imprint) from German-language website text.
Return ONLY a valid JSON object, no markdown or commentary. The JSON must have exactly these keys:
{
  "company_name": "string or null",
  "postal_address": {"street":"string or null", "house_no":"string or null", "postcode":"string or null", "city":"string or null", "country":"string or null"},
  "handelsregister": "string or null", "vat_number": "string or null", "phone": "string or null", "email": "string or null", "responsible_person": "string or null"
}
Extract only information explicitly present in the text; use null when absent. Never guess. Keep phone international format where possible. Lowercase email. Return valid JSON only.'''


def normalize_url(url):
    value = (url or "").strip()
    if not value:
        return None
    if not re.match(r"^https?://", value, re.IGNORECASE):
        value = "https://" + value
    parsed = urlparse(value)
    if not parsed.netloc:
        raise ValueError("Invalid website URL")
    return value


def fetch_html(url, session=None):
    client = session or requests
    response = client.get(url, headers={"User-Agent": USER_AGENT}, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    return response.text


def find_impressum_url(home_url, html):
    soup = BeautifulSoup(html, "lxml")
    links = soup.find_all("a", href=True)
    for link in links:
        label = " ".join(link.get_text(" ", strip=True).lower().split())
        if label in {"impressum", "imprint"}:
            return urljoin(home_url, link["href"])
    for link in links:
        href = link.get("href", "").lower()
        if "impressum" in href or "imprint" in href:
            return urljoin(home_url, link["href"])
    return None


def visible_text(html):
    soup = BeautifulSoup(html, "lxml")
    for node in soup(["script", "style", "noscript", "svg", "nav", "header", "footer", "form"]):
        node.decompose()
    text = soup.get_text("\n", strip=True)
    lines = []
    for line in text.splitlines():
        line = re.sub(r"\s+", " ", line).strip()
        if not line:
            continue
        if BOILERPLATE.fullmatch(line):
            continue
        lines.append(line)
    return "\n".join(lines)


def optimize_impressum_text(text, max_chars=MAX_TEXT_CHARS):
    """Keep the legal-section heading and its final legal identifiers, dropping page boilerplate.

    If the text is long, use the first legal heading as a head anchor and the last
    occurrence of a phone/VAT/email/register/responsibility pattern as the tail
    anchor. Keep a 400-character context margin after that anchor. If either anchor
    is missing, or the reduced text loses all strong legal signals, fall back safely.
    """
    original = re.sub(r"\n{3,}", "\n\n", (text or "")).strip()
    if len(original) <= max_chars:
        return original
    head = HEAD_ANCHORS.search(original)
    matches = []
    for pattern in LEGAL_SIGNALS:
        matches.extend(pattern.finditer(original))
    if not head or not matches:
        return original[:max_chars] + "\n" + original[-max_chars:]
    last_end = max(match.end() for match in matches)
    start = max(0, head.start() - 120)
    end = min(len(original), last_end + TAIL_MARGIN)
    reduced = original[start:end]
    has_head = HEAD_ANCHORS.search(reduced) is not None
    has_signal = any(pattern.search(reduced) for pattern in LEGAL_SIGNALS)
    if not (has_head and has_signal):
        return original
    if len(reduced) > max_chars:
        # Preserve the heading and a wide tail window around the last legal field.
        tail_budget = max_chars - min(1200, max_chars // 4)
        tail_start = max(start, end - tail_budget)
        reduced = original[start:min(end, start + max_chars // 4)] + "\n...\n" + original[tail_start:end]
    return reduced


def extract_json_with_deepseek(text, session=None, retries=2):
    api_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("DEEPSEEK_API_KEY environment variable is not set")
    endpoint = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/") + "/chat/completions"
    model = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")
    client = session or requests
    user_prompt = ("Extract the Impressum data from the text below and return JSON matching "
                   "the exact schema in the system prompt.\n\n" + text)
    last_error = None
    for attempt in range(retries + 1):
        try:
            response = client.post(endpoint,
                headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json"},
                json={"model": model, "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": user_prompt}],
                    "response_format": {"type": "json_object"}, "max_tokens": 1024,
                    "temperature": 0}, timeout=60)
            response.raise_for_status()
            payload = response.json()
            content = payload["choices"][0]["message"]["content"]
            parsed = json.loads(content)
            if not isinstance(parsed, dict):
                raise ValueError("DeepSeek response is not a JSON object")
            return parsed
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(2 ** attempt)
    raise RuntimeError("DeepSeek extraction failed after retries: {}".format(last_error))

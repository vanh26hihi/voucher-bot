#!/usr/bin/env python3
"""Automated voucher alert bot for Shopee, Lazada, and Sendo (Vietnam).

Zero external dependencies (Python 3.6.8+ stdlib only).
Uses sanctioned sources only (official Affiliate / Accesstrade APIs, RSS/Atom,
and custom JSON feeds). Never bypasses CAPTCHA or anti-bot challenges.
"""

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import html
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import random
import re
import sqlite3
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

# Keep Vietnamese output safe even on legacy Windows codepages.
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
if hasattr(sys.stderr, "reconfigure"):
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

USER_AGENT = "VoucherAlertBot/1.0 (+https://localhost; polite-polling)"
ALLOWED_PLATFORMS = ("shopee", "lazada", "sendo")
PLATFORM_META: Dict[str, Dict[str, Any]] = {
    "shopee": {"label": "Shopee", "color": 0xEE4D2D, "badge": "🧡"},
    "lazada": {"label": "Lazada", "color": 0x0F146D, "badge": "💜"},
    "sendo": {"label": "Sendo", "color": 0xD82B27, "badge": "❤️"},
    "unknown": {"label": "Khác", "color": 0x64748B, "badge": "🏷️"},
}

CODE_PATTERNS = (
    re.compile(r"(?:mã(?:\s+giảm(?:\s+giá)?)?|code|voucher)\s*[:\-]\s*([A-Z0-9][A-Z0-9_-]{3,24})\b", re.IGNORECASE),
    re.compile(r"\b([A-Z]{2,}[A-Z0-9]*\d[A-Z0-9_-]{1,20})\b"),
)
CODE_TAG_PATTERN = re.compile(r"<(?:code|pre)\b[^>]*>\s*([A-Z0-9][A-Z0-9_-]{3,24})\s*</(?:code|pre)>", re.IGNORECASE)
CODE_AMOUNT_PATTERN = re.compile(r"^\d+(?:[.,]\d+)?(?:K|M|D|Đ|H|TR|%|K-\d+K)$", re.IGNORECASE)
CODE_STOPWORDS = {
    "HTTP", "HTTPS", "SHOPEE", "LAZADA", "SENDO", "VOUCHER", "FREESHIP",
    "FLASH", "SALE", "MEGA", "LIVE", "VIDEO", "MALL", "EXTRA", "BONUS",
    "ORDER", "HTML", "JSON", "VNĐ", "VND", "MAX", "MIN", "NGON", "BACK",
    "SHOP", "DEAL", "SANG", "TRUA", "CHIEU", "TOI", "NGAY", "THOI", "VIP",
    "TIKTOK", "TIKTOKSHOP", "NOTI", "LINK", "XEM", "NHANH", "MOI", "HOT",
}
PERCENT_PATTERN = re.compile(r"(?:giảm|hoàn(?:\s+xu)?|off|tới)?\s*(\d{1,2})\s*%", re.IGNORECASE)
MONEY_PATTERN = re.compile(
    r"(?:giảm|tối\s*đa|hoàn(?:\s+xu)?|voucher)\s*(?:đến|tới|lên\s*đến)?\s*(\d{1,4}(?:[.,]\d{1,3})*)\s*(k|nghìn|ngàn|tr|triệu|đ|d|vnd|vnđ)\b",
    re.IGNORECASE,
)
MIN_SPEND_PATTERN = re.compile(
    r"(?:đơn(?:\s+từ|\s+tối\s+thiểu)?|min|từ)\s*(\d{1,4}(?:[.,]\d{1,3})*)\s*(k|nghìn|ngàn|tr|triệu|đ|d|vnd|vnđ)\b",
    re.IGNORECASE,
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def safe_http_url(url: str) -> str:
    cleaned = (url or "").strip()
    if not cleaned:
        return ""
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return cleaned
    return ""


def _parse_vnd_amount(raw_num: str, unit: str) -> int:
    u = unit.lower().strip()
    num_txt = raw_num.strip()
    if u in ("tr", "triệu"):
        val = float(num_txt.replace(",", "."))
        return int(round(val * 1_000_000))
    if u in ("k", "nghìn", "ngàn"):
        val = float(num_txt.replace(",", "."))
        return int(round(val * 1_000))
    digits = re.sub(r"[.,]", "", num_txt)
    return int(digits) if digits.isdigit() else 0


def format_vnd(amount: int) -> str:
    if amount <= 0:
        return ""
    if amount >= 1_000_000 and amount % 100_000 == 0:
        tr = amount / 1_000_000
        return f"{tr:g}tr"
    if amount >= 1_000 and amount % 1_000 == 0:
        return f"{amount // 1_000}k"
    return f"{amount:,}đ".replace(",", ".")


def detect_platform(text: str, url: str = "", default: str = "unknown") -> str:
    hay = f"{text} {url}".lower()
    if any(tok in hay for tok in ("shopee", "shp.ee", "s.shopee.vn", "shopeepay")):
        return "shopee"
    if any(tok in hay for tok in ("lazada", "lzd.co", "s.lazada.vn", "lazmall")):
        return "lazada"
    if any(tok in hay for tok in ("sendo", "sendo.vn", "senpay")):
        return "sendo"
    return default if default in ALLOWED_PLATFORMS else "unknown"


def _is_valid_voucher_code(candidate: str) -> bool:
    c = (candidate or "").upper().strip("-_")
    if len(c) < 4 or len(c) > 24:
        return False
    if c in CODE_STOPWORDS or c.isdigit():
        return False
    if CODE_AMOUNT_PATTERN.match(c):
        return False
    if re.fullmatch(r"\d+[KMDH]|\d+TR", c):
        return False
    if re.fullmatch(r"\d+[KMDĐ]?-?\d*[KMDĐ]?", c):
        return False
    return True


def extract_code(text: str, raw_html: str = "") -> str:
    if raw_html:
        for tag_match in CODE_TAG_PATTERN.finditer(raw_html):
            candidate = tag_match.group(1).upper().strip("-_")
            if _is_valid_voucher_code(candidate):
                return candidate
    if not text:
        return ""
    first = CODE_PATTERNS[0].search(text)
    if first:
        candidate = first.group(1).upper().strip("-_")
        if _is_valid_voucher_code(candidate):
            return candidate
    for match in CODE_PATTERNS[1].finditer(text):
        candidate = match.group(1).upper().strip("-_")
        if _is_valid_voucher_code(candidate):
            return candidate
    return ""


def parse_discount(text: str) -> Tuple[str, int, int]:
    pct_val = 0
    vnd_val = 0
    pct_match = PERCENT_PATTERN.search(text or "")
    if pct_match:
        pct = int(pct_match.group(1))
        if 1 <= pct <= 99:
            pct_val = pct
    money_match = MONEY_PATTERN.search(text or "")
    if money_match:
        vnd_val = _parse_vnd_amount(money_match.group(1), money_match.group(2))
    parts: List[str] = []
    if pct_val:
        parts.append(f"Giảm {pct_val}%")
    if vnd_val:
        prefix = "Tối đa " if pct_val else "Giảm "
        parts.append(f"{prefix}{format_vnd(vnd_val)}")
    return (", ".join(parts), pct_val, vnd_val)


def parse_min_spend(text: str) -> int:
    m = MIN_SPEND_PATTERN.search(text or "")
    return _parse_vnd_amount(m.group(1), m.group(2)) if m else 0


class Voucher:
    def __init__(
        self,
        platform: str,
        title: str,
        code: str = "",
        discount_text: str = "",
        discount_percent: int = 0,
        discount_vnd: int = 0,
        min_spend_vnd: int = 0,
        expires_at: str = "",
        url: str = "",
        source_name: str = "",
        description: str = "",
    ) -> None:
        self.platform = platform
        self.title = title
        self.code = code
        self.discount_text = discount_text
        self.discount_percent = discount_percent
        self.discount_vnd = discount_vnd
        self.min_spend_vnd = min_spend_vnd
        self.expires_at = expires_at
        self.url = url
        self.source_name = source_name
        self.description = description

    @property
    def fingerprint(self) -> str:
        norm_title = re.sub(r"\s+", " ", self.title.strip().lower())
        norm_code = self.code.strip().upper()
        norm_url = self.url.split("?")[0].strip().lower()
        key = f"{self.platform}|{norm_code}|{norm_title}|{norm_url}"
        return hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]


class FilterConfig:
    def __init__(
        self,
        platforms: Optional[List[str]] = None,
        include_keywords: Optional[List[str]] = None,
        exclude_keywords: Optional[List[str]] = None,
        min_discount_percent: int = 0,
        min_discount_vnd: int = 0,
        max_per_cycle: int = 12,
        require_code: bool = False,
        exclude_url_hosts: Optional[List[str]] = None,
    ) -> None:
        self.platforms = list(ALLOWED_PLATFORMS) if platforms is None else list(platforms)
        self.include_keywords = [] if include_keywords is None else list(include_keywords)
        self.exclude_keywords = (
            ["hết hạn", "expired", "đã kết thúc"]
            if exclude_keywords is None
            else list(exclude_keywords)
        )
        self.min_discount_percent = min_discount_percent
        self.min_discount_vnd = min_discount_vnd
        self.max_per_cycle = max_per_cycle
        self.require_code = bool(require_code)
        self.exclude_url_hosts = (
            [] if exclude_url_hosts is None else [h.lower().strip() for h in exclude_url_hosts if h.strip()]
        )

    def matches(self, v: Voucher) -> bool:
        if self.platforms and v.platform not in self.platforms:
            return False
        if self.require_code and not v.code:
            return False
        if self.exclude_url_hosts and v.url:
            host = urllib.parse.urlparse(v.url).netloc.lower()
            if any(host == h or host.endswith("." + h) for h in self.exclude_url_hosts):
                return False
        hay = f"{v.title} {v.description} {v.code} {v.discount_text}".lower()
        if any(kw.lower() in hay for kw in self.exclude_keywords if kw.strip()):
            return False
        if self.include_keywords:
            if not any(kw.lower() in hay for kw in self.include_keywords if kw.strip()):
                return False
        if self.min_discount_percent > 0 or self.min_discount_vnd > 0:
            pct_ok = self.min_discount_percent > 0 and v.discount_percent >= self.min_discount_percent
            vnd_ok = self.min_discount_vnd > 0 and v.discount_vnd >= self.min_discount_vnd
            if not (pct_ok or vnd_ok):
                return False
        return True


def build_voucher(
    title: str,
    *,
    platform: str = "",
    code: str = "",
    description: str = "",
    url: str = "",
    expires_at: str = "",
    source_name: str = "",
    default_platform: str = "unknown",
) -> Voucher:
    clean_title = html.unescape(re.sub(r"<[^>]+>", " ", title or ""))
    clean_title = re.sub(r"\s+", " ", clean_title).strip()
    clean_desc = html.unescape(re.sub(r"<[^>]+>", " ", description or ""))
    clean_desc = re.sub(r"\s+", " ", clean_desc).strip()[:400]
    combined = f"{clean_title} {clean_desc}"
    resolved_platform = platform.lower().strip() if platform else detect_platform(combined, url, default_platform)
    if resolved_platform not in ALLOWED_PLATFORMS:
        resolved_platform = detect_platform(combined, url, default_platform)
    resolved_code = code.strip().upper() if code else extract_code(combined)
    discount_text, pct_val, vnd_val = parse_discount(combined)
    min_spend = parse_min_spend(combined)
    return Voucher(
        platform=resolved_platform,
        title=clean_title or "(Không có tiêu đề)",
        code=resolved_code,
        discount_text=discount_text,
        discount_percent=pct_val,
        discount_vnd=vnd_val,
        min_spend_vnd=min_spend,
        expires_at=expires_at.strip(),
        url=safe_http_url(url),
        source_name=source_name,
        description=clean_desc,
    )


class VoucherStore:
    """SQLite WAL store for strict cross-restart deduplication."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA synchronous=NORMAL;")
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS vouchers (
                fingerprint TEXT PRIMARY KEY,
                platform TEXT NOT NULL,
                title TEXT NOT NULL,
                code TEXT NOT NULL DEFAULT '',
                discount_text TEXT NOT NULL DEFAULT '',
                url TEXT NOT NULL DEFAULT '',
                source_name TEXT NOT NULL DEFAULT '',
                first_seen_at TEXT NOT NULL,
                notified_at TEXT
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS watchlist (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id TEXT NOT NULL,
                target TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(chat_id, target)
            )
            """
        )
        self.conn.commit()

    def get_meta(self, key: str, default: str = "") -> str:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return str(row[0]) if row is not None else default

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, str(value))
        )
        self.conn.commit()

    def latest(self, platform: Optional[str] = None, limit: int = 5) -> List[Voucher]:
        if platform:
            rows = self.conn.execute(
                """
                SELECT platform, title, code, discount_text, url, source_name, first_seen_at
                FROM vouchers
                WHERE platform = ?
                ORDER BY first_seen_at DESC, rowid DESC
                LIMIT ?
                """,
                (platform, max(1, int(limit))),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """
                SELECT platform, title, code, discount_text, url, source_name, first_seen_at
                FROM vouchers
                ORDER BY first_seen_at DESC, rowid DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
        out: List[Voucher] = []
        for r in rows:
            out.append(
                Voucher(
                    platform=str(r[0]),
                    title=str(r[1]),
                    code=str(r[2]),
                    discount_text=str(r[3]),
                    url=str(r[4]),
                    source_name=str(r[5]),
                    expires_at=str(r[6]),
                )
            )
        return out

    def is_seen(self, fingerprint: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM vouchers WHERE fingerprint = ?", (fingerprint,)
        ).fetchone()
        return row is not None

    def mark_seen(self, v: Voucher, notified: bool) -> None:
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT OR IGNORE INTO vouchers
                (fingerprint, platform, title, code, discount_text, url, source_name, first_seen_at, notified_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                v.fingerprint,
                v.platform,
                v.title,
                v.code,
                v.discount_text,
                v.url,
                v.source_name,
                now,
                now if notified else None,
            ),
        )
        self.conn.commit()

    def stats_by_platform(self) -> Dict[str, int]:
        rows = self.conn.execute(
            "SELECT platform, COUNT(*) FROM vouchers GROUP BY platform ORDER BY platform"
        ).fetchall()
        return {str(r[0]): int(r[1]) for r in rows}

    def prune(self, keep_days: int = 30) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=keep_days)).isoformat(timespec="seconds")
        cur = self.conn.execute("DELETE FROM vouchers WHERE first_seen_at < ?", (cutoff,))
        self.conn.commit()
        return cur.rowcount

    def latest_zero_deals(self, limit: int = 6) -> List[Voucher]:
        rows = self.conn.execute(
            """
            SELECT platform, title, code, discount_text, url, source_name, first_seen_at
            FROM vouchers
            WHERE LOWER(title || ' ' || discount_text) LIKE '%0đ%'
               OR (title || ' ' || discount_text) LIKE '%0Đ%'
               OR LOWER(title || ' ' || discount_text) LIKE '%0d%'
               OR LOWER(title || ' ' || discount_text) LIKE '%1k%'
               OR LOWER(title || ' ' || discount_text) LIKE '%flash sale%'
               OR LOWER(title || ' ' || discount_text) LIKE '%freeship 0%'
            ORDER BY first_seen_at DESC, rowid DESC
            LIMIT ?
            """,
            (max(1, int(limit)),),
        ).fetchall()
        out: List[Voucher] = []
        for r in rows:
            out.append(
                Voucher(
                    platform=str(r[0]),
                    title=str(r[1]),
                    code=str(r[2]),
                    discount_text=str(r[3]),
                    url=str(r[4]),
                    source_name=str(r[5]),
                    expires_at=str(r[6]),
                )
            )
        return out

    def get_by_prefix(self, prefix: str) -> Optional[Tuple[str, Voucher]]:
        clean = (prefix or "").strip().lower()
        if len(clean) < 4:
            return None
        row = self.conn.execute(
            """
            SELECT fingerprint, platform, title, code, discount_text, url, source_name, first_seen_at
            FROM vouchers
            WHERE LOWER(fingerprint) LIKE ?
            ORDER BY first_seen_at DESC, rowid DESC
            LIMIT 1
            """,
            (clean + "%",),
        ).fetchone()
        if row is None:
            return None
        v = Voucher(
            platform=str(row[1]),
            title=str(row[2]),
            code=str(row[3]),
            discount_text=str(row[4]),
            url=str(row[5]),
            source_name=str(row[6]),
            expires_at=str(row[7]),
        )
        return (str(row[0]), v)

    def remove_by_prefix(self, prefix: str) -> int:
        clean = (prefix or "").strip().lower()
        if len(clean) < 4:
            return 0
        cur = self.conn.execute("DELETE FROM vouchers WHERE LOWER(fingerprint) LIKE ?", (clean + "%",))
        self.conn.commit()
        return cur.rowcount

    def add_track(self, chat_id: str, target: str) -> Tuple[bool, int]:
        clean_target = (target or "").strip()
        if not clean_target:
            return (False, 0)
        existing = self.conn.execute(
            "SELECT id FROM watchlist WHERE chat_id = ? AND LOWER(target) = LOWER(?)",
            (str(chat_id), clean_target),
        ).fetchone()
        if existing is not None:
            return (False, int(existing[0]))
        cur = self.conn.execute(
            "INSERT INTO watchlist (chat_id, target, created_at) VALUES (?, ?, ?)",
            (str(chat_id), clean_target, utc_now_iso()),
        )
        self.conn.commit()
        return (True, int(cur.lastrowid or 0))

    def list_tracks(self, chat_id: str) -> List[Tuple[int, str, str]]:
        rows = self.conn.execute(
            "SELECT id, target, created_at FROM watchlist WHERE chat_id = ? ORDER BY id DESC",
            (str(chat_id),),
        ).fetchall()
        return [(int(r[0]), str(r[1]), str(r[2])) for r in rows]

    def remove_track(self, chat_id: str, track_id: int) -> bool:
        cur = self.conn.execute(
            "DELETE FROM watchlist WHERE chat_id = ? AND id = ?",
            (str(chat_id), int(track_id)),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def close(self) -> None:
        self.conn.close()


class HttpClientError(RuntimeError):
    def __init__(self, message: str, status: Optional[int] = None, blocked: bool = False) -> None:
        super().__init__(message)
        self.status = status
        self.blocked = blocked


def http_request(
    url: str,
    *,
    method: str = "GET",
    headers: Optional[Dict[str, str]] = None,
    data: Optional[bytes] = None,
    timeout: int = 12,
) -> bytes:
    if not safe_http_url(url):
        raise HttpClientError(f"Blocked invalid URL scheme: {url}")
    req_headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read(2_500_000)  # Hard 2.5 MB response cap.
    except urllib.error.HTTPError as exc:
        body_hint = ""
        try:
            raw = exc.read(512).decode("utf-8", errors="ignore").lower()
            if any(tok in raw for tok in ("captcha", "cloudflare", "verify you are human", "baxia")):
                body_hint = " (anti-bot/CAPTCHA challenge detected)"
        except Exception:
            pass
        blocked = exc.code in (403, 429, 503) or bool(body_hint)
        raise HttpClientError(f"HTTP {exc.code}{body_hint}", status=exc.code, blocked=blocked) from exc
    except urllib.error.URLError as exc:
        raise HttpClientError(f"Network error: {exc.reason}") from exc


# --- Cryptographic Signing Helpers (Official Affiliate APIs) ---

def sign_shopee_affiliate(app_id: str, timestamp: int, payload_str: str, secret: str) -> str:
    """Shopee Affiliate GraphQL SHA-256 signature: SHA256(AppId + Timestamp + Payload + Secret)."""
    factor = f"{app_id}{timestamp}{payload_str}{secret}"
    return hashlib.sha256(factor.encode("utf-8")).hexdigest()


def sign_lazada_open_api(api_path: str, params: Dict[str, Any], app_secret: str) -> str:
    """Lazada Open Platform HMAC-SHA256 signature (uppercase hex)."""
    sorted_keys = sorted(k for k in params.keys() if k != "sign")
    joined = "".join(f"{k}{params[k]}" for k in sorted_keys)
    base_string = f"{api_path}{joined}"
    return hmac.new(
        app_secret.encode("utf-8"),
        base_string.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest().upper()


# --- Source Adapters ---

def parse_rss_or_atom(xml_bytes: bytes, source_name: str, default_platform: str = "unknown") -> List[Voucher]:
    root = ET.fromstring(xml_bytes)
    results: List[Voucher] = []

    def strip_ns(tag: str) -> str:
        return tag.split("}", 1)[-1].lower()

    root_tag = strip_ns(root.tag)
    if root_tag == "rss" or root.find(".//item") is not None:
        for item in root.findall(".//item"):
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            desc = (item.findtext("description") or "").strip()
            if title:
                results.append(
                    build_voucher(
                        title,
                        description=desc,
                        url=link,
                        source_name=source_name,
                        default_platform=default_platform,
                    )
                )
        return results

    # Atom fallback
    for entry in root.iter():
        if strip_ns(entry.tag) != "entry":
            continue
        title = ""
        desc = ""
        link = ""
        for child in entry:
            ct = strip_ns(child.tag)
            if ct == "title" and child.text:
                title = child.text.strip()
            elif ct in ("summary", "content") and child.text and not desc:
                desc = child.text.strip()
            elif ct == "link":
                href = child.attrib.get("href", "").strip()
                if href:
                    link = href
                elif child.text:
                    link = child.text.strip()
        if title:
            results.append(
                build_voucher(
                    title,
                    description=desc,
                    url=link,
                    source_name=source_name,
                    default_platform=default_platform,
                )
            )
    return results


def parse_json_feed(
    payload: Any,
    source_name: str,
    default_platform: str = "unknown",
    items_path: str = "",
) -> List[Voucher]:
    items = payload
    if items_path:
        for part in items_path.split("."):
            if isinstance(items, dict):
                items = items.get(part)
            else:
                items = []
                break
    elif isinstance(items, dict):
        for candidate in ("data", "items", "vouchers", "offers", "results"):
            if isinstance(items.get(candidate), list):
                items = items[candidate]
                break
    if not isinstance(items, list):
        return []
    out: List[Voucher] = []
    for row in items:
        if not isinstance(row, dict):
            continue
        title = str(row.get("title") or row.get("name") or row.get("offerName") or "").strip()
        if not title:
            continue
        desc = str(row.get("description") or row.get("content") or row.get("note") or "").strip()
        code = str(row.get("code") or row.get("coupon_code") or row.get("voucher_code") or "").strip()
        url = str(row.get("url") or row.get("link") or row.get("offerLink") or row.get("aff_link") or "").strip()
        expires = str(row.get("expires_at") or row.get("end_time") or row.get("expired_date") or "").strip()
        plat = str(row.get("platform") or row.get("merchant") or "").strip()
        out.append(
            build_voucher(
                title,
                platform=plat,
                code=code,
                description=desc,
                url=url,
                expires_at=expires,
                source_name=source_name,
                default_platform=default_platform,
            )
        )
    return out


class VoucherSource:
    name: str = "base"

    def fetch(self) -> List[Voucher]:
        raise NotImplementedError


class RssFeedSource(VoucherSource):
    def __init__(self, name: str, url: str, default_platform: str = "unknown") -> None:
        self.name = name
        self.url = url
        self.default_platform = default_platform

    def fetch(self) -> List[Voucher]:
        raw = http_request(self.url)
        return parse_rss_or_atom(raw, self.name, self.default_platform)


class JsonFeedSource(VoucherSource):
    def __init__(
        self,
        name: str,
        url: str,
        default_platform: str = "unknown",
        items_path: str = "",
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self.name = name
        self.url = url
        self.default_platform = default_platform
        self.items_path = items_path
        self.headers = headers or {}

    def fetch(self) -> List[Voucher]:
        raw = http_request(self.url, headers=self.headers)
        data = json.loads(raw.decode("utf-8"))
        return parse_json_feed(data, self.name, self.default_platform, self.items_path)


class AccesstradeSource(VoucherSource):
    """Official ACCESSTRADE Vietnam Publisher API v1 (/v1/offers_informations)."""

    name = "accesstrade-vn"

    def __init__(
        self,
        api_key: str,
        merchants: Optional[Dict[str, str]] = None,
        limit: int = 30,
        scope: str = "public",
    ) -> None:
        self.api_key = api_key
        self.merchants = merchants or {"shopee": "shopee", "lazada": "lazada", "sendo": "sendo"}
        self.limit = limit
        self.scope = scope

    def fetch(self) -> List[Voucher]:
        headers = {
            "Authorization": f"Token {self.api_key}",
            "Content-Type": "application/json",
        }
        vouchers: List[Voucher] = []
        for platform, merchant_slug in self.merchants.items():
            query = urllib.parse.urlencode(
                {"merchant": merchant_slug, "scope": self.scope, "limit": str(self.limit)}
            )
            url = f"https://api.accesstrade.vn/v1/offers_informations?{query}"
            raw = http_request(url, headers=headers)
            payload = json.loads(raw.decode("utf-8"))
            rows = payload.get("data", []) if isinstance(payload, dict) else []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                coupons = row.get("coupons") or []
                base_title = str(row.get("name") or row.get("title") or "").strip()
                base_desc = str(row.get("content") or row.get("description") or "").strip()
                link = str(row.get("aff_link") or row.get("link") or "").strip()
                end_time = str(row.get("end_time") or "").strip()
                if isinstance(coupons, list) and coupons:
                    for cp in coupons:
                        if not isinstance(cp, dict):
                            continue
                        code = str(cp.get("coupon_code") or "").strip()
                        cp_desc = str(cp.get("coupon_desc") or base_desc).strip()
                        cp_title = base_title or cp_desc[:100]
                        vouchers.append(
                            build_voucher(
                                cp_title,
                                platform=platform,
                                code=code,
                                description=cp_desc,
                                url=link,
                                expires_at=end_time,
                                source_name=self.name,
                                default_platform=platform,
                            )
                        )
                elif base_title:
                    vouchers.append(
                        build_voucher(
                            base_title,
                            platform=platform,
                            description=base_desc,
                            url=link,
                            expires_at=end_time,
                            source_name=self.name,
                            default_platform=platform,
                        )
                    )
        return vouchers


class ShopeeAffiliateSource(VoucherSource):
    """Official Shopee Affiliate Open API (GraphQL, SHA-256 Authorization header)."""

    name = "shopee-affiliate"

    def __init__(
        self,
        app_id: str,
        secret: str,
        endpoint: str = "https://open-api.affiliate.shopee.vn/graphql",
        limit: int = 20,
    ) -> None:
        self.app_id = app_id
        self.secret = secret
        self.endpoint = endpoint
        self.limit = limit

    def fetch(self) -> List[Voucher]:
        query = (
            "{shopeeOfferV2(sortType:1,page:1,limit:%d){nodes{offerName commissionRate "
            "offerLink originalLink periodStartTime periodEndTime}}}" % self.limit
        )
        payload_str = json.dumps({"query": query, "variables": {}}, separators=(",", ":"))
        ts = int(time.time())
        sig = sign_shopee_affiliate(self.app_id, ts, payload_str, self.secret)
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"SHA256 Credential={self.app_id},Timestamp={ts},Signature={sig}",
        }
        raw = http_request(self.endpoint, method="POST", headers=headers, data=payload_str.encode("utf-8"))
        data = json.loads(raw.decode("utf-8"))
        nodes = (
            data.get("data", {}).get("shopeeOfferV2", {}).get("nodes", [])
            if isinstance(data, dict)
            else []
        )
        out: List[Voucher] = []
        for node in nodes:
            if not isinstance(node, dict):
                continue
            end_ts = node.get("periodEndTime")
            expires = ""
            if isinstance(end_ts, (int, float)) and end_ts > 0:
                expires = datetime.fromtimestamp(end_ts, timezone(timedelta(hours=7))).strftime("%d/%m/%Y %H:%M")
            out.append(
                build_voucher(
                    str(node.get("offerName") or ""),
                    platform="shopee",
                    description=f"Hoa hồng/Ưu đãi Shopee Affiliate ({node.get('commissionRate', '')})",
                    url=str(node.get("offerLink") or node.get("originalLink") or ""),
                    expires_at=expires,
                    source_name=self.name,
                    default_platform="shopee",
                )
            )
        return out


class LazadaAffiliateSource(VoucherSource):
    """Official Lazada Open Platform Affiliate API adapter (HMAC-SHA256 signed)."""

    name = "lazada-affiliate"

    def __init__(
        self,
        app_key: str,
        app_secret: str,
        access_token: str = "",
        base_url: str = "https://api.lazada.vn/rest",
        api_path: str = "/marketing/voucher/list",
        limit: int = 20,
    ) -> None:
        self.app_key = app_key
        self.app_secret = app_secret
        self.access_token = access_token
        self.base_url = base_url.rstrip("/")
        self.api_path = api_path
        self.limit = limit

    def fetch(self) -> List[Voucher]:
        params: Dict[str, Any] = {
            "app_key": self.app_key,
            "timestamp": str(int(time.time() * 1000)),
            "sign_method": "sha256",
            "limit": str(self.limit),
        }
        if self.access_token:
            params["access_token"] = self.access_token
        params["sign"] = sign_lazada_open_api(self.api_path, params, self.app_secret)
        url = f"{self.base_url}{self.api_path}?{urllib.parse.urlencode(params)}"
        raw = http_request(url)
        payload = json.loads(raw.decode("utf-8"))
        return parse_json_feed(payload, self.name, default_platform="lazada")


VOUCHER_HINT_KEYWORDS = (
    "voucher", "mã giảm", "ma giam", "freeship", "free ship",
    "giảm ", "giam ", "hoàn xu", "hoan xu", "flash sale", "deal ",
    "mã:", "code:", "coupon", "ưu đãi",
)
URL_EXTRACT_PATTERN = re.compile(r"https?://[^\s<>\"')]+", re.IGNORECASE)
TG_POST_SPLIT = re.compile(r'<div[^>]+class="[^"]*tgme_widget_message_wrap[^"]*"', re.IGNORECASE)
TG_TEXT_PATTERN = re.compile(r'<div[^>]+class="[^"]*tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', re.IGNORECASE | re.DOTALL)
TG_LINK_PATTERN = re.compile(r'<a[^>]+class="[^"]*tgme_widget_message_date[^"]*"[^>]+href="([^"]+)"', re.IGNORECASE)


def normalize_tg_channel(raw: str) -> str:
    s = (raw or "").strip()
    s = re.sub(r"^https?://t\.me/(?:s/)?", "", s, flags=re.IGNORECASE)
    s = s.lstrip("@").split("?")[0].split("/")[0].strip()
    if not re.fullmatch(r"[A-Za-z0-9_]{4,64}", s):
        return ""
    return s


def is_voucher_like(v: Voucher, raw_text: str = "") -> bool:
    if v.code or v.discount_percent > 0 or v.discount_vnd > 0:
        return True
    hay = f"{v.title} {raw_text}".lower()
    return any(tok in hay for tok in VOUCHER_HINT_KEYWORDS)


def pick_best_deal_url(raw_html_or_text: str, fallback_url: str = "") -> str:
    candidates = URL_EXTRACT_PATTERN.findall(html.unescape(raw_html_or_text or ""))
    priority_hosts = ("shopee.vn", "shp.ee", "s.shopee.vn", "lazada.vn", "lzd.co", "s.lazada.vn", "sendo.vn")
    for u in candidates:
        low = u.lower()
        if any(h in low for h in priority_hosts):
            cleaned = safe_http_url(u.rstrip(".,;"))
            if cleaned:
                return cleaned
    for u in candidates:
        if "t.me/" not in u.lower():
            cleaned = safe_http_url(u.rstrip(".,;"))
            if cleaned:
                return cleaned
    return safe_http_url(fallback_url)


def parse_telegram_public_channel(
    html_bytes: bytes,
    source_name: str,
    default_platform: str = "unknown",
) -> List[Voucher]:
    """Parse public Telegram channel web preview HTML (https://t.me/s/<channel>)."""
    page = html_bytes.decode("utf-8", errors="ignore")
    chunks = TG_POST_SPLIT.split(page)
    out: List[Voucher] = []
    for chunk in chunks[1:]:
        tm = TG_TEXT_PATTERN.search(chunk)
        if not tm:
            continue
        raw_html = tm.group(1)
        plain = re.sub(r"<br\s*/?>", " | ", raw_html, flags=re.IGNORECASE)
        plain = html.unescape(re.sub(r"<[^>]+>", " ", plain))
        plain = re.sub(r"\s+", " ", plain).strip()
        if len(plain) < 10:
            continue
        lm = TG_LINK_PATTERN.search(chunk)
        post_link = lm.group(1).strip() if lm else ""
        deal_url = pick_best_deal_url(raw_html, fallback_url=post_link)
        extracted_code = extract_code(plain, raw_html=raw_html)
        title = plain.split("|")[0].strip()[:180]
        v = build_voucher(
            title,
            code=extracted_code,
            description=plain[:400],
            url=deal_url,
            source_name=source_name,
            default_platform=default_platform,
        )
        if is_voucher_like(v, plain):
            out.append(v)
    return out


class TelegramPublicChannelSource(VoucherSource):
    """Reads public Telegram voucher broadcast channels via official t.me/s/ web preview."""

    def __init__(self, name: str, username: str, default_platform: str = "unknown") -> None:
        clean = normalize_tg_channel(username)
        if not clean:
            raise ValueError(f"Invalid Telegram channel username: {username}")
        self.name = name or f"tg:{clean}"
        self.username = clean
        self.default_platform = default_platform

    def fetch(self) -> List[Voucher]:
        url = f"https://t.me/s/{self.username}"
        raw = http_request(url)
        return parse_telegram_public_channel(raw, self.name, self.default_platform)


class DemoSource(VoucherSource):
    """Built-in realistic sample feed for offline end-to-end verification."""

    name = "demo-local"

    def fetch(self) -> List[Voucher]:
        return [
            build_voucher(
                "Shopee Mall giảm 20% tối đa 100k đơn từ 250k - Mã: SHP20MALL",
                platform="shopee",
                code="SHP20MALL",
                description="Áp dụng toàn ngành Điện tử & Gia dụng khung giờ 12h-24h.",
                url="https://shopee.vn/m/ma-giam-gia",
                expires_at="Hôm nay 23:59",
                source_name=self.name,
            ),
            build_voucher(
                "Lazada Freeship Max + giảm 50k đơn từ 199k - Mã: LZD50MAX",
                platform="lazada",
                code="LZD50MAX",
                description="Dùng cho đơn hàng LazMall có gắn nhãn Voucher Tích Lũy.",
                url="https://www.lazada.vn/wow/gcp/route/lazada/vn/upr_1000345_lazada/channel/vn/upr-router/vn",
                expires_at="Hết ngày mai",
                source_name=self.name,
            ),
            build_voucher(
                "Sendo giảm 30k đơn từ 149k Freeship toàn quốc - Mã: SENDO30K",
                platform="sendo",
                code="SENDO30K",
                description="Áp dụng thanh toán SenPay / ví điện tử trên app Sendo.",
                url="https://www.sendo.vn/khuyen-mai",
                expires_at="3 ngày tới",
                source_name=self.name,
            ),
            # Intentional duplicate (same code/title/url) to demonstrate SQLite dedup.
            build_voucher(
                "Shopee Mall giảm 20% tối đa 100k đơn từ 250k - Mã: SHP20MALL",
                platform="shopee",
                code="SHP20MALL",
                description="Bản trùng để kiểm chứng bộ lọc chống spam.",
                url="https://shopee.vn/m/ma-giam-gia",
                source_name=self.name,
            ),
            # Intentional expired voucher to demonstrate keyword filter.
            build_voucher(
                "Shopee giảm 90% đã hết hạn - Mã: EXPIRED99",
                platform="shopee",
                code="EXPIRED99",
                description="Mẫu kiểm thử bộ lọc từ khóa loại trừ.",
                url="https://shopee.vn/",
                source_name=self.name,
            ),
        ]


# --- Notification Formatters & Senders ---

def format_console_message(v: Voucher) -> str:
    meta = PLATFORM_META.get(v.platform, PLATFORM_META["unknown"])
    lines = [f"{meta['badge']} [{meta['label'].upper()}] {v.title}"]
    details: List[str] = []
    if v.discount_text:
        details.append(f"Ưu đãi: {v.discount_text}")
    if v.min_spend_vnd:
        details.append(f"Đơn từ: {format_vnd(v.min_spend_vnd)}")
    if v.code:
        details.append(f"Mã: {v.code}")
    if v.expires_at:
        details.append(f"HSD: {v.expires_at}")
    if details:
        lines.append("   " + " | ".join(details))
    if v.url:
        lines.append(f"   Link: {v.url}")
    return "\n".join(lines)


def format_telegram_html(v: Voucher) -> str:
    meta = PLATFORM_META.get(v.platform, PLATFORM_META["unknown"])
    lines = [f"{meta['badge']} <b>[{html.escape(meta['label'].upper())}]</b> {html.escape(v.title)}"]
    if v.discount_text:
        lines.append(f"💸 <b>Ưu đãi:</b> {html.escape(v.discount_text)}")
    if v.min_spend_vnd:
        lines.append(f"🛒 <b>Đơn tối thiểu:</b> {html.escape(format_vnd(v.min_spend_vnd))}")
    if v.code:
        lines.append(f"🎟️ <b>Mã (chạm để chép):</b> <code>{html.escape(v.code)}</code>")
    else:
        lines.append("🎟️ <b>Loại mã:</b> Lưu trên banner / ví (không có mã chữ)")
    if v.expires_at:
        lines.append(f"⏳ <b>HSD:</b> {html.escape(v.expires_at)}")
    if v.url:
        safe_link = html.escape(v.url, quote=True)
        host = urllib.parse.urlparse(v.url).netloc.lower()
        direct_hosts = ("shopee.vn", "shp.ee", "lazada.vn", "lzd.co", "sendo.vn")
        if any(host == h or host.endswith("." + h) for h in direct_hosts):
            link_label = "Mở thẳng sàn lấy mã"
        else:
            link_label = f"Mở trang trung gian ({html.escape(host)})"
        lines.append(f'🔗 <a href="{safe_link}">{link_label}</a>')
    lines.append(f"🔎 Chi tiết: /detail_{v.fingerprint[:8]}")
    return "\n".join(lines)


def build_discord_payload(v: Voucher) -> Dict[str, Any]:
    meta = PLATFORM_META.get(v.platform, PLATFORM_META["unknown"])
    fields: List[Dict[str, Any]] = []
    if v.code:
        fields.append({"name": "Mã giảm giá", "value": f"`{v.code}`", "inline": True})
    if v.discount_text:
        fields.append({"name": "Ưu đãi", "value": v.discount_text, "inline": True})
    if v.min_spend_vnd:
        fields.append({"name": "Đơn tối thiểu", "value": format_vnd(v.min_spend_vnd), "inline": True})
    if v.expires_at:
        fields.append({"name": "HSD", "value": v.expires_at, "inline": True})
    embed: Dict[str, Any] = {
        "title": f"{meta['badge']} [{meta['label']}] {v.title}"[:250],
        "description": (v.description or "")[:300],
        "color": meta["color"],
        "fields": fields,
        "footer": {"text": f"Nguồn: {v.source_name or 'voucher-bot'}"},
    }
    if v.url:
        embed["url"] = v.url
    return {"username": "Voucher Bot VN", "embeds": [embed]}


class Notifier:
    name = "base"

    def send(self, v: Voucher) -> bool:
        raise NotImplementedError


class ConsoleNotifier(Notifier):
    name = "console"

    def send(self, v: Voucher) -> bool:
        print(format_console_message(v))
        print("-" * 60)
        return True


def send_telegram_text(bot_token: str, chat_id: str, text_html: str) -> bool:
    endpoint = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = {
        "chat_id": str(chat_id),
        "text": text_html,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    body = json.dumps(payload).encode("utf-8")
    try:
        http_request(endpoint, method="POST", headers={"Content-Type": "application/json"}, data=body)
        return True
    except HttpClientError as exc:
        # Never log bot token URL.
        logging.error("Telegram send failed: %s", exc)
        return False


ALLOWED_SHOPEE_HOSTS = ("shopee.vn", "www.shopee.vn", "s.shopee.vn", "shp.ee", "vn.shp.ee")
SHOPEE_SHORT_HOSTS = ("s.shopee.vn", "shp.ee", "vn.shp.ee")
SHOPEE_SLUG_ID_RE = re.compile(r"-i\.(\d+)\.(\d+)(?:/|$)")
SHOPEE_PROD_ID_RE = re.compile(r"^/product/(\d+)/(\d+)(?:/|$)")


def is_allowed_shopee_url(raw_url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse((raw_url or "").strip())
        if parsed.scheme not in ("http", "https"):
            return False
        host = (parsed.hostname or "").lower()
        return host in ALLOWED_SHOPEE_HOSTS
    except Exception:
        return False


def extract_first_shopee_url(text: str) -> str:
    if not text:
        return ""
    for candidate in URL_EXTRACT_PATTERN.findall(text):
        cleaned = candidate.rstrip("),.;!?")
        if is_allowed_shopee_url(cleaned):
            return cleaned
    return ""


def parse_shopee_product_url(raw_url: str) -> Optional[Dict[str, str]]:
    if not is_allowed_shopee_url(raw_url):
        return None
    parsed = urllib.parse.urlparse(raw_url.strip())
    m = SHOPEE_SLUG_ID_RE.search(parsed.path)
    if not m:
        m = SHOPEE_PROD_ID_RE.search(parsed.path)
    if not m:
        return None
    shop_id = m.group(1)
    item_id = m.group(2)
    return {
        "shop_id": shop_id,
        "item_id": item_id,
        "canonical_url": f"https://shopee.vn/product/{shop_id}/{item_id}",
    }


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


def resolve_shopee_short_url(raw_url: str, timeout: int = 5) -> str:
    current = (raw_url or "").strip()
    opener = urllib.request.build_opener(_NoRedirectHandler())
    for _ in range(4):
        if not is_allowed_shopee_url(current):
            break
        parsed = urllib.parse.urlparse(current)
        host = (parsed.hostname or "").lower()
        if host not in SHOPEE_SHORT_HOSTS:
            return current
        req = urllib.request.Request(current, method="HEAD", headers={"User-Agent": USER_AGENT})
        try:
            with opener.open(req, timeout=timeout) as resp:
                location = resp.headers.get("Location")
        except urllib.error.HTTPError as exc:
            location = exc.headers.get("Location") if exc.headers else None
        except Exception:
            break
        if not location:
            break
        next_url = urllib.parse.urljoin(current, location)
        if not is_allowed_shopee_url(next_url):
            break
        current = next_url
    return current


def register_telegram_commands(bot_token: str) -> bool:
    endpoint = f"https://api.telegram.org/bot{bot_token}/setMyCommands"
    payload = {
        "commands": [
            {"command": "all", "description": "Xem mã giảm giá mới nhất (cả 3 sàn)"},
            {"command": "0d", "description": "Săn deal 0Đ & Flash Sale mới nhất"},
            {"command": "voucher", "description": "Khung giờ vàng săn mã Shopee"},
            {"command": "shopee", "description": "Xem voucher Shopee mới nhất"},
            {"command": "lazada", "description": "Xem voucher Lazada mới nhất"},
            {"command": "sendo", "description": "Xem voucher Sendo mới nhất"},
            {"command": "track", "description": "Theo dõi từ khóa hoặc link Shopee"},
            {"command": "mytracks", "description": "Xem danh sách đang theo dõi"},
            {"command": "check", "description": "Quét nguồn ngay lập tức"},
            {"command": "stats", "description": "Thống kê số mã đã lưu"},
            {"command": "help", "description": "Hướng dẫn dùng bot"},
        ]
    }
    try:
        http_request(
            endpoint,
            method="POST",
            headers={"Content-Type": "application/json"},
            data=json.dumps(payload).encode("utf-8"),
        )
        return True
    except HttpClientError as exc:
        logging.error("Failed to register Telegram commands: %s", exc)
        return False


def _format_voucher_list_reply(platform: Optional[str], vouchers: List[Voucher], has_sources: bool) -> str:
    label = PLATFORM_META[platform]["label"] if platform in PLATFORM_META else "Shopee · Lazada · Sendo"
    if not vouchers:
        hint = (
            "\n\n💡 Bấm /check để quét ngay."
            if has_sources
            else "\n\n⚠️ Chưa gắn nguồn lấy mã nào. Thêm kênh Telegram công khai (<code>telegram_channels</code>) hoặc RSS/JSON vào <code>config.json</code>, hoặc <code>ACCESSTRADE_API_KEY</code> vào <code>.env</code> nhé!"
        )
        return f"📭 Chưa có voucher <b>{html.escape(label)}</b> mới trong kho.{hint}"
    blocks = [f"🔥 <b>Voucher {html.escape(label)} mới nhất ({len(vouchers)}):</b>"]
    for v in vouchers:
        blocks.append(format_telegram_html(v))
    return "\n\n".join(blocks)[:3900]


def process_telegram_updates(
    bot_token: str,
    owner_chat_id: str,
    store: VoucherStore,
    sources: List[VoucherSource],
    flt: FilterConfig,
    notifiers: List[Notifier],
    long_poll_timeout: int = 0,
    send_fn: Optional[Callable[[str, str, str], bool]] = None,
    updates_override: Optional[List[Dict[str, Any]]] = None,
) -> int:
    """Handle Telegram bot commands (/shopee, /lazada, /sendo, /all, /check, /stats)
    and capture voucher posts from any group/channel where the bot is added."""
    sender = send_fn or send_telegram_text
    if updates_override is not None:
        updates = updates_override
    else:
        offset_raw = store.get_meta("tg_update_offset", "0")
        offset = int(offset_raw) if offset_raw.isdigit() else 0
        qs = urllib.parse.urlencode({"timeout": str(long_poll_timeout), "offset": str(offset)})
        endpoint = f"https://api.telegram.org/bot{bot_token}/getUpdates?{qs}"
        try:
            raw = http_request(endpoint, timeout=max(12, long_poll_timeout + 10))
            parsed = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            logging.warning("Telegram getUpdates skipped: %s", exc)
            return 0
        if not isinstance(parsed, dict) or not parsed.get("ok"):
            return 0
        updates = parsed.get("result") or []

    handled = 0
    max_uid = 0
    owner_str = str(owner_chat_id).strip()

    for upd in updates:
        if not isinstance(upd, dict):
            continue
        uid = int(upd.get("update_id") or 0)
        if uid > max_uid:
            max_uid = uid
        msg = upd.get("message") or upd.get("channel_post") or upd.get("edited_channel_post")
        if not isinstance(msg, dict):
            continue
        chat = msg.get("chat") or {}
        chat_id = str(chat.get("id") or "")
        text = str(msg.get("text") or msg.get("caption") or "").strip()
        if not chat_id or not text:
            continue

        # Capture vouchers shared inside any Telegram group/channel the bot belongs to.
        if owner_str and chat_id != owner_str:
            entities = msg.get("entities") or msg.get("caption_entities") or []
            entity_urls = " ".join(str(e.get("url") or "") for e in entities if isinstance(e, dict))
            kb_urls: List[str] = []
            markup = msg.get("reply_markup") or {}
            if isinstance(markup, dict):
                for row in markup.get("inline_keyboard") or []:
                    if not isinstance(row, list):
                        continue
                    for btn in row:
                        if isinstance(btn, dict) and btn.get("url"):
                            kb_urls.append(str(btn["url"]))
            entity_code = ""
            for e in entities:
                if isinstance(e, dict) and e.get("type") in ("code", "pre"):
                    off = int(e.get("offset") or 0)
                    ln = int(e.get("length") or 0)
                    if ln > 0:
                        cand = text[off:off + ln].strip().upper()
                        if _is_valid_voucher_code(cand):
                            entity_code = cand
                            break
            if not entity_code:
                entity_code = extract_code(text)
            chat_title = str(chat.get("title") or chat.get("username") or f"chat:{chat_id}")
            deal_url = pick_best_deal_url(f"{text} {entity_urls} {' '.join(kb_urls)}")
            title = text.splitlines()[0].strip()[:180]
            v = build_voucher(
                title,
                code=entity_code,
                description=text[:400],
                url=deal_url,
                source_name=f"tg-group:{chat_title}",
            )
            if is_voucher_like(v, text) and (v.platform in ALLOWED_PLATFORMS or bool(entity_code)):
                if not store.is_seen(v.fingerprint) and flt.matches(v):
                    ok = sender(bot_token, owner_str, format_telegram_html(v))
                    store.mark_seen(v, notified=ok)
                    handled += 1
            continue

        # Private commands and Shopee link inspector from owner chat.
        if not text.startswith("/"):
            shopee_url = extract_first_shopee_url(text)
            if shopee_url:
                handled += 1
                resolved = resolve_shopee_short_url(shopee_url)
                info = parse_shopee_product_url(resolved)
                if info:
                    sender(
                        bot_token,
                        chat_id,
                        "✅ <b>LINK SHOPEE SẠCH</b>\n"
                        f"• <b>Shop ID:</b> <code>{info['shop_id']}</code>\n"
                        f"• <b>Item ID:</b> <code>{info['item_id']}</code>\n"
                        f"• <b>Link chuẩn:</b> {html.escape(info['canonical_url'])}",
                    )
                else:
                    sender(
                        bot_token,
                        chat_id,
                        f"🔗 <b>Link Shopee:</b> {html.escape(resolved)}\n"
                        "ℹ️ Link sự kiện/shop (không chứa ShopID/ItemID sản phẩm).",
                    )
            continue
        parts = text.split(None, 1)
        cmd = parts[0].split("@")[0].lower()
        arg_text = parts[1].strip() if len(parts) > 1 else ""
        handled += 1
        if cmd in ("/start", "/help"):
            src_names = ", ".join(s.name for s in sources) if sources else "chưa cấu hình"
            sender(
                bot_token,
                chat_id,
                "🤖 <b>Bot Săn Voucher &amp; Deal 0Đ (Shopee · Lazada · Sendo)</b>\n\n"
                "/all — Mã mới nhất cả 3 sàn\n"
                "/0d — Deal 0Đ &amp; Flash Sale\n"
                "/voucher — Khung giờ vàng săn mã Shopee\n"
                "/shopee · /lazada · /sendo — Mã theo từng sàn\n"
                "/track &lt;từ khóa&gt; — Theo dõi deal/từ khóa\n"
                "/mytracks · /untrack &lt;id&gt; — Quản lý theo dõi\n"
                "/adddeal Tên | Giá | URL — Thêm deal thủ công\n"
                "/deldeal &lt;mã_fp&gt; — Xóa deal theo fingerprint\n"
                "/check — Quét nguồn ngay lập tức\n"
                "/stats — Thống kê kho mã\n"
                "🔗 <i>Hoặc dán link Shopee bất kỳ để bóc ShopID/ItemID &amp; lọc link sạch!</i>\n\n"
                f"📡 <b>Nguồn đang bật:</b> {html.escape(src_names)}",
            )
        elif cmd in ("/0d", "/deals"):
            zero_list = store.latest_zero_deals(6)
            if not zero_list:
                sender(
                    bot_token,
                    chat_id,
                    "😴 Chưa có deal 0Đ/Flash Sale nào trong kho.\n"
                    "💡 Dùng <code>/adddeal Tên deal | 0Đ | https://shopee.vn/...</code> hoặc /check để quét thêm.",
                )
            else:
                blocks = [f"🔥 <b>Deal 0Đ &amp; Flash Sale ({len(zero_list)}):</b>"]
                for v in zero_list:
                    blocks.append(format_telegram_html(v))
                sender(bot_token, chat_id, "\n\n".join(blocks)[:3900])
        elif cmd == "/voucher":
            sender(
                bot_token,
                chat_id,
                "🎟️ <b>KHUNG GIỜ VÀNG SĂN MÃ SHOPEE</b>\n\n"
                "• <b>00:00</b>: Reset mã Freeship 0Đ + Mã toàn sàn 15%-50%\n"
                "• <b>09:00 &amp; 12:00</b>: Flash Sale 0Đ/1K &amp; Voucher Shopee Live\n"
                "• <b>15:00 &amp; 18:00</b>: Mã Shopee Video giảm 50% (tối đa 25K-30K)\n"
                "• <b>20:00 &amp; 21:00</b>: Xả kho Live &amp; mã ngành hàng\n\n"
                "🔗 <a href=\"https://shopee.vn/m/ma-giam-gia\">Mở trang Mã Giảm Giá Shopee</a>",
            )
        elif cmd == "/track":
            if not arg_text:
                sender(bot_token, chat_id, "⚠️ Cú pháp: <code>/track tai nghe 0d</code>")
            else:
                added, trk_id = store.add_track(chat_id, arg_text)
                if added:
                    sender(bot_token, chat_id, f"📌 Đã thêm theo dõi #{trk_id}: <b>{html.escape(arg_text)}</b>")
                else:
                    sender(bot_token, chat_id, f"ℹ️ Mục này đã có trong danh sách (#{trk_id}).")
        elif cmd == "/mytracks":
            tracks = store.list_tracks(chat_id)
            if not tracks:
                sender(bot_token, chat_id, "📭 Chưa theo dõi mục nào. Dùng <code>/track &lt;từ khóa&gt;</code>.")
            else:
                lines = ["📌 <b>DANH SÁCH ĐANG THEO DÕI</b>"]
                for tid, tgt, _ in tracks:
                    lines.append(f"• <code>#{tid}</code> — {html.escape(tgt)}")
                lines.append("\n💡 Xóa bằng: <code>/untrack &lt;id&gt;</code>")
                sender(bot_token, chat_id, "\n".join(lines))
        elif cmd == "/untrack":
            clean_id = arg_text.lstrip("#").strip()
            if not clean_id.isdigit():
                sender(bot_token, chat_id, "⚠️ Cú pháp: <code>/untrack &lt;id&gt;</code>")
            else:
                ok = store.remove_track(chat_id, int(clean_id))
                sender(bot_token, chat_id, f"🗑️ Đã xóa theo dõi #{clean_id}." if ok else "❌ Không tìm thấy ID này.")
        elif cmd == "/adddeal":
            deal_parts = [p.strip() for p in arg_text.split("|")]
            if len(deal_parts) < 3 or not deal_parts[0] or not deal_parts[1] or not safe_http_url(deal_parts[2]):
                sender(bot_token, chat_id, "⚠️ Cú pháp: <code>/adddeal Tên deal | 0Đ | https://shopee.vn/...</code>")
            else:
                v = build_voucher(
                    deal_parts[0],
                    platform=detect_platform(deal_parts[2], deal_parts[0]),
                    description=deal_parts[1],
                    url=safe_http_url(deal_parts[2]),
                    source_name="manual-tg",
                )
                if not v.discount_text:
                    v.discount_text = deal_parts[1]
                store.mark_seen(v, notified=True)
                sender(
                    bot_token,
                    chat_id,
                    f"✅ Đã lưu deal mới (<code>{v.fingerprint[:8]}</code>):\n{format_telegram_html(v)}",
                )
        elif cmd == "/deldeal":
            if len(arg_text) < 4:
                sender(bot_token, chat_id, "⚠️ Nhập ít nhất 4 ký tự đầu của fingerprint: <code>/deldeal abcd1234</code>")
            else:
                removed = store.remove_by_prefix(arg_text)
                sender(bot_token, chat_id, f"🗑️ Đã xóa {removed} deal khớp mã." if removed else "❌ Không tìm thấy deal.")
        elif cmd == "/detail" or cmd.startswith("/detail_"):
            fp_prefix = cmd.split("_", 1)[1] if cmd.startswith("/detail_") else arg_text
            found = store.get_by_prefix(fp_prefix)
            if not found:
                sender(bot_token, chat_id, "❌ Không tìm thấy mã với ID này.")
            else:
                full_fp, fv = found
                detail_lines = [
                    format_telegram_html(fv),
                    f"📡 <b>Nguồn:</b> <code>{html.escape(fv.source_name or 'N/A')}</code>",
                    f"🆔 <b>Fingerprint:</b> <code>{html.escape(full_fp[:12])}</code>",
                ]
                sender(bot_token, chat_id, "\n".join(detail_lines))
        elif cmd in ("/shopee", "/lazada", "/sendo"):
            plat = cmd.lstrip("/")
            sender(bot_token, chat_id, _format_voucher_list_reply(plat, store.latest(plat, 5), bool(sources)))
        elif cmd in ("/all", "/moi", "/latest"):
            sender(bot_token, chat_id, _format_voucher_list_reply(None, store.latest(None, 6), bool(sources)))
        elif cmd == "/stats":
            st = store.stats_by_platform()
            total = sum(st.values())
            lines = [f"📊 <b>Tổng voucher đã lưu: {total}</b>"]
            for p in ALLOWED_PLATFORMS:
                lines.append(f"{PLATFORM_META[p]['badge']} {PLATFORM_META[p]['label']}: <b>{st.get(p, 0)}</b>")
            src_names = ", ".join(s.name for s in sources) if sources else "chưa có"
            lines.append(f"\n📡 Nguồn: {html.escape(src_names)}")
            sender(bot_token, chat_id, "\n".join(lines))
        elif cmd == "/check":
            if not sources:
                sender(
                    bot_token,
                    chat_id,
                    "⚠️ Chưa có nguồn voucher nào được bật. Thêm <code>telegram_channels</code> / <code>rss_feeds</code> vào <code>config.json</code> hoặc <code>ACCESSTRADE_API_KEY</code> vào <code>.env</code> nhé!",
                )
            else:
                rep = run_cycle(sources, store, flt, notifiers)
                sender(
                    bot_token,
                    chat_id,
                    f"✅ <b>Đã quét xong!</b>\nThu về: {rep.fetched} | Khớp lọc: {rep.matched} | Mới gửi: {rep.sent} | Trùng: {rep.duplicates} | Lỗi: {rep.errors}",
                )

    if max_uid > 0 and updates_override is None:
        store.set_meta("tg_update_offset", str(max_uid + 1))
    return handled


class TelegramNotifier(Notifier):
    name = "telegram"

    def __init__(self, bot_token: str, chat_id: str) -> None:
        self.bot_token = bot_token
        self.chat_id = chat_id

    def send(self, v: Voucher) -> bool:
        return send_telegram_text(self.bot_token, self.chat_id, format_telegram_html(v))


class DiscordNotifier(Notifier):
    name = "discord"

    def __init__(self, webhook_url: str) -> None:
        self.webhook_url = webhook_url

    def send(self, v: Voucher) -> bool:
        body = json.dumps(build_discord_payload(v)).encode("utf-8")
        try:
            http_request(self.webhook_url, method="POST", headers={"Content-Type": "application/json"}, data=body)
            return True
        except HttpClientError as exc:
            logging.error("Discord webhook send failed: %s", exc)
            return False


class WindowsToastNotifier(Notifier):
    name = "windows-toast"

    def send(self, v: Voucher) -> bool:
        if os.name != "nt":
            return False
        meta = PLATFORM_META.get(v.platform, PLATFORM_META["unknown"])
        title = f"[{meta['label']}] {v.code or v.discount_text or 'Voucher mới'}"
        body = v.title
        ps_title = title.replace("'", "''")[:80]
        ps_body = body.replace("'", "''")[:180]
        script = (
            "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null; "
            "$t = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02); "
            f"$x = $t.GetElementsByTagName('text'); $x.Item(0).AppendChild($t.CreateTextNode('{ps_title}')) > $null; "
            f"$x.Item(1).AppendChild($t.CreateTextNode('{ps_body}')) > $null; "
            "$toast = [Windows.UI.Notifications.ToastNotification]::new($t); "
            "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('VoucherBotVN').Show($toast);"
        )
        try:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", script],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=8,
                check=False,
            )
            return res.returncode == 0
        except Exception as exc:
            logging.debug("Windows toast unavailable: %s", exc)
            return False


# --- Env & Config Loader ---

def load_dotenv(env_path: Path) -> None:
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def load_config(config_path: Path) -> Dict[str, Any]:
    if not config_path.exists():
        return {}
    return json.loads(config_path.read_text(encoding="utf-8"))


def build_filter_config(cfg: Dict[str, Any]) -> FilterConfig:
    raw = cfg.get("filters") or {}
    platforms = [str(p).lower().strip() for p in raw.get("platforms", ALLOWED_PLATFORMS)]
    return FilterConfig(
        platforms=[p for p in platforms if p in ALLOWED_PLATFORMS] or list(ALLOWED_PLATFORMS),
        include_keywords=[str(k) for k in raw.get("include_keywords", [])],
        exclude_keywords=[str(k) for k in raw.get("exclude_keywords", ["hết hạn", "expired", "đã kết thúc"])],
        min_discount_percent=int(raw.get("min_discount_percent", 0) or 0),
        min_discount_vnd=int(raw.get("min_discount_vnd", 0) or 0),
        max_per_cycle=max(1, int(raw.get("max_per_cycle", 12) or 12)),
        require_code=bool(raw.get("require_code", False)),
        exclude_url_hosts=[str(h) for h in raw.get("exclude_url_hosts", [])],
    )


def build_sources(cfg: Dict[str, Any], demo: bool = False) -> List[VoucherSource]:
    if demo:
        return [DemoSource()]
    sources: List[VoucherSource] = []

    at_cfg = cfg.get("accesstrade") or {}
    at_key = os.environ.get("ACCESSTRADE_API_KEY", "").strip()
    if at_cfg.get("enabled", True) and at_key:
        sources.append(
            AccesstradeSource(
                api_key=at_key,
                merchants=at_cfg.get("merchants") or {"shopee": "shopee", "lazada": "lazada", "sendo": "sendo"},
                limit=int(at_cfg.get("limit", 30)),
                scope=str(at_cfg.get("scope", "public")),
            )
        )

    sp_cfg = cfg.get("shopee_affiliate") or {}
    sp_id = os.environ.get("SHOPEE_AFFILIATE_APP_ID", "").strip()
    sp_secret = os.environ.get("SHOPEE_AFFILIATE_SECRET", "").strip()
    if sp_cfg.get("enabled", True) and sp_id and sp_secret:
        sources.append(
            ShopeeAffiliateSource(
                app_id=sp_id,
                secret=sp_secret,
                endpoint=str(sp_cfg.get("endpoint", "https://open-api.affiliate.shopee.vn/graphql")),
                limit=int(sp_cfg.get("limit", 20)),
            )
        )

    lz_cfg = cfg.get("lazada_affiliate") or {}
    lz_key = os.environ.get("LAZADA_APP_KEY", "").strip()
    lz_secret = os.environ.get("LAZADA_APP_SECRET", "").strip()
    if lz_cfg.get("enabled", True) and lz_key and lz_secret:
        sources.append(
            LazadaAffiliateSource(
                app_key=lz_key,
                app_secret=lz_secret,
                access_token=os.environ.get("LAZADA_ACCESS_TOKEN", "").strip(),
                base_url=str(lz_cfg.get("base_url", "https://api.lazada.vn/rest")),
                api_path=str(lz_cfg.get("api_path", "/marketing/voucher/list")),
                limit=int(lz_cfg.get("limit", 20)),
            )
        )

    for feed in cfg.get("rss_feeds") or []:
        if isinstance(feed, dict) and feed.get("enabled", True) and feed.get("url"):
            sources.append(
                RssFeedSource(
                    name=str(feed.get("name") or "rss-feed"),
                    url=str(feed["url"]),
                    default_platform=str(feed.get("platform") or "unknown").lower(),
                )
            )

    for feed in cfg.get("json_feeds") or []:
        if isinstance(feed, dict) and feed.get("enabled", True) and feed.get("url"):
            sources.append(
                JsonFeedSource(
                    name=str(feed.get("name") or "json-feed"),
                    url=str(feed["url"]),
                    default_platform=str(feed.get("platform") or "unknown").lower(),
                    items_path=str(feed.get("items_path") or ""),
                )
            )

    for ch in cfg.get("telegram_channels") or []:
        if isinstance(ch, dict) and ch.get("enabled", True) and ch.get("username"):
            try:
                sources.append(
                    TelegramPublicChannelSource(
                        name=str(ch.get("name") or f"tg:{ch['username']}"),
                        username=str(ch["username"]),
                        default_platform=str(ch.get("platform") or "unknown").lower(),
                    )
                )
            except ValueError as exc:
                logging.warning("Skipping invalid telegram_channels entry: %s", exc)

    return sources


def build_notifiers(cfg: Dict[str, Any], force_console: bool = False) -> List[Notifier]:
    ncfg = cfg.get("notifications") or {}
    notifiers: List[Notifier] = []
    if force_console or ncfg.get("console", True):
        notifiers.append(ConsoleNotifier())
    if ncfg.get("windows_toast", False) and os.name == "nt":
        notifiers.append(WindowsToastNotifier())
    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if ncfg.get("telegram", True) and tg_token and tg_chat:
        notifiers.append(TelegramNotifier(tg_token, tg_chat))
    discord_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if ncfg.get("discord", True) and discord_url:
        notifiers.append(DiscordNotifier(discord_url))
    return notifiers


# --- Core Runner ---

class CycleReport:
    def __init__(
        self,
        fetched: int = 0,
        matched: int = 0,
        sent: int = 0,
        duplicates: int = 0,
        errors: int = 0,
    ) -> None:
        self.fetched = fetched
        self.matched = matched
        self.sent = sent
        self.duplicates = duplicates
        self.errors = errors


def run_cycle(
    sources: List[VoucherSource],
    store: VoucherStore,
    flt: FilterConfig,
    notifiers: List[Notifier],
    backoff_until: Optional[Dict[str, float]] = None,
    fail_counts: Optional[Dict[str, int]] = None,
    now_fn: Callable[[], float] = time.monotonic,
) -> CycleReport:
    report = CycleReport()
    now = now_fn()
    for src in sources:
        if backoff_until and now < backoff_until.get(src.name, 0.0):
            remaining = int(backoff_until[src.name] - now)
            logging.info("Skipping %s (cooldown %ss remaining)", src.name, remaining)
            continue
        try:
            items = src.fetch()
            if fail_counts is not None:
                fail_counts[src.name] = 0
            if backoff_until is not None:
                backoff_until.pop(src.name, None)
        except HttpClientError as exc:
            report.errors += 1
            count = (fail_counts.get(src.name, 0) + 1) if fail_counts is not None else 1
            if fail_counts is not None:
                fail_counts[src.name] = count
            # Respect anti-bot / rate-limit blocks strictly with longer cooldown (no bypass).
            wait_sec = min(3600, (300 if exc.blocked else 60) * (2 ** min(count - 1, 4)))
            if backoff_until is not None:
                backoff_until[src.name] = now + wait_sec
            logging.warning("Source %s skipped (%s). Cooldown %ss.", src.name, exc, wait_sec)
            continue
        except Exception as exc:
            report.errors += 1
            logging.error("Source %s failed: %s", src.name, exc)
            continue

        report.fetched += len(items)
        for v in items:
            if store.is_seen(v.fingerprint):
                report.duplicates += 1
                continue
            if not flt.matches(v):
                store.mark_seen(v, notified=False)
                continue
            report.matched += 1
            if report.sent >= flt.max_per_cycle:
                # Defer excess matches so next cycle sends them without spamming.
                continue
            delivered = False
            for notifier in notifiers:
                try:
                    if notifier.send(v):
                        delivered = True
                except Exception as exc:
                    logging.error("Notifier %s error: %s", notifier.name, exc)
            store.mark_seen(v, notified=delivered)
            if delivered:
                report.sent += 1
    return report


def setup_logging(log_path: Path, verbose: bool = False) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    level = logging.DEBUG if verbose else logging.INFO
    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    fh = RotatingFileHandler(str(log_path), maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(sh)
    root.addHandler(fh)


def main(argv: Optional[List[str]] = None) -> int:
    base_dir = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description="Bot auto thông báo voucher Shopee, Lazada, Sendo")
    parser.add_argument("--config", type=Path, default=base_dir / "config.json")
    parser.add_argument("--env", type=Path, default=base_dir / ".env")
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--once", action="store_true", help="Chạy 1 lượt rồi thoát")
    parser.add_argument("--demo", action="store_true", help="Chạy dữ liệu mẫu Shopee/Lazada/Sendo để test luồng")
    parser.add_argument("--test-notify", action="store_true", help="Gửi 1 tin nhắn thử tới mọi kênh đã cấu hình")
    parser.add_argument("--poll-tg", action="store_true", help="Đọc và trả lời lệnh Telegram 1 lượt")
    parser.add_argument("--bot", action="store_true", help="Chạy long-poll trả lời lệnh Telegram liên tục")
    parser.add_argument("--set-commands", action="store_true", help="Đăng ký menu lệnh /shopee /lazada /sendo lên Telegram")
    parser.add_argument("--stats", action="store_true", help="Xem thống kê voucher đã lưu")
    parser.add_argument("--interval", type=int, default=0, help="Chu kỳ quét (giây), mặc định đọc từ config.json")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    load_dotenv(args.env)
    cfg = load_config(args.config)
    setup_logging(base_dir / "data" / "bot.log", verbose=args.verbose)

    default_db = base_dir / "data" / ("demo_vouchers.db" if args.demo else "vouchers.db")
    db_path = args.db or default_db
    store = VoucherStore(db_path)
    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

    try:
        if args.stats:
            stats = store.stats_by_platform()
            total = sum(stats.values())
            print(f"DB: {db_path} | Tổng: {total} voucher")
            for plat in ALLOWED_PLATFORMS:
                print(f"  - {PLATFORM_META[plat]['label']}: {stats.get(plat, 0)}")
            return 0

        if args.set_commands:
            if not tg_token:
                logging.error("Thiếu TELEGRAM_BOT_TOKEN trong .env")
                return 1
            ok = register_telegram_commands(tg_token)
            logging.info("setMyCommands -> %s", "OK" if ok else "FAILED")
            return 0 if ok else 1

        notifiers = build_notifiers(cfg, force_console=args.demo or args.test_notify)
        if args.test_notify:
            sample = build_voucher(
                "[TEST] Bot săn voucher Shopee/Lazada/Sendo đã kết nối thành công! - Mã: TEST2026",
                platform="shopee",
                code="TEST2026",
                description="Tin nhắn kiểm tra kết nối thông báo.",
                url="https://shopee.vn/",
                expires_at="Không áp dụng",
                source_name="test-notify",
            )
            for n in notifiers:
                ok = n.send(sample)
                logging.info("Channel %s -> %s", n.name, "OK" if ok else "FAILED")
            return 0

        sources = build_sources(cfg, demo=args.demo)
        flt = build_filter_config(cfg)

        if args.poll_tg:
            if not (tg_token and tg_chat):
                logging.error("Thiếu TELEGRAM_BOT_TOKEN hoặc TELEGRAM_CHAT_ID trong .env")
                return 1
            handled = process_telegram_updates(tg_token, tg_chat, store, sources, flt, notifiers, long_poll_timeout=0)
            logging.info("Telegram updates handled: %d", handled)
            return 0

        if args.bot:
            if not (tg_token and tg_chat):
                logging.error("Thiếu TELEGRAM_BOT_TOKEN hoặc TELEGRAM_CHAT_ID trong .env")
                return 1
            register_telegram_commands(tg_token)
            logging.info("Telegram interactive bot mode started (long-polling)...")
            while True:
                process_telegram_updates(tg_token, tg_chat, store, sources, flt, notifiers, long_poll_timeout=25)

        if not sources:
            if tg_token and tg_chat and not args.demo:
                handled = process_telegram_updates(tg_token, tg_chat, store, sources, flt, notifiers, long_poll_timeout=0)
                logging.info("Chưa cấu hình nguồn voucher | Telegram commands handled=%d", handled)
            else:
                logging.warning(
                    "Chưa có nguồn voucher nào được bật hoặc chưa điền API key trong .env. "
                    "Thêm telegram_channels / rss_feeds vào config.json hoặc ACCESSTRADE_API_KEY vào .env."
                )
            return 0

        interval = args.interval or int(cfg.get("interval_seconds", 300) or 300)
        interval = max(30, interval)

        logging.info(
            "Voucher Bot started | sources=%s | notifiers=%s | platforms=%s",
            [s.name for s in sources],
            [n.name for n in notifiers],
            flt.platforms,
        )

        backoff_until: Dict[str, float] = {}
        fail_counts: Dict[str, int] = {}

        while True:
            report = run_cycle(sources, store, flt, notifiers, backoff_until, fail_counts)
            handled = 0
            if tg_token and tg_chat and not args.demo:
                handled = process_telegram_updates(tg_token, tg_chat, store, sources, flt, notifiers, long_poll_timeout=0)
            logging.info(
                "Cycle done | fetched=%d matched=%d sent=%d duplicates=%d errors=%d tg_handled=%d",
                report.fetched,
                report.matched,
                report.sent,
                report.duplicates,
                report.errors,
                handled,
            )
            if args.once or args.demo:
                break
            sleep_for = interval + random.uniform(0, min(15.0, interval * 0.1))
            time.sleep(sleep_for)
        return 0
    except KeyboardInterrupt:
        logging.info("Stopped by user.")
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())

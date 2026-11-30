"""Enrich company records with legal details from their Impressum pages."""
import argparse
import logging
import os
import time
from enum import IntEnum

import psycopg2
from psycopg2.extras import RealDictCursor, Json

from impressum import (fetch_html, find_impressum_url, normalize_url,
                       optimize_impressum_text, visible_text, extract_json_with_deepseek)


class CompanyStatus(IntEnum):
    OK = 0
    NO_IMPRESSUM_LINK_FOUND = 1
    PARSING_FAILED = 2
    ADDRESS_INCOMPLETE = 3
    ERROR = 4
    NO_WEBSITE = 5


def db_config():
    return {"host": os.environ.get("DB_HOST", "db"),
            "port": int(os.environ.get("DB_PORT", "5432")),
            "dbname": os.environ.get("DB_NAME", os.environ.get("POSTGRES_DB", "videos")),
            "user": os.environ.get("DB_USER", os.environ.get("POSTGRES_USER", "video_user")),
            "password": os.environ.get("DB_PASSWORD", os.environ.get("POSTGRES_PASSWORD", "")),
            "connect_timeout": 10}


def connect_db():
    return psycopg2.connect(**db_config(), cursor_factory=RealDictCursor)


def _clean(value):
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def _join_address(address):
    parts = [address.get(key) for key in ("street", "house_no", "postcode", "city", "country")]
    return ", ".join(str(part).strip() for part in parts if _clean(part)) or None


def _has_detected_fields(data):
    address = data.get("postal_address") if isinstance(data.get("postal_address"), dict) else {}
    values = [data.get("company_name"), data.get("handelsregister"), data.get("vat_number"),
              data.get("phone"), data.get("email"), data.get("responsible_person")]
    values.extend(address.get(key) for key in ("street", "house_no", "postcode", "city", "country"))
    return any(_clean(value) for value in values)


def _status_for(data):
    if not _has_detected_fields(data):
        return CompanyStatus.PARSING_FAILED
    address = data.get("postal_address") if isinstance(data.get("postal_address"), dict) else {}
    required = ("postcode", "city", "street", "house_no")
    if not all(_clean(address.get(key)) for key in required):
        return CompanyStatus.ADDRESS_INCOMPLETE
    return CompanyStatus.OK


def enrich_one(record, connection):
    company_name = record["company_name"]
    web = record.get("web")
    if not _clean(web):
        _save_failure(connection, record["id"], CompanyStatus.NO_WEBSITE, None)
        logging.warning("%s: no website (status=%s)", company_name, CompanyStatus.NO_WEBSITE.value)
        return
    try:
        home_url = normalize_url(web)
        home_html = fetch_html(home_url)
        impressum_url = find_impressum_url(home_url, home_html)
        if not impressum_url:
            _save_failure(connection, record["id"], CompanyStatus.NO_IMPRESSUM_LINK_FOUND, None)
            logging.warning("%s: no Impressum link on %s", company_name, home_url)
            return
        impressum_html = fetch_html(impressum_url)
        page_text = visible_text(impressum_html)
        optimized = optimize_impressum_text(page_text)
        logging.info("%s: text %d -> %d chars (estimated tokens %d -> %d)",
                     company_name, len(page_text), len(optimized), len(page_text)//4, len(optimized)//4)
        data = extract_json_with_deepseek(optimized)
        address = data.get("postal_address") if isinstance(data.get("postal_address"), dict) else {}
        status = _status_for(data)
        legal_name = _clean(data.get("company_name")) or company_name
        with connection:
            with connection.cursor() as cursor:
                cursor.execute("""UPDATE companies SET impressum_url=%s, legal_name=%s,
                    postal_address=%s, handelsregister=%s, vat_number=%s, phone=%s,
                    email=%s, responsible_person=%s, raw_json=%s, status=%s, updated_at=NOW()
                    WHERE id=%s""", (impressum_url, legal_name, _join_address(address),
                    _clean(data.get("handelsregister")), _clean(data.get("vat_number")),
                    _clean(data.get("phone")), _clean(data.get("email")),
                    _clean(data.get("responsible_person")), Json(data), int(status), record["id"]))
        logging.info("%s: completed with status=%s", company_name, status.value)
    except Exception as exc:
        _save_failure(connection, record["id"], CompanyStatus.ERROR, None)
        logging.exception("%s: enrichment error: %s", company_name, exc)


def _save_failure(connection, record_id, status, impressum_url):
    with connection:
        with connection.cursor() as cursor:
            cursor.execute("UPDATE companies SET status=%s, impressum_url=COALESCE(%s, impressum_url), updated_at=NOW() WHERE id=%s",
                           (int(status), impressum_url, record_id))


def main():
    parser = argparse.ArgumentParser(description="Extract company Impressum data using DeepSeek")
    parser.add_argument("--company", help="Process only this exact company name")
    parser.add_argument("--limit", type=int, help="Maximum number of companies to process")
    parser.add_argument("--status", type=int, help="Process only this status code (0-5)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
    connection = connect_db()
    try:
        with connection.cursor() as cursor:
            conditions, params = [], []
            if args.company:
                conditions.append("company_name=%s")
                params.append(args.company)
            if args.status is not None:
                if args.status not in [item.value for item in CompanyStatus]:
                    parser.error("--status must be between 0 and 5")
                conditions.append("status=%s")
                params.append(args.status)
            else:
                conditions.append("(status IS NULL OR status <> 0)")
            query = "SELECT id, company_name, web FROM companies WHERE " + " AND ".join(conditions) + " ORDER BY id"
            if args.limit is not None:
                if args.limit < 1:
                    parser.error("--limit must be at least 1")
                query += " LIMIT %s"
                params.append(args.limit)
            cursor.execute(query, params)
            companies = cursor.fetchall()
        logging.info("Companies selected: %d", len(companies))
        for index, record in enumerate(companies):
            enrich_one(record, connection)
            if index + 1 < len(companies):
                time.sleep(1.0)
    finally:
        connection.close()


if __name__ == "__main__":
    main()

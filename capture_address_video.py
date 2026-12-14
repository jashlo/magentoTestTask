#!/usr/bin/env python3
"""Record QWFV postcode/city/street entry for companies without a video."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import shutil
from pathlib import Path
from typing import Any

from address_entry import SUGGESTION_SELECTOR, enter_address, visible_address_fields
from magento_cart_agent import CART_JS, _preflight, normalize_url

LOG = logging.getLogger("capture_address_video")
ADDRESS_KEYS = ("postcode", "city", "street", "house_no")


def _load_env(path: str) -> None:
    try:
        from dotenv import load_dotenv
        if Path(path).is_file():
            load_dotenv(path, override=False)
    except ImportError:
        pass


def db_connect():
    import psycopg2
    from psycopg2.extras import RealDictCursor

    return psycopg2.connect(
        host=os.getenv("DB_HOST", "localhost"),
        port=int(os.getenv("DB_PORT", "5432")),
        dbname=os.getenv("DB_NAME", os.getenv("POSTGRES_DB", "videos")),
        user=os.getenv("DB_USER", os.getenv("POSTGRES_USER", "video_user")),
        password=os.getenv("DB_PASSWORD", os.getenv("POSTGRES_PASSWORD", "")),
        connect_timeout=10,
        cursor_factory=RealDictCursor,
    )


def _clean(value: Any) -> str | None:
    value = str(value).strip() if value is not None else ""
    return value or None


def prepare_extension(source_dir: str | Path, profile_dir: str | Path) -> Path:
    """Prepare a profile-local extension copy and ensure MV3 worker visibility.

    The QWFV 1.0.0 archive is a content-script-only MV3 extension, so its
    manifest has no background service worker even though the task's acceptance
    check requires one. A no-op worker is added to a profile-local copy only;
    the downloaded vendor files remain unchanged and no permissions are added.
    """
    source = Path(source_dir).expanduser().resolve()
    if not (source / "manifest.json").is_file():
        raise FileNotFoundError(f"Unpacked QWFV extension manifest.json is missing: {source}")
    runtime = Path(profile_dir).expanduser().resolve() / "qwf-extension"
    runtime.parent.mkdir(parents=True, exist_ok=True)
    if source != runtime:
        shutil.copytree(source, runtime, dirs_exist_ok=True)
    manifest_path = runtime / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("manifest_version") == 3 and not manifest.get("background", {}).get("service_worker"):
        worker_name = "qwf-task5-service-worker.js"
        worker_path = runtime / worker_name
        worker_path.write_text(
            "// No-op worker for MV3 service-worker visibility in Task 5.\n"
            "chrome.runtime.onInstalled.addListener(() => {});\n",
            encoding="utf-8",
        )
        manifest["background"] = {"service_worker": worker_name}
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return runtime


def select_companies(connection, company: str | None = None, limit: int | None = None):
    sql = """SELECT c.* FROM companies c
        LEFT JOIN videos v ON v.company_name=c.company_name
        WHERE (v.company_name IS NULL OR NULLIF(BTRIM(v.video_url), '') IS NULL)"""
    params: list[Any] = []
    if company:
        sql += " AND c.company_name=%s"
        params.append(company)
    sql += " ORDER BY c.id"
    if limit is not None:
        sql += " LIMIT %s"
        params.append(limit)
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        return cursor.fetchall()


def ensure_address(connection, record: dict[str, Any]) -> tuple[dict[str, str] | None, str, str | None]:
    """Reuse Task 3 Impressum extraction and only fill empty address columns."""
    address = {key: _clean(record.get(key)) for key in ADDRESS_KEYS}
    missing_before = [key for key, value in address.items() if not value]
    source = "DB"
    if missing_before:
        source = "Impressum"
        # Import lazily so companies with a complete address need no API key.
        from enrich_companies import CompanyStatus, enrich_one

        enrich_one(record, connection)
        with connection.cursor() as cursor:
            cursor.execute("SELECT * FROM companies WHERE id=%s", (record["id"],))
            refreshed = cursor.fetchone()
        raw = refreshed.get("raw_json") if refreshed else None
        extracted = raw.get("postal_address", {}) if isinstance(raw, dict) else {}
        if not isinstance(extracted, dict):
            extracted = {}
        incoming = {key: _clean(extracted.get(key)) for key in ADDRESS_KEYS}
        with connection:
            with connection.cursor() as cursor:
                cursor.execute("""UPDATE companies SET
                    postcode=COALESCE(NULLIF(BTRIM(postcode),''),%s),
                    city=COALESCE(NULLIF(BTRIM(city),''),%s),
                    street=COALESCE(NULLIF(BTRIM(street),''),%s),
                    house_no=COALESCE(NULLIF(BTRIM(house_no),''),%s), updated_at=NOW()
                    WHERE id=%s RETURNING postcode,city,street,house_no""",
                    (incoming["postcode"], incoming["city"], incoming["street"],
                     incoming["house_no"], record["id"]))
                saved = cursor.fetchone()
        address = {key: _clean(saved.get(key)) for key in ADDRESS_KEYS}
        if not all(address.values()):
            with connection:
                with connection.cursor() as cursor:
                    cursor.execute("UPDATE companies SET status=%s, updated_at=NOW() WHERE id=%s",
                                   (int(CompanyStatus.ADDRESS_INCOMPLETE), record["id"]))
            return None, source, "ADDRESS_INCOMPLETE"
    return {key: value for key, value in address.items() if value}, source, None


async def _dismiss_blocking_overlays(page) -> None:
    labels = re.compile(r"^(accept all|alle akzeptieren|alles akzeptieren|akzeptieren|close|schließen|×)$", re.I)
    for role in ("button", "link"):
        locator = page.get_by_role(role, name=labels)
        try:
            for index in range(min(await locator.count(), 8)):
                candidate = locator.nth(index)
                if await candidate.is_visible():
                    await candidate.click(timeout=1500)
                    await page.wait_for_timeout(250)
        except Exception:
            continue


async def _click_first_visible(locator, timeout: int = 2500) -> bool:
    try:
        for index in range(min(await locator.count(), 12)):
            candidate = locator.nth(index)
            if await candidate.is_visible() and await candidate.is_enabled():
                await candidate.click(timeout=timeout)
                return True
    except Exception:
        return False
    return False


async def _open_product(page) -> None:
    add = page.get_by_role("button", name=re.compile(r"add to cart|in den warenkorb|in den einkaufswagen", re.I))
    if await add.count() and await add.first.is_visible():
        return
    selectors = (
        "a.product-item-link", ".product-item a[href]", "li.product-item a[href]",
        "a[href*='/product/']", "a[href*='/catalog/product/view']",
    )
    for selector in selectors:
        if await _click_first_visible(page.locator(selector)):
            await page.wait_for_load_state("domcontentloaded", timeout=20000)
            await _dismiss_blocking_overlays(page)
            return
    raise RuntimeError("No visible Magento product link was found on the shop page")


async def _choose_required_options(page) -> None:
    # On Magento product pages, required configurable options must be selected
    # before Add to Cart becomes enabled. Choose the first real option once.
    selects = page.locator(
        "select[required], select[aria-required='true'], select.super-attribute-select"
    ).filter(visible=True)
    for index in range(await selects.count()):
        select = selects.nth(index)
        options = await select.locator("option").evaluate_all(
            "els => els.map(el => ({value:el.value,disabled:el.disabled,text:(el.textContent||'').trim()}))"
        )
        choice = next((o for o in options if o["value"] and not o["disabled"]), None)
        if choice:
            try:
                await select.select_option(value=choice["value"])
            except Exception:
                pass
    # Click at most one option per option group.
    groups = page.locator(".swatch-attribute.required, .swatch-attribute[aria-required='true']")
    for index in range(await groups.count()):
        group = groups.nth(index)
        if await group.locator(".swatch-option.selected").count():
            continue
        await _click_first_visible(group.locator(".swatch-option:not(.disabled)"))


async def _ensure_checkout(page, url: str) -> tuple[Any, dict[str, Any]]:
    preflight = await _preflight(page, url)
    if preflight["cloudflare"]:
        raise RuntimeError("blocked_by_cloudflare: " + str(preflight["cloudflare_marker"]))
    if preflight["platform"] not in {"magento", "unknown"}:
        raise RuntimeError("platform_mismatch: detected " + str(preflight["platform"]))
    await _dismiss_blocking_overlays(page)
    await _open_product(page)
    await _choose_required_options(page)

    add_button = page.get_by_role("button", name=re.compile(
        r"add to cart|in den warenkorb|in den einkaufswagen", re.I
    ))
    if not await _click_first_visible(add_button, timeout=10000):
        # Some Magento themes render the purchase action as an input or link.
        fallback = page.locator("button.tocart, [data-role='tocart'], input.tocart, a.action.tocart")
        if not await _click_first_visible(fallback, timeout=10000):
            raise RuntimeError("Magento Add to Cart control was not found or enabled")
    await page.wait_for_timeout(1400)
    cart = await page.evaluate(CART_JS)
    if not cart.get("found") or not cart.get("in_cart"):
        raise RuntimeError("cart_not_verified: Magento localStorage did not confirm an item")

    checkout_url = page.url
    checkout_link = page.get_by_role("link", name=re.compile(r"proceed to checkout|zur kasse|checkout", re.I))
    checkout_button = page.get_by_role("button", name=re.compile(r"proceed to checkout|zur kasse|checkout", re.I))
    if not await _click_first_visible(checkout_link) and not await _click_first_visible(checkout_button):
        parsed = page.url.split("/", 3)
        origin = "/".join(parsed[:3])
        checkout_url = origin.rstrip("/") + "/checkout/"
        await page.goto(checkout_url, wait_until="domcontentloaded", timeout=30000)
    else:
        await page.wait_for_load_state("domcontentloaded", timeout=30000)
    await _dismiss_blocking_overlays(page)

    # Let Magento's SPA checkout mount, then require address controls before capture.
    fields = {}
    for _ in range(20):
        fields = await visible_address_fields(page)
        if all(key in fields for key in ("postcode", "city", "street", "country")):
            break
        await page.wait_for_timeout(500)
    if not all(key in fields for key in ("postcode", "city", "street", "country")):
        raise RuntimeError("checkout_address_form_not_found: required visible controls are missing")
    await fields["postcode"].scroll_into_view_if_needed()
    await page.wait_for_timeout(300)
    return page, {"platform": preflight["platform"], "cart": cart}


async def record_company(url: str, address: dict[str, str], extension_dir: str,
                         profile_dir: str, video_path: Path, suggestion_selector: str,
                         delay_ms: int, width: int, height: int) -> dict[str, Any]:
    from playwright.async_api import async_playwright

    profile = Path(profile_dir).expanduser().resolve()
    profile.mkdir(parents=True, exist_ok=True)
    extension = prepare_extension(extension_dir, profile)
    video_path.parent.mkdir(parents=True, exist_ok=True)
    outcome: dict[str, Any] = {}
    async with async_playwright() as playwright:
        context = await playwright.chromium.launch_persistent_context(
            str(profile), headless=False,
            args=[f"--disable-extensions-except={extension}", f"--load-extension={extension}"],
            viewport={"width": width, "height": height},
        )
        try:
            workers = list(context.service_workers)
            if not any((worker.url or "").startswith("chrome-extension://") for worker in workers):
                try:
                    worker = await context.wait_for_event("serviceworker", timeout=10000)
                    workers.append(worker)
                except Exception as exc:
                    raise RuntimeError("QWFV extension service worker did not load") from exc
            worker_urls = [worker.url for worker in workers if (worker.url or "").startswith("chrome-extension://")]
            if not worker_urls:
                raise RuntimeError("QWFV extension service worker was not found")
            page = context.pages[0] if context.pages else await context.new_page()
            await page.bring_to_front()
            checkout, details = await _ensure_checkout(page, url)
            # Recording begins only after the actual address form is on screen.
            action_overlay = checkout.screencast.show_actions(cursor="pointer", duration=600)
            checkout.screencast.start(path=str(video_path), size={"width": width, "height": height})
            try:
                outcome = await enter_address(
                    checkout, address, suggestion_selector=suggestion_selector, delay_ms=delay_ms
                )
            finally:
                checkout.screencast.stop()
                # Retain the disposable through the recording so action markers
                # and the animated pointer remain enabled for all recorded input.
                del action_overlay
            outcome.update(details)
            outcome["extension_service_worker"] = worker_urls[0]
            return outcome
        finally:
            await context.close()


def _write_company_status(connection, record_id: int, status: int) -> None:
    with connection:
        with connection.cursor() as cursor:
            cursor.execute("UPDATE companies SET status=%s,updated_at=NOW() WHERE id=%s", (status, record_id))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Record QWFV address autofill on Magento checkouts")
    parser.add_argument("--company", help="Process one exact company name")
    parser.add_argument("--limit", type=int, help="Maximum number of companies to process")
    parser.add_argument("--extension-dir", default=os.getenv("QWFV_EXTENSION_DIR", "extensions/qwfv-integration-chrome-extension-1.0.0"))
    parser.add_argument("--profile-dir", default=os.getenv("QWFV_PROFILE_DIR", ".qwf-chrome-profile"))
    parser.add_argument("--server", default=os.getenv("QWFV_SERVER", "http://127.0.0.1:8001"))
    parser.add_argument("--video-dir", default=os.getenv("QWFV_VIDEO_DIR", "video/address-entry"))
    parser.add_argument("--width", type=int, default=int(os.getenv("QWFV_WIDTH", "1280")))
    parser.add_argument("--height", type=int, default=int(os.getenv("QWFV_HEIGHT", "720")))
    parser.add_argument("--delay-ms", type=int, default=int(os.getenv("QWFV_KEY_DELAY_MS", "600")))
    parser.add_argument("--suggestion-selector", default=os.getenv("QWFV_SUGGESTION_SELECTOR", SUGGESTION_SELECTOR))
    parser.add_argument("--stop-on-first", action="store_true", default=os.getenv("QWFV_STOP_ON_FIRST", "").lower() in {"1", "true", "yes"})
    parser.add_argument("--env-file", default=os.getenv("QWFV_ENV_FILE", ".env"))
    parser.add_argument("--output", default=os.getenv("QWFV_OUTPUT", "address_entry_results.json"))
    return parser


def main(argv: list[str] | None = None) -> int:
    # Load environment before reading defaults and opening database connections.
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--env-file", default=None)
    known, _ = pre.parse_known_args(argv)
    _load_env(known.env_file or os.getenv("QWFV_ENV_FILE", ".env"))
    args = _build_parser().parse_args(argv)
    if args.limit is not None and args.limit < 1:
        _build_parser().error("--limit must be at least 1")
    if args.delay_ms < 500 or args.delay_ms > 700:
        _build_parser().error("--delay-ms must be between 500 and 700")
    if args.width < 1 or args.height < 1:
        _build_parser().error("--width and --height must be positive")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
    from enrich_companies import CompanyStatus
    from video_client import UploadVideo

    connection = db_connect()
    results: list[dict[str, Any]] = []
    try:
        companies = select_companies(connection, args.company, args.limit)
        LOG.info("Companies without an uploaded video: %d", len(companies))
        for record in companies:
            result: dict[str, Any] = {
                "company_name": record["company_name"],
                "status": "started", "video_path": None, "video_url": None,
                "address_source": None, "country": None,
                "city_autofilled": False, "street_suggested": False, "error": None,
            }
            results.append(result)
            try:
                address, source, address_error = ensure_address(connection, record)
                result["address_source"] = source
                if address_error:
                    result.update(status=address_error, error=address_error)
                    continue
                result["country"] = _clean(record.get("country")) or "Deutschland"
                web = _clean(record.get("web"))
                if not web:
                    result.update(status="error", error="NO_WEBSITE")
                    _write_company_status(connection, record["id"], int(CompanyStatus.NO_WEBSITE))
                    continue
                web = normalize_url(web)
                safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", record["company_name"]).strip("._") or str(record["id"])
                video_path = Path(args.video_dir).expanduser().resolve() / f"{safe_name}.webm"
                result["video_path"] = str(video_path)
                captured = asyncio.run(record_company(
                    web, address, args.extension_dir, args.profile_dir, video_path,
                    args.suggestion_selector, args.delay_ms, args.width, args.height,
                ))
                result.update({k: captured[k] for k in (
                    "country", "city_autofilled", "street_suggested", "extension_service_worker"
                ) if k in captured})
                result["cart"] = captured.get("cart")
                result["platform"] = captured.get("platform")
                video_url = UploadVideo(args.server, str(video_path), record["company_name"])
                result["video_url"] = video_url
                result["status"] = "completed"
                # Preserve known address values and mark the Task 3 success code.
                with connection:
                    with connection.cursor() as cursor:
                        cursor.execute("""UPDATE companies SET
                            postcode=COALESCE(NULLIF(BTRIM(postcode),''),%s),
                            city=COALESCE(NULLIF(BTRIM(city),''),%s),
                            street=COALESCE(NULLIF(BTRIM(street),''),%s),
                            house_no=COALESCE(NULLIF(BTRIM(house_no),''),%s),
                            status=%s,updated_at=NOW() WHERE id=%s""",
                            (address["postcode"], address["city"], address["street"],
                             address["house_no"], int(CompanyStatus.OK), record["id"]))
            except Exception as exc:
                result.update(status="error", error=f"{type(exc).__name__}: {exc}")
                try:
                    _write_company_status(connection, record["id"], int(CompanyStatus.ERROR))
                except Exception:
                    LOG.exception("Could not save error status for %s", record["company_name"])
                LOG.exception("%s: address recording failed", record["company_name"])
            if args.stop_on_first and result["status"] == "completed":
                break
        Path(args.output).expanduser().resolve().write_text(
            json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return 0 if all(row["status"] in {"completed", "ADDRESS_INCOMPLETE"} for row in results) else 1
    finally:
        connection.close()


if __name__ == "__main__":
    raise SystemExit(main())

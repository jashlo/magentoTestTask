"""Deterministic address entry helpers for the QWFV Magento extension."""
from __future__ import annotations

import re
from typing import Any


FIELD_HINTS = {
    "postcode": re.compile(r"post.?code|postal|zip|plz", re.I),
    "city": re.compile(r"city|town|stadt|ort", re.I),
    "street": re.compile(r"street|address.?1|strasse|straße|street.?address", re.I),
    "house_no": re.compile(r"house.?no|house.?number|hausnummer|houseno", re.I),
    "country": re.compile(r"country|land", re.I),
}

SUGGESTION_SELECTOR = (
    '[role="option"], [role="listbox"] li, ul li, li, '
    '[class*="suggest"], [class*="autocomplete"], '
    '[class*="dropdown"], [data-value], [aria-selected="true"]'
)


def normalize_label(value: str | None) -> str:
    """Normalize visible labels for exact, case-insensitive comparison."""
    return " ".join((value or "").split()).casefold()


async def visible_address_fields(page: Any) -> dict[str, Any]:
    """Map address names to visible form controls using common Magento labels."""
    controls = page.locator("input, select, textarea")
    records = await controls.evaluate_all(
        """els => els.map(el => {
          const r = el.getBoundingClientRect();
          const labels = el.labels ? Array.from(el.labels).map(x => x.innerText).join(' ') : '';
          return {visible: !!(r.width && r.height) && getComputedStyle(el).visibility !== 'hidden',
            disabled: el.disabled, tag: el.tagName.toLowerCase(), type: el.type || '',
            id: el.id || '', name: el.name || '', placeholder: el.placeholder || '',
            aria: el.getAttribute('aria-label') || '', autocomplete: el.autocomplete || '',
            labels};
        })"""
    )
    found: dict[str, Any] = {}
    for index, record in enumerate(records):
        if not record["visible"] or record["disabled"]:
            continue
        haystack = " ".join(str(record.get(key, "")) for key in (
            "id", "name", "placeholder", "aria", "autocomplete", "labels"
        ))
        for field, pattern in FIELD_HINTS.items():
            if field not in found and pattern.search(haystack):
                found[field] = controls.nth(index)
    return found


async def _suggestion_click(page: Any, target: str, selector: str = SUGGESTION_SELECTOR) -> bool:
    """Click an exact visible suggestion with the real Playwright mouse."""
    target_text = normalize_label(target)
    selectors = [selector]
    if selector != SUGGESTION_SELECTOR:
        selectors.append(SUGGESTION_SELECTOR)
    for candidate_selector in selectors:
        matches = page.locator(candidate_selector)
        for index in range(await matches.count()):
            option = matches.nth(index)
            try:
                if not await option.is_visible():
                    continue
                text = normalize_label(await option.inner_text())
                if text == target_text:
                    await option.click()
                    return True
            except Exception:
                continue
    return False


async def type_until_suggested(
    page: Any,
    field: Any,
    value: str,
    *,
    selector: str = SUGGESTION_SELECTOR,
    delay_ms: int = 600,
) -> bool:
    """Type letter-by-letter and select the exact suggestion when it appears."""
    await field.click()
    await field.fill("")
    for character in value:
        await page.keyboard.type(character)
        await page.wait_for_timeout(delay_ms)
        if await _suggestion_click(page, value, selector):
            return True
    # Some extension builds only publish the option after the final debounce.
    await page.wait_for_timeout(delay_ms)
    return await _suggestion_click(page, value, selector)


async def set_germany(country_field: Any, page: Any, selector: str = SUGGESTION_SELECTOR) -> str:
    """Set Germany on a native select or extension-controlled text field."""
    tag = await country_field.evaluate("el => el.tagName.toLowerCase()")
    if tag == "select":
        options = await country_field.locator("option").evaluate_all(
            "els => els.map(el => ({label: (el.label || el.textContent || '').trim(), value: el.value}))"
        )
        option = next((o for o in options if normalize_label(o["label"]) in {"deutschland", "germany"}), None)
        if option is None:
            option = next((o for o in options if normalize_label(o["value"]) == "de"), None)
        if option is None:
            raise RuntimeError("Country selector has no Deutschland/Germany option")
        if option["label"]:
            await country_field.select_option(label=option["label"])
        else:
            await country_field.select_option(value=option["value"])
        selected = await country_field.locator("option:checked").inner_text()
        if normalize_label(selected) not in {"deutschland", "germany"}:
            raise RuntimeError(f"Country selection was not confirmed: {selected!r}")
        return selected.strip()

    await country_field.click()
    await country_field.fill("Deutschland")
    await page.wait_for_timeout(600)
    if await _suggestion_click(page, "Deutschland", selector) or await _suggestion_click(page, "Germany", selector):
        selected = (await country_field.input_value()).strip()
        if normalize_label(selected) not in {"deutschland", "germany", "de"}:
            # Some controls retain their query after selecting; the exact clicked
            # option still confirms the selection, but prefer a stable visible value.
            selected = "Deutschland"
        return selected
    selected = (await country_field.input_value()).strip()
    if normalize_label(selected) not in {"deutschland", "germany", "de"}:
        raise RuntimeError(f"Could not confirm Deutschland in country field: {selected!r}")
    return selected


async def enter_address(
    page: Any,
    address: dict[str, str],
    *,
    suggestion_selector: str = SUGGESTION_SELECTOR,
    delay_ms: int = 600,
) -> dict[str, Any]:
    """Perform the required address-entry sequence on a visible checkout form."""
    fields = await visible_address_fields(page)
    missing = [key for key in ("postcode", "city", "street", "country") if key not in fields]
    if missing:
        raise RuntimeError("Checkout address controls not found: " + ", ".join(missing))

    country = await set_germany(fields["country"], page, suggestion_selector)
    postcode = str(address["postcode"]).strip()
    await fields["postcode"].click()
    await fields["postcode"].fill("")
    await page.keyboard.type(postcode, delay=35)

    city_field = fields["city"]
    city_autofilled = False
    expected_city = normalize_label(str(address["city"]))
    for _ in range(12):
        current_city = normalize_label(await city_field.input_value())
        if current_city == expected_city:
            city_autofilled = True
            break
        await page.wait_for_timeout(250)

    if not city_autofilled:
        city_suggested = await type_until_suggested(
            page, city_field, str(address["city"]), selector=suggestion_selector, delay_ms=delay_ms
        )
        if not city_suggested:
            raise RuntimeError("City suggestion did not appear; address entry stopped safely")

    street_suggested = await type_until_suggested(
        page, fields["street"], str(address["street"]),
        selector=suggestion_selector, delay_ms=delay_ms,
    )
    if not street_suggested:
        raise RuntimeError("Street suggestion did not appear; address entry stopped safely")

    house_no = str(address["house_no"]).strip()
    if "house_no" in fields:
        await fields["house_no"].click()
        await fields["house_no"].fill(house_no)
    else:
        await fields["street"].click()
        await fields["street"].press("End")
        await page.keyboard.type(" " + house_no, delay=35)

    return {
        "country": country,
        "city_autofilled": city_autofilled,
        "street_suggested": street_suggested,
    }

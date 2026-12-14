import asyncio

from address_entry import FIELD_HINTS, normalize_label, type_until_suggested
from capture_address_video import ensure_address, prepare_extension


def test_normalize_label_collapses_whitespace_and_case():
    assert normalize_label("  Neue   Stadt ") == "neue stadt"


def test_field_hints_cover_german_and_checkout_names():
    assert FIELD_HINTS["postcode"].search("shippingAddress.postcode")
    assert FIELD_HINTS["postcode"].search("PLZ")
    assert FIELD_HINTS["city"].search("shippingAddress.city")
    assert FIELD_HINTS["street"].search("street[0]")
    assert FIELD_HINTS["house_no"].search("Hausnummer")
    assert FIELD_HINTS["country"].search("country_id")


class _Field:
    def __init__(self, page):
        self.page = page

    async def click(self):
        self.page.clicked_input = True

    async def fill(self, value):
        self.page.typed = value


class _Keyboard:
    def __init__(self, page):
        self.page = page

    async def type(self, value):
        self.page.typed += value


class _Option:
    def __init__(self, page):
        self.page = page

    async def is_visible(self):
        return self.page.typed == self.page.target

    async def inner_text(self):
        return self.page.target

    async def click(self):
        self.page.selected = True


class _Options:
    def __init__(self, page):
        self.option = _Option(page)

    async def count(self):
        return 1

    def nth(self, index):
        assert index == 0
        return self.option


class _Page:
    def __init__(self, target):
        self.target = target
        self.typed = ""
        self.clicked_input = False
        self.selected = False
        self.waits = []
        self.keyboard = _Keyboard(self)

    def locator(self, _selector):
        return _Options(self)

    async def wait_for_timeout(self, ms):
        self.waits.append(ms)


def test_types_letter_by_letter_and_clicks_exact_visible_suggestion():
    page = _Page("Berlin")
    result = asyncio.run(type_until_suggested(page, _Field(page), "Berlin", delay_ms=600))
    assert result is True
    assert page.clicked_input is True
    assert page.typed == "Berlin"
    assert page.selected is True
    assert page.waits == [600] * len("Berlin")


def test_complete_db_address_is_used_without_impressum_fallback():
    address, source, error = ensure_address(None, {
        "postcode": "10115", "city": "Berlin", "street": "Invalidenstraße",
        "house_no": "1",
    })
    assert address == {
        "postcode": "10115", "city": "Berlin", "street": "Invalidenstraße", "house_no": "1"
    }
    assert source == "DB"
    assert error is None


def test_extension_worker_is_added_to_profile_copy_only(tmp_path):
    import json

    source = tmp_path / "extension"
    source.mkdir()
    manifest = '{"manifest_version":3,"name":"qWFV","content_scripts":[]}'
    (source / "manifest.json").write_text(manifest, encoding="utf-8")
    runtime = prepare_extension(source, tmp_path / "profile")
    updated = json.loads((runtime / "manifest.json").read_text(encoding="utf-8"))
    assert updated["background"]["service_worker"] == "qwf-task5-service-worker.js"
    assert (runtime / "qwf-task5-service-worker.js").is_file()
    assert (source / "manifest.json").read_text(encoding="utf-8") == manifest

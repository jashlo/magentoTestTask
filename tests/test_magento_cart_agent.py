import json

from magento_cart_agent import (
    detect_cloudflare,
    detect_platform,
    host_matches,
    load_urls,
    normalize_cart_payload,
    normalize_url,
)


def test_normalize_bare_domain():
    assert normalize_url("shop.example.de") == "https://shop.example.de"
    assert normalize_url("http://shop.example.de") == "http://shop.example.de"


def test_load_urls_ignores_blank_and_comments(tmp_path):
    source = tmp_path / "urls.txt"
    source.write_text("# comment\n\nshop.example.de\nhttps://other.example\n", encoding="utf-8")
    assert load_urls(source) == ["https://shop.example.de", "https://other.example"]


def test_platform_detection():
    assert detect_platform('<script src="https://cdn.shopify.com/a.js"></script>') == "shopify"
    assert detect_platform('<div class="woocommerce"></div>') == "woocommerce"
    assert detect_platform('<script>window.Shopware = {};</script>') == "shopware"
    assert detect_platform('<script>localStorage.getItem("mage-cache-storage")</script>') == "magento"
    assert detect_platform("<html>plain shop</html>") == "unknown"


def test_cloudflare_detection_from_challenge_and_cookie():
    blocked, marker = detect_cloudflare("Just a moment...", "", [])
    assert blocked and marker
    blocked, marker = detect_cloudflare("Shop", "Normal shop", [{"name": "__cf_bm"}])
    assert blocked and "__cf_bm" in marker


def test_cloudflare_403_requires_cloudflare_server_header():
    assert detect_cloudflare("Error", "", [], 403, "cloudflare-nginx")[0]
    assert not detect_cloudflare("Error", "", [], 403, "nginx")[0]


def test_host_matching_is_scoped():
    assert host_matches("https://www.shop.example.de/cart", "https://shop.example.de")
    assert host_matches("https://sub.shop.example.de", "https://shop.example.de")
    assert not host_matches("https://shop.example.com", "https://shop.example.de")
    assert not host_matches("https://evilshop.example.de", "https://shop.example.de")


def test_cart_payload_normalization():
    assert normalize_cart_payload({"found": False, "platform": "shopify"})["platform_mismatch"] is True
    assert normalize_cart_payload({"found": False, "platform": "unknown"})["platform_mismatch"] is False
    cart = normalize_cart_payload({"found": True, "summary_count": 1, "items_count": 1, "in_cart": True})
    assert cart["in_cart"] is True
    assert cart["summary_count"] == 1
    assert cart["platform_mismatch"] is False

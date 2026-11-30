from impressum import find_impressum_url, normalize_url, optimize_impressum_text, visible_text


def test_normalize_url_adds_https():
    assert normalize_url("example.com") == "https://example.com"


def test_find_impressum_link_resolves_relative_url():
    html = '<html><a href="/impressum/">Impressum</a></html>'
    assert find_impressum_url("https://example.com", html) == "https://example.com/impressum/"


def test_visible_text_removes_navigation_and_scripts():
    html = '<nav>Menu</nav><main>Impressum<br>ACME GmbH</main><script>noise()</script>'
    text = visible_text(html)
    assert "ACME GmbH" in text
    assert "noise" not in text


def test_optimizer_keeps_legal_head_and_tail_signal():
    legal = "Impressum\n" + ("irrelevant text " * 1000) + "\nUSt-IdNr.: DE123456789\nE-Mail: info@example.de"
    result = optimize_impressum_text(legal, max_chars=8000)
    assert "Impressum" in result
    assert "DE123456789" in result
    assert len(result) < len(legal)

from pathlib import Path

HTML = (Path(__file__).parent.parent / "web" / "index.html").read_text(encoding="utf-8")


def test_landing_present_with_hero_and_sections():
    for marker in [
        'id="landing"',
        "Stock, expiry, delivery aur payment",
        "Roz ke kaam ke liye bana hai",
        "Teen step me shuru",
        "Saaf pricing, koi chhupa kharcha nahi",
        "Sawaal-jawaab",
        "heroScene",
        "Demo data — sample, asli data login ke baad",
    ]:
        assert marker in HTML, marker


def test_no_fake_pricing_or_testimonials():
    for banned in ["₹499", "₹999", "Rajesh Gupta", "Start Free Trial", "Most Popular"]:
        assert banned not in HTML, banned
    assert "Baat karke tay" in HTML


def test_landing_hidden_after_login_and_shown_on_logout():
    assert '$("landing").classList.add("hidden")' in HTML
    assert '$("landing").classList.remove("hidden")' in HTML


def test_auth_card_and_eye_fix_preserved():
    assert "#auth{position:relative;width:min(100%,440px)" in HTML
    assert ".pw{display:block;position:relative" in HTML
    assert "padding-right:104px" in HTML

import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1] / "projects" / "nexora-store"


class NexoraStorefrontCheckoutTests(unittest.TestCase):
    def test_checkout_markup_has_matching_styles_and_handlers(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        css = (ROOT / "style.css").read_text(encoding="utf-8")
        js = (ROOT / "app.js").read_text(encoding="utf-8")

        self.assertIn('class="modal-backdrop" id="checkoutBackdrop"', html)
        self.assertIn('class="icon-button modal-close" id="checkoutClose"', html)
        self.assertIn('class="test-warning"', html)

        self.assertIn(".modal-backdrop{", css)
        self.assertIn(".modal-backdrop.open{", css)
        self.assertIn(".modal-close{", css)
        self.assertIn(".test-warning{", css)

        self.assertIn('$("#checkoutBackdrop").classList.add("open")', js)
        self.assertIn('$("#checkoutBackdrop").classList.remove("open")', js)
        self.assertIn('$("#checkoutClose").addEventListener("click", closeCheckout)', js)

    def test_storefront_keeps_checkout_explicitly_in_demo_mode(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        js = (ROOT / "app.js").read_text(encoding="utf-8")

        self.assertIn("Förhandsvisning – gästköp planeras, medlemskap är frivilligt", html)
        self.assertIn("Inga riktiga beställningar eller betalningar skapas", html)
        self.assertIn("NX-TEST-", js)

    def test_catalog_uses_database_api_not_hardcoded_demo_products(self):
        js = (ROOT / "app.js").read_text(encoding="utf-8")

        self.assertIn('fetch("/api/nexora/products"', js)
        self.assertIn("data.products.map(normalizeProduct)", js)
        self.assertIn("Inga produkter är ännu godkända för publicering", js)
        self.assertIn("Produktkatalogen kunde inte hämtas just nu", js)
        self.assertNotIn("Nordic bordslampa", js)
        self.assertNotIn("Mjuk ullpläd", js)

    def test_guest_checkout_is_default_and_membership_is_optional(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        js = (ROOT / "app.js").read_text(encoding="utf-8")

        self.assertIn("Handla utan konto", html)
        self.assertIn("Du behöver inget konto för att beställa", html)
        self.assertIn("Medlemskap är helt frivilligt", html)
        self.assertIn("Medlemsförmåner planeras – inte aktiverade ännu", html)
        self.assertNotIn('type="password"', html)
        self.assertNotIn("password", js.lower())
        self.assertIn('name="email"', html)
        self.assertIn('name="address"', html)

    def test_product_content_is_escaped_before_rendering(self):
        js = (ROOT / "app.js").read_text(encoding="utf-8")

        self.assertIn("const escapeHtml =", js)
        self.assertIn("const safeImage =", js)
        self.assertIn('url.protocol === "https:"', js)


if __name__ == "__main__":
    unittest.main()

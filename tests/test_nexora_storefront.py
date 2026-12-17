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
        self.assertIn('$("#checkoutClose").addEventListener("click",closeCheckout)', js)

    def test_storefront_keeps_checkout_explicitly_in_demo_mode(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        js = (ROOT / "app.js").read_text(encoding="utf-8")

        self.assertIn("Förhandsvisning – ännu inte öppen för beställningar", html)
        self.assertIn("Inga riktiga beställningar eller betalningar skapas", html)
        self.assertIn("NX-TEST-", js)


    def test_product_detail_gallery_uses_safe_dom_and_preview_fallback(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        js = (ROOT / "app.js").read_text(encoding="utf-8")

        self.assertIn('id="detailImageCaption"', html)
        self.assertIn('id="detailGalleryThumbs"', html)
        self.assertIn("function renderDetailGallery()", js)
        self.assertIn('thumbs.replaceChildren()', js)
        self.assertIn('document.createElement("button")', js)
        self.assertIn("thumbnail.src=image.src", js)
        self.assertIn("FÖRHANDSVISNING", js)
        self.assertNotIn('$("#detailGalleryThumbs").innerHTML', js)


if __name__ == "__main__":
    unittest.main()

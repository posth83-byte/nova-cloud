import { chromium } from "playwright";

const baseUrl = "http://127.0.0.1:4173/projects/nexora-store/";
const browser = await chromium.launch({ headless: true });
const failures = [];

try {
  for (const viewport of [
    { name: "desktop", width: 1365, height: 900 },
    { name: "mobile", width: 390, height: 844 }
  ]) {
    const page = await browser.newPage({
      viewport: { width: viewport.width, height: viewport.height },
      serviceWorkers: "block"
    });
    const pageErrors = [];
    page.on("pageerror", error => pageErrors.push(error.message));

    try {
      const response = await page.goto(baseUrl, { waitUntil: "domcontentloaded", timeout: 15000 });
      if (!response?.ok()) throw new Error("NEXORA storefront did not load successfully.");
      await page.waitForFunction(
        () => document.querySelectorAll("#productGrid .product-card").length === 6,
        null,
        { timeout: 7000 }
      );

      const sourceImage = await page.locator('[data-open-product="lamp"] .product-image').getAttribute("src");
      await page.locator('[data-open-product="lamp"]').first().click();
      await page.locator("#productModalBackdrop.open").waitFor({ state: "visible", timeout: 3000 });

      if ((await page.locator("#detailName").innerText()) !== "Nordic bordslampa") {
        throw new Error("The selected product name was not shown in its detail view.");
      }
      const detailImage = await page.locator("#detailImage").getAttribute("src");
      if (detailImage !== sourceImage) throw new Error("The detail view did not retain the selected product image.");
      if (!(await page.locator("#detailImageCaption").innerText()).includes("FÖRHANDSVISNING")) {
        throw new Error("Unverified product imagery was not clearly labelled as a preview.");
      }
      if (await page.locator("#detailGalleryThumbs .detail-thumb").count() !== 0) {
        throw new Error("The preview product unexpectedly displayed unverified gallery images.");
      }

      await page.locator("#detailAddToCart").click();
      if ((await page.locator("#cartCount").innerText()) !== "1") {
        throw new Error("Adding the product from its detail view did not update the cart.");
      }
      if (!(await page.locator("#cartDrawer").evaluate(el => el.classList.contains("open")))) {
        throw new Error("The cart did not open after adding from the detail view.");
      }
      if (!(await page.locator("#cartLines").innerText()).includes("Nordic bordslampa")) {
        throw new Error("The cart does not show the product added from the detail view.");
      }

      await page.locator("#cartClose").click();
      await page.locator('[data-open-product="lamp"]').first().click();
      await page.keyboard.press("Escape");
      if (await page.locator("#productModalBackdrop").evaluate(el => el.classList.contains("open"))) {
        throw new Error("Escape did not close the product detail view.");
      }

      const dimensions = await page.evaluate(() => ({
        viewport: document.documentElement.clientWidth,
        document: document.documentElement.scrollWidth
      }));
      if (dimensions.document > dimensions.viewport + 2) {
        throw new Error("Product detail view causes horizontal overflow.");
      }
      if (pageErrors.length) throw new Error("Browser errors: " + pageErrors.join("; "));
      console.log("PASS NEXORA product detail (" + viewport.name + ")");
    } catch (error) {
      failures.push(viewport.name + ": " + (error.stack || error.message));
      console.error("FAIL NEXORA product detail (" + viewport.name + "): " + error.message);
    } finally {
      await page.close();
    }
  }
} finally {
  await browser.close();
}

if (failures.length) {
  console.error(failures.join("\n"));
  process.exit(1);
}

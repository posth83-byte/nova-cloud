import fs from "node:fs";
import path from "node:path";
import { chromium } from "playwright";

const root = process.cwd();
const baseUrl = "http://127.0.0.1:4173";
const entrypoints = ["/", "/shopping-list/"];
const projectEntrypoints = [];

// Keep Swedish compound forms such as "testvideo", "humorvideo" and
// "videomotorn" routed into the JARVIS video pipeline.
const videoRequestPattern = /\b(skapa|gör(?:a)?|bygg|producera|framställ|ta fram|fixa)\b.{0,80}(?:\b(?:video|short|film|klipp|avsnitt|tiktok|reel)\w*|\w*video\w*)|(?:\b(?:video|short|film|klipp|avsnitt|tiktok|reel)\w*|\w*video\w*).{0,80}\b(skapa|gör|bygg|producera|fixa)\b/i;
for (const phrase of ["Gör en testvideo åt mig", "Skapa en humorvideo", "Fixa videomotorn", "Skapa en kort TikTok-video"]) {
  if (!videoRequestPattern.test(phrase)) {
    console.error("FAIL: JARVIS did not recognize video request: " + phrase);
    process.exit(1);
  }
}

function collectHtml(directory) {
  if (!fs.existsSync(directory)) return;
  for (const entry of fs.readdirSync(directory, { withFileTypes: true })) {
    const full = path.join(directory, entry.name);
    if (entry.isDirectory()) collectHtml(full);
    else if (entry.isFile() && entry.name.toLowerCase() === "index.html") {
      const route = "/" + path.relative(root, full).split(path.sep).join("/");
      entrypoints.push(route);
      projectEntrypoints.push(route);
    }
  }
}

if (fs.existsSync(path.join(root, "arcade.html"))) entrypoints.push("/arcade.html");
if (fs.existsSync(path.join(root, "aqua-world.html"))) entrypoints.push("/aqua-world.html");
if (fs.existsSync(path.join(root, "infinity-match3.html"))) entrypoints.push("/infinity-match3.html");
collectHtml(path.join(root, "projects"));
if (projectEntrypoints.length === 0) {
  console.error("FAIL: no generated project entrypoints found; browser QA cannot pass.");
  process.exit(1);
}

const browser = await chromium.launch({ headless: true });
const failures = [];
const results = [];
try {
  for (const route of entrypoints) {
    for (const viewport of [
      { name: "desktop", width: 1365, height: 900 },
      { name: "mobile", width: 390, height: 844 }
    ]) {
      const page = await browser.newPage({ viewport: { width: viewport.width, height: viewport.height }, serviceWorkers: "block" });
      if (route.includes("/projects/nexora-store/")) {
        // Use isolated, clearly synthetic QA fixtures. The live storefront itself
        // reads only approved active products from the database API.
        await page.route("**/api/nexora/products", route => route.fulfill({
          status: 200, contentType: "application/json",
          body: JSON.stringify({ products: [
            { id: "lamp", name: "Nordic bordslampa", description: "Testprodukt för belysning.", category: "Belysning", price_sek: 899, active: true },
            { id: "wool-throw", name: "Mjuk ullpläd", description: "Testprodukt i ull.", category: "Textil", price_sek: 699, active: true },
            { id: "dinner-set", name: "Keramisk servis", description: "Testprodukt för dukning.", category: "Dukning", price_sek: 499, active: true },
            { id: "vase", name: "Skulptural vas", description: "Testprodukt för inredning.", category: "Inredning", price_sek: 299, active: true },
            { id: "wall-light", name: "Vägglampa", description: "Testprodukt för belysning.", category: "Belysning", price_sek: 549, active: true },
            { id: "linen", name: "Linneservetter", description: "Testprodukt för dukning.", category: "Dukning", price_sek: 149, active: true }
          ], count: 6, source: "browser-qa-fixture" })
        }));
      }
      await page.route("**/api/status", route => route.fulfill({
        status: 200, contentType: "application/json",
        body: JSON.stringify({ version: "browser-qa", gemini_configured: false, youtube_api_configured: false,
          youtube_channels_configured: 0, youtube_analytics_ready: false, openrouter_configured: false,
          jarvis: "online", nova: "online" })
      }));
      await page.route("**/api/team/status", route => route.fulfill({
        status: 200, contentType: "application/json",
        body: JSON.stringify({ status: "idle", task: "", phase: "Browser QA", active: [], completed: [] })
      }));
      await page.route("**/api/trading/live/dashboard", route => route.fulfill({
        status: 401, contentType: "application/json",
        body: JSON.stringify({ detail: "Dashboard locked in browser QA" })
      }));
      const pageErrors = [];
      const localFailures = [];
      page.on("pageerror", error => pageErrors.push(error.message));
      page.on("response", response => {
        const isExpectedRetry = response.url() === baseUrl + "/api/video/team/jobs/abcdef123456" && response.status() === 503;
        const isExpectedTradeLock = response.url() === baseUrl + "/api/trading/live/dashboard" && response.status() === 401;
        if (!isExpectedRetry && !isExpectedTradeLock && response.url().startsWith(baseUrl) && response.status() >= 400) {
          localFailures.push(response.status() + " " + response.url());
        }
      });
      try {
        const response = await page.goto(baseUrl + route, { waitUntil: "domcontentloaded", timeout: 20000 });
        if (!response || !response.ok()) localFailures.push("Document request did not return a successful response.");
        await page.locator("body").waitFor({ state: "visible", timeout: 5000 });
        await page.waitForTimeout(500);
        const bodyTextLength = await page.locator("body").innerText().then(value => value.trim().length).catch(() => 0);
        const visibleCanvas = await page.locator("canvas:visible").count();
        if (bodyTextLength === 0 && visibleCanvas === 0) localFailures.push("Page appears blank.");
        const dimensions = await page.evaluate(() => ({ viewport: document.documentElement.clientWidth, document: document.documentElement.scrollWidth }));
        if (dimensions.document > dimensions.viewport + 2) localFailures.push("Horizontal overflow: " + dimensions.document + "px > " + dimensions.viewport + "px.");

        if (route === "/arcade.html") {
          const matchCard = page.locator('a[href="/infinity-match3"]');
          if (await matchCard.count() !== 1) localFailures.push("Arcade Hub does not expose the INFINITY MATCH game link.");
          const mainSource = fs.readFileSync(path.join(root, "main.py"), "utf8");
          if (!mainSource.includes('@app.get("/infinity-match3")') || !mainSource.includes("async def infinity_match_home")) {
            localFailures.push("FastAPI route for INFINITY MATCH is missing.");
          }
        }

        if (route === "/arcade.html") {
          const aquaCard = page.locator('a[href="/aqua-world"]');
          if (await aquaCard.count() !== 1) localFailures.push("Arcade Hub does not expose the AQUA WORLD game link.");
          const mainSource = fs.readFileSync(path.join(root, "main.py"), "utf8");
          if (!mainSource.includes('@app.get("/aqua-world")') || !mainSource.includes("async def aqua_world_home")) {
            localFailures.push("FastAPI route for AQUA WORLD is missing.");
          }
        }

        if (route === "/aqua-world.html") {
          await page.waitForFunction(() => {
            const canvas = document.querySelector("#tank");
            return canvas && canvas.width > 0 && canvas.height > 0 && document.querySelectorAll("#fishList .fish-row").length >= 3;
          }, null, { timeout: 5000 });
          await page.waitForTimeout(500);
          const renderedPixels = await page.locator("#tank").evaluate(canvas => {
            const pixels = canvas.getContext("2d").getImageData(0, 0, canvas.width, canvas.height).data;
            let visible = 0;
            for (let i = 3; i < pixels.length; i += 4) if (pixels[i] > 0) visible++;
            return visible;
          });
          if (renderedPixels < 1000) localFailures.push("Aquarium canvas did not render visible scene pixels.");
          if (await page.locator("#coins").innerText() === "") localFailures.push("Aquarium coin balance is missing.");
          await page.locator("#feed").click();
          if (!(await page.locator("#actionNote").innerText()).toLowerCase().includes("mat")) localFailures.push("Feed action did not provide visible feedback.");
          await page.locator("#shop").click();
          await page.locator("#modal").waitFor({ state: "visible", timeout: 3000 });
          if (!(await page.locator("#modalTitle").innerText()).includes("Fiskbutiken")) localFailures.push("Fish shop did not open.");
          if (await page.locator("#modalItems .shop-item").count() < 7) localFailures.push("Fish shop does not show all seven species.");
          const scalarItem = page.locator("#modalItems .shop-item").filter({ hasText: "Skalär" });
          if (await scalarItem.count() !== 1) localFailures.push("Skalär is missing from the fish shop.");
          else await scalarItem.locator("button").click();
          const scalarRow = page.locator("#fishList .fish-row").filter({ hasText: "Skalär" });
          if (await scalarRow.count() !== 1) localFailures.push("Buying a Skalär did not add it to the aquarium.");
          else if (!(await scalarRow.innerText()).includes("Hälsa 100%")) localFailures.push("New fish did not receive initialized wellbeing values.");
          const plantsBefore = Number(await page.locator("#plantCount").innerText());
          const coinsBeforePlant = Number(await page.locator("#coins").innerText());
          await page.locator("#decorate").click();
          await page.locator("#modal").waitFor({ state: "visible", timeout: 3000 });
          const javaFern = page.locator("#modalItems .shop-item").filter({ hasText: "Javaormbunke" });
          if (await javaFern.count() !== 1) localFailures.push("Java fern is missing from the plant shop.");
          else await javaFern.locator("button").click();
          if (Number(await page.locator("#plantCount").innerText()) !== plantsBefore + 1) localFailures.push("Buying a Java fern did not increase the plant count.");
          if (Number(await page.locator("#coins").innerText()) !== coinsBeforePlant - 25) localFailures.push("Plant purchase did not deduct the correct coin amount.");
          // Force weak water values, then verify both care actions restore the ecosystem.
          await page.evaluate(() => {
            const state = JSON.parse(localStorage.getItem("aquaworld-save"));
            state.quality = 50;
            state.oxygen = 45;
            state.clean = 40;
            localStorage.setItem("aquaworld-save", JSON.stringify(state));
          });
          await page.reload();
          await page.locator("#water").click();
          await page.locator("#water").click();
          const waterState = await page.evaluate(() => JSON.parse(localStorage.getItem("aquaworld-save") || "{}"));
          if (waterState.quality < 94 || waterState.oxygen < 61 || waterState.clean < 60) localFailures.push("Water changes did not restore the expected water parameters.");
          await page.locator("#filter").click();
          const filterState = await page.evaluate(() => JSON.parse(localStorage.getItem("aquaworld-save") || "{}"));
          if (filterState.quality < 100 || filterState.clean < 94) localFailures.push("Filter cleaning did not restore cleanliness and water quality.");
          await page.locator("#breed").click();
          await page.locator("#modal").waitFor({ state: "visible", timeout: 3000 });
          if (!(await page.locator("#modalTitle").innerText()).includes("Avel")) localFailures.push("Breeding and fry panel did not open.");
          const neonBreeding = page.locator("#modalItems .shop-item").filter({ hasText: "Neontetra" });
          if (await neonBreeding.count() !== 1) localFailures.push("Eligible Neontetra breeding option is missing.");
          else await neonBreeding.locator("button").click();
          const breedingState = await page.evaluate(() => JSON.parse(localStorage.getItem("aquaworld-save") || "{}"));
          if (!breedingState.breeding || breedingState.breeding.speciesId !== 1) localFailures.push("Starting breeding did not persist an active egg batch.");
          if (!(await page.locator("#actionNote").innerText()).includes("Rom utvecklas")) localFailures.push("Active breeding countdown is not visible.");
          // Move the persisted hatch deadline into the past to exercise the real hatch handler deterministically.
          await page.evaluate(() => {
            const state = JSON.parse(localStorage.getItem("aquaworld-save"));
            state.breeding.hatchAt = Date.now() - 1;
            localStorage.setItem("aquaworld-save", JSON.stringify(state));
          });
          await page.reload();
          await page.waitForFunction(() => document.querySelector("#fishList")?.innerText.includes("4 yngel"), null, { timeout: 5000 });
          const hatchedState = await page.evaluate(() => JSON.parse(localStorage.getItem("aquaworld-save") || "{}"));
          if (hatchedState.breeding) localFailures.push("Hatched eggs were not cleared from the active breeding state.");
          if (!hatchedState.fryBatches?.some(batch => batch.speciesId === 1 && batch.count === 4)) localFailures.push("Hatched fry batch was not persisted.");
          if (await page.evaluate(() => localStorage.getItem("aquaworld-save")) === null) localFailures.push("Aquarium save did not survive a browser reload.");
        }

        if (route === "/infinity-match3.html") {
          await page.waitForFunction(() => document.querySelectorAll("#board .tile").length === 64, null, { timeout: 5000 });
          const validMove = await page.evaluate(() => {
            const board = document.querySelector("#board");
            for (let i = 0; i < 64; i++) {
              const r = Math.floor(i / 8), c = i % 8;
              for (const [dr, dc] of [[0, 1], [1, 0]]) {
                const rr = r + dr, cc = c + dc;
                if (rr >= 8 || cc >= 8) continue;
                const before = document.querySelector("#moves").textContent;
                board.children[i].click();
                board.children[rr * 8 + cc].click();
                if (document.querySelector("#moves").textContent !== before) return true;
              }
            }
            return false;
          });
          if (!validMove) localFailures.push("Match-3 board did not expose a legal adjacent swap.");
          await page.waitForFunction(() => Number((document.querySelector("#score")?.textContent || "0").replace(/[^0-9]/g, "")) > 0, null, { timeout: 4000 });
          if (await page.locator("#moves").innerText() !== "24") localFailures.push("A valid match did not consume exactly one move.");
          // Wait for the complete match cascade before interacting with controls.
          // The level-result overlay is opened at the end of the cascade, after the
          // score changes, so checking for it before the board unlocks is racy.
          await page.waitForFunction(() => document.querySelector("#shuffle")?.disabled === false, null, { timeout: 8000 });
          const resultOverlay = page.locator("#overlay.show");
          if (await resultOverlay.count()) {
            await page.locator("#continue").click();
            await page.locator("#overlay").waitFor({ state: "hidden", timeout: 3000 });
          }
          await page.locator("#hint").click();
          if (await page.locator("#board .tile.hint").count() === 0) localFailures.push("Hint did not highlight a legal move.");
          await page.locator("#shuffle").click();
          await page.locator("#hammer").click();
          const beforeHammer = await page.locator("#score").innerText();
          await page.locator("#board .tile").first().click();
          await page.waitForFunction(previous => document.querySelector("#score")?.textContent !== previous, beforeHammer, { timeout: 4000 });
          if (await page.locator("#board .tile").count() !== 64) localFailures.push("Board size changed after using the hammer power-up.");
          const hammerScore = Number((await page.locator("#score").innerText()).replace(/[^0-9]/g, ""));
          if (!(await page.evaluate(score => Number(localStorage.getItem("infinity-match-best") || 0) >= score, hammerScore))) {
            localFailures.push("High score did not include the hammer power-up points.");
          }
          if (!(await page.evaluate(() => Number(localStorage.getItem("infinity-match-best") || 0) > 0))) {
            localFailures.push("High score was not persisted to local storage.");
          }
        }

        if (route === "/shopping-list/") {
          // Functional checks for the shopping list's core interactions on desktop and mobile.
          const qaRow = page.locator(".item[data-item-id]").filter({ hasText: "QA-Apples" });
          await page.locator("#itemInput").fill("QA-Apples");
          await page.locator('#addForm button[type="submit"]').click();
          await page.waitForTimeout(300);
          if (await qaRow.count() !== 1) {
            localFailures.push("Shopping list add failed: " + await page.locator("#toast").innerText() + " | " + pageErrors.join("; "));
          } else {
            await page.locator("#extrasToggle").click();
            await page.locator("#extrasPanel").waitFor({ state: "visible", timeout: 3000 });
            await page.locator("#itemPrice").fill("12.5");
            await page.locator("#itemInput").fill("QA-Price");
            await page.locator('#addForm button[type="submit"]').click();
            await page.waitForTimeout(300);
            const priceRow = page.locator(".item[data-item-id]").filter({ hasText: "QA-Price" });
            if (await priceRow.count() !== 1) localFailures.push("Price item add failed: " + await page.locator("#toast").innerText());
            else if (!(await priceRow.locator(".price").innerText()).includes("12,50")) localFailures.push("Shopping list did not display the entered price.");

            // The current shopping-list UI uses a shared background image picker,
            // not per-item photo uploads. Verify the supported control instead.
            if (!(await page.locator("#backgroundFile").count())) localFailures.push("Shopping list background image picker is missing.");
            if (!(await page.locator("#chooseBackground").count())) localFailures.push("Shopping list background image button is missing.");

            await qaRow.click();
            if (!(await qaRow.evaluate(el => el.classList.contains("done")))) localFailures.push("Tapping the shopping item did not mark it complete.");
            await page.locator("#toast button").getByText("Ångra").click();
            if (await qaRow.evaluate(el => el.classList.contains("done"))) localFailures.push("Undo did not restore the unchecked shopping item.");
            await qaRow.locator("[data-fav]").click();
            await page.locator("#menuToggle").click();
            await page.locator("#favoritesBtn").click();
            if (await page.locator(".item[data-item-id]").filter({ hasText: "QA-Apples" }).count() !== 1) localFailures.push("Favorites filter did not show the favorited item.");
            await page.locator("#favoritesBtn").click();
            await page.locator("#themeSelect").selectOption("dark");
            if (!(await page.locator("body").evaluate(el => el.classList.contains("dark")))) localFailures.push("Dark mode did not activate.");
            await page.locator("#themeSelect").selectOption("light");
            await page.locator("#templatesBtn").click();
            if (!(await page.locator("#modal").evaluate(el => el.classList.contains("open")))) localFailures.push("Shopping list templates modal did not open.");
            await page.locator("#modalClose").click();
            await qaRow.locator("[data-del]").click();
            await page.locator("#toast button").getByText("Ångra").click();
            if (await qaRow.count() !== 1) localFailures.push("Undo did not restore a deleted shopping item.");
          }
        }

        if (projectEntrypoints.includes(route)) {
          const html = fs.readFileSync(path.join(root, route.replace(/^\//, "")), "utf8");
          const scripts = [...html.matchAll(/<script\b[^>]*src=["']([^"']+)["'][^>]*>/gi)].map(match => match[1]);
          for (const script of scripts) {
            if (/^(https?:)?\/\//i.test(script)) continue;
            const scriptPath = path.resolve(path.dirname(path.join(root, route.replace(/^\//, ""))), script.split(/[?#]/)[0]);
            if (!fs.existsSync(scriptPath)) localFailures.push("Missing project script: " + script);
          }
          if (route.includes("/projects/nexora-store/")) {
            await page.waitForFunction(() => document.querySelectorAll("#productGrid .product-card").length === 6, null, { timeout: 7000 });
            const nexoraCopy = await page.locator("body").innerText();
            if (!nexoraCopy.includes("Handla utan konto")) localFailures.push("Guest shopping information is missing.");
            if (!nexoraCopy.includes("Medlemskap är helt frivilligt")) localFailures.push("Membership is not clearly optional.");
            if (await page.locator('#checkoutForm input[type="password"]').count() !== 0) localFailures.push("Guest checkout unexpectedly asks for a password.");
            const imageResults = await page.locator("#productGrid .product-image").evaluateAll(images => Promise.all(images.map(img => {
              img.loading = "eager";
              return img.decode().then(() => ({ src: img.currentSrc || img.src, ok: img.naturalWidth > 0 })).catch(() => ({ src: img.src, ok: false }));
            })));
            for (const image of imageResults) if (!image.ok) localFailures.push("Product image failed to load: " + image.src);
            await page.locator('[data-category="belysning"]').click();
            if (await page.locator("#productGrid .product-card").count() !== 2) localFailures.push("Category filter did not return the two expected lighting products.");
            await page.locator('[data-category="alla"]').click();
            await page.locator("#searchInput").fill("ullpläd");
            if (await page.locator("#productGrid .product-card").count() !== 1) localFailures.push("Product search did not return the expected result.");
            await page.locator("#searchInput").fill("");
            await page.locator('[data-add="lamp"]').click();
            if ((await page.locator("#cartCount").innerText()) !== "1") localFailures.push("Add-to-cart did not update the cart count.");
            await page.locator("#cartOpen").click();
            if (!(await page.locator("#cartDrawer").evaluate(el => el.classList.contains("open")))) localFailures.push("Cart drawer did not open.");
            await page.locator('[data-quantity="1"]').click();
            if (!(await page.locator("#cartLines").innerText()).includes("2")) localFailures.push("Cart quantity control did not increment.");
            await page.locator("#checkoutOpen").click();
            if (!(await page.locator("#checkoutBackdrop").evaluate(el => el.classList.contains("open")))) localFailures.push("Checkout test modal did not open.");
            await page.locator('#checkoutForm input[name="name"]').fill("Testkund");
            await page.locator('#checkoutForm input[name="email"]').fill("test@example.com");
            await page.locator('#checkoutForm input[name="address"]').fill("Testgatan 1");
            await page.locator('#checkoutForm input[name="postal"]').fill("12345");
            await page.locator('#checkoutForm input[name="city"]').fill("Stockholm");
            await page.locator('#checkoutForm button[type="submit"]').click();
            if (await page.locator("#checkoutSuccess").isHidden()) localFailures.push("Checkout did not show the test-order confirmation.");
            if ((await page.locator("#cartCount").innerText()) !== "0") localFailures.push("Cart was not cleared after the test order.");
          }
          if (route.includes("jarvis-kritisk-slutgranskning-av-pr-26-o")) {
            // Functional checks for the generated JARVIS portal, not just page-load smoke tests.
            await page.locator("#taskInput").fill("QA funktionstest");
            await page.locator("#addTaskBtn").click();
            if (await page.locator("#taskList").getByText("QA funktionstest").count() !== 1) localFailures.push("Task add did not create a visible task.");
            await page.locator("#taskList").getByRole("button", { name: "Klar" }).last().click();
            if (await page.locator("#taskList").getByText("QA funktionstest").count() !== 0) localFailures.push("Task completion did not remove the task.");

            if (viewport.name === "mobile") {
              await page.locator("#menuToggle").click();
              if (!(await page.locator("#mainNav").evaluate(el => el.classList.contains("open")))) localFailures.push("Mobile menu did not open.");
            }
            await page.locator('[data-target="panel-game"]').click();
            await page.waitForFunction(() => { const panel = document.querySelector("#panel-game"); const canvas = document.querySelector("#gameCanvas"); const container = document.querySelector("#game-container"); return panel?.classList.contains("active") && canvas && canvas.width >= 280 && container?.clientWidth > 0; }, null, { timeout: 5000 });
            await page.locator("#startGameBtn").click();
            if ((await page.locator("#gameOverlay").evaluate(el => getComputedStyle(el).display)) !== "none") localFailures.push("Game overlay did not close after Start.");
            const beforeX = await page.evaluate(() => window.__jarvisGame?.player.x);
            if (viewport.name === "mobile") {
              await page.locator("#btnRight").dispatchEvent("pointerdown", { pointerId: 1, pointerType: "touch", isPrimary: true });
              await page.waitForTimeout(160);
              await page.locator("#btnRight").dispatchEvent("pointerup", { pointerId: 1, pointerType: "touch", isPrimary: true });
            } else {
              await page.keyboard.down("ArrowRight");
              await page.waitForTimeout(160);
              await page.keyboard.up("ArrowRight");
            }
            const afterX = await page.evaluate(() => window.__jarvisGame?.player.x);
            const gameRunning = await page.evaluate(() => window.__jarvisGame?.isRunning);
            if (gameRunning !== true) localFailures.push("Game is not running after Start.");
            if (!(afterX > beforeX)) localFailures.push("Right movement control did not move the player.");

            if (viewport.name === "mobile") {
              await page.locator("#menuToggle").click();
              if (!(await page.locator("#mainNav").evaluate(el => el.classList.contains("open")))) localFailures.push("Mobile menu did not reopen before Diagnostics navigation.");
            }
            await page.locator('[data-target="panel-diag"]').click();
            await page.route("**/health", route => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ status: "online" }) }));
            await page.route("**/api/status", route => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ gemini_configured: true }) }));
            await page.route("**/api/chat", route => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ status: "online", engine: "Gemini", reply: "OK" }) }));
            await page.route("**/api/memory/status", route => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ status: "online", storage: "supabase" }) }));
            await page.locator("#runDiagBtn").click();
            await page.waitForFunction(() => document.querySelector("#status-gemini")?.textContent.includes("Gemini-anrop lyckades"), null, { timeout: 5000 });
            await page.waitForFunction(() => document.querySelector("#status-supabase")?.textContent.includes("Supabase används"), null, { timeout: 5000 });
          }
          if (await page.locator("canvas#wf-canvas").count()) {
            await page.locator("#wf-start-btn").click();
            await page.waitForFunction(() => document.querySelector("#wf-overlay")?.classList.contains("hidden"), null, { timeout: 3000 });
            const status = await page.locator("#wf-status").innerText();
            if (status !== "AKTIV") localFailures.push("Game did not enter active state after Start.");
            const canvasSize = await page.locator("#wf-canvas").evaluate(canvas => ({ width: canvas.width, height: canvas.height }));
            if (canvasSize.width < 1 || canvasSize.height < 1) localFailures.push("Game canvas has invalid dimensions.");
          }
          if (route.includes("/projects/jarvis-led-confidential-surprise-project/")) {
            await page.locator("#businessName").fill("QA Testbutik");
            await page.locator("#businessType").selectOption("butik");
            await page.locator("#location").fill("Örebro");
            await page.locator("#audience").fill("lokala kunder");
            await page.locator("#offer").fill("vårens nyheter och personlig service");
            await page.locator("#generateBtn").click();
            await page.waitForFunction(() => {
              const root = document.querySelector("#resultsContent");
              return root && !root.hidden && document.querySelectorAll("#resultCards [data-output-card]").length >= 9;
            }, null, { timeout: 6000 });
            const generatedText = await page.locator("#resultCards").innerText();
            if (!generatedText.includes("QA Testbutik")) localFailures.push("Generated campaign does not include the business name.");
            if (!generatedText.includes("vårens nyheter")) localFailures.push("Generated campaign does not include the supplied offer.");
            if (generatedText.includes("QA Testbutik i i Örebro")) localFailures.push("Generated Instagram copy duplicated the location preposition.");
            const editable = page.locator("#resultCards [data-card-body]").first();
            await editable.fill("QA redigerad kampanjtext");
            const downloadPromise = page.waitForEvent("download", { timeout: 6000 });
            await page.locator("#exportBtn").click();
            const download = await downloadPromise;
            if (!download.suggestedFilename().endsWith(".txt")) localFailures.push("Campaign export did not produce a text file.");
            const exportedPath = await download.path();
            const exportedText = exportedPath ? fs.readFileSync(exportedPath, "utf8") : "";
            if (!exportedText.includes("QA redigerad kampanjtext")) localFailures.push("Campaign export did not include the edited card text.");
            if (!generatedText.includes("Instagram · Erbjudandet i fokus") || !generatedText.includes("Facebook · Erbjudandet i fokus")) localFailures.push("Selected channels did not receive their own tailored post cards.");
            const instagramCard = page.locator("#resultCards [data-output-card]").filter({ hasText: "Instagram · Erbjudandet i fokus" }).first();
            const facebookCard = page.locator("#resultCards [data-output-card]").filter({ hasText: "Facebook · Erbjudandet i fokus" }).first();
            if ((await instagramCard.innerText()) === (await facebookCard.innerText())) localFailures.push("Instagram and Facebook copy was not differentiated.");
            await page.reload({ waitUntil: "domcontentloaded" });
            if (await page.locator("#businessName").inputValue() !== "QA Testbutik") localFailures.push("Campaign draft was not restored after reload.");
            if (!(await page.locator("#resultCards [data-card-body]").first().innerText()).includes("QA redigerad kampanjtext")) localFailures.push("Edited campaign text was not restored after reload.");
          }
        }
        if (route === "/shopping-list/") {
          await page.evaluate(async () => {
            const registrations = await navigator.serviceWorker?.getRegistrations?.() || [];
            await Promise.all(registrations.map(registration => registration.unregister()));
          });
          await page.addInitScript(() => {
            Object.defineProperty(navigator, "serviceWorker", {
              configurable: true,
              value: { register: async () => ({}) }
            });
          });
          await page.reload({ waitUntil: "domcontentloaded" });
          let sharedItems = [];
          let itemSequence = 0;
          let mainReadCount = 0;
          let updatedAt = "2026-11-23T19:00:00.000Z";
          const token = "a".repeat(64);
          await page.evaluate(() => {
            Object.defineProperty(navigator, "share", {
              configurable: true,
              value: async data => { window.__sharedPayload = data; }
            });
            Object.defineProperty(navigator, "clipboard", {
              configurable: true,
              value: { writeText: async text => { window.__sharedPayload = { url: text }; } }
            });
          });
          await page.route("**/api/shopping-list", async route => {
            if (route.request().method() === "POST") {
              const body = route.request().postDataJSON();
              sharedItems = (body.items || []).map((item, index) => ({
                ...item, id: "item-" + (index + 1), created_at: updatedAt, updated_at: updatedAt
              }));
              itemSequence = sharedItems.length;
              return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
                token, list_id: "shared-list-1", updated_at: updatedAt, items: sharedItems
              }) });
            }
            mainReadCount++;
            if (route.request().headers()["authorization"] !== "Bearer " + token) {
              localFailures.push("Shared list read did not send its bearer token.");
            }
            return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
              list_id: "shared-list-1", updated_at: updatedAt, items: sharedItems
            }) });
          });
          await page.route("**/api/shopping-list/items", async route => {
            if (route.request().method() !== "POST") return route.fulfill({ status: 405, body: "Method not allowed" });
            const body = route.request().postDataJSON();
            const item = { ...body, id: "item-" + (++itemSequence), done: false, created_at: updatedAt, updated_at: updatedAt };
            sharedItems.unshift(item);
            updatedAt = new Date(Date.parse(updatedAt) + 1000).toISOString();
            return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ item }) });
          });
          await page.route("**/api/shopping-list/items/*", async route => {
            const id = route.request().url().split("/").pop();
            if (route.request().method() === "PATCH") {
              const item = sharedItems.find(entry => entry.id === id);
              if (item) Object.assign(item, route.request().postDataJSON());
              updatedAt = new Date(Date.parse(updatedAt) + 1000).toISOString();
              return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ item }) });
            }
            if (route.request().method() === "DELETE") {
              sharedItems = sharedItems.filter(entry => entry.id !== id);
              updatedAt = new Date(Date.parse(updatedAt) + 1000).toISOString();
              return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ deleted: true }) });
            }
            return route.fulfill({ status: 405, body: "Method not allowed" });
          });
          await page.route("**/api/shopping-list/clear-completed", async route => {
            sharedItems = sharedItems.filter(item => !item.done);
            updatedAt = new Date(Date.parse(updatedAt) + 1000).toISOString();
            return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ deleted: 1 }) });
          });

          await page.locator("#itemInput").fill("Mjölk");
          await page.locator('#addForm button[type="submit"]').click();
          if (await page.locator("#list").getByText("Mjölk").count() !== 1) localFailures.push("Local shopping-list add failed.");
          await page.locator("#share").click();
          console.log("SHOPPING QA: waiting for share link");
          await page.waitForFunction(() => !!window.__sharedPayload?.url, null, { timeout: 5000 });
          const shareData = await page.evaluate(() => window.__sharedPayload);
          if (!shareData.url.includes("#list=" + token)) localFailures.push("Share URL did not contain the private fragment token.");
          if (await page.evaluate(() => localStorage.getItem("shoppingListToken")) !== token) localFailures.push("Shared-list token was not saved locally.");
          if (!(await page.locator("#syncStatus").innerText()).includes("synkas automatiskt")) localFailures.push("Shared sync status was not displayed.");

          const partner = await browser.newPage({ viewport: { width: viewport.width, height: viewport.height } });
          await partner.addInitScript(() => {
            Object.defineProperty(navigator, "serviceWorker", {
              configurable: true,
              value: { register: async () => ({}) }
            });
          });
          const partnerFailures = [];
          partner.on("pageerror", error => partnerFailures.push(error.message));
          partner.on("request", request => {
            if (request.url().includes("/api/shopping-list")) console.log("SHOPPING QA: partner request", request.method(), request.url());
          });
          partner.on("response", response => {
            if (response.url().includes("/api/shopping-list")) console.log("SHOPPING QA: partner response", response.status(), response.url());
          });
          partner.on("console", message => {
            if (message.type() === "error") console.log("SHOPPING QA: partner console error", message.text());
          });
          await partner.route(/\/api\/shopping-list(?:\/.*)?$/, async route => {
            const requestUrl = new URL(route.request().url());
            const method = route.request().method();
            if (route.request().headers()["authorization"] !== "Bearer " + token) {
              partnerFailures.push("Partner request did not send the shared bearer token.");
            }
            if (requestUrl.pathname === "/api/shopping-list" && method === "GET") {
              return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
                list_id: "shared-list-1", updated_at: updatedAt, items: sharedItems
              }) });
            }
            if (requestUrl.pathname === "/api/shopping-list/items" && method === "POST") {
              const body = route.request().postDataJSON();
              const item = { ...body, id: "item-" + (++itemSequence), done: false, created_at: updatedAt, updated_at: updatedAt };
              sharedItems.unshift(item);
              updatedAt = new Date(Date.parse(updatedAt) + 1000).toISOString();
              return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ item }) });
            }
            if (requestUrl.pathname.startsWith("/api/shopping-list/items/") && method === "PATCH") {
              const id = requestUrl.pathname.split("/").pop();
              const item = sharedItems.find(entry => entry.id === id);
              if (item) Object.assign(item, route.request().postDataJSON());
              updatedAt = new Date(Date.parse(updatedAt) + 1000).toISOString();
              return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ item }) });
            }
            if (requestUrl.pathname.startsWith("/api/shopping-list/items/") && method === "DELETE") {
              const id = requestUrl.pathname.split("/").pop();
              sharedItems = sharedItems.filter(entry => entry.id !== id);
              updatedAt = new Date(Date.parse(updatedAt) + 1000).toISOString();
              return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ deleted: true }) });
            }
            return route.fulfill({ status: 404, contentType: "application/json", body: JSON.stringify({ detail: "Unhandled partner test route" }) });
          });
          await partner.goto(shareData.url, { waitUntil: "domcontentloaded", timeout: 10000 });
          console.log("SHOPPING QA: waiting for partner initial list");
          await partner.waitForFunction(() => document.querySelector("#list")?.innerText.includes("Mjölk"), null, { timeout: 5000 });
          if (await partner.evaluate(() => localStorage.getItem("shoppingListToken")) !== token) partnerFailures.push("Partner device did not store the shared token.");
          console.log("SHOPPING QA: checkbox before click", await partner.locator('[data-check="item-1"]').evaluate(el => el.outerHTML));
          await partner.locator('[data-check="item-1"]').click();
          await partner.waitForTimeout(500);
          console.log("SHOPPING QA: state after click", JSON.stringify(sharedItems), await partner.locator("#list").innerText(), await partner.locator("#list").innerHTML());
          console.log("SHOPPING QA: waiting for partner checkbox mutation");
          await partner.waitForFunction(() => document.querySelector("#list .item.done .name")?.textContent === "Mjölk", null, { timeout: 5000 });
          console.log("SHOPPING QA: partner state changed", JSON.stringify(sharedItems));
          await page.bringToFront();
          console.log("SHOPPING QA: waiting for first device to see partner check-off");
          await page.waitForTimeout(3500);
          const ownerSyncDebug = await page.evaluate(() => ({
            hidden: document.hidden,
            token: localStorage.getItem("shoppingListToken"),
            doneName: document.querySelector("#list .item.done .name")?.textContent || "",
            listText: document.querySelector("#list")?.innerText || "",
            syncStatus: document.querySelector("#syncStatus")?.textContent || ""
          }));
          console.log("SHOPPING QA DEBUG OWNER", JSON.stringify({mainReadCount, ownerSyncDebug, sharedItems}));
          if (ownerSyncDebug.doneName !== "Mjölk") localFailures.push("Owner did not receive partner checkbox update within one poll interval.");

          await partner.locator("#itemInput").fill("Ägg");
          await partner.locator('#addForm button[type="submit"]').click();
          await page.bringToFront();
          console.log("SHOPPING QA: waiting for owner to see partner-added item");
          await page.waitForFunction(() => document.querySelector("#list")?.innerText.includes("Ägg"), null, { timeout: 7000 });

          await page.locator("#itemInput").fill("Bröd");
          await page.locator('#addForm button[type="submit"]').click();
          await partner.bringToFront();
          console.log("SHOPPING QA: waiting for partner to see owner-added item");
          await partner.waitForFunction(() => document.querySelector("#list")?.innerText.includes("Bröd"), null, { timeout: 7000 });
          const breadDelete = partner.locator(".item").filter({ hasText: "Bröd" }).locator("[data-del]");
          await breadDelete.click();
          await page.bringToFront();
          console.log("SHOPPING QA: waiting for owner to see partner deletion");
          await page.waitForFunction(() => !document.querySelector("#list")?.innerText.includes("Bröd"), null, { timeout: 7000 });

          await page.locator("#clear").click();
          await partner.bringToFront();
          console.log("SHOPPING QA: waiting for partner to see completed item removed");
          await partner.waitForFunction(() => !document.querySelector("#list")?.innerText.includes("Mjölk"), null, { timeout: 7000 });
          if (partnerFailures.length) localFailures.push(...partnerFailures);
          await partner.close();
        }

        if (route === "/") {
          // Navigate through the real home-screen control instead of force-opening the studio.
          await page.locator(".jarvis-nova-link").click();
          const novaOpened = await page.waitForFunction(() => !document.querySelector("#novaView")?.classList.contains("hidden"), null, { timeout: 5000 }).then(() => true).catch(() => false);
          if (!novaOpened) {
            const navigationDebug = await page.evaluate(() => {
              const button = document.querySelector(".jarvis-nova-link");
              const rect = button?.getBoundingClientRect();
              const hit = rect ? document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2) : null;
              const view = document.querySelector("#novaView");
              return {
                viewport: { width: innerWidth, height: innerHeight },
                novaClass: view?.className,
                novaDisplay: view ? getComputedStyle(view).display : null,
                homeClass: document.querySelector("#homeView")?.className,
                enterRoomType: typeof window.enterRoom,
                button: button ? { rect: { x: rect.x, y: rect.y, width: rect.width, height: rect.height }, display: getComputedStyle(button).display, pointerEvents: getComputedStyle(button).pointerEvents, onclick: button.getAttribute("onclick"), hitTag: hit?.tagName, hitClass: hit?.className } : null
              };
            });
            localFailures.push("NOVA navigation failed after button click: " + JSON.stringify(navigationDebug));
          }
          if (await page.locator("#videoTeamCreator").count() !== 1) localFailures.push("Video creator panel is missing.");
          if (await page.locator("#videoFindIdeas").count() !== 1) localFailures.push("Trend discovery button is missing.");
          if (await page.locator("#videoCreateOriginal").count() !== 1) localFailures.push("Original video button is missing.");
          if (await page.locator("#videoAspectSelect").count() !== 1) localFailures.push("Video aspect selector is missing.");
          if (await page.locator("#videoDurationSelect").count() !== 1) localFailures.push("Factual video duration selector is missing.");
          await page.locator("#videoTypeSelect").selectOption("explainer");
          if (await page.locator("#videoDurationWrap").evaluate(el => getComputedStyle(el).display) === "none") localFailures.push("Factual duration selector did not appear for explainers.");
          await page.locator("#videoTypeSelect").selectOption("humor");
          if (await page.locator("#videoDurationWrap").evaluate(el => getComputedStyle(el).display) !== "none") localFailures.push("Factual duration selector remained visible for humor.");

          let videoIdeasRequestSeen = false;
          page.on("request", request => {
            if (request.url().includes("/api/video/team/ideas")) videoIdeasRequestSeen = true;
          });
          await page.route("**/api/video/team/ideas", route => route.fulfill({
            status: 200, contentType: "application/json",
            body: JSON.stringify({ status: "ok", ideas: [{ title: "Testtrend Sverige", traffic: "20K+", source: "Google Trends Sverige", source_url: "https://trends.google.com/", angle: "Gör en egen version." }], note: "Testdata." })
          }));
          await page.locator("#videoFindIdeas").scrollIntoViewIfNeeded();
          await page.locator("#videoFindIdeas").click({ force: true });
          const trendRendered = await page.waitForFunction(() => document.querySelector("#videoIdeasList")?.innerText.includes("Testtrend Sverige"), null, { timeout: 5000 }).then(() => true).catch(() => false);
          if (!trendRendered) {
            localFailures.push("Trend discovery did not render. requestSeen=" + videoIdeasRequestSeen +
              "; button=" + JSON.stringify(await page.locator("#videoFindIdeas").evaluate(el => ({ disabled: el.disabled, text: el.textContent }))) +
              "; status=" + JSON.stringify(await page.locator("#videoCreatorStatus").innerText().catch(() => "")) +
              "; result=" + JSON.stringify(await page.locator("#videoIdeasList").innerText().catch(() => "")));
          } else if (!(await page.locator("#videoIdeasList").innerText()).includes("SKAPA EGEN VIDEO")) {
            localFailures.push("Trend result does not offer an original-video action.");
          }

          let createCount = 0;
          await page.route("**/api/video/team/create", async route => {
            createCount++;
            const jobId = createCount === 1 ? "abcdef123456" : "failed123456";
            await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
              status: "queued", job_id: jobId, status_url: "/api/video/team/jobs/" + jobId, topic: "QA humor"
            }) });
          });
          let statusCount = 0;
          await page.route("**/api/video/team/jobs/abcdef123456", async route => {
            statusCount++;
            if (statusCount === 1) return route.fulfill({ status: 503, contentType: "application/json", body: JSON.stringify({ detail: "Tillfälligt servicefel" }) });
            const state = statusCount === 2 ? "queued" : statusCount === 3 ? "running" : "completed";
            const body = state === "completed" ? { status: state, result: {
              status: "completed", job_id: "abcdef123456", topic: "QA humor", format: "9:16", resolution: "720x1280",
              storage_status: "persistent", visual_source: "Egen grafik", script: [{ heading: "TEST", line: "En testscen.", punchline: "Testpoäng." }],
              video_url: "/api/video/team/created/abcdef123456", subtitles_url: "/api/video/team/subtitles/abcdef123456"
            }} : { status: state, job_id: "abcdef123456" };
            return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) });
          });
          const mp4Bytes = Buffer.from([0,0,0,24,102,116,121,112,105,115,111,109,0,0,2,0,105,115,111,109,105,115,111,50]);
          await page.route("**/api/video/team/created/*", route => route.fulfill({ status: 200, contentType: "video/mp4", body: mp4Bytes }));
          await page.route("**/api/video/team/subtitles/*", route => route.fulfill({ status: 200, contentType: "text/plain; charset=utf-8", body: "1\\n00:00:00,000 --> 00:00:02,000\\nTestundertext\\n" }));
          await page.evaluate(() => {
            const originalTimeout = window.setTimeout.bind(window);
            window.setTimeout = (callback, delay, ...args) => originalTimeout(callback, delay === 2500 || delay === 1000 || delay === 2000 || delay === 4000 ? 5 : delay, ...args);
          });
          await page.locator("#videoOriginalTopic").fill("QA humor");
          await page.locator("#videoCreateOriginal").click();
          await page.waitForFunction(() => document.querySelector("#videoCreatorResult a")?.textContent.includes("FÄRDIG MP4"), null, { timeout: 8000 });
          if (statusCount < 4) localFailures.push("Queued/running/completed status sequence was not fully polled after a transient 503.");
          if (!(await page.locator("#videoCreatorResult video").count())) localFailures.push("Created-video preview element is missing.");
          if (!(await page.locator("#videoCreatorResult").innerText()).includes("TEST")) localFailures.push("Created-video script was not displayed.");
          const exportLinks = page.locator("#videoCreatorResult a");
          const mp4Href = await exportLinks.filter({ hasText: "FÄRDIG MP4" }).getAttribute("href");
          const srtHref = await exportLinks.filter({ hasText: "UNDERtexter" }).getAttribute("href");
          if (!mp4Href || !srtHref) localFailures.push("MP4 or SRT download link is missing.");
          else {
            // Use the page's browser context so these requests pass through page.route mocks.
            const exportResults = await page.evaluate(async ([mp4Url, srtUrl]) => {
              const [mp4Response, srtResponse] = await Promise.all([fetch(mp4Url), fetch(srtUrl)]);
              const mp4 = await mp4Response.arrayBuffer();
              const srt = await srtResponse.text();
              return {
                mp4Ok: mp4Response.ok && (mp4Response.headers.get("content-type") || "").includes("video/mp4") && mp4.byteLength >= 16,
                srtOk: srtResponse.ok && srt.includes("Testundertext")
              };
            }, [mp4Href, srtHref]);
            if (!exportResults.mp4Ok) localFailures.push("MP4 export endpoint did not return video content.");
            if (!exportResults.srtOk) localFailures.push("SRT export endpoint did not return subtitle content.");
          }
          // A failed background job must produce a visible, actionable error state.
          await page.route("**/api/video/team/jobs/failed123456", route => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ status: "failed", error: "Simulerat renderingsfel" }) }));
          await page.locator("#videoCreateOriginal").click();
          await page.waitForFunction(() => document.querySelector("#videoCreatorStatus")?.textContent.includes("Simulerat renderingsfel"), null, { timeout: 8000 });
          if (!(await page.locator("#videoCreatorStatus").evaluate(el => el.classList.contains("error")))) localFailures.push("Failed job did not display an error state.");

           // JARVIS chat must start the real video queue and show the finished MP4 in the same chat bubble.
           let jarvisChatApiCalled = false;
           await page.route("**/api/chat", async route => {
             if ((route.request().postData() || "").includes("JARVIS CHAT BRIDGE TEST")) {
               jarvisChatApiCalled = true;
               return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ status: "online", reply: "Unexpected generic chat response." }) });
             }
             return route.fallback();
           });
           await page.route("**/api/video/team/create", async route => {
             if ((route.request().postData() || "").includes("JARVIS CHAT BRIDGE TEST")) {
               return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
                 status: "queued", job_id: "jarvis123456", status_url: "/api/video/team/jobs/jarvis123456"
               }) });
             }
             return route.fallback();
           });
           await page.route("**/api/video/team/jobs/jarvis123456", route => route.fulfill({
             status: 200, contentType: "application/json",
             body: JSON.stringify({ status: "completed", job_id: "jarvis123456", result: {
               status: "completed", job_id: "jarvis123456", topic: "JARVIS CHAT BRIDGE TEST", format: "9:16",
               resolution: "540x960", storage_status: "persistent", video_url: "/api/video/team/created/jarvis123456",
               subtitles_url: "/api/video/team/subtitles/jarvis123456", script: [{ heading: "TEST", line: "Direktleverans från JARVIS." }]
             } })
           }));
           await page.route("**/api/video/team/created/jarvis123456", route => route.fulfill({
             status: 200, contentType: "video/mp4", body: mp4Bytes
           }));
           await page.route("**/api/video/team/subtitles/jarvis123456", route => route.fulfill({
             status: 200, contentType: "text/plain; charset=utf-8", body: "1\\n00:00:00,000 --> 00:00:02,000\\nJARVIS test\\n"
           }));
           await page.locator("#novaView .room-topbar .back-btn").first().click();
           await page.waitForFunction(() => document.querySelector("#novaView")?.classList.contains("hidden"), null, { timeout: 5000 });
           await page.locator(".jarvis-open").click();
           await page.waitForFunction(() => !document.querySelector("#jarvisView")?.classList.contains("hidden"), null, { timeout: 5000 });
           await page.locator("#jarvisInput").fill("Skapa en kort video om JARVIS CHAT BRIDGE TEST");
           await page.locator("#jarvisSend").click();
           await page.waitForFunction(() => {
             const bubble = [...document.querySelectorAll("#jarvisMessages .msg.ai")].find(node => node.querySelector('a[href*="jarvis123456"]'));
             return !!bubble && !!bubble.querySelector("video");
           }, null, { timeout: 8000 });
           if (jarvisChatApiCalled) localFailures.push("JARVIS video request incorrectly went through the generic /api/chat route.");
           const jarvisVideoBubble = page.locator("#jarvisMessages .msg.ai").filter({ has: page.locator('a[href*="jarvis123456"]') }).first();
           if (!(await jarvisVideoBubble.innerText()).includes("Din video är färdig")) localFailures.push("JARVIS chat did not display the completed-video confirmation.");
           if (!(await jarvisVideoBubble.locator("a").count())) localFailures.push("JARVIS chat did not include an MP4 delivery link.");
           if (!(await jarvisVideoBubble.locator("video").count())) localFailures.push("JARVIS chat did not include an inline MP4 preview.");

           // Trade AI's new room must be reachable on both desktop and mobile,
           // and private Kraken data must remain locked until the read key is supplied.
           await page.locator("#jarvisView .room-topbar button").filter({ hasText: "AI-TEAMETS RUM" }).click();
           await page.waitForFunction(() => document.querySelector("#homeView")?.classList.contains("hidden") === false, null, { timeout: 5000 });
           await page.locator('#teamRoomShell button[onclick="openTradeRoom()"]').click();
           await page.waitForFunction(() => !document.querySelector("#tradeView")?.classList.contains("hidden"), null, { timeout: 5000 });
           await page.locator("#tradeAccessPanel").waitFor({ state: "visible", timeout: 5000 });
           if (await page.locator("#tradeAccessPanel").isHidden()) localFailures.push("Private Trade AI dashboard access panel is not visible.");
           if (!(await page.locator("#tradeDashboardKey").count())) localFailures.push("Trade AI dashboard read-key input is missing.");
           if (!(await page.locator("#tradeDashboardContent").isHidden())) localFailures.push("Private Kraken account data was exposed before dashboard authentication.");


        }
        const errors = [...pageErrors, ...localFailures];
        if (errors.length) failures.push(route + " [" + viewport.name + "]: " + errors.join(" | "));
        results.push({ route, viewport: viewport.name, status: errors.length ? "FAIL" : "PASS" });
      } catch (error) {
        failures.push(route + " [" + viewport.name + "]: " + (error.stack || error.message));
        results.push({ route, viewport: viewport.name, status: "FAIL" });
      } finally {
        await page.close();
      }
    }
  }
} finally {
  await browser.close();
}
for (const result of results) console.log(result.status + " " + result.route + " (" + result.viewport + ")");
console.log("\nJARVIS QA: " + results.filter(item => item.status === "PASS").length + "/" + results.length + " viewport checks passed across " + entrypoints.length + " page(s).");
if (failures.length) {
  console.error("\nFailures:");
  for (const failure of failures) console.error("- " + failure);
  process.exit(1);
}

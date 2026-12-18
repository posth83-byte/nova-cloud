(() => {
  "use strict";
  const $ = (selector, root=document) => root.querySelector(selector);
  const $$ = (selector, root=document) => Array.from(root.querySelectorAll(selector));
  const money = value => new Intl.NumberFormat("sv-SE").format(value) + " kr";
  const escapeHtml = value => String(value ?? "").replace(/[&<>"']/g, char => {
    if (char === "&") return "&amp;";
    if (char === "<") return "&lt;";
    if (char === ">") return "&gt;";
    if (char === '"') return "&quot;";
    return "&#39;";
  });
  const safeImage = value => {
    if (typeof value !== "string" || !value.trim()) return "";
    try { const url = new URL(value); return url.protocol === "https:" ? url.href : ""; }
    catch (_) { return ""; }
  };
  let products = [];
  let cart = [];
  try {
    const stored = JSON.parse(localStorage.getItem("nexora-cart") || "[]");
    if (Array.isArray(stored)) cart = stored.filter(line =>
      line && typeof line.id === "string" && Number.isInteger(line.quantity) && line.quantity > 0
    );
  } catch (_) { cart = []; }
  let category = "alla";
  let search = "";
  let catalogState = "loading";

  function saveCart(){ try { localStorage.setItem("nexora-cart", JSON.stringify(cart)); } catch (_) {} }
  function visibleProducts(){
    return products.filter(p =>
      (category === "alla" || p.categoryKey === category) &&
      (p.name + " " + p.description + " " + p.categoryLabel).toLocaleLowerCase("sv").includes(search)
    );
  }
  function renderFilters(){
    const row = $("#filterRow");
    if (!row) return;
    const categories = [...new Map(products.map(p => [p.categoryKey, p.categoryLabel])).entries()];
    row.innerHTML = '<button class="filter-chip active" data-category="alla" type="button">Alla produkter</button>' +
      categories.map(([key,label]) => '<button class="filter-chip" data-category="' + escapeHtml(key) + '" type="button">' + escapeHtml(label) + '</button>').join("");
  }
  function renderProducts(){
    const grid = $("#productGrid");
    if (!grid) return;
    if (catalogState === "loading") {
      $("#resultCount").textContent = "Hämtar produkter";
      grid.innerHTML = '<p class="empty-state">Hämtar den aktuella produktkatalogen…</p>';
      return;
    }
    if (catalogState === "error") {
      $("#resultCount").textContent = "Tillfälligt fel";
      grid.innerHTML = '<p class="empty-state">Produktkatalogen kunde inte hämtas just nu. Försök igen om en liten stund.</p>';
      return;
    }
    const matches = visibleProducts();
    $("#resultCount").textContent = matches.length + " produkter";
    if (!matches.length) {
      grid.innerHTML = products.length
        ? '<p class="empty-state">Vi hittade inga produkter som matchar din sökning. Prova ett annat sökord eller filter.</p>'
        : '<p class="empty-state">Vi förbereder sortimentet. Inga produkter är ännu godkända för publicering. Kom gärna tillbaka snart.</p>';
      return;
    }
    grid.innerHTML = matches.map(p => {
      const image = p.image
        ? '<img class="product-image" src="' + escapeHtml(p.image) + '" alt="' + escapeHtml(p.alt) + '" loading="lazy">'
        : '<div class="product-image-placeholder" role="img" aria-label="Produktbild saknas">NEXORA</div>';
      return '<article class="product-card" data-product="' + escapeHtml(p.id) + '"><div class="product-image-wrap">' +
        image + '<span class="product-badge">' + escapeHtml(p.badge || p.categoryLabel) + '</span>' +
        '<button class="quick-add" type="button" data-add="' + escapeHtml(p.id) + '">Lägg i varukorg</button></div>' +
        '<div class="product-info"><span class="product-category">' + escapeHtml(p.categoryLabel) +
        '</span><div class="product-title-row"><h3 class="product-title">' + escapeHtml(p.name) +
        '</h3><span class="product-price">' + money(p.price) + '</span></div><p class="product-description">' +
        escapeHtml(p.description) + '</p></div></article>';
    }).join("");
  }
  function normalizeProduct(row){
    if (!row || row.id == null || !row.name || !Number.isFinite(Number(row.price_sek))) return null;
    const categoryLabel = String(row.category || "Övrigt").trim() || "Övrigt";
    const categoryKey = categoryLabel.toLocaleLowerCase("sv").normalize("NFD").replace(/[\u0300-\u036f]/g, "").replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || "ovrigt";
    return {
      id: String(row.id),
      name: String(row.name),
      description: String(row.description || ""),
      categoryLabel,
      categoryKey,
      price: Number(row.price_sek),
      badge: row.featured ? "Utvald" : "",
      image: safeImage(row.image_url),
      alt: "Produktbild: " + String(row.name)
    };
  }
  async function loadProducts(){
    catalogState = "loading";
    renderProducts();
    try {
      const response = await fetch("/api/nexora/products", { headers: { "Accept": "application/json" } });
      if (!response.ok) throw new Error("Catalog request failed");
      const data = await response.json();
      if (!data || !Array.isArray(data.products)) throw new Error("Invalid catalog response");
      products = data.products.map(normalizeProduct).filter(Boolean);
      cart = cart.filter(line => products.some(p => p.id === line.id));
      saveCart();
      category = "alla";
      catalogState = "ready";
      renderFilters();
    } catch (_) {
      products = [];
      catalogState = "error";
    }
    renderProducts();
    renderCart();
  }
  function cartCount(){ return cart.reduce((sum,line) => sum + line.quantity, 0); }
  function cartTotal(){
    return cart.reduce((sum,line) => {
      const product = products.find(item => item.id === line.id);
      return sum + (product ? product.price * line.quantity : 0);
    }, 0);
  }
  function renderCart(){
    const count = cartCount(), total = cartTotal();
    $("#cartCount").textContent = count;
    $("#drawerCount").textContent = "(" + count + ")";
    $("#cartSubtotal").textContent = money(total);
    $("#checkoutTotal").textContent = money(total);
    const lines = $("#cartLines");
    if (!cart.length) {
      lines.innerHTML = '<p class="empty-cart">Din varukorg är tom.<br>Hitta något du tycker om i kollektionen.</p>';
      return;
    }
    lines.innerHTML = cart.map(line => {
      const p = products.find(item => item.id === line.id);
      if (!p) return "";
      return '<div class="cart-line" data-line="' + escapeHtml(p.id) + '">' +
        (p.image ? '<img src="' + escapeHtml(p.image) + '" alt="">' : '') +
        '<div><h3>' + escapeHtml(p.name) + '</h3><p>' + money(p.price) +
        '</p><div class="quantity-control"><button type="button" data-quantity="-1" data-id="' +
        escapeHtml(p.id) + '" aria-label="Minska antal">−</button><span>' + line.quantity +
        '</span><button type="button" data-quantity="1" data-id="' + escapeHtml(p.id) +
        '" aria-label="Öka antal">+</button></div></div><button class="remove-line" type="button" data-remove="' +
        escapeHtml(p.id) + '">Ta bort</button></div>';
    }).join("");
  }
  function addToCart(id){
    const product = products.find(item => item.id === id);
    if (!product) return;
    const line = cart.find(item => item.id === id);
    if (line) line.quantity += 1; else cart.push({ id, quantity: 1 });
    saveCart(); renderCart(); showToast("Produkten har lagts i varukorgen.");
  }
  function openCart(){
    renderCart(); $("#cartDrawer").classList.add("open"); $("#drawerBackdrop").classList.add("open");
    $("#cartDrawer").setAttribute("aria-hidden","false"); document.body.style.overflow="hidden";
  }
  function closeCart(){
    $("#cartDrawer").classList.remove("open"); $("#drawerBackdrop").classList.remove("open");
    $("#cartDrawer").setAttribute("aria-hidden","true"); document.body.style.overflow="";
  }
  function openCheckout(){
    if (!cart.length) { showToast("Varukorgen är tom."); return; }
    closeCart(); $("#checkoutBackdrop").classList.add("open"); $("#checkoutSuccess").hidden=true;
    $("#checkoutForm").hidden=false; document.body.style.overflow="hidden";
  }
  function closeCheckout(){ $("#checkoutBackdrop").classList.remove("open"); document.body.style.overflow=""; }
  let toastTimer;
  function showToast(message){
    const toast=$("#toast"); toast.textContent=message; toast.classList.add("show");
    clearTimeout(toastTimer); toastTimer=setTimeout(()=>toast.classList.remove("show"),2200);
  }

  $("#productGrid").addEventListener("click", event => {
    const button = event.target.closest("[data-add]");
    if (button) addToCart(button.dataset.add);
  });
  $("#filterRow").addEventListener("click", event => {
    const button = event.target.closest("[data-category]");
    if (!button) return;
    category = button.dataset.category;
    $$(".filter-chip").forEach(chip => chip.classList.toggle("active", chip === button));
    renderProducts();
  });
  $("#searchInput").addEventListener("input", event => {
    search = event.target.value.trim().toLocaleLowerCase("sv"); renderProducts();
  });
  $("#cartOpen").addEventListener("click", openCart);
  $("#cartClose").addEventListener("click", closeCart);
  $("#drawerBackdrop").addEventListener("click", closeCart);
  $("#cartLines").addEventListener("click", event => {
    const qty = event.target.closest("[data-quantity]");
    const remove = event.target.closest("[data-remove]");
    if (qty) {
      const line = cart.find(item => item.id === qty.dataset.id);
      if (line) { line.quantity += Number(qty.dataset.quantity); if (line.quantity < 1) cart = cart.filter(item => item.id !== qty.dataset.id); }
    } else if (remove) cart = cart.filter(item => item.id !== remove.dataset.remove);
    saveCart(); renderCart();
  });
  $("#checkoutOpen").addEventListener("click", openCheckout);
  $("#checkoutClose").addEventListener("click", closeCheckout);
  $("#checkoutBackdrop").addEventListener("click", event => { if (event.target === $("#checkoutBackdrop")) closeCheckout(); });
  $("#checkoutForm").addEventListener("submit", event => {
    event.preventDefault();
    if (!cart.length) return;
    const order = "NX-TEST-" + Math.floor(100000 + Math.random() * 900000);
    $("#successOrderNumber").textContent = "Referensnummer: " + order;
    $("#checkoutForm").hidden = true; $("#checkoutSuccess").hidden = false;
    cart = []; saveCart(); renderCart();
  });
  $("#continueShopping").addEventListener("click", () => { closeCheckout(); showToast("Tack för att du testade NEXORA."); });
  $("#explore-btn")?.addEventListener("click", () => $("#produkter").scrollIntoView({behavior:"smooth"}));
  $("#newsletterForm").addEventListener("submit", event => {
    event.preventDefault();
    $("#newsletterMessage").textContent = "Tack! Detta är en visningsfunktion och ingen prenumeration har sparats.";
    event.target.reset();
  });
  $("#currentYear").textContent = new Date().getFullYear();
  renderProducts(); renderCart(); loadProducts();
})();

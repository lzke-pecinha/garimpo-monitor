"""
Garimpo OLX -> Discord (um canal só para a OLX, Brasil inteiro).

Usa a mesma ideia do monitor do Enjoei: cada anúncio da OLX tem um número
no fim do link (...-1234567890). O bot guarda o maior número visto em cada
marca (olx_state.json) e só envia anúncios com número maior, ou seja, novos.
Quando a página mostra a data, vale a data: anúncio publicado/renovado hoje.
"""
import os
import random
import re
import time
from urllib.parse import quote_plus

from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

from monitor import (
    CONFIG, ROOT, BLOCK_RE, load_json, save_json, matches_brand, price_from_text, card_price,
    format_price, clean_title, now_iso, valid_webhook, deliver_queue, check_health,
)

OLX = CONFIG.get("olx", {})
STATE_FILE = ROOT / "olx_state.json"
PENDING_FILE = ROOT / "olx_pending.json"
SEEN_FILE = ROOT / "olx_seen.json"
SEEN_LIMIT = 4000
OLX_COLOR = 0x6E0AD6
RULE_VERSION = "date_v2"

TODAY_RE = re.compile(r"\bHoje,?\s*\d{1,2}:\d{2}", re.I)
OTHER_DATE_RE = re.compile(
    r"\bOntem,?\s*\d{1,2}:\d{2}|\b\d{1,2}\s+(?:jan|fev|mar|abr|mai|jun|jul|ago|set|out|nov|dez)\b", re.I
)


def recency(card):
    """True = publicado/renovado hoje; False = mais antigo; None = a página não mostrou data."""
    text = card.get("text") or ""
    if TODAY_RE.search(text):
        return True
    if OTHER_DATE_RE.search(text):
        return False
    stamp = card.get("date")
    if isinstance(stamp, (int, float)) and stamp > 0:
        stamp = stamp / 1000 if stamp > 1e11 else stamp
        return (time.time() - stamp) < 86400
    return None


# 1) tenta ler os dados que a própria página traz (__NEXT_DATA__)
# 2) se não achar, lê os cartões da página
EXTRACT_JS = r"""
(maxCards) => {
  const clean = v => (v || '').toString().replace(/\u00a0/g, ' ').replace(/\s+/g, ' ').trim();
  const idOf = href => { const m = (href || '').split(/[?#]/)[0].match(/-(\d{7,})\/?$/); return m ? m[1] : null; };
  const isOlx = u => { try { return /(^|\.)olx\.com\.br$/i.test(new URL(u, location.href).hostname); } catch (_) { return false; } };
  const out = [], seen = new Set();
  const push = o => { if (!o.id || seen.has(o.id) || out.length >= maxCards) return; seen.add(o.id); out.push(o); };

  const nd = document.getElementById('__NEXT_DATA__');
  if (nd) {
    try {
      const walk = (x, depth) => {
        if (!x || typeof x !== 'object' || depth > 12 || out.length >= maxCards) return;
        if (Array.isArray(x)) { x.forEach(v => walk(v, depth + 1)); return; }
        const url = x.url || x.friendlyUrl;
        if ((x.subject || x.title) && typeof url === 'string' && isOlx(url)) {
          const id = String(x.listId || x.adId || idOf(url) || '');
          let image = '';
          const imgs = x.images || x.thumbnails || [];
          if (Array.isArray(imgs) && imgs.length) image = imgs[0].original || imgs[0].originalWebp || imgs[0].url || imgs[0].src || '';
          image = image || x.thumbnail || x.image || '';
          const loc = x.location || x.locationDetails || {};
          push({
            id, url: url.split(/[?#]/)[0],
            title: clean(x.subject || x.title),
            text: clean(`${x.subject || x.title} ${x.price || x.priceValue || ''}`),
            price: clean(x.price || x.priceValue || ''),
            image: typeof image === 'string' ? image : '',
            location: clean(typeof loc === 'string' ? loc : [loc.municipality, loc.uf].filter(Boolean).join(' - ')),
            date: x.date || x.listTime || null,
          });
          return;
        }
        Object.values(x).forEach(v => walk(v, depth + 1));
      };
      walk(JSON.parse(nd.textContent), 0);
    } catch (_) {}
  }
  if (out.length) return out;

  // cartões do design system da OLX
  const cardSel = '[data-ds-component="DS-AdCard"], section[class*="adcard"], section[class*="ad-card"], li[class*="adcard"], div[class*="adcard__content"]';
  for (const card of document.querySelectorAll(cardSel)) {
    const a = [...card.querySelectorAll('a[href]')].find(x => isOlx(x.getAttribute('href')) && idOf(x.getAttribute('href')));
    if (!a) continue;
    const url = new URL(a.getAttribute('href'), location.href);
    const text = clean(card.innerText);
    const img = card.querySelector('img');
    const titleNode = card.querySelector('h2, [class*="title"]');
    const priceNode = card.querySelector('h3, [class*="price"]');
    const locNode = card.querySelector('[class*="location"]');
    push({
      id: idOf(url.pathname), url: url.origin + url.pathname, text,
      title: clean(titleNode && titleNode.innerText) || clean(a.getAttribute('title')) || clean(img && img.alt),
      price: clean(priceNode && priceNode.innerText),
      image: img ? (img.currentSrc || img.src || img.getAttribute('data-src') || '') : '',
      location: clean(locNode && locNode.innerText), date: null,
    });
  }
  if (out.length >= 8) return out;

  for (const a of document.querySelectorAll('a[href]')) {
    const href = a.getAttribute('href');
    if (!isOlx(href)) continue;
    const url = new URL(href, location.href);
    const id = idOf(url.pathname);
    if (!id || seen.has(id)) continue;
    let node = a, card = null;
    for (let i = 0; i < 7 && node; i++, node = node.parentElement) {
      const ids = new Set([...node.querySelectorAll('a[href]')].map(x => idOf(x.getAttribute('href'))).filter(Boolean));
      if (ids.size > 1) break;
      card = node;
      if (/R\$\s*[\d.]/.test(clean(node.innerText)) && node.querySelector('img')) break;
    }
    if (!card) continue;
    const text = clean(card.innerText);
    if (!/R\$\s*[\d.]/.test(text)) continue;
    const img = card.querySelector('img');
    const titleNode = card.querySelector('h2, h3');
    push({
      id, url: url.origin + url.pathname,
      title: clean(titleNode && titleNode.innerText) || clean(a.getAttribute('title')) || clean(img && img.alt),
      text, price: '', image: img ? (img.currentSrc || img.src || img.getAttribute('data-src') || '') : '',
      location: '', date: null,
    });
  }
  return out;
}
"""


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

DIAG_JS = r"""
() => ({
  title: document.title || '',
  body: ((document.body && document.body.innerText) || '').replace(/\s+/g, ' ').slice(0, 220),
  links: document.querySelectorAll('a[href]').length,
  nextData: !!document.getElementById('__NEXT_DATA__'),
  adLinks: [...new Set([...document.querySelectorAll('a[href]')].map(a => a.href).filter(h => /olx\.com\.br/.test(h) && /\d{7,}/.test(h)))].length,
  cards: document.querySelectorAll('[data-ds-component="DS-AdCard"], section[class*="adcard"], section[class*="ad-card"]').length,
  sample: [...new Set([...document.querySelectorAll('a[href]')].map(a => a.href).filter(h => /\d{7,}/.test(h)))].slice(0, 3),
})
"""


MIN_LINKS = 30  # uma página normal da OLX tem 100+ links; bloqueada/degradada tem muito menos


def page_ok(diag):
    return bool(diag["title"].strip()) and diag["links"] >= MIN_LINKS


def new_context(browser):
    ctx = browser.new_context(
        user_agent=USER_AGENT,
        locale="pt-BR",
        viewport={"width": 1366, "height": 900},
        extra_http_headers={"Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8"},
    )
    ctx.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
    return ctx


def open_olx(context, url):
    page = context.new_page()
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        try:
            page.wait_for_load_state("networkidle", timeout=6000)
        except PlaywrightTimeoutError:
            pass
        page.wait_for_timeout(2000)
        diag = page.evaluate(DIAG_JS)
        if BLOCK_RE.search(diag["title"] + " " + diag["body"]):
            raise RuntimeError(f"bloqueio: tela de verificação ({diag['title'][:60]!r})")
        if not page_ok(diag):
            raise RuntimeError(
                f"bloqueio: página incompleta ({diag['links']} links, título {diag['title'][:60]!r}, "
                f"texto {diag['body'][:120]!r})"
            )
    except Exception:
        page.close()
        raise
    return page, diag


def fetch_cards(holder, url):
    """Abre a busca e lê os anúncios. Se falhar, espera um pouco e tenta de novo com cookies limpos."""
    last_err = None
    for attempt in (1, 2):
        try:
            page, diag = open_olx(holder["context"], url)
            try:
                for _ in range(OLX.get("scroll_rounds", 10)):
                    page.mouse.wheel(0, 1200)
                    page.wait_for_timeout(450)
                cards = page.evaluate(EXTRACT_JS, OLX.get("max_cards_per_search", 50))
                diag = page.evaluate(DIAG_JS)
            finally:
                page.close()
            return cards, diag, None
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"[:300]
            print(f"  Tentativa {attempt} falhou: {last_err}")
            if attempt == 1:
                try:
                    holder["context"].close()
                except Exception:
                    pass
                time.sleep(random.uniform(6, 12))
                holder["context"] = new_context(holder["browser"])
    return None, None, last_err


def search_url(brand):
    url = f"https://www.olx.com.br/brasil?q={quote_plus(brand)}&pe={CONFIG['max_price']}"
    extra = OLX.get("search_extra_params", "").strip().lstrip("&")
    return f"{url}&{extra}" if extra else url


def load_webhook():
    url = os.getenv("DISCORD_WEBHOOK_OLX", "").strip()
    if not valid_webhook(url):
        raise RuntimeError("A Secret DISCORD_WEBHOOK_OLX está ausente ou inválida.")
    return url


SLOW_AFTER = 3        # marca sem nenhum anúncio em N rodadas seguidas vira "lenta"
SLOW_EVERY = 6        # marca lenta só é buscada a cada N rodadas (~1 h)
ABORT_AFTER = 4       # N buscas seguidas falhando: para a rodada em vez de insistir


def scan(holder, brand_max, seen, pending, seed_mode, run_no, empty_streak):
    new_max = dict(brand_max)
    seeded = []
    stats = {
        "novos": 0, "antigos_ignorados": 0, "fora_da_marca": 0, "erros": 0, "bloqueios": 0,
        "cartoes": 0, "tentadas": 0, "puladas": [], "abortada": False, "amostra_erros": [],
    }
    brands = list(CONFIG["brands"])
    random.shuffle(brands)  # se a rodada for abortada, não é sempre a mesma marca que fica sem busca
    fail_streak = 0
    for brand in brands:
        if empty_streak.get(brand, 0) >= SLOW_AFTER and run_no % SLOW_EVERY != 0:
            stats["puladas"].append(brand)
            continue
        if fail_streak >= ABORT_AFTER:
            stats["abortada"] = True
            print(f"\n[OLX] {fail_streak} buscas seguidas falharam: parando a rodada para não insistir.")
            break

        url = search_url(brand)
        baseline = not brand_max.get(brand)
        print(f"\n[OLX] {brand}{' (linha de base)' if baseline else ''}: {url}")
        stats["tentadas"] += 1
        cards, diag, err = fetch_cards(holder, url)
        if err:
            stats["erros"] += 1
            fail_streak += 1
            if err.startswith("RuntimeError: bloqueio") or "bloqueio" in err:
                stats["bloqueios"] += 1
            if len(stats["amostra_erros"]) < 3:
                stats["amostra_erros"].append(f"{brand}: {err}")
            continue
        fail_streak = 0

        print(f"  {len(cards)} anúncios na página")
        stats["cartoes"] += len(cards)
        empty_streak[brand] = 0 if cards else empty_streak.get(brand, 0) + 1
        if len(cards) < 8 and diag.get("adLinks"):
            print(f"  [diagnóstico] links de anúncio: {diag['adLinks']} | cartões: {diag['cards']} | exemplos: {diag['sample']}")
        if not cards:
            print(
                f"  [diagnóstico] título: {diag['title'][:80]!r} | links: {diag['links']} | "
                f"next_data: {diag['nextData']} | texto: {diag['body'][:160]!r}"
            )
        last_max = brand_max.get(brand, 0)
        run_max = last_max
        if cards:
            marks = [recency(c) for c in cards]
            print(f"  datas lidas: {marks.count(True)} de hoje | {marks.count(False)} antigas | {marks.count(None)} sem data")
        for card in cards:
            try:
                pid = int(card["id"])
            except (TypeError, ValueError):
                continue
            # anúncio de outra marca (destaque/patrocinado) não entra no máximo
            if not matches_brand(brand, f'{card["title"]} {card["text"]}'):
                stats["fora_da_marca"] += 1
                continue
            run_max = max(run_max, pid)
            rec = recency(card)
            item_id = f"olx-{pid}"
            if baseline or seed_mode:
                # rodada quieta: só anota o que já está na página para não repetir depois
                if rec is True and item_id not in seen:
                    seen.add(item_id)
                    seeded.append(item_id)
                continue
            # vale se foi publicado/renovado HOJE (inclui anúncio antigo que o vendedor renovou);
            # sem data na página, cai na regra do número do anúncio
            if not (rec is True or (rec is None and pid > last_max)):
                stats["antigos_ignorados"] += 1
                continue
            price = price_from_text(card.get("price")) or card_price(card.get("text"))
            if price is None or price > CONFIG["max_price"]:
                continue
            if item_id in seen or item_id in pending:
                continue
            pending[item_id] = {
                "brand": brand, "product_id": pid,
                "title": clean_title(card["title"] or card["text"].split("R$")[0]),
                "price": price, "url": card["url"], "image": card.get("image", ""),
                "location": card.get("location", ""), "found_at": now_iso(),
            }
            stats["novos"] += 1
        if run_max:
            new_max[brand] = run_max
        time.sleep(random.uniform(1.0, 2.5))
    return new_max, stats, seeded


def make_embed(item):
    fields = [
        {"name": "Preço", "value": f"**R$ {format_price(item['price'])}**", "inline": True},
        {"name": "Marca", "value": item["brand"], "inline": True},
    ]
    if item.get("location"):
        fields.append({"name": "Local", "value": item["location"][:100], "inline": True})
    fields.append({"name": "Link", "value": f"[Abrir na OLX]({item['url']})", "inline": False})
    embed = {
        "author": {"name": f"✦ {item['brand']} • OLX"},
        "title": (item.get("title") or "Novo anúncio")[:256],
        "url": item["url"],
        "color": OLX_COLOR,
        "fields": fields,
        "footer": {"text": "Garimpo • OLX"},
        "timestamp": item.get("found_at") or now_iso(),
    }
    if (item.get("image") or "").startswith("http"):
        embed["image"] = {"url": item["image"]}
    return embed


def main():
    if not OLX.get("enabled", True):
        print("OLX desativada no config.json.")
        return
    webhook = load_webhook()
    state = load_json(STATE_FILE, {})
    brand_max = state.get("brand_max_ids", {})
    health = state.get("health", {})
    seen = load_json(SEEN_FILE, [])
    pending = load_json(PENDING_FILE, {})
    seen_set = set(seen)
    seed_mode = state.get("rule") != RULE_VERSION
    if seed_mode:
        print("Regra nova (data de hoje): rodada quieta para anotar o que já existe.")
        pending = {}

    run_no = int(state.get("runs", 0)) + 1
    empty_streak = dict(state.get("empty_streak", {}))

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=CONFIG.get("headless", True),
            args=["--disable-blink-features=AutomationControlled"],
        )
        holder = {"browser": browser, "context": new_context(browser)}
        try:
            new_max, stats, seeded = scan(holder, brand_max, seen_set, pending, seed_mode, run_no, empty_streak)
        finally:
            browser.close()

    seen.extend(seeded)
    sent, broken, working = 0, [], []
    ids = sorted(pending, key=lambda k: pending[k].get("product_id", 0))
    if ids:
        sent, ok = deliver_queue(pending, seen, webhook, ids, "OLX", make_embed)
        if ok is True:
            working.append("OLX")
        elif ok is False:
            broken.append("OLX")

    scan_ok = stats["tentadas"] > 0 and stats["erros"] < stats["tentadas"] and stats["cartoes"] > 0
    must_fail = check_health(health, "OLX", scan_ok, broken, working)

    if scan_ok:
        health.pop("last_error", None)
    elif stats["amostra_erros"]:
        health["last_error"] = stats["amostra_erros"][0]
    save_json(STATE_FILE, {
        "brand_max_ids": new_max, "rule": RULE_VERSION, "health": health, "runs": run_no,
        "empty_streak": empty_streak, "updated_at": now_iso(),
        "last_run": {
            "ok": scan_ok, "tentadas": stats["tentadas"], "erros": stats["erros"],
            "bloqueios": stats["bloqueios"], "cartoes": stats["cartoes"], "novos": stats["novos"],
            "abortada": stats["abortada"], "puladas": stats["puladas"], "amostra_erros": stats["amostra_erros"],
        },
    })
    save_json(PENDING_FILE, pending)
    save_json(SEEN_FILE, seen[-SEEN_LIMIT:])
    print(
        f"\n[OLX] Resumo: {stats['novos']} novos | {sent} enviados | "
        f"{stats['antigos_ignorados']} antigos ignorados | {stats['fora_da_marca']} fora da marca | "
        f"{stats['erros']} buscas com erro ({stats['bloqueios']} bloqueios) | {len(pending)} na fila | "
        f"{len(stats['puladas'])} marcas sem anúncio puladas nesta rodada"
    )
    for e in stats["amostra_erros"]:
        print(f"  erro: {e}")
    if must_fail:
        raise SystemExit(
            "Execução marcada com erro: "
            + ("webhook da OLX recusado. " if health["broken_webhooks"] else "")
            + (f"{health['failed_runs']} rodadas seguidas sem ler as buscas. " if health["failed_runs"] else "")
            + (f"Último erro: {health['last_error']}" if health.get("last_error") else "")
        )


if __name__ == "__main__":
    main()

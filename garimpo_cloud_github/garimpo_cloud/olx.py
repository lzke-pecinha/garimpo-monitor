"""
Garimpo OLX -> Discord (um canal só para a OLX, Brasil inteiro).

Usa a mesma ideia do monitor do Enjoei: cada anúncio da OLX tem um número
no fim do link (...-1234567890). O bot guarda o maior número visto em cada
marca (olx_state.json) e só envia anúncios com número maior, ou seja, novos.
"""
import json
import os
import re
import time
from datetime import datetime, timezone
from urllib.parse import quote_plus, urlparse

import requests
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

from monitor import (
    CONFIG, ROOT, BLOCK_RE, load_json, save_json, matches_brand, price_from_text,
    format_price, clean_title, retry_after, now_iso,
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


def open_olx(context, url):
    page = context.new_page()
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    try:
        page.wait_for_load_state("networkidle", timeout=6000)
    except PlaywrightTimeoutError:
        pass
    page.wait_for_timeout(2000)
    diag = page.evaluate(DIAG_JS)
    if BLOCK_RE.search(diag["title"] + " " + diag["body"]):
        page.close()
        raise RuntimeError(f"tela de bloqueio da OLX ({diag['title'][:60]})")
    return page, diag


def search_url(brand):
    url = f"https://www.olx.com.br/brasil?q={quote_plus(brand)}&pe={CONFIG['max_price']}"
    extra = OLX.get("search_extra_params", "").strip().lstrip("&")
    return f"{url}&{extra}" if extra else url


def load_webhook():
    url = os.getenv("DISCORD_WEBHOOK_OLX", "").strip()
    p = urlparse(url)
    if p.scheme != "https" or p.hostname not in ("discord.com", "discordapp.com") or not p.path.startswith("/api/webhooks/"):
        raise RuntimeError("A Secret DISCORD_WEBHOOK_OLX está ausente ou inválida.")
    return url


def scan(context, brand_max, seen, pending, seed_mode):
    new_max = dict(brand_max)
    seeded = []
    stats = {"novos": 0, "antigos_ignorados": 0, "fora_da_marca": 0, "erros": 0, "bloqueios": 0}
    for brand in CONFIG["brands"]:
        url = search_url(brand)
        baseline = not brand_max.get(brand)
        print(f"\n[OLX] {brand}{' (linha de base)' if baseline else ''}: {url}")
        try:
            page, diag = open_olx(context, url)
            try:
                for _ in range(OLX.get("scroll_rounds", 10)):
                    page.mouse.wheel(0, 1200)
                    page.wait_for_timeout(450)
                cards = page.evaluate(EXTRACT_JS, OLX.get("max_cards_per_search", 50))
                diag = page.evaluate(DIAG_JS)
            finally:
                page.close()
        except Exception as exc:
            stats["erros"] += 1
            if "bloqueio" in str(exc):
                stats["bloqueios"] += 1
            print(f"  Erro: {type(exc).__name__}: {exc}")
            continue

        print(f"  {len(cards)} anúncios na página")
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
            price = price_from_text(card.get("price") or card.get("text"))
            if price is None or price > CONFIG["max_price"]:
                continue
            if not matches_brand(brand, f'{card["title"]} {card["text"]}'):
                stats["fora_da_marca"] += 1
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
        time.sleep(1.0)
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


def send_batch(webhook, items):
    payload = {"embeds": [make_embed(i) for i in items], "allowed_mentions": {"parse": []}}
    for attempt in range(1, 7):
        try:
            r = requests.post(webhook, json=payload, timeout=30)
        except requests.RequestException:
            time.sleep(min(2 ** attempt, 20))
            continue
        if 200 <= r.status_code < 300:
            print(f"  ✓ {len(items)} enviado(s)")
            return "ok"
        if r.status_code == 429:
            time.sleep(retry_after(r) + 0.25)
            continue
        if r.status_code >= 500:
            time.sleep(min(2 ** attempt, 20))
            continue
        print(f"  ✗ HTTP {r.status_code} {r.text[:200]}")
        return "drop" if r.status_code in (400, 404) else "retry"
    return "retry"


def main():
    if not OLX.get("enabled", True):
        print("OLX desativada no config.json.")
        return
    webhook = load_webhook()
    state = load_json(STATE_FILE, {})
    brand_max = state.get("brand_max_ids", {})
    seen = load_json(SEEN_FILE, [])
    pending = load_json(PENDING_FILE, {})
    seen_set = set(seen)
    seed_mode = state.get("rule") != RULE_VERSION
    if seed_mode:
        print("Regra nova (data de hoje): rodada quieta para anotar o que já existe.")
        pending = {}

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=CONFIG.get("headless", True),
            args=["--disable-blink-features=AutomationControlled"],
        )
        context = browser.new_context(
            user_agent=USER_AGENT,
            locale="pt-BR",
            viewport={"width": 1366, "height": 900},
            extra_http_headers={"Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8"},
        )
        context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
        try:
            new_max, stats, seeded = scan(context, brand_max, seen_set, pending, seed_mode)
        finally:
            browser.close()

    seen.extend(seeded)
    sent = 0
    ids = sorted(pending, key=lambda k: pending[k].get("product_id", 0))
    size = CONFIG.get("discord_batch_size", 10)
    for start in range(0, len(ids), size):
        batch = ids[start:start + size]
        result = send_batch(webhook, [pending[k] for k in batch])
        if result in ("ok", "drop"):
            for k in batch:
                seen.append(k)
                pending.pop(k, None)
            sent += len(batch) if result == "ok" else 0
        time.sleep(1.0)

    save_json(STATE_FILE, {"brand_max_ids": new_max, "rule": RULE_VERSION, "updated_at": now_iso()})
    save_json(PENDING_FILE, pending)
    save_json(SEEN_FILE, seen[-SEEN_LIMIT:])
    print(
        f"\n[OLX] Resumo: {stats['novos']} novos | {sent} enviados | "
        f"{stats['antigos_ignorados']} antigos ignorados | {stats['fora_da_marca']} fora da marca | "
        f"{stats['erros']} buscas com erro ({stats['bloqueios']} bloqueios) | {len(pending)} na fila"
    )
    if stats["bloqueios"] == len(CONFIG["brands"]):
        raise SystemExit("A OLX bloqueou todas as buscas nesta rodada.")


if __name__ == "__main__":
    main()

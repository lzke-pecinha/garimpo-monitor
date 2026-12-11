"""
Garimpo Enjoei -> Discord (um canal/webhook por marca).

Como ele evita mandar coisa antiga:
  Todo anúncio do Enjoei tem um número no fim do link (/p/nome-do-item-156274341).
  Esse número só cresce. O bot guarda o MAIOR número já visto em cada marca
  (state.json) e só avisa anúncios com número MAIOR que esse, ou seja,
  publicados depois da última rodada. Itens antigos que "reaparecem" na busca
  são ignorados.
"""
import json
import os
import re
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote_plus, urlparse

import requests
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")

CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
SEEN_FILE = ROOT / "seen.json"
PENDING_FILE = ROOT / "pending_notifications.json"
STATE_FILE = ROOT / "state.json"
SEEN_LIMIT = 4000

BRAND_WEBHOOK_KEYS = {
    "Enfants Riches Déprimés": "enfants_riches_deprimes",
    "Number (N)ine": "number_nine",
    "Hysteric Glamour": "hysteric_glamour",
    "Chrome Hearts": "chrome_hearts",
    "Rick Owens": "rick_owens",
    "Vetements": "vetements",
    "Balenciaga": "balenciaga",
    "Dior": "dior",
    "Maison Margiela": "maison_margiela",
    "If Six Was Nine": "if_six_was_nine",
    "KMRii": "kmrii",
    "14th Addiction": "14th_addiction",
    "Le Grand Bleu": "le_grand_bleu",
    "Undercover": "undercover",
    "Supreme": "supreme",
}

BRAND_COLORS = {
    "Enfants Riches Déprimés": 0xC0392B,
    "Number (N)ine": 0x5D6D7E,
    "Hysteric Glamour": 0xE91E63,
    "Chrome Hearts": 0xBDC3C7,
    "Rick Owens": 0x2C2F33,
    "Vetements": 0xF1C40F,
    "Balenciaga": 0x34495E,
    "Dior": 0xD4AF37,
    "Maison Margiela": 0xF5F5F5,
    "If Six Was Nine": 0x8E44AD,
    "KMRii": 0x16A085,
    "14th Addiction": 0x7F8C8D,
    "Le Grand Bleu": 0x2980B9,
    "Undercover": 0x27AE60,
    "Supreme": 0xE74C3C,
}

BLOCK_RE = re.compile(
    r"just a moment|access denied|verify you are human|captcha|checking your browser|you have been blocked|attention required|acesso negado|request blocked", re.I
)


# ---------------------------------------------------------------- utilidades

def now_iso():
    return datetime.now(timezone.utc).isoformat()


def load_json(path, default):
    if not path.exists():
        return default
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, type(default)) else default
    except Exception:
        print(f"AVISO: não foi possível ler {path.name}; usando vazio.")
        return default


def save_json(path, data):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def norm(text):
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def brand_terms(brand):
    aliases = CONFIG.get("brand_aliases", {}).get(brand, [])
    return {t for t in [norm(brand)] + [norm(a) for a in aliases] if t}


def matches_brand(brand, text):
    if not CONFIG.get("require_brand_in_title", True):
        return True
    padded = f" {norm(text)} "
    return any(f" {term} " in padded for term in brand_terms(brand))


def price_from_text(text):
    for raw in re.findall(r"R\$\s*([\d\.]+(?:,\d{1,2})?)", text or "", re.I):
        try:
            value = float(raw.replace(".", "").replace(",", "."))
            if value > 0:
                return value
        except ValueError:
            pass
    return None


def format_price(value):
    return f"{value:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def clean_title(title):
    title = re.sub(r"\s+", " ", title or "").strip()
    title = re.sub(r"\s*[|\-–]\s*enjoei.*$", "", title, flags=re.I)
    return title[:200]


def search_url(brand):
    url = f"https://www.enjoei.com.br/s?q={quote_plus(brand)}&pl={CONFIG['max_price']}"
    extra = CONFIG.get("search_extra_params", "").strip().lstrip("&")
    return f"{url}&{extra}" if extra else url


# ---------------------------------------------------------------- webhooks

def load_webhooks():
    raw = os.getenv("DISCORD_WEBHOOKS_JSON", "").strip()
    if not raw:
        raise RuntimeError("A Secret DISCORD_WEBHOOKS_JSON não foi encontrada.")
    try:
        mapping = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError("DISCORD_WEBHOOKS_JSON não é um JSON válido. Confira aspas e vírgulas.") from exc
    if not isinstance(mapping, dict):
        raise RuntimeError("DISCORD_WEBHOOKS_JSON precisa ser um objeto JSON { }.")

    webhooks = {}
    for brand in CONFIG["brands"]:
        key = BRAND_WEBHOOK_KEYS.get(brand)
        if not key:
            raise RuntimeError(f"A marca {brand} não tem chave em BRAND_WEBHOOK_KEYS.")
        url = (mapping.get(key) or "").strip()
        parsed = urlparse(url)
        if (
            parsed.scheme != "https"
            or parsed.hostname not in ("discord.com", "discordapp.com")
            or not parsed.path.startswith("/api/webhooks/")
        ):
            raise RuntimeError(f"Webhook ausente ou inválido para a chave '{key}'.")
        webhooks[brand] = url
    return webhooks


# ---------------------------------------------------------------- navegador

# Só aceita links de PRODUTO (/p/nome-123456). Links de perfil (/@vendedor),
# lojas e categorias são descartados.
EXTRACT_JS = r"""
(maxCards) => {
  const clean = v => (v || '').replace(/\u00a0/g, ' ').replace(/\s+/g, ' ').trim();
  const idOf = href => { const m = (href || '').match(/\/p\/[^/?#]+-(\d+)(?:[/?#]|$)/); return m ? m[1] : null; };
  const pickImg = img => {
    if (!img) return '';
    const list = [];
    const ss = img.getAttribute('srcset') || img.getAttribute('data-srcset');
    if (ss) { const parts = ss.split(',').map(s => s.trim().split(' ')[0]).filter(Boolean); if (parts.length) list.push(parts[parts.length - 1]); }
    list.push(img.currentSrc, img.src, img.getAttribute('data-src'), img.getAttribute('data-lazy-src'));
    for (const c of list) { if (c && /^https?:\/\//.test(c)) return c; }
    return '';
  };
  const out = [], seen = new Set();
  for (const a of document.querySelectorAll('a[href*="/p/"]')) {
    let url;
    try { url = new URL(a.getAttribute('href'), location.href); } catch (_) { continue; }
    if (!/(^|\.)enjoei\.com\.br$/i.test(url.hostname)) continue;
    const id = idOf(url.pathname);
    if (!id || seen.has(id)) continue;

    // sobe até o "cartão" do produto, sem engolir a grade inteira
    let node = a, card = null;
    for (let i = 0; i < 8 && node; i++, node = node.parentElement) {
      const ids = new Set([...node.querySelectorAll('a[href*="/p/"]')].map(x => idOf(x.getAttribute('href'))).filter(Boolean));
      if (ids.size > 1) break;
      card = node;
      if (/R\$\s*[\d.]/.test(clean(node.innerText)) && node.querySelector('img')) break;
    }
    if (!card) continue;
    const text = clean(card.innerText);
    if (!/R\$\s*[\d.]/.test(text)) continue;

    const titleNode = card.querySelector('[data-testid*="title"], h2, h3');
    const img = a.querySelector('img') || card.querySelector('img');
    seen.add(id);
    out.push({
      id, url: url.origin + url.pathname, text,
      title: clean(titleNode && titleNode.innerText) || clean(a.getAttribute('title')) || clean(img && img.alt),
      image: pickImg(img),
    });
    if (out.length >= maxCards) break;
  }
  return out;
}
"""

DETAIL_JS = r"""
() => {
  const meta = p => { const el = document.querySelector(`meta[property="${p}"], meta[name="${p}"]`); return el ? (el.content || '') : ''; };
  return {
    title: meta('og:title'),
    image: meta('og:image'),
    price: meta('product:price:amount') || meta('og:price:amount'),
    text: ((document.body && document.body.innerText) || '').slice(0, 3000),
  };
}
"""


def open_page(browser, url):
    page = browser.new_page(viewport={"width": 1440, "height": 1000}, locale="pt-BR")
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    try:
        page.wait_for_load_state("networkidle", timeout=12000)
    except PlaywrightTimeoutError:
        pass
    page.wait_for_timeout(1500)
    head = page.evaluate("() => (document.title || '') + ' ' + ((document.body && document.body.innerText) || '').slice(0, 600)")
    if BLOCK_RE.search(head):
        page.close()
        raise RuntimeError("O Enjoei mostrou uma tela de bloqueio/verificação.")
    return page


def scan(browser, brand_max, seen, pending):
    """Busca cada marca. Retorna os novos máximos por marca e estatísticas."""
    new_max = dict(brand_max)
    stats = {"novos": 0, "antigos_ignorados": 0, "fora_da_marca": 0, "erros": 0}

    for brand in CONFIG["brands"]:
        url = search_url(brand)
        baseline = not brand_max.get(brand)
        print(f"\n{brand}{' (linha de base)' if baseline else ''}: {url}")
        try:
            page = open_page(browser, url)
            try:
                for _ in range(CONFIG.get("scroll_rounds", 4)):  # carrega as fotos (lazy load)
                    page.mouse.wheel(0, 2500)
                    page.wait_for_timeout(700)
                cards = page.evaluate(EXTRACT_JS, CONFIG.get("max_cards_per_search", 80))
            finally:
                page.close()
        except Exception as exc:
            stats["erros"] += 1
            print(f"  Erro: {type(exc).__name__}: {exc}")
            continue

        print(f"  {len(cards)} produtos na página")
        last_max = brand_max.get(brand, 0)
        run_max = last_max

        for card in cards:
            pid = int(card["id"])
            run_max = max(run_max, pid)
            if baseline:
                continue
            if pid <= last_max:
                stats["antigos_ignorados"] += 1
                continue

            price = price_from_text(card["text"])
            if price is None or price > CONFIG["max_price"]:
                continue
            if not matches_brand(brand, f'{card["title"]} {card["text"]}'):
                stats["fora_da_marca"] += 1
                continue

            item_id = f"enjoei-{pid}"
            if item_id in seen or item_id in pending:
                continue
            title = card["title"] or card["text"].split("R$")[0]
            pending[item_id] = {
                "brand": brand,
                "product_id": pid,
                "title": clean_title(title),
                "price": price,
                "url": card["url"],
                "image": card.get("image", ""),
                "found_at": now_iso(),
                "detailed": False,
            }
            stats["novos"] += 1

        if run_max:
            new_max[brand] = run_max
        time.sleep(1.0)

    return new_max, stats


def enrich(browser, pending):
    """Abre a página de cada anúncio novo para pegar foto grande, título limpo e preço certo."""
    todo = [k for k, v in pending.items() if not v.get("detailed")][: CONFIG.get("max_details_per_run", 40)]
    for item_id in todo:
        item = pending[item_id]
        try:
            page = open_page(browser, item["url"])
            try:
                info = page.evaluate(DETAIL_JS)
            finally:
                page.close()
        except Exception as exc:
            print(f"  Detalhe falhou ({item['url']}): {type(exc).__name__}")
            item["detailed"] = True
            continue

        if info.get("image", "").startswith("http"):
            item["image"] = info["image"]
        if info.get("title"):
            item["title"] = clean_title(info["title"])
        price = None
        try:
            price = float(str(info.get("price") or "").replace(",", ".")) or None
        except ValueError:
            pass
        price = price or price_from_text(info.get("text", ""))
        if price:
            item["price"] = price
        item["detailed"] = True

        if item["price"] > CONFIG["max_price"]:
            print(f"  Removido (preço real R$ {format_price(item['price'])}): {item['title']}")
            pending.pop(item_id, None)
        time.sleep(0.5)


# ---------------------------------------------------------------- Discord

def make_embed(item):
    brand = item["brand"]
    embed = {
        "author": {"name": f"✦ {brand}"},
        "title": item.get("title") or "Novo anúncio",
        "url": item["url"],
        "color": BRAND_COLORS.get(brand, 0x5865F2),
        "fields": [
            {"name": "Preço", "value": f"**R$ {format_price(item['price'])}**", "inline": True},
            {"name": "Link", "value": f"[Abrir no Enjoei]({item['url']})", "inline": True},
        ],
        "footer": {"text": "Garimpo • Enjoei"},
    }
    if item.get("found_at"):
        embed["timestamp"] = item["found_at"]
    image = item.get("image") or ""
    if image.startswith("http"):
        embed["image"] = {"url": image}
    return embed


def retry_after(response):
    try:
        body = response.json()
        if isinstance(body, dict) and body.get("retry_after") is not None:
            return max(0.5, float(body["retry_after"]))
    except (ValueError, TypeError):
        pass
    try:
        return max(0.5, float(response.headers.get("Retry-After", 2)))
    except (TypeError, ValueError):
        return 2.0


def send_batch(brand, webhook, items):
    payload = {"embeds": [make_embed(i) for i in items], "allowed_mentions": {"parse": []}}
    for attempt in range(1, 7):
        try:
            r = requests.post(webhook, json=payload, timeout=30)
        except requests.RequestException as exc:
            print(f"  Conexão falhou ({brand}): {type(exc).__name__}")
            time.sleep(min(2 ** attempt, 20))
            continue
        if 200 <= r.status_code < 300:
            print(f"  ✓ {len(items)} enviado(s) para {brand}")
            return "ok"
        if r.status_code == 429:
            time.sleep(retry_after(r) + 0.25)
            continue
        if r.status_code >= 500:
            time.sleep(min(2 ** attempt, 20))
            continue
        print(f"  ✗ {brand}: HTTP {r.status_code} {r.text[:200]}")
        # 404 = webhook apagado; 400 = conteúdo recusado. Não adianta repetir.
        return "drop" if r.status_code in (400, 404) else "retry"
    return "retry"


def deliver(seen, pending, webhooks):
    sent = 0
    for brand in CONFIG["brands"]:
        ids = sorted(
            (k for k, v in pending.items() if v.get("brand") == brand),
            key=lambda k: pending[k].get("product_id", 0),
        )
        for start in range(0, len(ids), CONFIG.get("discord_batch_size", 10)):
            batch = ids[start:start + CONFIG.get("discord_batch_size", 10)]
            result = send_batch(brand, webhooks[brand], [pending[k] for k in batch])
            if result in ("ok", "drop"):
                for k in batch:
                    seen.append(k)
                    pending.pop(k, None)
                if result == "ok":
                    sent += len(batch)
            time.sleep(1.0)
    return sent


# ---------------------------------------------------------------- principal

def main():
    webhooks = load_webhooks()
    state = load_json(STATE_FILE, {})
    brand_max = state.get("brand_max_ids", {})
    seen = load_json(SEEN_FILE, [])
    seen = [s for s in seen if isinstance(s, str) and s.startswith("enjoei-")]
    pending = load_json(PENDING_FILE, {})

    if not state:
        # Primeira rodada desta versão: descarta a fila antiga (eram itens velhos).
        print("Primeira rodada da versão nova: limpando fila antiga e criando linha de base.")
        pending = {}

    seen_set = set(seen)
    print(f"Marcas: {len(CONFIG['brands'])} | pendentes: {len(pending)}")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=CONFIG.get("headless", True))
        try:
            new_max, stats = scan(browser, brand_max, seen_set, pending)
            enrich(browser, pending)
        finally:
            browser.close()

    sent = deliver(seen, pending, webhooks) if pending else 0

    save_json(STATE_FILE, {"brand_max_ids": new_max, "updated_at": now_iso()})
    save_json(PENDING_FILE, pending)
    save_json(SEEN_FILE, seen[-SEEN_LIMIT:])

    print(
        f"\nResumo: {stats['novos']} novos | {sent} enviados | "
        f"{stats['antigos_ignorados']} antigos ignorados | "
        f"{stats['fora_da_marca']} fora da marca | {stats['erros']} buscas com erro | "
        f"{len(pending)} ainda na fila"
    )


if __name__ == "__main__":
    main()

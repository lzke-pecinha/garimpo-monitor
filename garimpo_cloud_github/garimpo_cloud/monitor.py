import json
import os
import re
import time
import hashlib
from pathlib import Path
from urllib.parse import quote_plus, urlparse

import requests
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
WEBHOOK = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
SEEN_FILE = ROOT / "seen.json"

def load_seen():
    if SEEN_FILE.exists():
        try:
            return set(json.loads(SEEN_FILE.read_text(encoding="utf-8")))
        except Exception:
            return set()
    return set()

def save_seen(seen):
    SEEN_FILE.write_text(json.dumps(sorted(seen), ensure_ascii=False, indent=2), encoding="utf-8")

def price_from_text(text):
    # Aceita formatos como R$ 1.999,90 / R$ 250 / 1999,90
    matches = re.findall(r"R\$\s*([\d\.]+(?:,\d{2})?)", text, re.I)
    for raw in matches:
        try:
            value = float(raw.replace(".", "").replace(",", "."))
            if value > 0:
                return value
        except ValueError:
            pass
    return None

def discord_send(item):
    if not WEBHOOK or "COLE_AQUI" in WEBHOOK:
        print("Webhook ainda não configurado. Confira o arquivo .env.")
        return
    embed = {
        "title": item["title"][:250] or "Novo anúncio encontrado",
        "url": item["url"],
        "description": f'**Preço:** R$ {item["price"]:,.2f}'.replace(",", "X").replace(".", ",").replace("X", ".")
                    + f'\n**Marca pesquisada:** {item["brand"]}\n**Site:** {item["site"].upper()}',
        "color": 5793266
    }
    if item.get("image"):
        embed["thumbnail"] = {"url": item["image"]}
    try:
        r = requests.post(WEBHOOK, json={"embeds": [embed]}, timeout=20)
        r.raise_for_status()
    except Exception as e:
        print(f"Falha ao enviar para o Discord: {e}")

def search_url(site, brand):
    q = quote_plus(brand)
    if site == "enjoei":
        return f"https://www.enjoei.com.br/s?q={q}&pl={CONFIG['max_price']}"
    raise ValueError(f"Site não configurado para busca: {site}")

def extract_cards(page, site, brand):
    """Extrai cartões do Enjoei e da OLX sem abrir os anúncios."""
    js = r"""
    (site) => {
      const out = [];
      const seen = new Set();
      const clean = (value) => (value || '').replace(/\u00a0/g, ' ').replace(/\s+/g, ' ').trim();
      const add = (url, node, titleNode) => {
        if (!url || seen.has(url)) return;
        let absolute;
        try { absolute = new URL(url, location.href).href; } catch (_) { return; }
        const host = new URL(absolute).hostname;
        if (site === 'olx' && !/(^|\.)olx\.com\.br$/i.test(host)) return;
        if (site === 'enjoei' && !/(^|\.)enjoei\.com\.br$/i.test(host)) return;
        if (absolute === location.href || /\/(s|brasil)\?/.test(absolute)) return;
        const text = clean(node && (node.innerText || node.textContent));
        if (text.length < 8 || !/R\$\s*[\d.]+/.test(text)) return;
        const title = clean(titleNode && (titleNode.innerText || titleNode.textContent));
        const img = node && node.querySelector('img');
        const image = img ? (img.currentSrc || img.src || img.getAttribute('data-src') || img.getAttribute('data-lazy-src') || '') : '';
        seen.add(absolute);
        out.push({url: absolute, text: title ? title + ' | ' + text : text, image});
      };

      if (site === 'olx') {
        // Primeiro tenta os cartões e atributos usados pela interface da OLX.
        const cardSelectors = [
          '[data-testid="adcard"]',
          '[data-testid*="adcard"]',
          'li[data-testid]',
          'article'
        ];
        for (const selector of cardSelectors) {
          for (const card of document.querySelectorAll(selector)) {
            const text = clean(card.innerText || card.textContent);
            if (!/R\$\s*[\d.]+/.test(text)) continue;
            const link = card.querySelector('a[href*="olx.com.br"], a[href^="/"]');
            if (!link) continue;
            const titleNode = card.querySelector('[data-testid*="title"], h2, h3');
            add(link.href, card, titleNode);
          }
          if (out.length) break;
        }
      }

      // Fallback genérico para OLX e Enjoei: sobe pela árvore até encontrar o cartão com preço.
      for (const a of document.querySelectorAll('a[href]')) {
        let href = a.href || '';
        if (!href) continue;
        if (site === 'olx' && !/(^|\.)olx\.com\.br$/i.test(new URL(href).hostname)) continue;
        if (site === 'enjoei' && !/(^|\.)enjoei\.com\.br$/i.test(new URL(href).hostname)) continue;
        let node = a;
        let best = null;
        for (let i = 0; i < 10 && node; i++, node = node.parentElement) {
          const t = clean(node.innerText || node.textContent);
          if (t.length >= 8 && t.length <= 1400 && /R\$\s*[\d.]+/.test(t)) {
            best = node;
            if (node.querySelector('img') || i >= 3) break;
          }
        }
        if (!best) continue;
        const titleNode = best.querySelector('[data-testid*="title"], h2, h3');
        add(href, best, titleNode);
      }
      return out;
    }
    """
    try:
        return page.evaluate(js, site)[:CONFIG.get("max_cards_per_search", 80)]
    except Exception as e:
        print(f"  Falha ao extrair cartões: {e}")
        return []

def stable_id(site, url):
    return hashlib.sha256((site + "|" + url.split("?")[0]).encode("utf-8")).hexdigest()

def run_once(browser, seen, first_run):
    found_count = 0
    for site in CONFIG["sites"]:
        for brand in CONFIG["brands"]:
            url = search_url(site, brand)
            print(f"Buscando {brand} em {site}: {url}")
            page = browser.new_page(viewport={"width": 1440, "height": 1000}, locale="pt-BR")
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=60000)
                try:
                    page.wait_for_load_state("networkidle", timeout=12000)
                except PlaywrightTimeoutError:
                    pass
                page.wait_for_timeout(3000)
                if site == "olx":
                    # A OLX pode carregar parte dos resultados somente após a rolagem.
                    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                    page.wait_for_timeout(1200)
                    page.evaluate("window.scrollTo(0, 0)")
                cards = extract_cards(page, site, brand)
                print(f"  {len(cards)} cartões candidatos")
                if site == "olx" and not cards:
                    diagnostics = page.evaluate("({title: document.title, url: location.href, links: document.querySelectorAll('a[href]').length, body: (document.body.innerText || '').slice(0, 350)})")
                    print(f"  Diagnóstico OLX: título={diagnostics['title']!r}, links={diagnostics['links']}, início={diagnostics['body']!r}")
                for card in cards:
                    price = price_from_text(card["text"])
                    if price is None or price > CONFIG["max_price"]:
                        continue
                    item_id = stable_id(site, card["url"])
                    if item_id in seen:
                        continue
                    item = {
                        "site": site,
                        "brand": brand,
                        "title": card["text"][:250],
                        "price": price,
                        "url": card["url"],
                        "image": card.get("image", "")
                    }
                    if not first_run or CONFIG.get("notify_existing_on_first_run", False):
                        discord_send(item)
                    seen.add(item_id)
                    found_count += 1
            except Exception as e:
                print(f"  Erro nessa busca: {e}")
            finally:
                page.close()
            time.sleep(1.5)
    save_seen(seen)
    print(f"Fim da rodada. Novos anúncios candidatos: {found_count}")

def main():
    if not WEBHOOK:
        raise RuntimeError("A variável DISCORD_WEBHOOK_URL não foi configurada nos Secrets do GitHub.")

    seen = load_seen()
    first_run = not SEEN_FILE.exists()
    print("Garimpo iniciado. Execução única para agendamento na nuvem.")
    if first_run:
        print("Primeira execução: anúncios atuais serão cadastrados como vistos, sem notificação.")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            run_once(browser, seen, first_run)
        finally:
            browser.close()

if __name__ == "__main__":
    main()

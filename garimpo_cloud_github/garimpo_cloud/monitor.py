"""
Garimpo Enjoei -> Discord (um canal/webhook por marca).

Como ele busca:
  Primeiro pela API de busca do Enjoei (rápida, sem navegador, com filtro de
  marca). Se a API falhar inteira, usa o navegador (Playwright) como antes.

Como ele evita mandar coisa antiga:
  Todo anúncio do Enjoei tem um número no fim do link (/p/nome-do-item-156274341).
  Esse número só cresce. O bot guarda o MAIOR número já visto em cada marca
  (state.json), contando só anúncios que são mesmo da marca (anúncio patrocinado
  ou recomendado de outra marca não conta). Avisa anúncios com número maior que
  (máximo - id_margin): a margem pega anúncio que o Enjoei demorou para mostrar
  na busca. O seen.json impede que o mesmo anúncio seja enviado duas vezes.

Alertas:
  Se a Secret DISCORD_WEBHOOK_ALERTS existir, o bot avisa nesse canal quando
  todas as buscas falham por várias rodadas seguidas (bloqueio ou mudança no site)
  ou quando o Discord recusa o webhook de uma marca. Nesses casos a execução
  também termina com erro no GitHub Actions.
"""
import json
import os
import re
import time
import unicodedata
from datetime import datetime, timedelta, timezone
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
PRICE_RE = re.compile(r"R\$\s*([\d\.]+(?:,\d{1,2})?)", re.I)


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


def prices_from_text(text):
    out = []
    for raw in PRICE_RE.findall(text or ""):
        try:
            value = float(raw.replace(".", "").replace(",", "."))
        except ValueError:
            continue
        if value > 0:
            out.append(value)
    return out


def price_from_text(text):
    """Primeiro preço do texto."""
    found = prices_from_text(text)
    return found[0] if found else None


def card_price(text):
    """Menor preço do cartão: com preço antigo riscado + preço com desconto, vale o com desconto."""
    found = prices_from_text(text)
    return min(found) if found else None


def format_price(value):
    return f"{value:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def clean_title(title):
    title = re.sub(r"\s+", " ", title or "").strip()
    # og:title do Enjoei vem como "Nome do item | Marca Usado 123456"
    title = re.sub(r"\s+\|\s+.*$", "", title)
    title = re.sub(r"\s*[-–]\s*enjoei.*$", "", title, flags=re.I)
    return title[:200]


def search_url(brand):
    url = f"https://www.enjoei.com.br/s?q={quote_plus(brand)}&pl={CONFIG['max_price']}"
    extra = CONFIG.get("search_extra_params", "").strip().lstrip("&")
    return f"{url}&{extra}" if extra else url


# ---------------------------------------------------------------- webhooks

def valid_webhook(url):
    parsed = urlparse(url or "")
    return (
        parsed.scheme == "https"
        and parsed.hostname in ("discord.com", "discordapp.com")
        and parsed.path.startswith("/api/webhooks/")
    )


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
        if not valid_webhook(url):
            raise RuntimeError(f"Webhook ausente ou inválido para a chave '{key}'.")
        webhooks[brand] = url
    return webhooks


# ---------------------------------------------------------------- navegador

# Só aceita links de PRODUTO (/p/nome-123456). Links de perfil (/@vendedor),
# lojas e categorias são descartados.
EXTRACT_JS = r"""
(maxCards) => {
  const clean = v => (v || '').replace(/ /g, ' ').replace(/\s+/g, ' ').trim();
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
    """Busca cada marca. Retorna os novos máximos por marca, estatísticas e ids anotados na linha de base."""
    new_max = dict(brand_max)
    seeded = []
    margin = CONFIG.get("id_margin", 20000)
    stats = {"novos": 0, "antigos_ignorados": 0, "fora_da_marca": 0, "erros": 0, "cartoes": 0}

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
        stats["cartoes"] += len(cards)
        last_max = brand_max.get(brand, 0)
        run_max = last_max

        for card in cards:
            pid = int(card["id"])
            item_id = f"enjoei-{pid}"
            # Anúncio de outra marca (patrocinado/recomendado) não entra no máximo,
            # senão um número alto "de fora" faz o bot pular anúncios reais da marca.
            if not matches_brand(brand, f'{card["title"]} {card["text"]}'):
                stats["fora_da_marca"] += 1
                continue
            run_max = max(run_max, pid)
            if baseline:
                if item_id not in seen:
                    seen.add(item_id)
                    seeded.append(item_id)
                continue
            if pid <= last_max - margin:
                stats["antigos_ignorados"] += 1
                continue
            if item_id in seen or item_id in pending:
                continue

            price = card_price(card["text"])
            if price is None or price > CONFIG["max_price"]:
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

    return new_max, stats, seeded


# ---------------------------------------------------------------- API do Enjoei
#
# A própria página de busca do Enjoei pega os resultados desta API. Ela responde
# JSON com marca, preço atual e foto, sem precisar de navegador. O `query_id` é
# fixo da consulta "searchProducts"; se o Enjoei mudar, a API responde 422 e o
# bot volta para o navegador. Para achar o novo: abra uma busca no Enjoei com
# as ferramentas do navegador (F12 > Rede), procure "graphql-search-x" e copie o
# query_id para o config.json.

API_URL = "https://enjusearch.enjoei.com.br/graphql-search-x"
API_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
    "Accept-Language": "pt-BR,pt;q=0.9",
    "Referer": "https://www.enjoei.com.br/",
}
PHOTO_URL = "https://photos.enjoei.com.br/public/1200x1200/{}"
BR_TZ = timezone(timedelta(hours=-3))


class ApiError(RuntimeError):
    pass


def api_page(params):
    for attempt in range(1, 4):
        try:
            r = requests.get(API_URL, params=params, headers=API_HEADERS, timeout=25)
        except requests.RequestException as exc:
            if attempt == 3:
                raise ApiError(f"conexão falhou: {type(exc).__name__}")
            time.sleep(2 * attempt)
            continue
        if r.status_code == 200:
            try:
                return r.json()["data"]["search"]["products"]
            except (ValueError, KeyError, TypeError):
                raise ApiError("resposta em formato inesperado")
        if r.status_code == 422:
            raise ApiError("HTTP 422: o query_id da API provavelmente mudou (veja enjoei_api no config.json)")
        if r.status_code in (429,) or r.status_code >= 500:
            time.sleep(3 * attempt)
            continue
        raise ApiError(f"HTTP {r.status_code}")
    raise ApiError("a API não respondeu depois de 3 tentativas")


def api_search(term, brand_slug=None):
    """Todos os anúncios das últimas `hours` horas para o termo (e marca, se houver)."""
    api = CONFIG.get("enjoei_api", {})
    since = datetime.now(BR_TZ) - timedelta(hours=api.get("hours", 24))
    params = {
        "operation_name": "searchProducts",
        "query_id": api.get("query_id", ""),
        "search_context": "products_search_default",
        "first": api.get("page_size", 50),
        "price_max": CONFIG["max_price"],
        "last_published_at": since.isoformat(timespec="seconds"),
        "term": term,
    }
    if brand_slug:
        params["brands"] = brand_slug
    nodes = []
    for _ in range(api.get("max_pages", 4)):
        products = api_page(params)
        edges = (products or {}).get("edges") or []
        nodes += [e["node"] for e in edges if isinstance(e, dict) and e.get("node")]
        total = (products or {}).get("total") or 0
        if not edges or len(nodes) >= total:
            break
        params["after"] = edges[-1].get("cursor")
        if not params["after"]:
            break
        time.sleep(0.3)
    return nodes


def node_to_card(node, from_brand_filter):
    path = node.get("path") or ""
    photo = ((node.get("photo") or {}).get("image_public_id")) or ""
    price = (node.get("price") or {}).get("current")
    return {
        "id": str(node.get("id") or ""),
        "url": f"https://www.enjoei.com.br/p/{path}" if path else "",
        "title": ((node.get("title") or {}).get("name")) or "",
        "brand_name": ((node.get("brand") or {}).get("displayable_name")) or "",
        "price": float(price) if isinstance(price, (int, float)) else None,
        "image": PHOTO_URL.format(photo) if photo else "",
        "brand_filter": from_brand_filter,
    }


def scan_api(brand_max, seen, pending):
    """Igual ao scan(), mas pela API. Levanta ApiError se nenhuma busca funcionou."""
    new_max = dict(brand_max)
    seeded = []
    margin = CONFIG.get("id_margin", 20000)
    slugs = CONFIG.get("enjoei_api", {}).get("brand_slugs", {})
    stats = {"novos": 0, "antigos_ignorados": 0, "fora_da_marca": 0, "erros": 0, "cartoes": 0}
    last_error = None

    for brand in CONFIG["brands"]:
        baseline = not brand_max.get(brand)
        print(f"\n{brand}{' (linha de base)' if baseline else ''} [API]")
        cards = {}
        try:
            # busca por texto: pega quem anunciou como "sem marca" mas escreveu a marca no título
            for node in api_search(brand):
                card = node_to_card(node, False)
                cards.setdefault(card["id"], card)
            # filtro de marca do Enjoei: só anúncios cadastrados nessa marca
            if slugs.get(brand):
                for node in api_search(brand, slugs[brand]):
                    card = node_to_card(node, True)
                    cards[card["id"]] = card
        except ApiError as exc:
            stats["erros"] += 1
            last_error = exc
            print(f"  Erro na API: {exc}")
            continue

        print(f"  {len(cards)} produtos ({sum(c['brand_filter'] for c in cards.values())} pelo filtro de marca)")
        stats["cartoes"] += len(cards)
        last_max = brand_max.get(brand, 0)
        run_max = last_max

        for card in cards.values():
            if not card["id"].isdigit() or not card["url"]:
                continue
            pid = int(card["id"])
            item_id = f"enjoei-{pid}"
            if not (card["brand_filter"] or matches_brand(brand, f'{card["title"]} {card["brand_name"]}')):
                stats["fora_da_marca"] += 1
                continue
            run_max = max(run_max, pid)
            if baseline:
                if item_id not in seen:
                    seen.add(item_id)
                    seeded.append(item_id)
                continue
            if pid <= last_max - margin:
                stats["antigos_ignorados"] += 1
                continue
            if item_id in seen or item_id in pending:
                continue
            if card["price"] is None or card["price"] > CONFIG["max_price"]:
                continue
            pending[item_id] = {
                "brand": brand,
                "product_id": pid,
                "title": clean_title(card["title"]),
                "price": card["price"],
                "url": card["url"],
                "image": card["image"],
                "found_at": now_iso(),
                "detailed": True,  # a API já traz foto grande e preço certo
            }
            stats["novos"] += 1

        if run_max:
            new_max[brand] = run_max
        time.sleep(0.5)

    if stats["erros"] == len(CONFIG["brands"]):
        raise ApiError(str(last_error))
    return new_max, stats, seeded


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
        "title": (item.get("title") or "Novo anúncio")[:256],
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


def post_embeds(webhook, embeds, label):
    """
    Envia uma mensagem com até 10 embeds. Resultado:
      ok     enviado
      drop   o Discord recusou o conteúdo (HTTP 400); repetir não adianta
      broken webhook apagado ou token inválido (401/403/404); só a Secret resolve
      retry  falha temporária (rede, 429 ou 5xx persistentes)
    """
    payload = {"embeds": embeds, "allowed_mentions": {"parse": []}}
    for attempt in range(1, 7):
        try:
            r = requests.post(webhook, json=payload, timeout=30)
        except requests.RequestException as exc:
            print(f"  Conexão falhou ({label}): {type(exc).__name__}")
            time.sleep(min(2 ** attempt, 20))
            continue
        if 200 <= r.status_code < 300:
            print(f"  ✓ {len(embeds)} enviado(s) para {label}")
            return "ok"
        if r.status_code == 429:
            time.sleep(retry_after(r) + 0.25)
            continue
        if r.status_code >= 500:
            time.sleep(min(2 ** attempt, 20))
            continue
        print(f"  ✗ {label}: HTTP {r.status_code} {r.text[:200]}")
        if r.status_code in (401, 403, 404):
            print(f"  ✗ {label}: o webhook foi apagado ou o token está errado. Confira a Secret.")
            return "broken"
        return "drop" if r.status_code == 400 else "retry"
    return "retry"


def deliver_queue(pending, seen, webhook, ids, label, embed_fn):
    """
    Envia os itens `ids` da fila em lotes. Itens que falham ganham +1 tentativa e
    são descartados depois de `max_send_attempts` rodadas, para a fila não crescer
    para sempre. Retorna (enviados, webhook_funciona), onde webhook_funciona é
    True (o Discord aceitou algo), False (webhook recusado) ou None (só falhas
    temporárias, não dá para saber).
    """
    size = CONFIG.get("discord_batch_size", 10)
    max_attempts = CONFIG.get("max_send_attempts", 72)
    sent = 0
    answered = False  # o Discord respondeu 2xx ou 400 pelo menos uma vez

    def done(k):
        seen.append(k)
        pending.pop(k, None)

    def failed(k):
        item = pending[k]
        item["attempts"] = item.get("attempts", 0) + 1
        if item["attempts"] >= max_attempts:
            print(f"  Desistindo depois de {item['attempts']} rodadas: {item.get('url')}")
            done(k)

    for start in range(0, len(ids), size):
        batch = ids[start:start + size]
        result = post_embeds(webhook, [embed_fn(pending[k]) for k in batch], label)
        answered = answered or result in ("ok", "drop")
        if result == "drop" and len(batch) > 1:
            # um embed ruim derruba o lote inteiro: tenta um por um
            for k in batch:
                single = post_embeds(webhook, [embed_fn(pending[k])], label)
                if single == "ok":
                    sent += 1
                    done(k)
                elif single == "drop":
                    print(f"  Recusado pelo Discord, descartado: {pending[k].get('url')}")
                    done(k)
                else:
                    failed(k)
                time.sleep(1.0)
            continue
        if result == "ok":
            sent += len(batch)
            for k in batch:
                done(k)
        elif result == "drop":
            print(f"  Recusado pelo Discord, descartado: {pending[batch[0]].get('url')}")
            done(batch[0])
        elif result == "broken":
            for k in ids[start:]:
                failed(k)
            return sent, False
        else:
            for k in batch:
                failed(k)
        time.sleep(1.0)
    return sent, (True if answered else None)


def deliver(seen, pending, webhooks):
    sent, broken, working = 0, [], []
    for brand in CONFIG["brands"]:
        ids = sorted(
            (k for k, v in pending.items() if v.get("brand") == brand),
            key=lambda k: pending[k].get("product_id", 0),
        )
        if not ids:
            continue
        n, ok = deliver_queue(pending, seen, webhooks[brand], ids, brand, make_embed)
        sent += n
        if ok is True:
            working.append(brand)
        elif ok is False:
            broken.append(brand)
    return sent, broken, working


# ---------------------------------------------------------------- alertas

def send_alert(text):
    url = os.getenv("DISCORD_WEBHOOK_ALERTS", "").strip()
    print(f"ALERTA: {text}")
    if not valid_webhook(url):
        return
    try:
        requests.post(url, json={"content": text[:1900], "allowed_mentions": {"parse": []}}, timeout=20)
    except requests.RequestException as exc:
        print(f"  Não consegui mandar o alerta: {type(exc).__name__}")


def check_health(health, label, scan_ok, broken, working):
    """
    Atualiza `health` (salvo no arquivo de estado), manda alertas quando algo
    muda e retorna True se a execução deve terminar com erro.
    """
    threshold = CONFIG.get("alert_after_failed_runs", 3)
    repeat = CONFIG.get("alert_repeat_every_runs", 36)

    failed = health.get("failed_runs", 0)
    if scan_ok:
        if failed >= threshold:
            send_alert(f"✅ {label}: as buscas voltaram a funcionar depois de {failed} rodadas com falha.")
        failed = 0
    else:
        failed += 1
        if failed == threshold or (failed > threshold and (failed - threshold) % repeat == 0):
            send_alert(
                f"⚠️ {label}: {failed} rodadas seguidas sem conseguir ler as buscas "
                f"(bloqueio ou mudança no site). Nenhum anúncio está sendo encontrado."
            )
    health["failed_runs"] = failed

    old = set(health.get("broken_webhooks", []))
    now_broken = (old - set(working)) | set(broken)
    for name in sorted(set(broken) - old):
        send_alert(
            f"⚠️ {label}: o Discord recusou o webhook de **{name}** (apagado ou token inválido). "
            f"Os anúncios ficam na fila até você corrigir a Secret."
        )
    for name in sorted(old & set(working)):
        send_alert(f"✅ {label}: o webhook de **{name}** voltou a funcionar.")
    health["broken_webhooks"] = sorted(now_broken)

    return failed >= threshold or bool(now_broken)


# ---------------------------------------------------------------- principal

def main():
    webhooks = load_webhooks()
    state = load_json(STATE_FILE, {})
    brand_max = state.get("brand_max_ids", {})
    health = state.get("health", {})
    seen = load_json(SEEN_FILE, [])
    seen = [s for s in seen if isinstance(s, str) and s.startswith("enjoei-")]
    pending = load_json(PENDING_FILE, {})
    # marca tirada do config.json: descarta o que ficou na fila dela
    pending = {k: v for k, v in pending.items() if v.get("brand") in webhooks}

    if not state:
        # Primeira rodada desta versão: descarta a fila antiga (eram itens velhos).
        print("Primeira rodada da versão nova: limpando fila antiga e criando linha de base.")
        pending = {}

    seen_set = set(seen)
    print(f"Marcas: {len(CONFIG['brands'])} | pendentes: {len(pending)}")

    api_error = None
    if CONFIG.get("enjoei_api", {}).get("enabled", True):
        try:
            new_max, stats, seeded = scan_api(brand_max, seen_set, pending)
        except ApiError as exc:
            api_error = str(exc)
            print(f"\nAPI do Enjoei falhou ({api_error}); usando o navegador.")
    else:
        api_error = "desativada no config.json"

    if api_error:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=CONFIG.get("headless", True))
            try:
                new_max, stats, seeded = scan(browser, brand_max, seen_set, pending)
                enrich(browser, pending)
            finally:
                browser.close()

    if CONFIG.get("enjoei_api", {}).get("enabled", True):
        if api_error and not health.get("api_failed"):
            send_alert(f"⚠️ Enjoei: a API de busca falhou ({api_error}). O bot está usando o navegador, que é mais lento.")
        elif not api_error and health.get("api_failed"):
            send_alert("✅ Enjoei: a API de busca voltou a funcionar.")
        health["api_failed"] = bool(api_error)

    seen.extend(seeded)
    sent, broken, working = deliver(seen, pending, webhooks) if pending else (0, [], [])

    # rodada "ok" = pelo menos uma busca abriu e a página trouxe produtos
    scan_ok = stats["erros"] < len(CONFIG["brands"]) and stats["cartoes"] > 0
    must_fail = check_health(health, "Enjoei", scan_ok, broken, working)

    save_json(STATE_FILE, {"brand_max_ids": new_max, "health": health, "updated_at": now_iso()})
    save_json(PENDING_FILE, pending)
    save_json(SEEN_FILE, seen[-SEEN_LIMIT:])

    print(
        f"\nResumo: {stats['novos']} novos | {sent} enviados | "
        f"{stats['antigos_ignorados']} antigos ignorados | "
        f"{stats['fora_da_marca']} fora da marca | {stats['erros']} buscas com erro | "
        f"{len(pending)} ainda na fila"
    )
    if must_fail:
        raise SystemExit(
            "Execução marcada com erro: "
            + (f"webhooks recusados: {', '.join(health['broken_webhooks'])}. " if health["broken_webhooks"] else "")
            + (f"{health['failed_runs']} rodadas seguidas sem ler as buscas." if health["failed_runs"] else "")
        )


if __name__ == "__main__":
    main()

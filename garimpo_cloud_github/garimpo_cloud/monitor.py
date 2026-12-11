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

CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
SEEN_FILE = ROOT / "seen.json"
PENDING_FILE = ROOT / "pending_notifications.json"
BASELINE_FILE = ROOT / "baseline_state.json"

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


def atomic_write_json(path, data):
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8"
    )
    temp_path.replace(path)


def load_seen():
    if not SEEN_FILE.exists():
        return set()
    try:
        data = json.loads(SEEN_FILE.read_text(encoding="utf-8"))
        return set(data) if isinstance(data, list) else set()
    except Exception:
        print("AVISO: não foi possível ler seen.json; o histórico foi iniciado vazio.")
        return set()


def save_seen(seen):
    atomic_write_json(SEEN_FILE, sorted(seen))


def load_pending():
    if not PENDING_FILE.exists():
        return {}
    try:
        data = json.loads(PENDING_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        print("AVISO: não foi possível ler pending_notifications.json.")
        return {}


def save_pending(pending):
    atomic_write_json(PENDING_FILE, pending)


def baseline_is_complete():
    if not BASELINE_FILE.exists():
        return False
    try:
        data = json.loads(BASELINE_FILE.read_text(encoding="utf-8"))
        return data.get("complete") is True
    except Exception:
        return False


def save_baseline_state(complete, searches_completed=0, search_errors=0):
    atomic_write_json(
        BASELINE_FILE,
        {
            "complete": bool(complete),
            "searches_completed": searches_completed,
            "search_errors": search_errors,
            "note": "Anúncios visíveis durante a linha de base são ignorados, sem notificação."
        }
    )


def load_webhooks():
    raw = os.getenv("DISCORD_WEBHOOKS_JSON", "").strip()
    if not raw:
        raise RuntimeError(
            "A Secret DISCORD_WEBHOOKS_JSON não foi encontrada nos Secrets do GitHub."
        )

    try:
        mapping = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            "DISCORD_WEBHOOKS_JSON não contém um JSON válido. Confira aspas e vírgulas."
        ) from exc

    if not isinstance(mapping, dict):
        raise RuntimeError("DISCORD_WEBHOOKS_JSON precisa ser um objeto JSON.")

    required_keys = {
        BRAND_WEBHOOK_KEYS[brand]
        for brand in CONFIG["brands"]
        if brand in BRAND_WEBHOOK_KEYS
    }
    missing = sorted(required_keys - set(mapping.keys()))
    if missing:
        raise RuntimeError(
            "Faltam webhooks no DISCORD_WEBHOOKS_JSON para estas chaves: "
            + ", ".join(missing)
        )

    validated = {}
    for key in required_keys:
        webhook = mapping.get(key)
        if not isinstance(webhook, str) or not webhook.strip():
            raise RuntimeError(f"O webhook da chave {key} está vazio ou inválido.")

        parsed = urlparse(webhook.strip())
        if (
            parsed.scheme != "https"
            or parsed.hostname not in ("discord.com", "discordapp.com")
            or not parsed.path.startswith("/api/webhooks/")
        ):
            raise RuntimeError(
                f"O valor da chave {key} não parece ser uma URL válida de webhook do Discord."
            )
        validated[key] = webhook.strip()

    return validated


def price_from_text(text):
    matches = re.findall(r"R\$\s*([\d\.]+(?:,\d{2})?)", text, re.I)
    for raw in matches:
        try:
            value = float(raw.replace(".", "").replace(",", "."))
            if value > 0:
                return value
        except ValueError:
            pass
    return None


def search_url(site, brand):
    q = quote_plus(brand)
    if site == "enjoei":
        return f"https://www.enjoei.com.br/s?q={q}&pl={CONFIG['max_price']}"
    raise ValueError(f"Site não configurado para busca: {site}")


def extract_cards(page, site):
    """Extrai cartões candidatos sem abrir os anúncios."""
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

      for (const a of document.querySelectorAll('a[href]')) {
        const href = a.href || '';
        if (!href) continue;
        let host = '';
        try { host = new URL(href).hostname; } catch (_) { continue; }
        if (site === 'enjoei' && !/(^|\.)enjoei\.com\.br$/i.test(host)) continue;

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
    except Exception as exc:
        print(f"  Falha ao extrair cartões: {type(exc).__name__}")
        return []


def stable_id(site, url):
    # Ignora parâmetros de rastreamento para que o mesmo anúncio não seja duplicado.
    canonical_url = url.split("?", 1)[0].rstrip("/")
    return hashlib.sha256(
        (site + "|" + canonical_url).encode("utf-8")
    ).hexdigest()


def make_embed(item):
    price = f'{item["price"]:,.2f}'.replace(",", "X").replace(".", ",").replace("X", ".")
    embed = {
        "title": (item.get("title") or "Novo anúncio encontrado")[:250],
        "url": item["url"],
        "description": (
            f'**Preço:** R$ {price}'
            f'\n**Marca pesquisada:** {item["brand"]}'
            f'\n**Site:** {item["site"].upper()}'
        ),
        "color": 5793266
    }
    image = item.get("image", "")
    if isinstance(image, str) and image.startswith(("https://", "http://")):
        embed["thumbnail"] = {"url": image}
    return embed


def retry_after_seconds(response):
    wait_values = [response.headers.get("Retry-After")]
    try:
        body = response.json()
        if isinstance(body, dict):
            wait_values.insert(0, body.get("retry_after"))
    except ValueError:
        pass

    for value in wait_values:
        if value is None:
            continue
        try:
            return max(0.5, float(value))
        except (TypeError, ValueError):
            continue
    return 2.0


def send_discord_batch(brand, webhook, items, last_sent):
    """Envia até 10 embeds por chamada e respeita o retry_after do Discord."""
    wait_since_last = 1.0 - (time.monotonic() - last_sent.get(brand, 0))
    if wait_since_last > 0:
        time.sleep(wait_since_last)

    payload = {
        "embeds": [make_embed(item) for item in items],
        "allowed_mentions": {"parse": []}
    }

    for attempt in range(1, 9):
        try:
            response = requests.post(webhook, json=payload, timeout=30)
            last_sent[brand] = time.monotonic()

            if 200 <= response.status_code < 300:
                print(f"  Discord confirmou {len(items)} anúncio(s) para {brand}.")
                return True

            if response.status_code == 429:
                wait_seconds = retry_after_seconds(response) + 0.25
                print(
                    f"  Limite 429 para {brand}; aguardando "
                    f"{wait_seconds:.1f}s (tentativa {attempt}/8)."
                )
                time.sleep(wait_seconds)
                continue

            if response.status_code >= 500 and attempt < 5:
                wait_seconds = min(2 ** attempt, 20)
                print(
                    f"  Discord retornou {response.status_code} para {brand}; "
                    f"nova tentativa em {wait_seconds}s."
                )
                time.sleep(wait_seconds)
                continue

            print(
                f"  Falha permanente/HTTP {response.status_code} para {brand}. "
                "Os anúncios permanecerão pendentes."
            )
            return False

        except requests.RequestException as exc:
            if attempt >= 5:
                print(
                    f"  Falha de conexão com Discord para {brand}: "
                    f"{type(exc).__name__}. Anúncios permanecerão pendentes."
                )
                return False
            wait_seconds = min(2 ** attempt, 20)
            print(
                f"  Erro de conexão para {brand}; nova tentativa em {wait_seconds}s."
            )
            time.sleep(wait_seconds)

    print(f"  Não foi possível enviar o lote de {brand}; ele continuará pendente.")
    return False


def scan_once(browser, seen, pending, baseline_mode):
    baseline_added = 0
    new_candidates = 0
    search_errors = 0
    searches_completed = 0
    observed_this_run = set()

    for site in CONFIG["sites"]:
        for brand in CONFIG["brands"]:
            url = search_url(site, brand)
            print(f"Buscando {brand} em {site}: {url}")
            page = browser.new_page(
                viewport={"width": 1440, "height": 1000},
                locale="pt-BR"
            )
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=60000)
                try:
                    page.wait_for_load_state("networkidle", timeout=12000)
                except PlaywrightTimeoutError:
                    pass
                page.wait_for_timeout(2500)

                diagnostics = page.evaluate(
                    """() => ({
                        title: document.title || "",
                        text: (document.body && document.body.innerText || "").slice(0, 700)
                    })"""
                )
                challenge_text = (diagnostics["title"] + " " + diagnostics["text"]).lower()
                if re.search(
                    r"just a moment|access denied|verify you are human|captcha|checking your browser",
                    challenge_text
                ):
                    raise RuntimeError("O Enjoei apresentou uma tela de bloqueio/verificação.")

                cards = extract_cards(page, site)
                searches_completed += 1
                print(f"  {len(cards)} cartões candidatos")

                for card in cards:
                    price = price_from_text(card["text"])
                    if price is None or price > CONFIG["max_price"]:
                        continue

                    item_id = stable_id(site, card["url"])
                    if item_id in observed_this_run:
                        continue
                    observed_this_run.add(item_id)

                    if baseline_mode:
                        if item_id not in seen:
                            seen.add(item_id)
                            baseline_added += 1
                        continue

                    if item_id in seen or item_id in pending:
                        continue

                    item = {
                        "site": site,
                        "brand": brand,
                        "title": card["text"][:250],
                        "price": price,
                        "url": card["url"],
                        "image": card.get("image", "")
                    }
                    pending[item_id] = item
                    new_candidates += 1

            except Exception as exc:
                search_errors += 1
                print(f"  Erro na busca de {brand}: {type(exc).__name__}: {exc}")
            finally:
                page.close()

            time.sleep(1.0)

    return baseline_added, new_candidates, searches_completed, search_errors


def deliver_pending(seen, pending, webhooks):
    last_sent = {}
    delivered = 0
    failed_batches = 0

    for brand in CONFIG["brands"]:
        webhook_key = BRAND_WEBHOOK_KEYS[brand]
        webhook = webhooks[webhook_key]
        brand_ids = [
            item_id for item_id, item in pending.items()
            if item.get("brand") == brand
        ]

        for start in range(0, len(brand_ids), 10):
            batch_ids = brand_ids[start:start + 10]
            batch_items = [pending[item_id] for item_id in batch_ids]

            if send_discord_batch(brand, webhook, batch_items, last_sent):
                for item_id in batch_ids:
                    seen.add(item_id)
                    pending.pop(item_id, None)
                    delivered += 1

                # Grava a confirmação do Discord no estado local imediatamente.
                save_seen(seen)
                save_pending(pending)
            else:
                failed_batches += 1

    return delivered, failed_batches


def main():
    webhooks = load_webhooks()
    missing_brands = [
        brand for brand in CONFIG["brands"]
        if brand not in BRAND_WEBHOOK_KEYS
    ]
    if missing_brands:
        raise RuntimeError(
            "Há marcas sem mapeamento de webhook: " + ", ".join(missing_brands)
        )

    seen = load_seen()
    pending = load_pending()
    baseline_mode = not baseline_is_complete()

    print("Garimpo iniciado. Execução única acionada pelo cron-job.org.")
    print(f"Marcas configuradas: {len(CONFIG['brands'])}")
    print(f"Anúncios já registrados: {len(seen)}")
    print(f"Anúncios pendentes de envio: {len(pending)}")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            baseline_added, new_candidates, searches_completed, search_errors = scan_once(
                browser, seen, pending, baseline_mode
            )
        finally:
            browser.close()

    save_seen(seen)
    save_pending(pending)

    if baseline_mode:
        complete = search_errors == 0 and searches_completed == (
            len(CONFIG["sites"]) * len(CONFIG["brands"])
        )
        save_baseline_state(
            complete,
            searches_completed=searches_completed,
            search_errors=search_errors
        )
        if complete:
            print(
                f"LINHA DE BASE CONCLUÍDA: {baseline_added} anúncios atuais "
                "foram registrados sem enviar notificações."
            )
            print("A partir da próxima rodada, somente anúncios novos serão notificados.")
        else:
            print(
                "LINHA DE BASE INCOMPLETA: houve falha em uma ou mais buscas. "
                "Nenhuma notificação foi enviada; a linha de base será repetida."
            )
        return

    delivered, failed_batches = deliver_pending(seen, pending, webhooks)
    save_seen(seen)
    save_pending(pending)

    print(f"Novos anúncios candidatos nesta rodada: {new_candidates}")
    print(f"Notificações confirmadas pelo Discord nesta rodada: {delivered}")
    print(f"Lotes com falha: {failed_batches}")
    print(f"Anúncios que continuam pendentes: {len(pending)}")
    print(f"Buscas concluídas: {searches_completed}; buscas com erro: {search_errors}")
    print("Fim da rodada.")


if __name__ == "__main__":
    main()

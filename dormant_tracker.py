#!/usr/bin/env python3
"""
Rastreador de carteiras Bitcoin dormentes + alerta de movimentação.

Só usa a biblioteca padrão do Python (3.8+). Dados via API pública da Blockstream.

Uso:
  python dormant_tracker.py scan            # mostra o status de todas as carteiras da watchlist
  python dormant_tracker.py watch           # monitora e avisa quando uma carteira dormente GASTA fundos
  python dormant_tracker.py watch --interval 600 --years 5
  python dormant_tracker.py check           # uma verificação só (usado pelo GitHub Actions)

Alertas no Telegram (opcional): defina TELEGRAM_TOKEN e TELEGRAM_CHAT_ID no ambiente.
"""
import argparse
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API = "https://blockstream.info/api"
SAT = 100_000_000
HERE = Path(__file__).parent
WATCHLIST = HERE / "watchlist.txt"
STATE = HERE / "state.json"


def get_json(url, retries=4):
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "dormant-tracker/0.1"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429:  # limite de requisições: espera e tenta de novo
                time.sleep(5 * (i + 1))
                continue
            raise
        except urllib.error.URLError:
            time.sleep(2)
    raise RuntimeError(f"Falha ao acessar {url}")


def load_watchlist():
    items = []
    for line in WATCHLIST.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        addr, _, label = line.partition("#")
        items.append((addr.strip(), label.strip()))
    return items


def fetch_address(addr):
    info = get_json(f"{API}/address/{addr}")
    cs, ms = info["chain_stats"], info["mempool_stats"]
    funded = cs["funded_txo_sum"] + ms["funded_txo_sum"]
    spent = cs["spent_txo_sum"] + ms["spent_txo_sum"]
    txs = get_json(f"{API}/address/{addr}/txs")
    confirmed = [t["status"]["block_time"] for t in txs if t["status"].get("confirmed")]
    return {
        "balance": (funded - spent) / SAT,
        "funded": funded,
        "spent": spent,
        "last_ts": max(confirmed) if confirmed else None,
        "pending": any(not t["status"].get("confirmed") for t in txs),
    }


def btc_price_brl():
    try:
        d = get_json("https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=brl")
        return d["bitcoin"]["brl"]
    except Exception:
        return None


def years_idle(ts):
    if ts is None:
        return None
    return (time.time() - ts) / (365.25 * 24 * 3600)


def fmt_date(ts):
    if ts is None:
        return "-"
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


def notify(msg):
    print(f"\n🚨 {msg}\n")
    token, chat = os.getenv("TELEGRAM_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if token and chat:
        try:
            data = urllib.parse.urlencode({"chat_id": chat, "text": msg}).encode()
            urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=20)
        except Exception as e:
            print(f"(falha ao enviar para o Telegram: {e})")


def cmd_scan(args):
    price = btc_price_brl()
    rows = []
    for addr, label in load_watchlist():
        try:
            d = fetch_address(addr)
        except Exception as e:
            print(f"Erro em {addr}: {e}")
            continue
        yrs = years_idle(d["last_ts"])
        dormant = yrs is not None and yrs >= args.years and d["balance"] >= args.min_btc
        rows.append((addr, label, d["balance"], d["last_ts"], yrs, dormant))
        time.sleep(0.6)
    rows.sort(key=lambda r: r[2], reverse=True)
    print(f"\n{'ENDEREÇO':36} {'BTC':>14} {'ÚLT. ATIV.':>11} {'ANOS':>5}  STATUS    RÓTULO")
    for addr, label, bal, ts, yrs, dormant in rows:
        yrs_s = f"{yrs:.1f}" if yrs is not None else "-"
        status = "DORMENTE" if dormant else "ativa"
        print(f"{addr[:34]:36} {bal:14.4f} {fmt_date(ts):>11} {yrs_s:>5}  {status:9} {label}")
        if price and dormant:
            print(f"{'':36} ≈ R$ {bal * price:,.0f}")
    print()


def check_once(args, state):
    """Verifica todas as carteiras uma vez, dispara alertas e devolve o estado atualizado."""
    for addr, label in load_watchlist():
        try:
            d = fetch_address(addr)
        except Exception as e:
            print(f"Erro em {addr}: {e}")
            continue
        prev = state.get(addr)
        if prev and d["spent"] > prev["spent"]:
            idle = years_idle(prev["last_ts"])
            if idle is not None and idle >= args.years:
                price = btc_price_brl()
                moved = (d["spent"] - prev["spent"]) / SAT
                valor = f" (≈ R$ {moved * price:,.0f})" if price else ""
                notify(
                    f"Carteira dormente ACORDOU: {label or addr}\n"
                    f"Parada há {idle:.1f} anos. Saíram {moved:.4f} BTC{valor}.\n"
                    f"https://blockstream.info/address/{addr}"
                )
        state[addr] = {"spent": d["spent"], "last_ts": d["last_ts"] or (prev or {}).get("last_ts")}
        time.sleep(0.6)
    return state


def load_state():
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def save_state(state):
    STATE.write_text(json.dumps(state, indent=2, sort_keys=True))


def cmd_check(args):
    """Uma única verificação (ideal para GitHub Actions / agendadores)."""
    save_state(check_once(args, load_state()))
    print("Verificação concluída.")


def cmd_watch(args):
    state = load_state()
    print(f"Monitorando a cada {args.interval}s (dormente = {args.years}+ anos sem atividade). Ctrl+C para sair.")
    while True:
        state = check_once(args, state)
        save_state(state)
        time.sleep(args.interval)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["scan", "watch", "check"])
    p.add_argument("--years", type=float, default=5, help="anos sem atividade para considerar dormente")
    p.add_argument("--min-btc", type=float, default=1, help="saldo mínimo em BTC para listar como dormente")
    p.add_argument("--interval", type=int, default=900, help="segundos entre verificações (watch)")
    args = p.parse_args()
    {"scan": cmd_scan, "watch": cmd_watch, "check": cmd_check}[args.command](args)


if __name__ == "__main__":
    main()

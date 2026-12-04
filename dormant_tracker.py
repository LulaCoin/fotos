#!/usr/bin/env python3
"""
Rastreador de carteiras Bitcoin dormentes + alerta de movimentação (v0.2).

Só usa a biblioteca padrão do Python (3.8+). Dados via API pública da Blockstream.
"Dormente" = carteira com saldo que NÃO GASTA há X anos (receber depósitos não conta).

Uso:
  python dormant_tracker.py scan                # tabela com a situação de cada carteira
  python dormant_tracker.py check               # uma verificação só (usado pelo GitHub Actions)
  python dormant_tracker.py watch               # fica rodando e avisa quando uma dormente GASTA
  python dormant_tracker.py discover            # busca carteiras dormentes no ranking das maiores
  python dormant_tracker.py discover --file candidatos.txt   # busca a partir de uma lista sua
  python dormant_tracker.py simulate            # manda um alerta de teste (marcado como SIMULAÇÃO)
  python dormant_tracker.py simulate --canal    # idem, e também posta no canal público
  python dormant_tracker.py resumo [--canal]    # resumo semanal (no canal só com --canal)

As carteiras vigiadas vêm de watchlist.txt (sua lista) e dormentes.txt (achadas pelo discover).
Alertas no Telegram (opcional): defina TELEGRAM_TOKEN e TELEGRAM_CHAT_ID no ambiente.
Canal público (opcional): escreva o @nome do canal em canal.txt (o bot precisa ser administrador).
"""
import argparse
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API = "https://blockstream.info/api"
RICH_LIST = "https://www.bitcoin.com/explorer/btc/rich-list/"
SAT = 100_000_000
PAUSE = 0.6
HERE = Path(__file__).parent
WATCHLIST = HERE / "watchlist.txt"
DORMENTES = HERE / "dormentes.txt"
STATE = HERE / "state.json"
CANAL_FILE = HERE / "canal.txt"
RESUMO_FILE = HERE / "resumo.json"
ADDR_RE = re.compile(r"/address/((?:[13][a-km-zA-HJ-NP-Z1-9]{25,34})|(?:bc1[a-z0-9]{20,87}))/")


# ---------------------------------------------------------------- rede
def _open(url, retries=4):
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (dormant-tracker/0.2)"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code in (429, 502, 503):  # limite de requisições / instabilidade: espera e tenta de novo
                time.sleep(5 * (i + 1))
                continue
            raise
        except urllib.error.URLError:
            time.sleep(2)
    raise RuntimeError(f"Falha ao acessar {url}")


def get_json(url):
    return json.loads(_open(url))


def get_text(url):
    return _open(url)


# ---------------------------------------------------------------- listas
def read_list(path):
    items = []
    if not path.exists():
        return items
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        addr, _, label = line.partition("#")
        if addr.strip():
            items.append((addr.strip(), label.strip()))
    return items


def load_watchlist():
    seen, items = set(), []
    for addr, label in read_list(WATCHLIST) + read_list(DORMENTES):
        if addr not in seen:
            seen.add(addr)
            items.append((addr, label))
    return items


# ---------------------------------------------------------------- dados da carteira
def fetch_info(addr):
    """Saldo e total já gasto (1 consulta)."""
    info = get_json(f"{API}/address/{addr}")
    cs, ms = info["chain_stats"], info["mempool_stats"]
    funded = cs["funded_txo_sum"] + ms["funded_txo_sum"]
    spent = cs["spent_txo_sum"] + ms["spent_txo_sum"]
    return {"balance": (funded - spent) / SAT, "spent": spent}


def _spends(tx, addr):
    return any((v.get("prevout") or {}).get("scriptpubkey_address") == addr for v in tx.get("vin", []))


def fetch_activity(addr, max_pages=12):
    """
    Descobre quando a carteira gastou pela última vez.
    Devolve last_spend (ou None), first_seen (1ª transação, só se leu o histórico todo)
    e idle_since: data do último gasto, ou da 1ª transação se nunca gastou, ou None se indeterminado.
    """
    url = f"{API}/address/{addr}/txs"
    last_spend, oldest, exhausted = None, None, False
    for _ in range(max_pages):
        txs = get_json(url)
        confirmed = [t for t in txs if t["status"].get("confirmed")]
        for t in txs:
            if _spends(t, addr):
                ts = t["status"]["block_time"] if t["status"].get("confirmed") else int(time.time())
                last_spend = max(last_spend or 0, ts)
        if last_spend:
            break  # as transações vêm da mais nova para a mais antiga
        if confirmed:
            oldest = confirmed[-1]["status"]["block_time"]
        if len(confirmed) < 25:
            exhausted = True
            break
        url = f"{API}/address/{addr}/txs/chain/{confirmed[-1]['txid']}"
        time.sleep(0.4)
    first_seen = oldest if exhausted else None
    idle_since = last_spend or first_seen
    return {"last_spend": last_spend, "first_seen": first_seen, "idle_since": idle_since}


def analyze(addr):
    d = fetch_info(addr)
    d.update(fetch_activity(addr))
    return d


def years_idle(ts):
    return None if ts is None else (time.time() - ts) / (365.25 * 24 * 3600)


def is_dormant(d, years, min_btc):
    idle = years_idle(d["idle_since"])
    return idle is not None and idle >= years and d["balance"] >= min_btc


def fmt_date(ts):
    return "-" if ts is None else datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


def btc_price_brl():
    try:
        return get_json("https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=brl")["bitcoin"]["brl"]
    except Exception:
        return None


def fmt_num(x, casas=0):
    """Formata número no padrão brasileiro (1.234,56)."""
    t = f"{x:,.{casas}f}"
    return t.replace(",", "§").replace(".", ",").replace("§", ".")


def mensagem_alerta(addr, label, idle, moved, restante, price, prefixo=""):
    linhas = [f"{prefixo}🚨 Carteira dormente de Bitcoin se mexeu!", ""]
    if label and not label.startswith("dormente:"):
        linhas.append(f"Carteira: {label}")
    linhas.append(f"Endereço: {addr[:6]}…{addr[-4:]}")
    linhas.append(f"Parada há {fmt_num(idle, 1)} anos sem gastar")
    saiu = f"Saiu agora: {fmt_num(moved, 4)} BTC"
    if price:
        saiu += f" (≈ R$ {fmt_num(moved * price)})"
    linhas.append(saiu)
    linhas.append(f"Saldo restante: {fmt_num(restante, 4)} BTC")
    linhas += ["", f"🔎 https://blockstream.info/address/{addr}"]
    return "\n".join(linhas)


def canal_id():
    """Canal público (ex.: @meucanal): variável TELEGRAM_CHANNEL ou primeira linha do canal.txt."""
    env = (os.getenv("TELEGRAM_CHANNEL") or "").strip()
    if env:
        return env
    for linha in read_raw(CANAL_FILE):
        return linha
    return ""


def read_raw(path):
    if not path.exists():
        return []
    return [l.strip() for l in path.read_text(encoding="utf-8").splitlines() if l.strip() and not l.strip().startswith("#")]


def _enviar(token, chat, texto):
    try:
        data = urllib.parse.urlencode({"chat_id": chat, "text": texto}).encode()
        urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=20)
        return True
    except urllib.error.HTTPError as e:
        corpo = e.read().decode("utf-8", "replace")[:200]
        print(f"(Telegram recusou o envio para {chat}: {e.code} {corpo})")
    except Exception as e:
        print(f"(falha ao enviar para o Telegram: {e})")
    return False


def notify(msg, canal=True):
    print(f"\n{msg}\n")
    token = (os.getenv("TELEGRAM_TOKEN") or "").strip()
    chat = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
    if token and chat:
        _enviar(token, chat, msg)
    destino = canal_id()
    if token and destino and canal:
        _enviar(token, destino, msg + "\n\n⚠️ Informativo, não é recomendação de investimento.")


# ---------------------------------------------------------------- comandos
def cmd_scan(args):
    price = btc_price_brl()
    rows = []
    for addr, label in load_watchlist():
        try:
            d = analyze(addr)
        except Exception as e:
            print(f"Erro em {addr}: {e}")
            continue
        rows.append((addr, label, d))
        time.sleep(PAUSE)
    rows.sort(key=lambda r: r[2]["balance"], reverse=True)
    print(f"\n{'ENDEREÇO':36} {'BTC':>14} {'ÚLT. GASTO':>12} {'ANOS':>5}  {'STATUS':10} RÓTULO")
    for addr, label, d in rows:
        yrs = years_idle(d["idle_since"])
        if d["last_spend"]:
            gasto = fmt_date(d["last_spend"])
        elif d["first_seen"]:
            gasto = "nunca"
        else:
            gasto = "?"
        yrs_s = f"{yrs:.1f}" if yrs is not None else "-"
        if yrs is None:
            status = "indeterm."
        elif is_dormant(d, args.years, args.min_btc):
            status = "DORMENTE"
        else:
            status = "ativa"
        print(f"{addr[:34]:36} {d['balance']:14.4f} {gasto:>12} {yrs_s:>5}  {status:10} {label}")
        if price and status == "DORMENTE":
            print(f"{'':36} ≈ R$ {d['balance'] * price:,.0f}")
    print("\n(ÚLT. GASTO 'nunca' = nunca gastou; ANOS conta desde a 1ª transação nesse caso)\n")


def check_once(args, state, items=None):
    """Verifica todas as carteiras uma vez, dispara alertas e devolve o estado atualizado."""
    prefixo = "[SIMULAÇÃO] " if getattr(args, "simulacao", False) else ""
    for addr, label in (items if items is not None else load_watchlist()):
        try:
            info = fetch_info(addr)
        except Exception as e:
            print(f"Erro em {addr}: {e}")
            continue
        prev = state.get(addr)
        if prev is None or "idle_since" not in prev or info["spent"] != prev["spent"]:
            try:
                act = fetch_activity(addr)
            except Exception as e:
                print(f"Erro em {addr}: {e}")
                continue
            if prev and "idle_since" in prev and info["spent"] > prev["spent"]:
                idle = years_idle(prev["idle_since"])
                if idle is not None and idle >= args.years:
                    price = btc_price_brl()
                    moved = (info["spent"] - prev["spent"]) / SAT
                    notify(
                        mensagem_alerta(addr, label, idle, moved, info["balance"], price, prefixo),
                        canal=(not prefixo) or getattr(args, "canal", False),
                    )
            state[addr] = {"spent": info["spent"], "idle_since": act["idle_since"]}
        time.sleep(PAUSE)
    return state


def load_state():
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def save_state(state):
    STATE.write_text(json.dumps(state, indent=2, sort_keys=True))


def cmd_check(args):
    save_state(check_once(args, load_state()))
    print("Verificação concluída.")


def cmd_watch(args):
    state = load_state()
    print(f"Monitorando a cada {args.interval}s (dormente = {args.years}+ anos sem gastar). Ctrl+C para sair.")
    while True:
        state = check_once(args, state)
        save_state(state)
        time.sleep(args.interval)


def cmd_simulate(args):
    """Simula o despertar de uma carteira dormente para testar o alerta (não altera state.json)."""
    items = read_list(DORMENTES) or load_watchlist()
    if not items:
        raise SystemExit("Nenhuma carteira na lista para simular.")
    for addr, label in items[:15]:
        info = fetch_info(addr)
        if info["spent"] <= 0:
            continue  # precisa ter gasto algo no passado para simular uma saída
        act = fetch_activity(addr)
        if act["idle_since"] is None:
            continue
        fake = {addr: {"spent": max(info["spent"] - SAT, 0), "idle_since": act["idle_since"]}}
        args.simulacao = True
        check_once(args, fake, items=[(addr, label)])
        print("Simulação concluída.")
        return
    raise SystemExit("Não achei uma carteira adequada para simular.")


def mensagem_resumo(dorm, price, years, acordaram=None):
    curto = lambda a: f"{a[:6]}…{a[-4:]}"
    total = sum(b for _, b, _ in dorm)
    linhas = ["📊 Resumo semanal: carteiras dormentes de Bitcoin", ""]
    linhas.append(f"Monitoradas: {len(dorm)} carteiras paradas há {fmt_num(years, 0)}+ anos")
    soma = f"Saldo somado: {fmt_num(total, 0)} BTC"
    if price:
        soma += f" (≈ R$ {fmt_num(total * price / 1e9, 1)} bilhões)"
    linhas.append(soma)
    velha = max(dorm, key=lambda x: x[2])
    linhas.append(f"Mais antiga: {curto(velha[0])}, parada há {fmt_num(velha[2], 1)} anos")
    linhas += ["", "Maiores saldos:"]
    for i, (a, b, idle) in enumerate(sorted(dorm, key=lambda x: x[1], reverse=True)[:3], 1):
        linhas.append(f"{i}) {curto(a)}: {fmt_num(b, 0)} BTC, parada há {fmt_num(idle, 1)} anos")
    if acordaram is not None:
        linhas.append("")
        if acordaram:
            lista = ", ".join(curto(a) for a in acordaram[:5])
            linhas.append(f"🚨 Desde o último resumo, {len(acordaram)} carteira(s) saiu(ram) da lista por voltar a gastar: {lista}")
        else:
            linhas.append("✅ Desde o último resumo, nenhuma carteira da lista se mexeu.")
    linhas += ["", "Quando alguma delas gastar fundos, o alerta sai aqui."]
    return "\n".join(linhas)


def cmd_resumo(args):
    """Resumo semanal das carteiras dormentes (usa o state.json para a idade, 1 consulta por carteira)."""
    state = load_state()
    dorm = []
    for addr, label in load_watchlist():
        st = state.get(addr)
        if not st or st.get("idle_since") is None:
            continue
        idle = years_idle(st["idle_since"])
        if idle < args.years:
            continue
        try:
            info = fetch_info(addr)
        except Exception as e:
            print(f"Erro em {addr}: {e}")
            continue
        if info["balance"] >= args.min_btc:
            dorm.append((addr, info["balance"], idle))
        time.sleep(PAUSE)
    if not dorm:
        raise SystemExit("Nenhuma carteira dormente no state.json ainda (rode o check primeiro).")
    anterior = None
    if RESUMO_FILE.exists():
        anterior = set(json.loads(RESUMO_FILE.read_text()).get("dormentes", []))
    atuais = {a for a, _, _ in dorm}
    acordaram = sorted(anterior - atuais) if anterior is not None else None
    msg = mensagem_resumo(dorm, btc_price_brl(), args.years, acordaram)
    notify(msg, canal=args.canal)
    RESUMO_FILE.write_text(
        json.dumps({"data": datetime.now(timezone.utc).strftime("%Y-%m-%d"), "dormentes": sorted(atuais)}, indent=2)
    )


def rich_list_candidates(pages):
    found = {}
    for p in range(pages):
        url = RICH_LIST if p == 0 else f"{RICH_LIST}?offset={p * 100}"
        try:
            html = get_text(url)
        except Exception as e:
            if p == 0:
                raise SystemExit(
                    f"Não consegui abrir o ranking ({e}).\n"
                    "Alternativa: coloque endereços num arquivo e rode: discover --file candidatos.txt"
                )
            print(f"Parei na página {p + 1}: {e}")
            break
        addrs = list(dict.fromkeys(ADDR_RE.findall(html)))
        if not addrs:
            print(f"Página {p + 1} sem endereços; parando.")
            break
        for a in addrs:
            found[a] = True
        print(f"Ranking, página {p + 1}: {len(addrs)} endereços")
        time.sleep(1)
    return list(found)


def cmd_discover(args):
    known = {a for a, _ in load_watchlist()}
    if args.file:
        cands = [a for a, _ in read_list(Path(args.file))]
    else:
        cands = rich_list_candidates(args.pages)
    if not args.segwit:
        cands = [a for a in cands if a[0] in "13"]  # carteiras antigas (1... e 3...)
    cands = [a for a in cands if a not in known]
    print(f"{len(cands)} candidatas para analisar (isso leva um tempo).")
    if not DORMENTES.exists():
        DORMENTES.write_text(
            "# Carteiras dormentes achadas pelo comando discover (uma por linha)\n", encoding="utf-8"
        )
    hoje = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    achadas = 0
    for i, addr in enumerate(cands, 1):
        try:
            info = fetch_info(addr)
            if info["balance"] < args.min_btc:
                continue
            d = {**info, **fetch_activity(addr)}
        except Exception as e:
            print(f"Erro em {addr}: {e}")
            continue
        if is_dormant(d, args.years, args.min_btc):
            achadas += 1
            idle = years_idle(d["idle_since"])
            with DORMENTES.open("a", encoding="utf-8") as f:
                f.write(f"{addr}  # dormente: {idle:.1f} anos sem gastar, {d['balance']:.2f} BTC (achada em {hoje})\n")
            print(f"✔ {addr}  {d['balance']:.2f} BTC, {idle:.1f} anos")
        if i % 25 == 0:
            print(f"... {i}/{len(cands)} analisadas, {achadas} dormentes")
        time.sleep(PAUSE)
    print(f"Pronto: {achadas} carteiras dormentes salvas em dormentes.txt")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["scan", "check", "watch", "discover", "simulate", "resumo"])
    p.add_argument("--years", type=float, default=5, help="anos sem gastar para considerar dormente")
    p.add_argument("--min-btc", type=float, default=1, help="saldo mínimo em BTC")
    p.add_argument("--interval", type=int, default=900, help="segundos entre verificações (watch)")
    p.add_argument("--pages", type=int, default=12, help="páginas do ranking (100 endereços cada) no discover")
    p.add_argument("--file", help="arquivo com endereços candidatos para o discover")
    p.add_argument("--canal", action="store_true", help="no simulate e no resumo, enviar também ao canal público")
    p.add_argument("--segwit", action="store_true", help="no discover, incluir endereços bc1 (mais novos)")
    args = p.parse_args()
    {"scan": cmd_scan, "check": cmd_check, "watch": cmd_watch, "discover": cmd_discover, "simulate": cmd_simulate, "resumo": cmd_resumo}[args.command](args)


if __name__ == "__main__":
    main()

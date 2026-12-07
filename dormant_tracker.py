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
  python dormant_tracker.py resumo [--canal]    # resumo semanal + atualiza a página docs/index.html

As carteiras vigiadas vêm de watchlist.txt (sua lista) e dormentes.txt (achadas pelo discover).
Alertas no Telegram (opcional): defina TELEGRAM_TOKEN e TELEGRAM_CHAT_ID no ambiente.
Canal público (opcional): escreva o @nome do canal em canal.txt (o bot precisa ser administrador).
"""
import argparse
import html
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
PAGINA = HERE / "docs" / "index.html"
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
    last_spend, oldest, exhausted, spend_tx = None, None, False, None
    for _ in range(max_pages):
        txs = get_json(url)
        confirmed = [t for t in txs if t["status"].get("confirmed")]
        for t in txs:
            if _spends(t, addr):
                ts = t["status"]["block_time"] if t["status"].get("confirmed") else int(time.time())
                if last_spend is None or ts > last_spend:
                    last_spend, spend_tx = ts, t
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
    return {"last_spend": last_spend, "first_seen": first_seen, "idle_since": idle_since, "tx": spend_tx}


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


def destinos(tx, addr, n=3):
    """Principais endereços que receberam o dinheiro da transação (sem contar a própria carteira)."""
    outs = {}
    for o in tx.get("vout", []):
        dest = o.get("scriptpubkey_address")
        if dest and dest != addr:
            outs[dest] = outs.get(dest, 0) + o.get("value", 0)
    ordenados = sorted(outs.items(), key=lambda x: x[1], reverse=True)
    return [(d, v / SAT) for d, v in ordenados[:n]], max(len(ordenados) - n, 0)


def mensagem_alerta(addr, label, idle, moved, restante, price, prefixo="", tx=None):
    curto = lambda a: f"{a[:6]}…{a[-4:]}"
    if idle >= 10:
        titulo = f"🚨🚨 Carteira de mais de {int(idle)} anos acordou!"
    else:
        titulo = "🚨 Carteira dormente de Bitcoin se mexeu!"
    linhas = [f"{prefixo}{titulo}", ""]
    if label and not label.startswith("dormente:"):
        linhas.append(f"Carteira: {label}")
    linhas.append(f"Endereço: {curto(addr)}")
    linhas.append(f"Parada há {fmt_num(idle, 1)} anos sem gastar")
    saiu = f"Saiu agora: {fmt_num(moved, 4)} BTC"
    if price:
        saiu += f" (≈ R$ {fmt_num(moved * price)})"
    linhas.append(saiu)
    linhas.append(f"Saldo restante: {fmt_num(restante, 4)} BTC")
    if tx:
        top, outros = destinos(tx, addr)
        if top:
            linhas += ["", "Para onde foi:"]
            for dest, valor in top:
                linhas.append(f"• {curto(dest)}: {fmt_num(valor, 4)} BTC")
            if outros:
                linhas.append(f"• e mais {outros} endereço(s)")
    link = f"https://blockstream.info/tx/{tx['txid']}" if tx and tx.get("txid") else f"https://blockstream.info/address/{addr}"
    linhas += ["", f"🔎 {link}"]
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
                        mensagem_alerta(addr, label, idle, moved, info["balance"], price, prefixo, act.get("tx")),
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


PAGINA_MODELO = """<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Carteiras dormentes de Bitcoin: lista atualizada toda semana</title>
<meta name="description" content="Carteiras antigas de Bitcoin paradas há 5 anos ou mais, com saldo e tempo sem gastar. Atualizado automaticamente toda semana. Alertas no Telegram quando uma delas se mexe.">
<meta property="og:title" content="Carteiras dormentes de Bitcoin">
<meta property="og:description" content="{{N}} carteiras paradas há 5+ anos, somando {{TOTAL}} BTC. Alertas no Telegram quando alguma se mexe.">
<style>
:root{--bg:#f7f8fa;--card:#fff;--txt:#1a2233;--mut:#5d6b82;--bd:#dde3ee;--ac:#f7931a;--lk:#1a5fb4}
@media (prefers-color-scheme:dark){:root{--bg:#0b1426;--card:#121d33;--txt:#e8eefb;--mut:#9db0d0;--bd:#24334f;--lk:#7fb2ff}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--txt);font:16px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
main{max-width:980px;margin:0 auto;padding:24px 16px 48px}
h1{font-size:1.7rem;margin:0 0 6px}
.sub{color:var(--mut);margin:0 0 20px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px;margin-bottom:20px}
.card{background:var(--card);border:1px solid var(--bd);border-radius:12px;padding:14px 16px}
.card b{display:block;font-size:1.35rem}
.card span{color:var(--mut);font-size:.85rem}
.cta{display:inline-block;background:var(--ac);color:#fff;text-decoration:none;font-weight:600;padding:10px 16px;border-radius:10px;margin-bottom:20px}
.tabela{overflow-x:auto;border:1px solid var(--bd);border-radius:12px;background:var(--card)}
table{border-collapse:collapse;width:100%;min-width:560px}
th,td{padding:10px 12px;text-align:right;border-bottom:1px solid var(--bd);white-space:nowrap}
th:first-child,td:first-child,th:nth-child(2),td:nth-child(2){text-align:left}
th{cursor:pointer;color:var(--mut);font-size:.85rem;user-select:none}
tr:last-child td{border-bottom:0}
a{color:var(--lk)}
code{font-family:ui-monospace,Menlo,Consolas,monospace}
.nota{color:var(--mut);font-size:.85rem;margin-top:18px}
</style>
</head>
<body>
<main>
<h1>Carteiras dormentes de Bitcoin</h1>
<p class="sub">Carteiras com saldo que não gastam nada há {{ANOS}} anos ou mais. Atualizado em {{DATA}}.</p>
<div class="cards">
<div class="card"><b>{{N}}</b><span>carteiras monitoradas</span></div>
<div class="card"><b>{{TOTAL}} BTC</b><span>saldo somado{{TOTAL_BRL}}</span></div>
<div class="card"><b>{{VELHA}} anos</b><span>a mais antiga parada</span></div>
</div>
{{CTA}}
<div class="tabela"><table id="t">
<thead><tr><th>#</th><th>Endereço</th><th data-k="1">Saldo (BTC)</th><th data-k="2">≈ R$</th><th data-k="3">Parada há (anos)</th></tr></thead>
<tbody>
{{LINHAS}}
</tbody></table></div>
<p class="nota">Dormente = carteira que não gasta (receber depósitos não conta) há {{ANOS}} anos ou mais. Dados da blockchain pública, via Blockstream. Carteira parada não é carteira abandonada: muitas podem ser reservas guardadas de propósito, e ninguém acessa esses fundos sem a chave privada. Conteúdo informativo, não é recomendação de investimento.</p>
</main>
<script>
(function(){var t=document.getElementById('t'),b=t.tBodies[0],dir={};
t.tHead.addEventListener('click',function(e){var th=e.target.closest('th');if(!th||!th.dataset.k)return;
var k=+th.dataset.k;dir[k]=!dir[k];var rows=[].slice.call(b.rows);
rows.sort(function(x,y){return(dir[k]?1:-1)*(+x.cells[k+1].dataset.v-+y.cells[k+1].dataset.v)});
rows.forEach(function(r,i){r.cells[0].textContent=i+1;b.appendChild(r)})})})();
</script>
</body>
</html>
"""


def gerar_pagina(dorm, price, years, hoje):
    """Gera docs/index.html (publicável com o GitHub Pages)."""
    total = sum(b for _, b, _ in dorm)
    velha = max(i for _, _, i in dorm)
    linhas = []
    for n, (addr, bal, idle) in enumerate(sorted(dorm, key=lambda x: x[1], reverse=True), 1):
        brl = bal * price if price else 0
        brl_txt = f"{fmt_num(brl)}" if price else "-"
        e = html.escape(addr)
        linhas.append(
            f'<tr><td>{n}</td><td><a href="https://blockstream.info/address/{e}" target="_blank" rel="noopener">'
            f'<code title="{e}">{e[:8]}…{e[-6:]}</code></a></td>'
            f'<td data-v="{bal:.4f}">{fmt_num(bal, 2)}</td>'
            f'<td data-v="{brl:.0f}">{brl_txt}</td>'
            f'<td data-v="{idle:.2f}">{fmt_num(idle, 1)}</td></tr>'
        )
    canal = canal_id().lstrip("@")
    cta = (
        f'<a class="cta" href="https://t.me/{html.escape(canal)}">🔔 Receber alertas no Telegram</a>' if canal else ""
    )
    total_brl = f" (≈ R$ {fmt_num(total * price / 1e9, 1)} bilhões)" if price else ""
    pagina = PAGINA_MODELO
    for chave, valor in {
        "{{N}}": str(len(dorm)),
        "{{TOTAL}}": fmt_num(total, 0),
        "{{TOTAL_BRL}}": total_brl,
        "{{VELHA}}": fmt_num(velha, 1),
        "{{ANOS}}": fmt_num(years, 0),
        "{{DATA}}": hoje,
        "{{CTA}}": cta,
        "{{LINHAS}}": "\n".join(linhas),
    }.items():
        pagina = pagina.replace(chave, valor)
    PAGINA.parent.mkdir(parents=True, exist_ok=True)
    PAGINA.write_text(pagina, encoding="utf-8")
    return PAGINA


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
    price = btc_price_brl()
    msg = mensagem_resumo(dorm, price, args.years, acordaram)
    hoje = datetime.now(timezone.utc).strftime("%d/%m/%Y")
    gerar_pagina(dorm, price, args.years, hoje)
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

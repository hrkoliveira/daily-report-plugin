#!/usr/bin/env python3
"""
Daily do Squad Dados a partir do Plane (substitui a daily do ClickUp).

Janela: das 11:30 do dia útil anterior até as 11:30 de hoje (horário de Brasília).
Na segunda-feira a janela começa na sexta às 11:30, para não perder o fim de semana.

Para cada integrante (Herik, Ângela, André) lista as tarefas do projeto DAD em que ele
mexeu na janela: criação, mudança de status, responsável, prioridade, descrição, datas,
etiquetas e comentários (com link direto para o comentário).
PRs: lê os links de PR do GitHub colocados nas tarefas (e os citados em comentário) e
registra só "criou o PR" (autor) e "mergeou o PR" (quem mergeou) dentro da janela.

Uso:
    python daily_plane.py                 # monta e imprime (não envia)
    python daily_plane.py --enviar        # monta e envia ao Slack
    python daily_plane.py --fim "2026-12-07 11:30"   # janela que termina nessa data/hora

Configuração em ~/.claude/daily-report.config.json, seção "plane_daily":
    {
      "plane_daily": {
        "slack_webhook_url": "https://hooks.slack.com/services/...",   # opção 1
        "slack_bot_token": "xoxb-...", "slack_channel": "U0123ABCD"      # opção 2
      }
    }
O token do Plane é lido de ~/.claude/task-flow/plane-token.txt (o mesmo do /task).
"""
import argparse
import datetime as dt
import html
import http.client
import json
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import urllib.error
import urllib.request
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# ── Constantes do squad ────────────────────────────────────────────────────────
WORKSPACE = "nexfar"
PROJECT_ID = "f9cdc323-3da6-4e52-a77d-ba6b16ca86a3"  # DAD — Squad Dados
PROJECT_KEY = "DAD"
API = f"https://api.plane.so/api/v1/workspaces/{WORKSPACE}"
BROWSE = f"https://app.plane.so/{WORKSPACE}/browse"

# Ordem de exibição no relatório.
MEMBERS = [
    ("8a9d83db-b3dd-44b0-a60d-ed4c0d5e25e9", "Herik"),
    ("9784f841-e688-40db-8587-8e716a6b4d14", "Ângela"),
    ("0e849bc7-fa4b-400d-a722-63e3ef452906", "André"),
]
MEMBER_NAME = dict(MEMBERS)
# display_name do Plane → nome curto, para "atribuiu a ..."
NICK = {"herik.oliveira": "Herik", "angela.ilha": "Ângela", "andre.silva": "André"}
# login do GitHub → integrante
GITHUB_MEMBERS = {
    "hrkoliveira": "8a9d83db-b3dd-44b0-a60d-ed4c0d5e25e9",
    "morailha": "9784f841-e688-40db-8587-8e716a6b4d14",
    "asilvis": "0e849bc7-fa4b-400d-a722-63e3ef452906",
}
PR_URL = re.compile(r"https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)")

BRT = dt.timezone(dt.timedelta(hours=-3))  # Brasil sem horário de verão desde 2019
CUTOFF = dt.time(11, 30)

CONFIG_PATH = Path.home() / ".claude" / "daily-report.config.json"
TOKEN_PATH = Path.home() / ".claude" / "task-flow" / "plane-token.txt"
# Cache dos links de PR por tarefa e do estado de cada PR: a 1ª execução varre os links
# das tarefas candidatas; as seguintes só releem as tarefas mexidas desde então.
CACHE_PATH = Path.home() / ".claude" / "daily-plane.cache.json"

# A migração do ClickUp tocou todos os itens até 27/11/2026: toque até aí não é trabalho.
MIGRATION_END = dt.datetime(2026, 11, 28, tzinfo=dt.timezone.utc)
# Tarefa fechada ainda pode ter o PR mergeado depois; olha as tocadas nestes dias.
PR_LOOKBACK_DAYS = 14

# Campos que não dizem nada na daily.
IGNORED_FIELDS = {"issue_subscriber", "subscriber", "sort_order"}

PRIORITY = {"none": "nenhuma", "low": "baixa", "medium": "média", "high": "alta", "urgent": "urgente"}



# ── Cliente HTTP com respeito ao limite de 60 chamadas/minuto ──────────────────
class Plane:
    MIN_INTERVAL = 1.1  # segundos entre INÍCIOS de chamada (~55/min, limite do Plane é 60)
    WORKERS = 4         # a latência (1–4 s) é o gargalo, não o limite

    def __init__(self, token):
        self.token = token
        self._next = 0.0
        self._lock = threading.Lock()
        self.calls = 0

    def _slot(self):
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next)
            self._next = start + self.MIN_INTERVAL
            self.calls += 1
        if start > now:
            time.sleep(start - now)

    def get(self, path):
        url = path if path.startswith("http") else API + path
        for attempt in range(5):
            self._slot()
            req = urllib.request.Request(url, headers={"X-API-Key": self.token, "User-Agent": "daily-plane"})
            try:
                with urllib.request.urlopen(req, timeout=90) as resp:
                    return json.load(resp)
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    reset = e.headers.get("x-ratelimit-reset")
                    pause = max(5, int(reset) - int(time.time()) + 1) if reset and reset.isdigit() else 30
                    time.sleep(min(pause, 70))
                    continue
                if e.code >= 500 and attempt < 4:
                    time.sleep(5 * (attempt + 1))
                    continue
                raise
            # conexão derrubada sem resposta (RemoteDisconnected/reset) também é passageira
            except (TimeoutError, urllib.error.URLError, http.client.HTTPException, ConnectionError):
                if attempt < 4:
                    time.sleep(5 * (attempt + 1))
                    continue
                raise
        raise RuntimeError(f"Plane não respondeu: {path}")

    def paged(self, path):
        sep = "&" if "?" in path else "?"
        cursor = None
        while True:
            data = self.get(path + (f"{sep}cursor={cursor}" if cursor else ""))
            if isinstance(data, list):
                yield from data
                return
            yield from data.get("results", [])
            if not data.get("next_page_results"):
                return
            cursor = data["next_cursor"]

    def list_all(self, path, per_page=100):
        """Lista paginada buscando as páginas em paralelo (cursor = per_page:página:0)."""
        sep = "&" if "?" in path else "?"
        base = f"{path}{sep}per_page={per_page}"
        first = self.get(base)
        pages = first.get("total_pages") or 1
        out = list(first.get("results", []))
        with ThreadPoolExecutor(self.WORKERS) as pool:
            for res in pool.map(lambda n: self.get(f"{base}&cursor={per_page}:{n}:0"), range(1, pages)):
                out.extend(res.get("results", []))
        return out


# ── Janela 11:30 → 11:30 ──────────────────────────────────────────────────────
def window(fim=None):
    """Fim = último 11:30 (ou o informado). Início = 11:30 do dia útil anterior."""
    if fim is None:
        now = dt.datetime.now(BRT)
        fim = dt.datetime.combine(now.date(), CUTOFF, BRT)
        if now < fim:
            fim -= dt.timedelta(days=1)
    inicio_dia = fim.date() - dt.timedelta(days=1)
    while inicio_dia.weekday() >= 5:  # sábado/domingo → volta para sexta
        inicio_dia -= dt.timedelta(days=1)
    return dt.datetime.combine(inicio_dia, CUTOFF, BRT), fim


def parse_ts(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


# ── Texto de cada evento ──────────────────────────────────────────────────────
def strip_html(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


MENTION = re.compile(r'<mention-component[^>]*?entity_identifier="([^"]+)"[^>]*>(?:\s*</mention-component>)?')


def comment_text(c, names):
    """Texto do comentário com a menção virando "@Nome" (o comment_stripped do Plane a apaga)."""
    raw = c.get("comment_html") or ""
    if not raw:
        return c.get("comment_stripped") or ""
    return strip_html(MENTION.sub(lambda m: f" @{names.get(m.group(1), 'alguém')} ", raw))


def member_names(plane):
    """id do Plane → nome curto, para as menções a quem está fora do squad (Roque, Claudia...)."""
    try:
        ms = plane.get("/members/")
        ms = ms if isinstance(ms, list) else ms.get("results", [])
    except Exception:
        ms = []
    names = {}
    for m in ms:
        full = f"{m.get('first_name') or ''} {m.get('last_name') or ''}".strip()
        names[m["id"]] = NICK.get(m.get("display_name")) or full or m.get("display_name") or "alguém"
    names.update(MEMBER_NAME)
    return names


def snippet(text, limit=160):
    text = re.sub(r"\s+", " ", (text or "")).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def describe_activity(a, states):
    """Converte uma atividade do Plane em frase. Devolve None para o que não interessa."""
    field = (a.get("field") or "").replace(" ", "_") or None  # vem "relates to"
    verb = a.get("verb")
    old = a.get("old_value") or ""
    new = a.get("new_value") or ""
    if field in IGNORED_FIELDS:
        return None
    if verb == "created" and not field:
        return "criou a tarefa"
    if field == "state":
        return f"alterou o status de *{old or '—'}* para *{new or '—'}*"
    if field == "assignees":
        return f"atribuiu a {NICK.get(new, new)}" if new else f"removeu {NICK.get(old, old)} dos responsáveis"
    if field == "priority":
        return f"alterou a prioridade de {PRIORITY.get(old, old)} para {PRIORITY.get(new, new)}"
    if field == "description":
        return "atualizou a descrição"
    if field == "name":
        return f"renomeou para “{esc(snippet(new, 80))}”"
    if field == "labels":
        return f"adicionou a etiqueta {new}" if new else f"removeu a etiqueta {old}"
    if field == "target_date":
        return f"alterou a data de entrega para {fmt_date(new)}" if new else "removeu a data de entrega"
    if field == "start_date":
        return f"alterou a data de início para {fmt_date(new)}" if new else "removeu a data de início"
    if field == "parent":
        return f"vinculou à tarefa pai {new}" if new else "removeu a tarefa pai"
    if field == "link":
        if new:
            if PR_URL.match(new):
                return None  # o PR já aparece como "criou o PR" / "mergeou o PR"
            return f"adicionou o link {new}" if new.startswith("http") else "adicionou um link"
        return "removeu um link"
    if field == "attachment":
        return "anexou um arquivo" if verb == "created" else "removeu um anexo"
    if field == "type":
        return f"alterou o tipo de {old} para {new}"
    if field == "intake":
        return {"Accepted": "aceitou a tarefa na triagem", "Declined": "recusou a tarefa na triagem"}.get(new, f"triagem: {new}")
    if field in ("cycles", "cycle"):
        return f"colocou no ciclo {new}" if new else f"tirou do ciclo {old}"
    if field in ("modules", "module"):
        return f"colocou no módulo {new}" if new else f"tirou do módulo {old}"
    if field == "estimate_point":
        return f"alterou a estimativa para {new}"
    if field in ("relates_to", "blocked_by", "blocking", "duplicate", "relation"):
        return "relacionou com outra tarefa" if new else "removeu uma relação entre tarefas"
    if field in ("initiative", "initiatives"):
        return "vinculou a uma iniciativa" if new else "desvinculou de uma iniciativa"
    if field == "archived_at":
        return "arquivou a tarefa" if new else "desarquivou a tarefa"
    if field:
        return f"alterou {field}"
    return None


def fmt_date(s):
    try:
        return dt.date.fromisoformat(s[:10]).strftime("%d/%m")
    except ValueError:
        return s


def collapse(events):
    """Junta repetições: várias edições de descrição viram uma; status em sequência vira caminho."""
    out = []
    for ts, text, kind, extra in events:
        if out and kind == "description" and out[-1][2] == "description":
            continue
        if out and kind == "state" and out[-1][2] == "state":
            prev = out[-1]
            path = prev[3] + [extra[1]]
            out[-1] = (prev[0], "alterou o status: " + " → ".join(f"*{p}*" for p in path), "state", path)
            continue
        if kind == "state":
            extra = [extra[0], extra[1]]
        out.append((ts, text, kind, extra))
    return out


# ── PRs do GitHub ─────────────────────────────────────────────────────────────
def gh_path():
    return shutil.which("gh") or next(
        (p for p in (r"C:\Program Files\GitHub CLI\gh.exe",) if Path(p).exists()), None)


def fetch_pr(gh, url):
    owner, repo, num = PR_URL.match(url).groups()
    out = subprocess.run([gh, "api", f"repos/{owner}/{repo}/pulls/{num}", "--jq",
                          "{title, state, created_at, merged_at, user: .user.login, merged_by: .merged_by.login}"],
                         capture_output=True, text=True, encoding="utf-8", timeout=60)
    if out.returncode != 0:
        return None
    pr = json.loads(out.stdout)
    pr["label"] = f"{repo}#{num}"
    return pr


def collect_prs(plane, items, states, last_touch, comment_prs, inicio, fim, add, log):
    cache = json.loads(CACHE_PATH.read_text(encoding="utf-8")) if CACHE_PATH.exists() else {}
    item_cache = cache.setdefault("items", {})
    pr_cache = cache.setdefault("prs", {})

    since = max(MIGRATION_END, inicio - dt.timedelta(days=PR_LOOKBACK_DAYS))
    candidates = [x for x in items
                  if states.get(x["state"], ("", ""))[1] not in ("completed", "cancelled")
                  or last_touch(x) >= since]
    stale = [x for x in candidates if item_cache.get(x["id"], {}).get("touch") != last_touch(x).isoformat()]
    log(f"PRs: {len(candidates)} tarefas candidatas, {len(stale)} com links a reler")

    def links(x):
        res = plane.get(f"/projects/{PROJECT_ID}/work-items/{x['id']}/links/")
        res = res.get("results", []) if isinstance(res, dict) else res
        return x, {l["url"].split("#")[0].rstrip("/") for l in res if PR_URL.match(l.get("url") or "")}

    with ThreadPoolExecutor(plane.WORKERS) as pool:
        for x, urls in pool.map(links, stale):
            old = set(item_cache.get(x["id"], {}).get("prs", []))
            item_cache[x["id"]] = {"touch": last_touch(x).isoformat(), "prs": sorted(old | urls)}
    for item_id, urls in comment_prs.items():
        entry = item_cache.setdefault(item_id, {"touch": "", "prs": []})
        entry["prs"] = sorted(set(entry["prs"]) | urls)

    gh = gh_path()
    if not gh:
        log("PRs: gh não encontrado, PRs ficam de fora")
    else:
        wanted = {u for x in candidates for u in item_cache.get(x["id"], {}).get("prs", [])}
        wanted |= {u for urls in comment_prs.values() for u in urls}
        # PR fechado (mergeado ou não) não muda mais; aberto é relido a cada execução.
        todo = [u for u in wanted if pr_cache.get(u, {}).get("state") != "closed"]
        log(f"PRs: {len(wanted)} PRs ligados, {len(todo)} consultados no GitHub")
        with ThreadPoolExecutor(4) as pool:
            for url, pr in zip(todo, pool.map(lambda u: fetch_pr(gh, u), todo)):
                if pr:
                    pr_cache[url] = pr

    by_id = {x["id"]: x for x in items}
    for item_id, entry in item_cache.items():
        if item_id not in by_id:
            continue
        for url in entry.get("prs", []):
            pr = pr_cache.get(url)
            if not pr:
                continue
            link = f"<{url}|{pr['label']}>"
            titulo = esc(snippet(pr.get("title"), 70))
            if pr.get("created_at") and inicio <= parse_ts(pr["created_at"]) < fim:
                add(GITHUB_MEMBERS.get(pr.get("user")), item_id, parse_ts(pr["created_at"]),
                    f"criou o PR {link} “{titulo}”", "pr")
            if pr.get("merged_at") and inicio <= parse_ts(pr["merged_at"]) < fim:
                add(GITHUB_MEMBERS.get(pr.get("merged_by")), item_id, parse_ts(pr["merged_at"]),
                    f"mergeou o PR {link} “{titulo}”", "pr")

    CACHE_PATH.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")


# ── Coleta ────────────────────────────────────────────────────────────────────
def collect(plane, inicio, fim, log):
    states = {s["id"]: (s["name"], s["group"]) for s in plane.paged(f"/projects/{PROJECT_ID}/states/")}
    # Comentário NÃO altera o updated_at do item, mas altera o last_activity_at
    # (medido em 07/12/2026). Por isso o filtro olha os dois.
    fields = "id,sequence_id,name,state,updated_at,created_at,last_activity_at"
    items = plane.list_all(f"/projects/{PROJECT_ID}/work-items/?fields={fields}")
    log(f"{len(items)} itens no {PROJECT_KEY}")

    def last_touch(x):
        return max(parse_ts(x["updated_at"]), parse_ts(x.get("last_activity_at") or x["updated_at"]))

    touched = [x for x in items if last_touch(x) >= inicio]
    log(f"{len(touched)} itens com movimento desde o início da janela")

    # events[member_id][item_id] = [(ts, texto, tipo, extra)]
    events = {mid: {} for mid, _ in MEMBERS}
    by_id = {x["id"]: x for x in items}

    def add(member, item_id, ts, text, kind, extra=None):
        if member in events and text:
            events[member].setdefault(item_id, []).append((ts, text, kind, extra))

    def fetch(x):
        base = f"/projects/{PROJECT_ID}/work-items/{x['id']}"
        return (x, list(plane.paged(f"{base}/activities/?per_page=100")),
                list(plane.paged(f"{base}/comments/?per_page=100")))

    with ThreadPoolExecutor(plane.WORKERS) as pool:
        fetched = list(pool.map(fetch, touched))

    names = member_names(plane)
    comentarios = []  # comentários dos integrantes na janela, para achar pedidos/perguntas
    comment_prs = {}
    for x, activities, comments in fetched:
        by_cid = {c["id"]: c for c in comments}
        for c in comments:
            urls = {u.group(0) for u in PR_URL.finditer(c.get("comment_html") or "")}
            if urls:
                comment_prs.setdefault(x["id"], set()).update(urls)
        for a in activities:
            ts = parse_ts(a["created_at"])
            if not (inicio <= ts < fim) or a.get("actor") not in events:
                continue
            text = describe_activity(a, states)
            kind = a.get("field") or a.get("verb")
            extra = (a.get("old_value"), a.get("new_value")) if a.get("field") == "state" else None
            add(a["actor"], x["id"], ts, text, kind, extra)

        for c in comments:
            ts = parse_ts(c["created_at"])
            if not (inicio <= ts < fim):
                continue
            actor = c.get("actor") or c.get("created_by")
            anchor = c.get("parent") or c["id"]  # resposta em thread abre pelo comentário raiz
            url = f"{BROWSE}/{PROJECT_KEY}-{x['sequence_id']}/#comment-{anchor}"
            completo = comment_text(c, names).lstrip(" ,;:-")
            verbo = "respondeu um comentário" if c.get("parent") else "comentou"
            add(actor, x["id"], ts, f"{verbo} (<{url}|ver>): “{esc(snippet(completo))}”", "comment")
            if actor in MEMBER_NAME and completo:
                pai = by_cid.get(c.get("parent"))
                pai_autor = (pai.get("actor") or pai.get("created_by")) if pai else None
                comentarios.append({
                    "id": len(comentarios) + 1, "autor": MEMBER_NAME[actor],
                    "tarefa": f"{PROJECT_KEY}-{x['sequence_id']}", "titulo": x["name"], "url": url,
                    "respondendo_a": names.get(pai_autor) if pai_autor and pai_autor != actor else None,
                    "texto": completo[:COMMENT_LIMIT_FOR_CLAUDE],
                })

    collect_prs(plane, items, states, last_touch, comment_prs, inicio, fim, add, log)
    return events, by_id, states, comentarios


# ── Pedidos e perguntas (lidos pelo Claude) ───────────────────────────────────
# A Ângela pediu, logo abaixo do resumo, quem pediu algo a quem (apoio, pergunta, pedido
# para seguir com a tarefa) e o quê. Pedido nem sempre tem "?" ("Me passe por gentileza um
# relatório...") e menção nem sempre é pedido ("apliquei em produção"), por isso quem decide
# é o Claude (Haiku, pelo `claude` instalado e logado neste PC). Se ele falhar, a daily
# sai igual, só sem a seção, e o motivo fica no log.
CLAUDE_MODEL = "haiku"
CLAUDE_TIMEOUT = 240
COMMENT_LIMIT_FOR_CLAUDE = 1500

PEDIDOS_PROMPT = """Você recebe, em JSON, comentários que integrantes do Squad Dados (Herik, Ângela, André) escreveram em tarefas do Plane.

Separe só os comentários em que o autor PEDE algo a alguém, PERGUNTA algo esperando resposta, ou SOLICITA APOIO para conseguir seguir com a tarefa (inclui pedir aprovação, autorização, publicação, dados, relatório, confirmação de alguém).

NÃO entram: avisos de que algo foi feito ou publicado, relatórios de análise ou de teste, aprovações e confirmações ("ok", "está ok", "aprovado"), agradecimentos, respostas a uma pergunta, avisos ao cliente de que o pedido dele foi atendido. Um relatório longo só entra se tiver uma pergunta ou pedido real dirigido a alguém, e o resumo fala só desse pedido.

Para cada comentário que entra, devolva:
- "id": o id do comentário;
- "tipo": "pedido", "pergunta" ou "apoio";
- "para": lista com o nome de quem deve atender. Use a @menção, o campo "respondendo_a" ou o nome citado no texto; se for cliente ou distribuidor, o nome da empresa. Se não der para saber, [];
- "resumo": uma frase curta em português (até 110 caracteres), começando por verbo no infinitivo, dizendo o que foi pedido ou perguntado. Sem repetir o nome de quem pediu.

Responda SOMENTE com o array JSON, sem texto antes ou depois. Se nenhum comentário entrar, responda [].

Comentários:
"""


def find_requests(comentarios, log):
    """{autor: [pedido]} ou None se o Claude não respondeu (a daily sai sem a seção)."""
    if not comentarios:
        return {}
    exe = shutil.which("claude")
    if not exe:
        log("pedidos: comando `claude` não encontrado; a daily sai sem a seção de pedidos")
        return None
    # Sem ferramentas, sem MCP e sem configurações do usuário (hooks): só ler e classificar.
    cmd = [exe, "-p", "--model", CLAUDE_MODEL, "--tools", "", "--strict-mcp-config",
           "--setting-sources", "", "--no-session-persistence", "--output-format", "json"]
    entrada = PEDIDOS_PROMPT + json.dumps(comentarios, ensure_ascii=False, indent=1)
    try:
        r = subprocess.run(cmd, input=entrada, capture_output=True, text=True, encoding="utf-8",
                           timeout=CLAUDE_TIMEOUT, cwd=str(Path.home()))
        out = json.loads(r.stdout)
        if out.get("is_error"):
            raise RuntimeError(out.get("result"))
        m = re.search(r"\[.*\]", out.get("result") or "", re.S)
        lista = json.loads(m.group(0)) if m else []
    except Exception as e:
        log(f"pedidos: Claude não respondeu ({snippet(str(e), 200)}); a daily sai sem a seção de pedidos")
        return None
    by_id = {c["id"]: c for c in comentarios}
    pedidos = {}
    for p in lista:
        c = by_id.get(p.get("id"))
        if not c or not p.get("resumo"):
            continue
        para = [n for n in (p.get("para") or []) if n and n != c["autor"]]
        pedidos.setdefault(c["autor"], []).append({
            "tipo": p.get("tipo") or "pedido", "para": para, "resumo": p["resumo"].strip(),
            "tarefa": c["tarefa"], "url": c["url"]})
    log(f"pedidos: {sum(len(v) for v in pedidos.values())} de {len(comentarios)} comentários")
    return pedidos


PEDIDO_VERBO = {"pedido": "pediu", "pergunta": "perguntou", "apoio": "pediu apoio"}


def request_lines(pedidos_da_pessoa):
    """Uma linha discreta por pedido, no tom dos demais movimentos (sem negrito nem título)."""
    lines = []
    for p in pedidos_da_pessoa:
        verbo = PEDIDO_VERBO.get(p["tipo"], "pediu")
        para = f" para {' e '.join(p['para'])}" if p["para"] else ""
        resumo = p["resumo"][:1].lower() + p["resumo"][1:]
        # Sem emoji: a Ângela achou forçado um 🙋 por linha (10/12/2026).
        lines.append(f"• {verbo}{esc(para)} (<{p['url']}|{p['tarefa']}>): {esc(resumo)}")
    return lines


# ── Montagem da mensagem ──────────────────────────────────────────────────────
# Cor da barra lateral de cada pessoa (o Slack não pinta texto; a barra é a cor possível).
MEMBER_COLOR = {"Herik": "#2E86DE", "Ângela": "#8E44AD", "André": "#27AE60"}

STATE_EMOJI = {
    "concluído": "🟢", "pronto para publicar": "🟢",
    "teste": "🟡", "reprovado teste": "🟠",
    "desenvolvimento": "🔵", "revisão": "🔵",
    "análise": "🟣", "refinamento": "🟣",
    "bloqueado": "🔴",
    "backlog": "⚪", "a fazer": "⚪",
    "recusado": "⚫",
}

KIND_ICON = {
    "created": "✨", "state": "➡️", "comment": "💬", "assignees": "👤", "priority": "⚡",
    "description": "📝", "name": "✏️", "labels": "🏷️", "target_date": "📅", "start_date": "📅",
    "parent": "🔗", "relates to": "🔗", "relates_to": "🔗", "relation": "🔗", "link": "🔗",
    "attachment": "📎", "type": "🔁", "intake": "📥", "cycles": "🗂️", "modules": "🗂️",
    "initiative": "🗂️", "initiatives": "🗂️", "archived_at": "🗄️",
}

ITEMS_PER_MESSAGE = 20      # 2 blocos por tarefa + cabeçalho: fica abaixo do limite de 50 blocos
BLOCK_TEXT_LIMIT = 2900     # limite do Slack por texto de bloco é 3000


def esc(s):
    """Escapa o que o mrkdwn do Slack interpreta (&, <, >) em texto vindo do Plane/GitHub."""
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def build_people(events, by_id):
    """[(nome, [(item, eventos_colapsados)])] na ordem de MEMBERS."""
    people = []
    for mid, name in MEMBERS:
        per_item = events.get(mid) or {}
        ordered = sorted(per_item.items(), key=lambda kv: min(e[0] for e in kv[1]))
        people.append((name, [(by_id[iid], collapse(sorted(evs, key=lambda e: e[0]))) for iid, evs in ordered]))
    return people


def item_key(item):
    return f"{PROJECT_KEY}-{item['sequence_id']}"


def render(events, by_id, states, inicio, fim, pedidos=None):
    """Versão em texto (arquivo/terminal)."""
    fmt = "%d/%m %H:%M"
    lines = [f"*Daily Squad Dados* — {inicio.strftime(fmt)} → {fim.strftime(fmt)}", ""]
    for name, items in build_people(events, by_id):
        lines.append(f"*{name}*")
        if not items:
            lines += ["_sem movimentação no Plane no período_", ""]
            continue
        lines += [f"  {l}" for l in request_lines((pedidos or {}).get(name, []))]
        for item, evs in items:
            key = item_key(item)
            status = states.get(item["state"], ("?",))[0]
            lines.append(f"• <{BROWSE}/{key}/|{key}> {esc(snippet(item['name'], 90))} _(agora: {status})_")
            for ts, text, _, _ in evs:
                lines.append(f"      ◦ {ts.astimezone(BRT).strftime('%d/%m %H:%M')} — {text}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def summary(items):
    """O que a pessoa FEZ na janela, com verbo, para não parecer contagem de tarefas criadas."""
    def pl(n, sing, plur):
        return f"{n} {sing if n == 1 else plur}"
    n_done = sum(1 for _, evs in items if any(k == "state" and ex and ex[-1] == "concluído" for _, _, k, ex in evs))
    n_new = sum(1 for _, evs in items if any(k == "created" for _, _, k, _ in evs))
    n_com = sum(1 for _, evs in items for _, _, k, _ in evs if k == "comment")
    n_pr_new = sum(1 for _, evs in items for _, t, k, _ in evs if k == "pr" and t.startswith("criou"))
    n_pr_merge = sum(1 for _, evs in items for _, t, k, _ in evs if k == "pr" and t.startswith("mergeou"))
    parts = []
    if n_done:
        parts.append(f"✅ concluiu {pl(n_done, 'tarefa', 'tarefas')}")
    if n_new:
        parts.append(f"✨ criou {pl(n_new, 'tarefa', 'tarefas')}")
    if n_pr_new:
        parts.append(f"🔀 abriu {pl(n_pr_new, 'PR', 'PRs')}")
    if n_pr_merge:
        parts.append(f"🚀 mergeou {pl(n_pr_merge, 'PR', 'PRs')}")
    if n_com:
        parts.append(f"💬 fez {pl(n_com, 'comentário', 'comentários')}")
    parts.append(f"ao todo, mexeu em {pl(len(items), 'tarefa', 'tarefas')}")
    return "No período: " + "  ·  ".join(parts)


def event_icon(kind, text):
    if kind == "pr":
        return "🚀" if text.startswith("mergeou") else "🔀"
    if kind == "state" and ("*concluído*" in text.split("para")[-1] or text.rstrip().endswith("*concluído*")):
        return "✅"
    return KIND_ICON.get(kind, "▫️")


def clip(text, limit=BLOCK_TEXT_LIMIT):
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def render_blocks(events, by_id, states, inicio, fim, pedidos=None):
    """Mensagens do Slack: 1 de cabeçalho + 1 por pessoa (barra colorida), divididas a cada 20 tarefas."""
    fmt = "%d/%m %H:%M"
    periodo = f"{inicio.strftime(fmt)} → {fim.strftime(fmt)}"
    msgs = [{
        "text": f"Daily Squad Dados — {periodo}",
        "blocks": [
            {"type": "header", "text": {"type": "plain_text", "text": f"📋 Daily Squad Dados — {periodo}"}},
            {"type": "context", "elements": [{"type": "mrkdwn", "text":
                "Movimentos no Plane (projeto DAD) e PRs no GitHub  ·  "
                "🟢 concluído  🟡 teste  🔵 desenvolvimento  🟣 análise  🔴 bloqueado  ⚪ backlog/a fazer"}]},
        ],
    }]
    if pedidos is None:
        msgs[0]["blocks"].append({"type": "context", "elements": [{"type": "mrkdwn", "text":
            "⚠️ Hoje os pedidos e perguntas dos comentários não puderam ser identificados (Claude indisponível)."}]})
    def person_header(title):
        # Bloco de título no topo: o nome sai grande, e o "text" da mensagem passa a ser só o
        # texto da notificação (sem blocks no topo, o Slack exibe o "text" acima da barra e o
        # resumo aparecia duas vezes).
        return [{"type": "header", "text": {"type": "plain_text", "text": f"👤 {title}"}}]

    for name, items in build_people(events, by_id):
        color = MEMBER_COLOR.get(name, "#999999")
        if not items:
            msgs.append({"text": f"{name}: sem movimentação", "blocks": person_header(name),
                         "attachments": [{"color": color, "blocks": [
                {"type": "section", "text": {"type": "mrkdwn", "text": "_sem movimentação no Plane no período_"}},
            ]}]})
            continue
        chunks = [items[i:i + ITEMS_PER_MESSAGE] for i in range(0, len(items), ITEMS_PER_MESSAGE)]
        for n, chunk in enumerate(chunks):
            title = name if n == 0 else f"{name} (continuação)"
            blocks = []
            if n == 0:
                blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": summary(items)}})
                reqs = request_lines((pedidos or {}).get(name, []))
                if reqs:
                    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": clip("\n".join(reqs))}]})
            blocks.append({"type": "divider"})
            for item, evs in chunk:
                key = item_key(item)
                status = states.get(item["state"], ("?",))[0]
                emoji = STATE_EMOJI.get(status, "▫️")
                blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": clip(
                    f"{emoji} *<{BROWSE}/{key}/|{key}>*  {esc(snippet(item['name'], 110))}  _{status}_")}})
                lines = [f"{event_icon(k, t)} {ts.astimezone(BRT).strftime('%d/%m %H:%M')}  {t}" for ts, t, k, _ in evs]
                blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": clip("\n".join(lines))}]})
            msgs.append({"text": f"{title}: {summary(items)}", "blocks": person_header(title),
                         "attachments": [{"color": color, "blocks": blocks}]})
    return msgs


# ── Envio ─────────────────────────────────────────────────────────────────────
def send_slack(cfg, msgs):
    """Envia cada mensagem em ordem (webhook ou bot)."""
    for m in msgs:
        payload = dict(m, unfurl_links=False, unfurl_media=False)
        if cfg.get("slack_webhook_url"):
            req = urllib.request.Request(cfg["slack_webhook_url"], data=json.dumps(payload).encode(),
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                r.read()
        elif cfg.get("slack_bot_token") and cfg.get("slack_channel"):
            payload["channel"] = cfg["slack_channel"]
            req = urllib.request.Request("https://slack.com/api/chat.postMessage",
                                         data=json.dumps(payload).encode(), headers={
                                             "Content-Type": "application/json; charset=utf-8",
                                             "Authorization": f"Bearer {cfg['slack_bot_token']}"})
            with urllib.request.urlopen(req, timeout=30) as r:
                resp = json.load(r)
            if not resp.get("ok"):
                raise RuntimeError(f"Slack recusou: {resp.get('error')} {resp.get('response_metadata', '')}")
        else:
            raise RuntimeError("Slack não configurado: defina slack_webhook_url ou slack_bot_token + slack_channel "
                               f"na seção plane_daily de {CONFIG_PATH}")
        time.sleep(1.1)  # ordem garantida e longe do limite de 1 msg/s por canal


def load_cfg():
    if CONFIG_PATH.exists():
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8")).get("plane_daily", {})
    return {}


def main():
    ap = argparse.ArgumentParser(description="Daily do Squad Dados (Plane → Slack)")
    ap.add_argument("--enviar", action="store_true", help="envia ao Slack (sem isso só imprime)")
    ap.add_argument("--fim", help='fim da janela, ex.: "2026-12-07 11:30" (horário de Brasília)')
    ap.add_argument("--saida", help="grava a mensagem também neste arquivo")
    args = ap.parse_args()

    fim = dt.datetime.strptime(args.fim, "%Y-%m-%d %H:%M").replace(tzinfo=BRT) if args.fim else None
    inicio, fim = window(fim)

    def log(msg):
        print(f"[{dt.datetime.now(BRT).strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)

    log(f"janela {inicio.isoformat()} → {fim.isoformat()}")
    plane = Plane(TOKEN_PATH.read_text(encoding="utf-8").strip())
    events, by_id, states, comentarios = collect(plane, inicio, fim, log)
    pedidos = find_requests(comentarios, log)
    text = render(events, by_id, states, inicio, fim, pedidos)
    msgs = render_blocks(events, by_id, states, inicio, fim, pedidos)
    log(f"{plane.calls} chamadas ao Plane")

    if args.saida:
        Path(args.saida).write_text(text, encoding="utf-8")
        Path(args.saida).with_suffix(".json").write_text(json.dumps(msgs, ensure_ascii=False, indent=1), encoding="utf-8")
    if args.enviar:
        send_slack(load_cfg(), msgs)
        log(f"enviado ao Slack ({len(msgs)} mensagens)")
    else:
        print(text)


if __name__ == "__main__":
    main()

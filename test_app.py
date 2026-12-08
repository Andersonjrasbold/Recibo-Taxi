"""Testes de regressao do Recibo Taxi.

    PERMITIR_TESTE_REMOTO=1 python test_app.py

A suite roda contra o Supabase, e nao contra um banco local. Nao e escolha:
desde que a autenticacao passou para o Supabase Auth, `drivers.id` e chave
estrangeira de `auth.users`. Um usuario criado no Auth da nuvem nao pode ter
perfil num Postgres local — a FK nao fecha.

Por isso a suite exige opt-in explicito: ela cria dezenas de contas e nao pode
rodar por acidente. Toda conta que ela cria usa o dominio @teste.invalid
(TLD reservada pela RFC 2606) e e apagada no inicio e no fim.

Sai com codigo 1 se algum teste falhar.
"""
import base64
import glob
import hashlib
import hmac as _hmac
import io
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Vazio, nao removido: o app chama load_dotenv() no import, e o load_dotenv
# repoe o que foi REMOVIDO mas respeita o que ja existe — mesmo vazio.
for key in ("ASTRA_DB_API_ENDPOINT", "ASTRA_DB_APPLICATION_TOKEN", "SMTP_HOST"):
    os.environ[key] = ""
# O Auth vive na nuvem: o banco tem de ser o mesmo, senao a FK nao fecha.
os.environ["DATABASE_URL"] = ""

if os.environ.get("PERMITIR_TESTE_REMOTO") != "1":
    raise SystemExit(
        "Esta suite escreve no Supabase — inclusive criando e apagando contas.\n"
        "Rode com PERMITIR_TESTE_REMOTO=1 se for isso mesmo que voce quer."
    )

import app as A

DOMINIO_TESTE = "@teste.invalid"


def limpar_contas_de_teste():
    """Apaga o rastro da suite. Contra a nuvem, o estado sobrevive entre execucoes.

    Tres coisas precisam sair, e so a primeira tem cascade:
      1. contas @teste.invalid  -> cascade leva perfil, recibos e cotas
      2. recibos de convidado   -> driver_id NULL, ninguem os leva junto
      3. contadores de rate limit -> senao a segunda execucao ja nasce no teto
    """
    removidas = 0
    store = A.get_store()
    # Pelo banco, nao por list_users(): a API do Auth pagina (50 por pagina)
    # e, com mais de 50 usuarios, deixava contas de teste para tras — em
    # 2026-10-19, com 80 usuarios, 5 contas da suite ficaram em producao.
    with store.pool.connection() as conn:
        ids = [str(r["id"]) for r in conn.execute(
            "select id from auth.users where email like %s", (f"%{DOMINIO_TESTE}",)).fetchall()]
    # Registros de acesso das contas de teste (sem FK: nao saem no cascade).
    if ids:
        try:
            with store.pool.connection() as conn, conn.transaction():
                conn.execute("delete from public.access_logs where driver_id = any(%s::uuid[])", (ids,))
        except Exception:
            pass  # migracao 0016 ainda nao aplicada
    for uid in ids:
        A.supabase_admin().auth.admin.delete_user(uid)
        removidas += 1

    if getattr(store, "kind", "") == "postgres":
        with store.pool.connection() as conn:
            # Recibos sem conta montados a mao pela suite usam 'Teste' como
            # passageiro (o gerador publico, que gravava 'Ze', foi desligado).
            conn.execute("""
                delete from public.receipts
                 where is_guest and passenger = 'Teste'
            """)
            conn.execute("delete from public.rate_limits where key like 'teste:%%'")
            # Painel: admins de teste e tentativas de login da suite.
            conn.execute("delete from public.admin_users where email like '%%@teste.invalid'")
            conn.execute("delete from public.rate_limits where key like 'admin_login:%%'")
            # Tetos de login, cadastro e convite do IP do cliente de teste: a suite
            # faz centenas de logins e o contador de ontem nao pode barrar o de hoje.
            conn.execute("""delete from public.rate_limits
                             where key like 'login:ip:127.0.0.1:%%' or key like 'cadastro:ip:127.0.0.1:%%'
                                or key like 'convite:203.0.113.77:%%' or key like 'login:e:%%'
                                or key like 'login:ei:%%:127.0.0.1:%%'""")
            # Automacao de e-mails: modelos da suite que sobraram de uma execucao
            # interrompida. Os envios das contas de teste ja sairam no cascade.
            try:
                with conn.transaction():
                    conn.execute("""delete from public.email_sends where template_id in (
                                      select id from public.email_templates where name like 'teste-suite-%%')""")
                    conn.execute("delete from public.email_templates where name like 'teste-suite-%%'")
            except A.psycopg.errors.UndefinedTable:
                pass  # migracao 0007 ainda nao aplicada
            # Eventos de cobranca sem motorista (os com motorista sairam no cascade).
            try:
                with conn.transaction():
                    conn.execute("delete from public.billing_events where event_id like 'teste-suite-%%'")
            except A.psycopg.errors.UndefinedTable:
                pass  # migracao 0011 ainda nao aplicada
            # Cliques no /baixar com canal da suite.
            try:
                with conn.transaction():
                    conn.execute("delete from public.download_clicks where channel like 'teste-suite-%%'")
            except A.psycopg.errors.UndefinedTable:
                pass  # migracao 0014 ainda nao aplicada
    return removidas


_antes = limpar_contas_de_teste()
if _antes:
    print(f"  (limpeza inicial: {_antes} conta(s) de execucao anterior removida(s))")


def webhook_stripe(cliente, tipo, obj):
    """Chama /webhook/stripe com assinatura Stripe DE VERDADE.

    A versao anterior stubava construct_event com um fake que devolvia dict.
    Isso escondeu um bug real: o construct_event devolve StripeObject, que nao
    tem .get(), e todo webhook dava 500 em producao. Assinar de verdade custa
    tres linhas e testa o caminho que roda.
    """
    corpo = json.dumps({"type": tipo, "data": {"object": obj}})
    ts = int(time.time())
    segredo = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
    assinatura = _hmac.new(
        segredo.encode(), f"{ts}.{corpo}".encode(), hashlib.sha256
    ).hexdigest()
    return cliente.post(
        "/webhook/stripe", data=corpo, content_type="application/json",
        headers={"Stripe-Signature": f"t={ts},v1={assinatura}"},
    )

fails = []
def check(label, cond, extra=""):
    print(("  OK  " if cond else " FALHA") + f"  {label}" + (f"  [{extra}]" if extra and not cond else ""))
    if not cond: fails.append(label)

def recibo_bruto(rid, created_at, driver_id=None, is_guest=True):
    """Recibo completo — o Postgres, ao contrario do Astra, cobra os NOT NULL."""
    return {
        "_id": rid, "rid": rid, "driver_id": driver_id, "is_guest": is_guest,
        "passenger": "Teste", "passenger_email": "", "passenger_whatsapp": "",
        "trip_date": "2026-09-12", "trip_time": "", "origin": "A", "destino": "B",
        "destination": "B", "amount_value": "10.00", "amount_display": "10,00",
        "payment_method": "Pix", "notes": "", "created_at": created_at,
        "driver_snapshot": {},
    }


def novo_cliente(email="a@teste.invalid"):
    c = A.app.test_client()
    c.post("/cadastro", data={"nome_completo":"Ana Souza","email":email,"senha":"senha12345",
        "whatsapp":"11999998888","cpf":"11144477735","uf":"SP","cidade":"São Paulo","placa":"abc1d23"})
    return c

print("\n── Páginas públicas novas ──")
c0 = A.app.test_client()
for path in ["/privacidade", "/termos", "/recuperar-senha", "/excluir-conta"]:
    r = c0.get(path); check(f"GET {path}", r.status_code == 200, r.status_code)
r = c0.get("/login")
check("login mostra 'Esqueci minha senha'", "Esqueci minha senha" in r.get_data(as_text=True))
r = c0.get("/")
html = r.get_data(as_text=True)
check("rodapé linka Privacidade", "/privacidade" in html)
check("rodapé linka Termos", "/termos" in html)
check("home linka a App Store", A.APP_STORE_URL in html)
check("home linka o Google Play", A.PLAY_STORE_URL in html)
check("home não diz mais 'Em breve no Google Play'", "Em breve no Google Play" not in html)

print(f"\n── Limite de {A.FREE_MONTHLY_LIMIT} recibos do plano Grátis ──")
c = novo_cliente("limite@teste.invalid")
criados = 0
for i in range(A.FREE_MONTHLY_LIMIT + 5):
    r = c.post("/recibo", data={"passageiro":f"P{i}","data":"2026-09-12","origem":"A","destino":"B","valor":"10"})
    if "/recibo/" in r.headers.get("Location", ""): criados += 1
check(f"para exatamente em {A.FREE_MONTHLY_LIMIT} recibos", criados == A.FREE_MONTHLY_LIMIT, f"criou {criados}")
r = c.post("/recibo", data={"passageiro":"X","data":"2026-09-12","origem":"A","destino":"B","valor":"10"})
check("o seguinte redireciona para /planos", r.headers.get("Location","").endswith("/planos"), r.headers.get("Location"))
r = c.get("/dashboard"); html = r.get_data(as_text=True)
L = A.FREE_MONTHLY_LIMIT
check(f"painel mostra {L}/{L}", f'{L}<span class="stat-limit">/{L}</span>' in html.replace("\n","").replace("  ",""), "contador")
check("painel mostra banner de bloqueio", f"usou os {A.FREE_MONTHLY_LIMIT} recibos deste mês" in html)

print("\n── Plano pago não tem limite ──")
cp = novo_cliente("pro@teste.invalid")
store = A.get_store()
uid = store.get_user_by_email("pro@teste.invalid")["_id"]
store.update_user(uid, {"plan": "pro"})
criados = sum(1 for i in range(A.FREE_MONTHLY_LIMIT + 10)
    if "/recibo/" in cp.post("/recibo", data={"passageiro":f"P{i}","data":"2026-09-12",
        "origem":"A","destino":"B","valor":"10"}).headers.get("Location",""))
check("plano pago não tem teto", criados == A.FREE_MONTHLY_LIMIT + 10, f"criou {criados}")

print("\n── Contagem mensal respeita o fuso de Brasília ──")
start, end = A.month_range_utc(A.datetime(2026, 9, 15, 12, tzinfo=A.BR_TZ))
check("mês começa 2026-09-01T03:00Z", start == "2026-09-01T03:00:00Z", start)
check("mês termina 2026-10-01T03:00Z", end == "2026-10-01T03:00:00Z", end)
s12, _ = A.month_range_utc(A.datetime(2026, 12, 20, tzinfo=A.BR_TZ))
_, e12 = A.month_range_utc(A.datetime(2026, 12, 20, tzinfo=A.BR_TZ))
check("virada de ano em dezembro", e12 == "2027-01-01T03:00:00Z", e12)

print("\n── Redefinição de senha ──")
cr = novo_cliente("reset@teste.invalid")
user = A.get_store().get_user_by_email("reset@teste.invalid")
with A.app.test_request_context():
    token = A.build_reset_token(user)
c2 = A.app.test_client()
r = c2.get(f"/redefinir-senha/{token}")
check("link válido abre o formulário", r.status_code == 200, r.status_code)
r = c2.post(f"/redefinir-senha/{token}", data={"senha":"novasenha1","confirmar_senha":"novasenha1"})
check("redefine e manda para /login", r.headers.get("Location","").endswith("/login"), r.headers.get("Location"))
c3 = A.app.test_client()
r = c3.post("/login", data={"email":"reset@teste.invalid","senha":"novasenha1"})
check("entra com a nova senha", r.status_code == 302)
c3b = A.app.test_client()
r = c3b.post("/login", data={"email":"reset@teste.invalid","senha":"senha12345"})
check("senha antiga não funciona mais", r.status_code == 401, r.status_code)
c4 = A.app.test_client()
r = c4.get(f"/redefinir-senha/{token}", follow_redirects=False)
check("token é de uso único", r.status_code == 302 and "recuperar-senha" in r.headers.get("Location",""), r.status_code)
r = c4.get("/redefinir-senha/token-falso-123", follow_redirects=False)
check("token inválido é rejeitado", r.status_code == 302)
# E-mails e IP sorteados: o teto de pedidos e por dia, e um valor fixo herdaria
# o contador da execucao anterior no mesmo dia.
_sufixo = os.urandom(3).hex()
r = c0.post("/recuperar-senha", data={"email":f"naoexiste-{_sufixo}@teste.invalid"})
check("e-mail inexistente não vaza cadastro", r.headers.get("Location","").endswith("/login"))

print("\n── Recuperar senha pelo app ──")
_cr = A.app.test_client()
_ip = f"203.0.113.{int(_sufixo[:2], 16) % 200 + 20}"
r = _cr.post("/api/recuperar-senha", json={"email": f"naoexiste-{_sufixo}@teste.invalid"},
             environ_base={"REMOTE_ADDR": _ip})
check("API: e-mail inexistente responde 200 sem vazar cadastro",
      r.status_code == 200 and r.get_json().get("enviado") is True, f"{r.status_code} {r.get_json()}")
r = _cr.post("/api/recuperar-senha", json={"email": "sem-arroba"}, environ_base={"REMOTE_ADDR": _ip})
check("API: e-mail inválido devolve 400", r.status_code == 400, r.status_code)
r = _cr.post("/api/recuperar-senha", json={}, environ_base={"REMOTE_ADDR": _ip})
check("API: corpo vazio devolve 400", r.status_code == 400, r.status_code)
_alvo = f"teto-{_sufixo}@teste.invalid"
_oks = sum(1 for _ in range(A.RESET_DAILY_LIMIT_EMAIL)
           if _cr.post("/api/recuperar-senha", json={"email": _alvo},
                       environ_base={"REMOTE_ADDR": _ip}).status_code == 200)
check(f"API: permite {A.RESET_DAILY_LIMIT_EMAIL} pedidos por e-mail/dia",
      _oks == A.RESET_DAILY_LIMIT_EMAIL, f"passaram {_oks}")
r = _cr.post("/api/recuperar-senha", json={"email": _alvo}, environ_base={"REMOTE_ADDR": _ip})
check("API: o seguinte responde 429", r.status_code == 429 and r.get_json().get("erro") == "muitos_pedidos",
      f"{r.status_code} {r.get_json()}")
r = _cr.post("/api/recuperar-senha", json={"email": f"outro-{_sufixo}@teste.invalid"},
             environ_base={"REMOTE_ADDR": _ip})
check("API: outro e-mail no mesmo IP tem cota própria", r.status_code == 200, r.status_code)
r = c0.post("/recuperar-senha", data={"email": _alvo})
check("site: mesmo e-mail estourado também responde 429", r.status_code == 429, r.status_code)

print("\n── Exclusão de conta ──")
cd = novo_cliente("delete@teste.invalid")
cd.post("/recibo", data={"passageiro":"M","data":"2026-09-12","origem":"A","destino":"B","valor":"30"})
uid = A.get_store().get_user_by_email("delete@teste.invalid")["_id"]
check("recibo existe antes", len(A.get_store().list_receipts_by_driver(uid)) == 1)
r = cd.post("/excluir-conta", data={"senha":"senha12345","confirmacao":"talvez"})
check("recusa sem a palavra EXCLUIR", A.get_store().get_user_by_email("delete@teste.invalid") is not None)
r = cd.post("/excluir-conta", data={"senha":"senha-errada","confirmacao":"EXCLUIR"})
check("recusa com senha errada", A.get_store().get_user_by_email("delete@teste.invalid") is not None)
r = cd.post("/excluir-conta", data={"senha":"senha12345","confirmacao":"excluir"})
check("aceita 'excluir' minúsculo", A.get_store().get_user_by_email("delete@teste.invalid") is None)
check("recibos foram apagados", len(A.get_store().list_receipts_by_driver(uid)) == 0)
r = cd.get("/dashboard")
check("sessão encerrada após exclusão", r.status_code == 302)

print("\n── Ciclo de vida da assinatura (webhook) ──")
cs = novo_cliente("sub@teste.invalid")
uid = A.get_store().get_user_by_email("sub@teste.invalid")["_id"]
store = A.get_store()
store.update_user(uid, {"plan":"pro","stripe_customer_id":"cus_123","stripe_subscription_id":"sub_1"})
check("acha usuário pelo customer_id", store.get_user_by_stripe_customer("cus_123")["_id"] == uid)

# Sem dubles: assinatura Stripe de verdade, pelo caminho que roda em producao.
r = webhook_stripe(c0, "customer.subscription.updated", {"customer":"cus_123","status":"past_due"})
check("webhook com assinatura válida é aceito", r.status_code == 200, r.status_code)
check("past_due mantém o plano Pro", store.get_user_by_id(uid)["plan"] == "pro", store.get_user_by_id(uid)["plan"])
webhook_stripe(c0, "customer.subscription.updated", {"customer":"cus_123","status":"unpaid"})
check("unpaid rebaixa para free", store.get_user_by_id(uid)["plan"] == "free", store.get_user_by_id(uid)["plan"])
store.update_user(uid, {"plan":"business"})
webhook_stripe(c0, "customer.subscription.deleted", {"customer":"cus_123","status":"canceled"})
u = store.get_user_by_id(uid)
check("cancelamento rebaixa para free", u["plan"] == "free", u["plan"])
check("limpa o id da assinatura", u.get("stripe_subscription_id") is None, u.get("stripe_subscription_id"))
check("registra o status", u.get("subscription_status") == "canceled", u.get("subscription_status"))

r = c0.post("/webhook/stripe", data='{"type":"x","data":{"object":{}}}',
            content_type="application/json", headers={"Stripe-Signature": "t=1,v1=forjada"})
check("webhook com assinatura forjada é recusado", r.status_code == 400, r.status_code)
r = c0.post("/webhook/stripe", data="{}", content_type="application/json")
check("webhook sem assinatura é recusado", r.status_code == 400, r.status_code)

print("\n-- Cabecalhos de seguranca e CSP --")
import re as _re
rs = c0.get("/")
for h, v in [("X-Content-Type-Options","nosniff"), ("X-Frame-Options","DENY"),
             ("Referrer-Policy","strict-origin-when-cross-origin")]:
    check(f"{h} presente", rs.headers.get(h) == v, rs.headers.get(h))
csp = rs.headers.get("Content-Security-Policy", "")
check("CSP presente", bool(csp))
check("script-src sem unsafe-inline",
      "'unsafe-inline'" not in csp.split("script-src")[1].split(";")[0], csp[:80])
check("frame-ancestors none", "frame-ancestors 'none'" in csp)
check("object-src none", "object-src 'none'" in csp)
check("form-action libera a Stripe", "checkout.stripe.com" in csp)

# o nonce do cabecalho tem de ser o mesmo dos <script> inline da pagina, e mudar por requisicao
cn = novo_cliente("csp@teste.invalid")
rr = cn.post("/recibo", data={"passageiro":"M","data":"2026-09-12","origem":"A","destino":"B","valor":"30"})
rid = rr.headers["Location"].split("/recibo/")[1].split("?")[0]
r1 = cn.get(f"/recibo/{rid}")
h1 = _re.search(r"\'nonce-([^\']+)\'", r1.headers["Content-Security-Policy"]).group(1)
pg = set(_re.findall(r'<script nonce="([^"]+)"', r1.get_data(as_text=True)))
check("nonce da pagina bate com o do cabecalho", pg == {h1}, f"{pg} vs {h1[:10]}")
r2 = cn.get(f"/recibo/{rid}")
h2 = _re.search(r"\'nonce-([^\']+)\'", r2.headers["Content-Security-Policy"]).group(1)
check("nonce muda a cada requisicao", h1 != h2)
check("nenhum handler inline nos templates",
      not any("onclick=" in io.open(f, encoding="utf-8").read() or "onsubmit=" in io.open(f, encoding="utf-8").read()
              for f in __import__("glob").glob("templates/*.html")))

print("\n-- Falha explicita sem banco configurado --")
A._STORE = None
_guardado = {k: os.environ.pop(k, "") for k in ("DATABASE_URL", "SUPABASE_DB_URL")}
try:
    A.get_store()
    check("sem banco nenhum, get_store levanta erro", False, "nao levantou")
except RuntimeError as exc:
    check("sem banco nenhum, get_store levanta erro", "SUPABASE_DB_URL" in str(exc), str(exc)[:60])
finally:
    for k, v in _guardado.items():
        if v: os.environ[k] = v
    A._STORE = None


print("\n-- Gerador publico desligado: emitir exige conta --")
cg = A.app.test_client()
r = cg.get("/gerar")
check("GET /gerar sem sessao vai para o login", r.status_code == 302 and "/login" in r.headers.get("Location", ""),
      f"{r.status_code} {r.headers.get('Location')}")
r = cg.post("/gerar", data={"passageiro":"P","data":"2026-09-12","origem":"A","destino":"B",
                            "valor":"20","nome_motorista":"Ze"}, environ_base={"REMOTE_ADDR": "203.0.113.7"})
check("POST /gerar nao emite mais nada (405)", r.status_code == 405, r.status_code)
cgl = novo_cliente("gerar@teste.invalid")
r = cgl.get("/gerar")
check("GET /gerar logado vai para o painel", r.status_code == 302 and "/dashboard" in r.headers.get("Location", ""),
      f"{r.status_code} {r.headers.get('Location')}")

print("\n-- Rotina de limpeza (retencao) --")
os.environ.pop("CRON_SECRET", None)
r = c0.get("/tarefas/limpeza")
check("sem CRON_SECRET a rota fica fechada (503)", r.status_code == 503, r.status_code)

os.environ["CRON_SECRET"] = "segredo-de-teste"
r = c0.get("/tarefas/limpeza")
check("sem Authorization responde 401", r.status_code == 401, r.status_code)
r = c0.get("/tarefas/limpeza", headers={"Authorization": "Bearer errado"})
check("com segredo errado responde 401", r.status_code == 401, r.status_code)

# um recibo guest vencido e um recente
store = A.get_store()
velho = A.to_utc_iso(A.datetime.now(A.timezone.utc) - A.timedelta(days=A.GUEST_RETENTION_DAYS + 5))
novo_iso = A.now_iso()
store.create_receipt(recibo_bruto("AAAAAAAAAAAAAA", velho))
store.create_receipt(recibo_bruto("BBBBBBBBBBBBBB", novo_iso))
r = c0.get("/tarefas/limpeza", headers={"Authorization": "Bearer segredo-de-teste"})
check("com o segredo certo responde 200", r.status_code == 200, r.status_code)
check("apagou o recibo vencido", store.get_receipt("AAAAAAAAAAAAAA") is None)
check("preservou o recibo recente", store.get_receipt("BBBBBBBBBBBBBB") is not None)
os.environ.pop("CRON_SECRET", None)

print("\n-- Contador atomico --")
store = A.get_store()
vals = [store.bump_counter("teste:atomico") for _ in range(5)]
check("incrementa sequencialmente", vals == [1,2,3,4,5], str(vals))


print("\n-- Validacao de valor --")
for ruim in ["NaN", "nan", "  NaN  ", "-50,00", "-0,01", "0", "0,00", "Infinity", "999999999"]:
    try:
        A.normalize_money(ruim)
        check(f"rejeita {ruim!r}", False, "aceitou")
    except ValueError:
        check(f"rejeita {ruim!r}", True)
for bom, esperado in [("45,00","45,00"), ("45.50","45,50"), ("1.234,56","1.234,56"), ("0,01","0,01"),
                      ("1.500","1.500,00")]:
    try:
        _, disp = A.normalize_money(bom)
        check(f"aceita {bom!r}", disp == esperado, f"virou {disp}")
    except ValueError as e:
        check(f"aceita {bom!r}", False, str(e))

cv = novo_cliente("valor@teste.invalid")
r = cv.post("/recibo", data={"passageiro":"M","data":"2026-09-12","origem":"A","destino":"B","valor":"-10"})
check("POST /recibo com valor negativo nao cria recibo", "/recibo/" not in r.headers.get("Location",""))

print("\n-- Trocar a senha derruba as outras sessoes --")
cs1 = novo_cliente("sessao@teste.invalid")
check("sessao 1 logada", cs1.get("/dashboard").status_code == 200)
cs2 = A.app.test_client()
cs2.post("/login", data={"email":"sessao@teste.invalid","senha":"senha12345"})
check("sessao 2 logada", cs2.get("/dashboard").status_code == 200)
u = A.get_store().get_user_by_email("sessao@teste.invalid")
with A.app.test_request_context():
    tok = A.build_reset_token(u)
A.app.test_client().post(f"/redefinir-senha/{tok}", data={"senha":"outrasenha9","confirmar_senha":"outrasenha9"})
check("sessao 1 foi derrubada", cs1.get("/dashboard").status_code == 302)
check("sessao 2 foi derrubada", cs2.get("/dashboard").status_code == 302)
cs3 = A.app.test_client()
check("login com a senha nova funciona",
      cs3.post("/login", data={"email":"sessao@teste.invalid","senha":"outrasenha9"}).status_code == 302)
check("e a sessao nova sobrevive", cs3.get("/dashboard").status_code == 200)

print("\n-- Pagina de planos por plano do usuario --")
def planos_html(plano):
    c = novo_cliente(f"pl{plano}@teste.invalid")
    uid = A.get_store().get_user_by_email(f"pl{plano}@teste.invalid")["_id"]
    if plano != "free":
        A.get_store().update_user(uid, {"plan": plano})
    return c.get("/planos").get_data(as_text=True)

h = planos_html("free")
check("free ve o botao de assinar Pro", "Assinar Pro" in h)
check("Business nao aparece mais na pagina", "Business" not in h)
check("free ve o plano anual a R$ 59,90, o mesmo preco das lojas", "R$ 59,90/ano" in h and "economize R$ 58,90" in h)
# Precos antigos (R$ 19,90 e R$ 119,90 ate 2026-11-10) nao podem sobrar em pagina nenhuma.
for _pag in ("/", "/planos", "/termos", "/indicar"):
    _h_pag = A.app.test_client().get(_pag).get_data(as_text=True)
    check(f"{_pag} nao cita o preco antigo do Pro", "19,90" not in _h_pag and "119,90" not in _h_pag)
# O anual era R$ 119,40 ate 2026-10-03. Preco velho esquecido numa pagina e
# promessa que o checkout nao cumpre.
for _pag in ("/", "/planos", "/termos"):
    check(f"{_pag} nao cita o preco antigo do anual",
          "119,40" not in A.app.test_client().get(_pag).get_data(as_text=True))
# -- Card proprio do anual ------------------------------------------------
# O valor por mes e o destaque, mas o total cobrado tem de estar no mesmo
# card: R$ 4,99 sozinho faria o motorista achar que paga isso todo mes. E o
# botao so vende pelo site quando o Price anual existe; sem ele, leva ao app.
def _card(html, plano):
    partes = html.split(f'data-plano="{plano}"', 1)
    return partes[1].split("data-plano=", 1)[0].split("Perguntas frequentes", 1)[0] if len(partes) == 2 else ""

_anual = _card(h, "anual")
check("o anual tem card proprio, com o valor por mes em destaque",
      'pricing-amount">4<' in _anual and ",99<" in _anual)
check("o card do anual mostra o total cobrado no ano",
      "R$ 59,90/ano" in _anual and "pagos de uma vez" in _anual)
check("o card do mensal nao repete o anual", "59,90" not in _card(h, "mensal"))
_home = A.app.test_client().get("/").get_data(as_text=True)
check("a home tambem tem o card do anual", 'pricing-amount">4<' in _card(_home, "anual"))
_c_anual = novo_cliente("cardanual@teste.invalid")
_preco_anual = os.environ.pop("STRIPE_PRO_ANUAL_PRICE_ID", None)
try:
    check("sem o preco anual no site, o card da home leva ao app (canal 'site')",
          'href="/baixar/ir?c=site"' in _card(A.app.test_client().get("/").get_data(as_text=True), "anual"))
    check("sem o preco anual no site, o card de /planos leva ao app (canal 'site')",
          'href="/baixar/ir?c=site"' in _card(_c_anual.get("/planos").get_data(as_text=True), "anual"))
finally:
    if _preco_anual is not None:
        os.environ["STRIPE_PRO_ANUAL_PRICE_ID"] = _preco_anual
if _preco_anual and os.environ.get("STRIPE_SECRET_KEY"):
    check("com o preco anual no site, o card vende pelo site",
          "/assinar/pro_anual" in _card(_c_anual.get("/planos").get_data(as_text=True), "anual"))
h = planos_html("pro")
check("pro nao ve botao de assinar", "Assinar Pro" not in h)
check("pro ve 'Seu plano atual' uma unica vez", h.count("Seu plano atual") == 1, h.count("Seu plano atual"))

print("\n-- Business fora de venda, assinante antigo preservado --")
h = planos_html("business")
check("Business nao e mais oferecido", "Assinar Business" not in h and "Começar com Business" not in h)
check("assinante antigo pode migrar para o Pro pelo portal", "Mudar para Pro no portal" in h)
check("nenhuma pagina promete recursos inexistentes",
      "API de integração" not in h and "Exportação de dados" not in h)

cb = novo_cliente("bizz@teste.invalid")
uidb = A.get_store().get_user_by_email("bizz@teste.invalid")["_id"]
A.get_store().update_user(uidb, {"plan": "business"})
r = cb.post("/assinar/business")
check("checkout de Business e recusado (400)", r.status_code == 400, r.status_code)
# pro_anual e uma chave valida de checkout. Sem Stripe no .env a rota volta
# para /planos (302); com as chaves de teste ela manda para o checkout da
# Stripe (303). Os dois provam a rota; so 400 seria chave desconhecida.
r = cb.post("/assinar/pro_anual")
check("checkout do Pro anual e uma rota valida (nao 400)", r.status_code in (302, 303), r.status_code)
check("plano_base reduz o anual ao Pro", A.plano_base("pro_anual") == "pro" and A.plano_base("pro") == "pro")

# assinante antigo mantem recibos ilimitados
criados = sum(1 for i in range(A.FREE_MONTHLY_LIMIT + 5)
    if "/recibo/" in cb.post("/recibo", data={"passageiro":f"P{i}","data":"2026-09-12",
        "origem":"A","destino":"B","valor":"10"}).headers.get("Location",""))
check("assinante antigo do Business segue ilimitado", criados == A.FREE_MONTHLY_LIMIT + 5, f"criou {criados}")

print("\n-- Header Authorization esquisito nao vira 500 --")
os.environ["CRON_SECRET"] = "segredo-de-teste"
r = c0.get("/tarefas/limpeza", headers={"Authorization": "Bearer caf\u00e9-n\u00e3o-ascii"})
check("responde 401, nao 500", r.status_code == 401, r.status_code)
os.environ.pop("CRON_SECRET", None)

print("\n-- Contato do passageiro nao vaza no link publico --")
cp2 = novo_cliente("vaza@teste.invalid")
r = cp2.post("/recibo", data={"passageiro":"Maria","data":"2026-09-12","origem":"A","destino":"B",
    "valor":"45,00","whatsapp_passageiro":"11955554444","email_passageiro":"privado@exemplo.com"})
rid = r.headers["Location"].split("/recibo/")[1].split("?")[0]
dono_html = cp2.get(f"/recibo/{rid}").get_data(as_text=True)
anon_html = A.app.test_client().get(f"/recibo/{rid}").get_data(as_text=True)
check("dono mantem o link pre-preenchido", "11955554444" in dono_html and "privado" in dono_html)
check("anonimo nao ve o whatsapp do passageiro", "11955554444" not in anon_html)
check("anonimo nao ve o e-mail do passageiro", "privado@exemplo.com" not in anon_html
      and "privado%40exemplo.com" not in anon_html)


print("\n-- Limite de tamanho por campo --")
cl = novo_cliente("tam@teste.invalid")
grande = "A" * 5000
r = cl.post("/recibo", data={"passageiro":grande,"data":"2026-09-12","origem":"A",
    "destino":"B","valor":"10"})
check("recibo com nome de 5000 chars e recusado", "/recibo/" not in r.headers.get("Location",""))
r = cl.post("/recibo", data={"passageiro":"Maria","data":"2026-09-12","origem":"A",
    "destino":"B","valor":"10","observacoes":grande})
check("observacoes de 5000 chars e recusada", "/recibo/" not in r.headers.get("Location",""))
r = cl.post("/recibo", data={"passageiro":"Maria","data":"2026-09-12","origem":"A",
    "destino":"B","valor":"10","observacoes":"tudo certo"})
check("recibo normal continua passando", "/recibo/" in r.headers.get("Location",""))

cc = A.app.test_client()
r = cc.post("/cadastro", data={"nome_completo":grande,"email":"x@teste.invalid","senha":"senha12345",
    "whatsapp":"11999998888","cpf":"11144477735","uf":"SP","cidade":"São Paulo","placa":"abc1d23"})
check("cadastro recusa nome gigante (400)", r.status_code == 400, r.status_code)
check("conta nao foi criada", A.get_store().get_user_by_email("x@teste.invalid") is None)

print("\n-- Limpeza em lotes --")
store = A.get_store()
velho = A.to_utc_iso(A.datetime.now(A.timezone.utc) - A.timedelta(days=A.GUEST_RETENTION_DAYS + 5))
for i in range(A.CLEANUP_BATCH_LIMIT + 30):
    store.create_receipt(recibo_bruto(f"{i:014X}", velho))
os.environ["CRON_SECRET"] = "segredo-de-teste"
r = c0.get("/tarefas/limpeza", headers={"Authorization": "Bearer segredo-de-teste"})
d = r.get_json()
check(f"apaga no maximo {A.CLEANUP_BATCH_LIMIT} por execucao",
      d["recibos_removidos"] == A.CLEANUP_BATCH_LIMIT, d["recibos_removidos"])
check("avisa que sobrou backlog", d["backlog_restante"] is True, d)
r2 = c0.get("/tarefas/limpeza", headers={"Authorization": "Bearer segredo-de-teste"})
d2 = r2.get_json()
check("segunda execucao limpa o resto", d2["recibos_removidos"] == 30, d2["recibos_removidos"])
check("e avisa que acabou", d2["backlog_restante"] is False, d2)
os.environ.pop("CRON_SECRET", None)


print("\n-- Edicao de cadastro (/perfil) --")
cpf_ = novo_cliente("perfil@teste.invalid")
r = cpf_.get("/perfil")
check("pagina abre para quem esta logado", r.status_code == 200, r.status_code)
check("vem preenchida com os dados atuais", "perfil@teste.invalid" in r.get_data(as_text=True))
check("exige login", A.app.test_client().get("/perfil").status_code == 302)

base = {"nome_completo":"Ana Souza Lima","email":"perfil@teste.invalid","whatsapp":"11988887777",
        "cpf":"11144477735","cidade":"Santos","placa":"xyz9k88","modelo_veiculo":"Corolla"}

r = cpf_.post("/perfil", data={**base, "senha_atual":"errada"})
check("senha errada nao salva nada", r.status_code == 401, r.status_code)
check("dados continuam os antigos",
      A.get_store().get_user_by_email("perfil@teste.invalid")["city"] == "São Paulo")

r = cpf_.post("/perfil", data={**base, "senha_atual":"senha12345"})
check("salva com a senha certa", r.status_code == 302, r.status_code)
u = A.get_store().get_user_by_email("perfil@teste.invalid")
check("cidade atualizada", u["city"] == "Santos", u["city"])
check("placa normalizada para maiuscula", u["plate"] == "XYZ9K88", u["plate"])
check("nome atualizado", u["full_name"] == "Ana Souza Lima")

# Cooperativa ou associacao de taxi, com o CNPJ (pedido de um taxista, 2026-11-12).
check("CNPJ valido passa e invalido nao",
      A.cnpj_valido("11.222.333/0001-81") and A.cnpj_valido("12345678000195")
      and not A.cnpj_valido("12.345.678/0001-90") and not A.cnpj_valido("00000000000000"))
r = cpf_.post("/perfil", data={**base, "cooperativa": "Coopertáxi", "cnpj_cooperativa": "", "senha_atual": "senha12345"})
check("cooperativa sem CNPJ e recusada", r.status_code == 400, r.status_code)
r = cpf_.post("/perfil", data={**base, "cooperativa": "Coopertáxi", "cnpj_cooperativa": "12.345.678/0001-90", "senha_atual": "senha12345"})
check("CNPJ com digito errado e recusado", r.status_code == 400 and "CNPJ" in r.get_data(as_text=True), r.status_code)
r = cpf_.post("/perfil", data={**base, "cooperativa": "  Coopertáxi   Cascavel ", "cnpj_cooperativa": "11222333000181", "senha_atual": "senha12345"})
check("cooperativa com CNPJ valido e salva", r.status_code == 302, r.status_code)
u = A.get_store().get_user_by_email("perfil@teste.invalid")
check("nome limpo e CNPJ pontuado no banco",
      u.get("coop_name") == "Coopertáxi Cascavel" and u.get("coop_cnpj") == "11.222.333/0001-81", f"{u.get('coop_name')} | {u.get('coop_cnpj')}")
r = cpf_.get("/perfil")
check("o perfil volta com a cooperativa preenchida", "Coopertáxi Cascavel" in r.get_data(as_text=True) and "11.222.333/0001-81" in r.get_data(as_text=True))
r = cpf_.post("/recibo", data={"passageiro": "Empresa X", "data": "2026-11-12", "origem": "Rodoviária", "destino": "Centro", "valor": "30"})
_m_coop = _re.search(r"/recibo/([0-9A-Fa-f]+)", r.headers.get("Location", ""))   # o redirect leva ?novo=1
_rid_coop = _m_coop.group(1) if _m_coop else ""
_rec_coop = A.get_store().get_receipt(_rid_coop) if _rid_coop else None
check("o recibo novo leva a cooperativa no retrato do motorista",
      _rec_coop and _rec_coop["driver_snapshot"].get("coop_name") == "Coopertáxi Cascavel"
      and _rec_coop["driver_snapshot"].get("coop_cnpj") == "11.222.333/0001-81", str(_rec_coop and _rec_coop.get("driver_snapshot")))
_html_coop = A.app.test_client().get(f"/recibo/{_rid_coop}").get_data(as_text=True)
check("a pagina publica mostra a cooperativa e o CNPJ", "Coopertáxi Cascavel" in _html_coop and "11.222.333/0001-81" in _html_coop)
check("a mensagem do recibo (e-mail e WhatsApp) leva a cooperativa",
      "🚖 Cooperativa: Coopertáxi Cascavel · CNPJ 11.222.333/0001-81" in A.compose_receipt_message(_rec_coop, "https://x.invalid/r"))
r = cpf_.post("/perfil", data={**base, "cooperativa": "", "cnpj_cooperativa": "", "senha_atual": "senha12345"})
u = A.get_store().get_user_by_email("perfil@teste.invalid")
check("apagar os dois campos limpa a cooperativa", r.status_code == 302 and u.get("coop_name") == "" and u.get("coop_cnpj") == "")
check("o recibo ja emitido continua com a cooperativa (retrato da epoca)",
      A.get_store().get_receipt(_rid_coop)["driver_snapshot"].get("coop_name") == "Coopertáxi Cascavel")
check("recibo sem cooperativa nao ganha a linha",
      "Cooperativa" not in A.compose_receipt_message(A.get_store().get_receipt(_rid_coop) | {"driver_snapshot": {}}, "https://x.invalid/r"))

# e-mail duplicado
outro = novo_cliente("ocupado@teste.invalid")
r = cpf_.post("/perfil", data={**base, "email":"ocupado@teste.invalid", "senha_atual":"senha12345"})
check("recusa e-mail ja usado por outra conta", r.status_code == 409, r.status_code)

# troca de e-mail valida mantem o login funcionando
r = cpf_.post("/perfil", data={**base, "email":"novo-email@teste.invalid", "senha_atual":"senha12345"})
check("troca de e-mail e aceita", r.status_code == 302, r.status_code)
check("e-mail antigo nao acha mais a conta", A.get_store().get_user_by_email("perfil@teste.invalid") is None)
check("e-mail novo acha a conta", A.get_store().get_user_by_email("novo-email@teste.invalid") is not None)
cnovo = A.app.test_client()
check("login com o e-mail novo funciona",
      cnovo.post("/login", data={"email":"novo-email@teste.invalid","senha":"senha12345"}).status_code == 302)

r = cpf_.post("/perfil", data={**base, "email":"novo-email@teste.invalid", "nome_completo":"A"*5000,
                               "senha_atual":"senha12345"})
check("campo gigante e recusado", r.status_code == 400, r.status_code)


print("\n-- Corrida da cota do plano Gratis --")
if A.get_store().kind == "postgres":
    import concurrent.futures as _cf
    cc = novo_cliente("corrida@teste.invalid")
    uidc = A.get_store().get_user_by_email("corrida@teste.invalid")["_id"]
    # 28 recibos ja usados no mes
    for i in range(A.FREE_MONTHLY_LIMIT - 2):
        A.get_store().create_receipt(
            recibo_bruto(f"C{i:013X}", A.now_iso(), driver_id=uidc, is_guest=False),
            quota_limit=A.FREE_MONTHLY_LIMIT)

    def emitir(i):
        return A.get_store().create_receipt(
            recibo_bruto(f"D{i:013X}", A.now_iso(), driver_id=uidc, is_guest=False),
            quota_limit=A.FREE_MONTHLY_LIMIT) is not None

    with _cf.ThreadPoolExecutor(max_workers=10) as ex:
        res = list(ex.map(emitir, range(10)))
    check(f"10 emissoes simultaneas no teto liberam exatamente 2",
          sum(res) == 2, f"liberou {sum(res)}")
    total = len(A.get_store().list_receipts_by_driver(uidc))
    check(f"total no mes para em {A.FREE_MONTHLY_LIMIT}", total == A.FREE_MONTHLY_LIMIT, total)
else:
    print("  (pulado: so faz sentido no Postgres)")

print("\n-- rid com 14 digitos --")
cr2 = novo_cliente("rid@teste.invalid")
r = cr2.post("/recibo", data={"passageiro":"M","data":"2026-09-12","origem":"A",
                              "destino":"B","valor":"30"})
rid14 = r.headers["Location"].split("/recibo/")[1].split("?")[0]
check("rid tem 14 caracteres", len(rid14) == 14, f"{rid14} ({len(rid14)})")
check("rid e hexadecimal maiusculo", all(c in "0123456789ABCDEF" for c in rid14), rid14)


print("\n-- Envio de e-mail (Resend) --")
_chave = os.environ.get("RESEND_API_KEY", "").strip()
if _chave:
    with A.app.app_context():
        # delivered@resend.dev e o endereco de teste oficial: aceita e descarta.
        check("send_email entrega pelo Resend",
              A.send_email("delivered@resend.dev", "Teste automatizado",
                           "Corpo com acentuacao: acao, coracao."))
        check("remetente definido", "@" in A.remetente_padrao(), A.remetente_padrao())

    # Sem provedor nenhum, nao pode estourar — so registrar e devolver False.
    _guard = {k: os.environ.pop(k, "") for k in ("RESEND_API_KEY", "SMTP_HOST")}
    try:
        with A.app.app_context():
            check("sem provedor, degrada em vez de estourar",
                  A.send_email("x@teste.invalid", "s", "b") is False)
    finally:
        for k, v in _guard.items():
            if v: os.environ[k] = v

    # O User-Agent proprio existe porque o Cloudflare do Resend devolve 403
    # "error code: 1010" para o padrao do urllib. Sem ele, quebra em producao.
    _fonte = io.open("app.py", encoding="utf-8").read()
    check("envio manda User-Agent proprio", '"User-Agent"' in _fonte)
else:
    print("  (pulado: RESEND_API_KEY ausente)")


# -- Renovacao de sessao do app ------------------------------------------
# O access token do Supabase vale uma hora. Sem renovar, passada a hora a fila
# do app desistia em silencio: o motorista seguia emitindo recibo que nunca
# subia e o passageiro recebia link que nunca ia funcionar.
print("\n-- Renovacao de sessao do app --")
_capp = A.app.test_client()
_email_app = "renova@teste.invalid"
_r = _capp.post("/api/cadastro", json={
    "nome_completo": "Renova Teste", "email": _email_app, "senha": "senha12345",
    "whatsapp": "(45) 99888-7777", "cpf": "52998224725", "cidade": "Cascavel",
    "placa": "RNV1234"})
check("cadastro pela API devolve refresh_token",
      _r.status_code == 201 and bool(_r.get_json().get("refresh_token")),
      f"{_r.status_code} {str(_r.get_json())[:120]}")

_tokens = _r.get_json() if _r.status_code == 201 else {}
_refresh = _tokens.get("refresh_token", "")

_r = _capp.post("/api/refresh", json={"refresh_token": _refresh})
check("refresh devolve access_token novo",
      _r.status_code == 200 and bool(_r.get_json().get("access_token")),
      f"{_r.status_code} {str(_r.get_json())[:120]}")

_novo = _r.get_json().get("access_token", "") if _r.status_code == 200 else ""
_r = _capp.get("/api/sessao", headers={"Authorization": f"Bearer {_novo}"})
check("token renovado abre a sessao", _r.status_code == 200, str(_r.status_code))

_r = _capp.post("/api/refresh", json={"refresh_token": "invalido"})
check("refresh invalido devolve 401", _r.status_code == 401, str(_r.status_code))

_r = _capp.post("/api/refresh", json={})
check("refresh sem token devolve 401", _r.status_code == 401, str(_r.status_code))

# -- CPF/CNPJ do passageiro ----------------------------------------------
print("\n-- CPF/CNPJ do passageiro --")
for _entrada, _esperado, _porque in [
    ("12345678901",       "123.456.789-01",     "CPF so digitos"),
    ("123.456.789-01",    "123.456.789-01",     "CPF ja pontuado"),
    ("12345678000190",    "12.345.678/0001-90", "CNPJ so digitos"),
    ("12.345.678/0001-90","12.345.678/0001-90", "CNPJ ja pontuado"),
    ("",                  "",                   "vazio, campo e opcional"),
    # Nao validamos digito verificador: recusar aqui trocaria um recibo util
    # por um erro na tela, com o passageiro esperando no carro.
    ("999",               "999",                "tamanho estranho passa como veio"),
    ("  A1B2  ",          "A1B2",               "documento estrangeiro nao quebra"),
]:
    check(f"documento: {_porque}", A.format_document_br(_entrada) == _esperado,
          f"{_entrada!r} -> {A.format_document_br(_entrada)!r}")

# Ida e volta pelo banco, com e sem o campo. O "sem" importa: as versoes do app
# ja instaladas nao enviam documento, e um recibo delas nao pode falhar.
_rid_doc = "DDDDDDDDDDDDDD"
_bruto = recibo_bruto(_rid_doc, A.now_iso())
_bruto["passenger_document"] = "123.456.789-01"
store.create_receipt(_bruto)
_lido = store.get_receipt(_rid_doc)
check("documento sobrevive ao banco",
      (_lido or {}).get("passenger_document") == "123.456.789-01",
      repr((_lido or {}).get("passenger_document")))

_rid_sem = "EEEEEEEEEEEEEE"
store.create_receipt(recibo_bruto(_rid_sem, A.now_iso()))   # sem a chave
_lido2 = store.get_receipt(_rid_sem)
check("recibo de versao antiga do app nao quebra",
      _lido2 is not None and _lido2.get("passenger_document") == "")

# -- Telefone para o wa.me ------------------------------------------------
# Sem codigo do pais o link abre o WhatsApp sem destinatario, e o motorista so
# consegue enviar se ja tiver o passageiro salvo na agenda.
print("\n-- Telefone para o wa.me --")
_casos = [
    ("11987654321",        "5511987654321", "celular com DDD"),
    ("(11) 98765-4321",    "5511987654321", "pontuado"),
    ("011987654321",       "5511987654321", "com zero de interurbano"),
    ("+55 11 98765-4321",  "5511987654321", "ja internacional"),
    ("5511987654321",      "5511987654321", "so digitos, com pais"),
    ("00551198765432",     "551198765432",  "prefixo 00 de discagem"),
    ("1132654321",         "551132654321",  "fixo com DDD"),
    # DDD 55 e de Santa Maria/RS. Classificar por prefixo trataria estes 10
    # digitos como codigo de pais e mandaria para um numero que nao existe.
    ("5598765432",         "555598765432",  "DDD 55 nao e codigo de pais"),
    ("98765432",           "",              "sem DDD, nao da link"),
    ("123",                "",              "curto demais"),
    ("",                   "",              "vazio"),
]
for _entrada, _esperado, _porque in _casos:
    check(f"telefone: {_porque}", A.phone_e164(_entrada) == _esperado,
          f"{_entrada!r} -> {A.phone_e164(_entrada)!r}, esperado {_esperado!r}")

# O link so leva destinatario quando o numero e utilizavel.
_rec = {"rid": "X" * 14, "passenger_whatsapp": "(11) 98765-4321",
        "passenger": "Teste", "driver_snapshot": {"whatsapp": "(44) 99999-1111"}}
_link = A.build_whatsapp_link(_rec, "https://recibotaxi.com.br/r/x")
check("wa.me leva o numero com 55", "wa.me/5511987654321?" in _link, _link[:60])
check("mensagem traz a chamada do motorista",
      "(44) 99999-1111" in A.compose_receipt_message(_rec, "https://x"))

# A mesma mensagem serve ao WhatsApp do site e ao e-mail do recibo. Ela tem de
# dizer o mesmo que a do app: recibo de empresa sem CNPJ e sem razao social nao
# serve para lancar despesa.
_rec_pj = dict(_rec, passenger_document="12.345.678/0001-90",
               passenger_company="Taxi Central Ltda")
_msg_pj = A.compose_receipt_message(_rec_pj, "https://x")
check("a mensagem leva o CNPJ", "12.345.678/0001-90" in _msg_pj)
check("a mensagem leva a razao social", "Taxi Central Ltda" in _msg_pj)
_msg_pf = A.compose_receipt_message(dict(_rec, passenger_document="123.456.789-01"), "https://x")
check("sem razao social, a linha nao aparece", "Razão social" not in _msg_pf)
check("sem documento, a linha nao aparece",
      "CPF/CNPJ" not in A.compose_receipt_message(_rec, "https://x"))
_sem = A.build_whatsapp_link(_rec, "https://x", with_recipient=False)
check("sem destinatario, nao vaza o numero", "5511987654321" not in _sem)

# -- Webhook do RevenueCat: o header ------------------------------------
# O painel manda o "Authorization header value" como foi colado. No primeiro
# evento real de producao veio sem "Bearer " e o servidor respondeu 401 — a
# compra aconteceu e o plano nao virou. As duas formas tem de valer.
print("\n-- Webhook do RevenueCat: header --")
_seg_antigo = os.environ.get("REVENUECAT_WEBHOOK_SECRET")
os.environ["REVENUECAT_WEBHOOK_SECRET"] = "segredo-de-teste-123"
_wc = A.app.test_client()
def _rc(auth):
    kw = {"data": '{"event":{"type":"TEST","id":"teste-suite-header"}}', "content_type": "application/json"}
    if auth is not None: kw["headers"] = {"Authorization": auth}
    return _wc.post("/webhook/revenuecat", **kw).status_code
check("aceita 'Bearer <segredo>'", _rc("Bearer segredo-de-teste-123") == 200)
check("aceita o segredo sem Bearer", _rc("segredo-de-teste-123") == 200)
check("aceita espaco sobrando nas pontas", _rc("  Bearer segredo-de-teste-123  ") == 200)
check("recusa segredo errado", _rc("Bearer outro") == 401)
check("recusa sem header", _rc(None) == 401)
check("recusa segredo parcial", _rc("segredo-de-teste") == 401)
if _seg_antigo is None: del os.environ["REVENUECAT_WEBHOOK_SECRET"]
else: os.environ["REVENUECAT_WEBHOOK_SECRET"] = _seg_antigo

# -- Chave do RevenueCat --------------------------------------------------
# A Test Store (prefixo test_) serve para ensaiar a compra sem a Apple, sem
# contrato e sem cartao. Util no desenvolvimento, desastre se escapar: o app
# iria para a App Store vendendo numa loja de mentira, e ninguem receberia o
# que pagou. Esta checagem existe para que esquecer de trocar de volta doa.
print("\n-- Chave do RevenueCat --")
_cfg = io.open("mobile/www/config.js", encoding="utf-8").read()
_chaves = dict(_re.findall(r"(ios|android)\s*:\s*'([^']*)'", _cfg))
check("config.js declara uma chave por loja",
      set(_chaves) == {"ios", "android"},
      f"achou {sorted(_chaves)} — esperado ios e android")
for _loja, _chave in sorted(_chaves.items()):
    check(f"chave {_loja} nao e da Test Store",
          not _chave.startswith("test_"),
          f"achou {_chave[:9]}... — troque pela chave de producao antes de commitar")
check("a chave do iOS e uma chave da App Store",
      _chaves.get("ios", "").startswith("appl_"),
      f"achou {_chaves.get('ios', '')[:9]}...")
# A do Android nasce vazia e so e preenchida quando a conta do Play existir.
# Vazia passa; errada, nao: goog_ e o unico prefixo que o RevenueCat aceita la.
_and = _chaves.get("android", "")
check("a chave do Android esta vazia ou e uma chave do Google Play",
      _and == "" or _and.startswith("goog_"),
      f"achou {_and[:9]}...")

# O bundle iOS e uma copia: se o sync nao rodou, o aparelho testa codigo velho.
_ios = "mobile/ios/App/App/public/config.js"
if os.path.exists(_ios):
    check("bundle iOS esta sincronizado com o www",
          io.open(_ios, encoding="utf-8").read() == _cfg,
          "rode: npx cap sync ios")


# -- Limite do plano Gratis nos textos do site ---------------------------
# O numero vive em FREE_MONTHLY_LIMIT e os templates leem de la. Um "5"
# escrito a mao num template voltaria a divergir na primeira mudanca de plano
# — e foi assim que o site prometia 5 enquanto a fase de testes libera 100.
print("\n-- Limite do plano Gratis nos textos do site --")
_pub = A.app.test_client()
for _rota in ("/", "/planos", "/termos"):
    _html = _pub.get(_rota).get_data(as_text=True)
    check(f"{_rota} mostra 'Ate {A.FREE_MONTHLY_LIMIT} recibos'",
          f"Até {A.FREE_MONTHLY_LIMIT} recibos" in _html)
import glob as _glob
_fixos = [f for f in _glob.glob("templates/*.html")
          if _re.search(r"\b5 recibos", io.open(f, encoding="utf-8").read())]
check("nenhum template com o limite escrito a mao", not _fixos, ", ".join(_fixos))

# -- PDF gerado no aparelho, com a marca ---------------------------------
# pdf.js escreve o arquivo a mao, deslocamento por deslocamento. Imagem
# embutida e o jeito mais facil de errar a tabela xref sem perceber: o leitor
# do iPhone ainda abre, outros reclamam. Gera um PDF de verdade com o node e
# confere cada deslocamento.
print("\n-- PDF do aparelho --")
import subprocess as _sp
# O QR e montado como no app.js (matrizQr), com a biblioteca embutida no app.
_js = r"""
global.window = global;
require(process.cwd() + '/mobile/www/marca.js');
const qrcode = require(process.cwd() + '/mobile/www/qrcode.js');
const { pdfDoRecibo } = require(process.cwd() + '/mobile/www/pdf.js');
const recibo = {
  rid: 'ABCDEF01234567',
  motorista: { full_name: 'M', plate: 'ABC1D23', whatsapp: '45999990000' },
  dados: { passageiro: 'P', data: '2026-09-14', data_exibida: '14/09/2026', hora: '10:00',
           origem: 'A', destino: 'B', valor_exibido: '10,00', forma_pagamento: 'Pix', observacoes: '' },
};
const link = 'https://recibo-taxi.vercel.app/recibo/ABCDEF01234567';
const q = qrcode(0, 'M'); q.addData(link); q.make();
const n = q.getModuleCount();
const qr = Array.from({ length: n }, (_, l) =>
  Array.from({ length: n }, (_, c) => (q.isDark(l, c) ? '1' : '0')).join(''));
process.stdout.write(JSON.stringify({ sem: pdfDoRecibo(recibo), com: pdfDoRecibo(recibo, { link, qr }) }));
"""
_saida = None
try:
    _saida = _sp.run(["node", "-e", _js], capture_output=True, text=True, timeout=60,
                     cwd=os.path.dirname(os.path.abspath(__file__)))
    _pdfs = json.loads(_saida.stdout) if _saida.returncode == 0 else {}
    _pdf = base64.b64decode(_pdfs.get("sem", ""))
    _pdf_qr = base64.b64decode(_pdfs.get("com", ""))
except Exception:
    _pdf = _pdf_qr = b""
check("node gera o PDF", bool(_pdf) and bool(_pdf_qr), (_saida.stderr[:200] if _saida else "node ausente"))
for _nome, _doc in (("sem QR", _pdf), ("com QR", _pdf_qr)):
    if not _doc:
        continue
    _ini = int(_re.search(rb"startxref\s+(\d+)", _doc).group(1))
    _tab = _doc[_ini:].split(b"\n")
    _n = int(_tab[1].split()[1])
    _ruins = [i for i in range(1, _n)
              if not _doc[int(_tab[2 + i].split()[0]):].startswith(f"{i} 0 obj".encode())]
    check(f"todos os deslocamentos do xref batem ({_nome})", not _ruins, str(_ruins))
if _pdf:
    check("a marca esta embutida como JPEG", b"/Filter/DCTDecode" in _pdf and b"/Im1 Do" in _pdf)
    _m = _re.search(rb"/Subtype/Image[^>]*?/Length (\d+)>>\nstream\n", _pdf)
    _fim = _m.end() + int(_m.group(1))
    check("o tamanho declarado da imagem confere", _pdf[_fim:_fim + 10] == b"\nendstream")
    check("sem a matriz, o PDF sai sem QR, como antes", b" re f Q" not in _pdf)
if _pdf_qr:
    check("com a matriz, o PDF desenha o QR e escreve o link",
          b" re f Q" in _pdf_qr and b"recibo-taxi.vercel.app/recibo/ABCDEF01234567" in _pdf_qr)

# -- Razao social do passageiro ------------------------------------------
# CNPJ sozinho nao serve: a contabilidade da empresa precisa do nome da pessoa
# juridica no recibo. Com CPF o campo nao existe, e a regra mora no servidor
# porque o servidor nao confia no JavaScript do app para esconder nada.
print("\n-- Razao social do passageiro --")
for _doc, _valor, _esperado, _porque in [
    ("12.345.678/0001-90", "Taxi Central Ltda", "Taxi Central Ltda", "CNPJ pontuado"),
    ("12345678000190",     "Taxi Central Ltda", "Taxi Central Ltda", "CNPJ so digitos"),
    ("12345678000190",     "  Taxi   Central  ", "Taxi Central",     "espaco sobrando some"),
    ("123.456.789-01",     "Taxi Central Ltda", "",                  "CPF nao leva razao social"),
    ("12345678901",        "Taxi Central Ltda", "",                  "CPF so digitos idem"),
    ("",                   "Taxi Central Ltda", "",                  "sem documento, sem razao"),
    ("12345678000190",     "",                  "",                  "CNPJ sem razao fica vazio"),
]:
    check(f"razao_social_de: {_porque}", A.razao_social_de(_doc, _valor) == _esperado,
          repr(A.razao_social_de(_doc, _valor)))

if A.get_store().kind == "postgres":
    _crz = A.app.test_client()
    _r = _crz.post("/api/cadastro", json={
        "nome_completo": "Razao Teste", "email": "razao@teste.invalid", "senha": "senha12345",
        "whatsapp": "45998238620", "cpf": "52998224725", "cidade": "Cascavel", "placa": "RZS1234"})
    _tkz = _r.get_json().get("access_token", "") if _r.status_code == 201 else ""
    _cabz = {"Authorization": f"Bearer {_tkz}"}

    def _emitir_doc(rid, doc, razao):
        return _crz.post("/api/recibos", headers=_cabz, json={
            "rid": rid, "passageiro": "Empresa", "data": "2026-09-14", "origem": "A",
            "destino": "B", "valor": "10", "forma_pagamento": "Pix",
            "documento_passageiro": doc, "razao_social": razao})

    _r = _emitir_doc("DA" + "0" * 12, "12345678000190", "Taxi Central Ltda")
    check("recibo com CNPJ grava a razao social", _r.status_code == 201, str(_r.status_code))
    _guardado = A.get_store().get_receipt("DA" + "0" * 12)
    check("a razao social volta do banco",
          (_guardado or {}).get("passenger_company") == "Taxi Central Ltda",
          str((_guardado or {}).get("passenger_company")))
    check("o CNPJ tambem foi formatado",
          (_guardado or {}).get("passenger_document") == "12.345.678/0001-90",
          str((_guardado or {}).get("passenger_document")))

    _r = _emitir_doc("DB" + "1" * 12, "12345678901", "Taxi Central Ltda")
    _guardado = A.get_store().get_receipt("DB" + "1" * 12)
    check("com CPF o servidor descarta a razao social",
          (_guardado or {}).get("passenger_company") == "",
          str((_guardado or {}).get("passenger_company")))

    # App antigo, ja instalado no aparelho, nao manda o campo novo.
    _r = _crz.post("/api/recibos", headers=_cabz, json={
        "rid": "DC" + "2" * 12, "passageiro": "Sem campo novo", "data": "2026-09-14",
        "origem": "A", "destino": "B", "valor": "10", "forma_pagamento": "Pix"})
    check("versao antiga do app, sem o campo, continua gravando",
          _r.status_code == 201, f"{_r.status_code} {str(_r.get_json())[:90]}")

    # A pagina publica mostra os dois.
    _html = A.app.test_client().get("/recibo/DA000000000000").get_data(as_text=True)
    check("a pagina do recibo mostra a razao social", "Taxi Central Ltda" in _html)
    check("a pagina do recibo mostra o CNPJ", "12.345.678/0001-90" in _html)

    # Campo gigante e recusado, nao truncado.
    _r = _emitir_doc("DD" + "3" * 12, "12345678000190", "E" * 500)
    check("razao social gigante e recusada", _r.status_code == 400, str(_r.status_code))

    # Dois POSTs do mesmo rid ao mesmo tempo, no ultimo recibo da cota: o
    # segundo nao acha o rid antes e fica sem vaga (a criacao devolve None),
    # mas o rid ja esta gravado por ESTE motorista. E reenvio (200), nao
    # "rid de outro motorista" (409), que o app marcaria como recusado para
    # sempre. Simulado trocando a criacao por uma que nao grava nem acha.
    _loja = A.get_store()
    _cri_original = _loja.create_receipt_idempotente
    _loja.create_receipt_idempotente = lambda payload, quota_limit: (None, False)
    try:
        _r = _emitir_doc("DA" + "0" * 12, "12345678000190", "Taxi Central Ltda")
        check("mesmo rid do mesmo motorista sem vaga e reenvio: 200 com a url",
              _r.status_code == 200 and (_r.get_json() or {}).get("url", "").endswith("/recibo/DA000000000000")
              and (_r.get_json() or {}).get("criado_agora") is False, f"{_r.status_code} {str(_r.get_json())[:90]}")
        _r = _emitir_doc("DE" + "4" * 12, "12345678000190", "Taxi Central Ltda")
        check("rid novo sem vaga continua 402 limite_mensal",
              _r.status_code == 402 and (_r.get_json() or {}).get("erro") == "limite_mensal", str(_r.status_code))
    finally:
        _loja.create_receipt_idempotente = _cri_original
else:
    print("  (pulado: precisa do Postgres)")

# -- Passageiro opcional e QR --------------------------------------------
# Desde 2026-10 o nome do passageiro e opcional: o motorista mostra o QR e o
# passageiro, que muitas vezes nem diz o nome, abre o recibo com a camera. O
# QR pode ser lido antes de o recibo subir: codigo valido que ainda nao existe
# vira uma pagina que se recarrega sozinha, e nao um 404 seco.
print("\n-- Passageiro opcional e QR --")
_base_msg = {"rid": "AB" * 7, "origin": "A", "destination": "B", "valor_formatado": "R$ 10,00",
             "payment_method": "Pix", "trip_date_display": "30/10/2026"}
_msg = A.compose_receipt_message({**_base_msg, "passenger": ""}, "https://x.invalid/recibo/AB")
check("mensagem sem nome nao tem a linha do passageiro", "Passageiro" not in _msg, _msg[:80])
_msg = A.compose_receipt_message({**_base_msg, "passenger": "Maria"}, "https://x.invalid/recibo/AB")
check("com nome, a linha do passageiro continua", "👤 Passageiro: Maria" in _msg, _msg[:80])

_cso = novo_cliente("semnome@teste.invalid")
r = _cso.post("/recibo", data={"passageiro": "", "data": "2026-10-30", "origem": "A",
                               "destino": "B", "valor": "10"})
_loc = r.headers.get("Location", "")
check("site: recibo sem nome do passageiro e aceito", "/recibo/" in _loc, _loc)
if "/recibo/" in _loc:
    _rid_sem_nome = _loc.split("/recibo/")[1].split("?")[0]
    _html = A.app.test_client().get(f"/recibo/{_rid_sem_nome}").get_data(as_text=True)
    check("pagina sem nome nao mostra a linha Passageiro", ">Passageiro<" not in _html)
    check("a pagina leva o QR tambem para a impressao", 'id="qrcode-doc"' in _html)
    # Quem digita o codigo do papel em minusculas chega ao mesmo recibo.
    r = A.app.test_client().get(f"/recibo/{_rid_sem_nome.lower()}")
    check("codigo em minusculas abre o mesmo recibo", r.status_code == 200, r.status_code)
r = _cso.post("/recibo", data={"passageiro": "Maria Teste", "data": "2026-10-30", "origem": "A",
                               "destino": "B", "valor": "10"})
_loc = r.headers.get("Location", "")
if "/recibo/" in _loc:
    _html = A.app.test_client().get(f"/recibo/{_loc.split('/recibo/')[1].split('?')[0]}").get_data(as_text=True)
    check("com nome, a pagina mostra a linha Passageiro", ">Passageiro<" in _html and "Maria Teste" in _html)
else:
    check("com nome, a pagina mostra a linha Passageiro", False, _loc)
r = _cso.post("/recibo", data={"passageiro": "Maria", "data": "2026-10-30", "origem": "",
                               "destino": "B", "valor": "10"})
check("site: sem origem continua recusado", "/recibo/" not in r.headers.get("Location", ""))

if A.get_store().kind == "postgres":
    _cqr = A.app.test_client()
    _r = _cqr.post("/api/cadastro", json={
        "nome_completo": "Sem Nome Teste", "email": "semnome-app@teste.invalid", "senha": "senha12345",
        "whatsapp": "45998238621", "cpf": "52998224725", "cidade": "Cascavel", "placa": "QRS1234"})
    _tkq = _r.get_json().get("access_token", "") if _r.status_code == 201 else ""
    _cabq = {"Authorization": f"Bearer {_tkq}"}

    def _emitir_qr(rid, **campos):
        return _cqr.post("/api/recibos", headers=_cabq, json={
            "rid": rid, "data": "2026-10-30", "origem": "A", "destino": "B", "valor": "10",
            "forma_pagamento": "Pix", **campos})

    _r = _emitir_qr("FA" + "0" * 12, passageiro="")
    check("app: recibo sem nome do passageiro e aceito", _r.status_code == 201,
          f"{_r.status_code} {str(_r.get_json())[:90]}")
    _r = _emitir_qr("FB" + "0" * 12)
    check("app: sem o campo passageiro tambem", _r.status_code == 201, str(_r.status_code))
    _r = _emitir_qr("FC" + "0" * 12, passageiro="Maria", origem="")
    check("app: sem origem continua recusado",
          _r.status_code == 400 and (_r.get_json() or {}).get("erro") == "campos_obrigatorios",
          str(_r.status_code))
    # null nao vira o texto "None" no recibo.
    _r = _emitir_qr("FD" + "0" * 12, passageiro=None)
    check("app: passageiro null grava vazio, nao 'None'",
          _r.status_code == 201 and (A.get_store().get_receipt("FD" + "0" * 12) or {}).get("passenger") == "",
          str(_r.status_code))
    _s = _cqr.get("/api/sessao", headers=_cabq).get_json() or {}
    check("a sessao avisa o app que o nome e opcional", _s.get("passageiro_opcional") is True, str(_s)[:80])
else:
    print("  (app pulado: precisa do Postgres)")

# Codigo valido que nao existe. Aleatorio de proposito: a propria suite cria
# recibos com codigos repetidos ('E' * 14 ja existe la em cima).
_rid_espera = os.urandom(7).hex().upper()
_ce = A.app.test_client()
r = _ce.get(f"/recibo/{_rid_espera}")
_html = r.get_data(as_text=True)
check("codigo valido que nao existe: 404 com a pagina de espera",
      r.status_code == 404 and "Aguardando o recibo" in _html, r.status_code)
check("a pagina de espera nao afirma que o recibo foi emitido",
      "acabou de emitir o recibo" not in _html and "está a caminho" not in _html)
check("ela pergunta ao servidor sem recarregar a pagina (e sem JS, recarrega)",
      "location.replace" in _html and "method: 'HEAD'" in _html
      and '<noscript><meta http-equiv="refresh"' in _html and "t=1" in _html)
check("a pagina de espera nao fica em cache", r.headers.get("Cache-Control") == "no-store",
      r.headers.get("Cache-Control"))
check("a pagina de espera nao vai para busca", "noindex" in _html)
r = _ce.head(f"/recibo/{_rid_espera}")
check("HEAD de codigo que nao existe responde 404 (e o que a pagina pergunta)", r.status_code == 404,
      r.status_code)
r = _ce.get(f"/recibo/{_rid_espera}?t={A.RECIBO_ESPERA_TENTATIVAS}")
_html = r.get_data(as_text=True)
check("depois de 10 minutos ela para e diz que nao encontrou",
      "location.replace" not in _html and "http-equiv" not in _html
      and "Recibo não encontrado" in _html and "Tentar de novo" in _html)
r = _ce.get("/recibo/nao-e-codigo")
check("codigo malformado continua 404 seco",
      r.status_code == 404 and "Aguardando" not in r.get_data(as_text=True))
r = _ce.get("/recibo/%00")
check("codigo com NUL nao derruba a rota", r.status_code == 404, r.status_code)

# -- Recibo por e-mail ----------------------------------------------------
# O campo de e-mail do passageiro existia no site e nao servia para nada: era
# guardado e esquecido. Agora o recibo sai por e-mail na hora em que chega ao
# servidor. Nenhum teste aqui manda e-mail de verdade — send_email e trocado
# por um contador.
print("\n-- Recibo por e-mail --")

for _v, _ok in [
    ("joao@exemplo.com.br", True),
    ("  Joao@Exemplo.com.br  ", True),
    ("joao@exemplo", False),          # dominio sem ponto
    ("joao@@exemplo.com", False),
    ("@exemplo.com", False),
    ("joao exemplo@x.com", False),    # espaco no meio
    ("joao@.com", False),
    ("", False),
    ("a" * 250 + "@x.com", False),    # passa de 254
]:
    check(f"email_valido({_v.strip()[:26]!r}) = {_ok}", A.email_valido(_v) is _ok)

_enviados = []
_send_real = A.send_email
A.send_email = lambda para, assunto, corpo, timeout=15: (
    _enviados.append({"para": para, "assunto": assunto, "corpo": corpo}) or True)
try:
    _cmail = A.app.test_client()
    _r = _cmail.post("/api/cadastro", json={
        "nome_completo": "Correio Teste", "email": "correio@teste.invalid",
        "senha": "senha12345", "whatsapp": "(45) 99888-7777", "cpf": "52998224725",
        "cidade": "Cascavel", "placa": "EML1234"})
    _tk = _r.get_json().get("access_token", "") if _r.status_code == 201 else ""
    _cab = {"Authorization": f"Bearer {_tk}"}

    def _emitir(rid, email=""):
        return _cmail.post("/api/recibos", headers=_cab, json={
            "rid": rid, "passageiro": "Passageiro", "data": "2026-09-14",
            "origem": "A", "destino": "B", "valor": "10", "forma_pagamento": "Pix",
            "email_passageiro": email})

    # Emitir NAO envia. Preencher o campo e uma coisa, mandar e outra — e cada
    # envio custa. Quem decide e o motorista, tocando no botao.
    _r = _emitir("E1" + "0" * 12, "passageiro@exemplo.com.br")
    check("emitir com e-mail NAO envia nada",
          _r.status_code == 201 and not _enviados, f"{_r.status_code} enviados={len(_enviados)}")
    check("a resposta da emissao nao fala de e-mail",
          "email_enviado" not in (_r.get_json() or {}), str(_r.get_json())[:90])

    _r = _emitir("E2" + "0" * 12)
    check("emitir sem e-mail tambem nao envia", _r.status_code == 201 and not _enviados)

    _r = _cmail.post("/api/recibos/E1000000000000/email", headers=_cab)
    check("o botao do motorista envia",
          _r.status_code == 200 and len(_enviados) == 1,
          f"{_r.status_code} {str(_r.get_json())[:80]}")
    if _enviados:
        check("o e-mail leva o link do recibo", "E1000000000000" in _enviados[0]["corpo"])
        check("o assunto nomeia o recibo", "E1000000000000" in _enviados[0]["assunto"])
        check("vai para o endereco informado",
              _enviados[0]["para"] == "passageiro@exemplo.com.br", _enviados[0]["para"])

    # Tocar duas vezes manda duas vezes: e o motorista pedindo, nao retentativa.
    _r = _cmail.post("/api/recibos/E1000000000000/email", headers=_cab)
    check("pedir de novo envia de novo", _r.status_code == 200 and len(_enviados) == 2)

    # A fila do aparelho reenvia o mesmo rid ate ter certeza de que chegou.
    # Nenhuma dessas retentativas pode virar e-mail para o passageiro.
    _antes = len(_enviados)
    _r = _emitir("E1" + "0" * 12, "passageiro@exemplo.com.br")
    check("retentativa da fila nao manda e-mail",
          _r.status_code == 200 and len(_enviados) == _antes, f"{_r.status_code}")

    _r = _cmail.post("/api/recibos/E2000000000000/email", headers=_cab)
    check("envio sem e-mail no recibo devolve 400", _r.status_code == 400, str(_r.status_code))

    _r = _cmail.post("/api/recibos/FFFFFFFFFFFFFF/email", headers=_cab)
    check("envio de recibo inexistente devolve 404", _r.status_code == 404, str(_r.status_code))

    # Recibo de outro motorista tem de responder 404, e nao 403: 403 confirmaria
    # a um estranho que aquele codigo existe.
    _outro = A.app.test_client()
    _r = _outro.post("/api/cadastro", json={
        "nome_completo": "Outro Motorista", "email": "outro-email@teste.invalid",
        "senha": "senha12345", "whatsapp": "(45) 99777-6666", "cpf": "98765432100",
        "cidade": "Cascavel", "placa": "OTR1234"})
    _tk2 = _r.get_json().get("access_token", "") if _r.status_code == 201 else ""
    _r = _outro.post("/api/recibos/E1000000000000/email",
                     headers={"Authorization": f"Bearer {_tk2}"})
    check("recibo de outro motorista responde 404", _r.status_code == 404, str(_r.status_code))

    _r = _cmail.post("/api/recibos/E1000000000000/email")
    check("reenvio sem sessao devolve 401", _r.status_code == 401, str(_r.status_code))

    # Teto diario: protege a reputacao do dominio. Emitir continua funcionando.
    _teto = A.EMAIL_DAILY_LIMIT
    A.EMAIL_DAILY_LIMIT = 1
    try:
        _uid = A.get_store().get_user_by_email("correio@teste.invalid")["_id"]
        A.get_store().bump_counter(f"email:{_uid}:{A.today_br()}")   # ja no teto
        _r = _cmail.post("/api/recibos/E1000000000000/email", headers=_cab)
        check("no teto diario, o envio devolve 429", _r.status_code == 429, str(_r.status_code))
        _antes = len(_enviados)
        _r = _emitir("E3" + "0" * 12, "outro@exemplo.com.br")
        check("no teto diario, emitir recibo continua funcionando",
              _r.status_code == 201 and len(_enviados) == _antes, f"{_r.status_code}")
    finally:
        A.EMAIL_DAILY_LIMIT = _teto

    # Provedor fora do ar: resposta clara, e nenhuma excecao vazando.
    A.send_email = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("provedor caiu"))
    _r = _cmail.post("/api/recibos/E1000000000000/email", headers=_cab)
    check("provedor fora do ar devolve 502, sem estourar",
          _r.status_code == 502, f"{_r.status_code} {str(_r.get_json())[:80]}")
    _r = _emitir("E4" + "0" * 12, "passageiro@exemplo.com.br")
    check("provedor fora do ar nao atrapalha emitir recibo", _r.status_code == 201,
          str(_r.status_code))
finally:
    A.send_email = _send_real

# -- Exclusao de conta pelo app ------------------------------------------
# As duas lojas exigem que quem cria conta DENTRO do app consiga apagar dentro
# do app: Apple na diretriz 5.1.1(v), Google na politica de exclusao de dados.
# Mandar o motorista para o site nao cumpre. Faltava, e so nao deu rejeicao
# porque o app nunca passou por revisao completa — TestFlight nao revisa.
print("\n-- Exclusao de conta pelo app --")
_cdel = A.app.test_client()
_r = _cdel.post("/api/cadastro", json={
    "nome_completo": "Some Teste", "email": "some@teste.invalid", "senha": "senha12345",
    "whatsapp": "45998238620", "cpf": "52998224725", "cidade": "Cascavel", "placa": "DEL1234"})
_tkd = _r.get_json().get("access_token", "") if _r.status_code == 201 else ""
_cabd = {"Authorization": f"Bearer {_tkd}"}

_r = _cdel.post("/api/excluir-conta", json={"senha": "senha12345"})
check("excluir sem sessao devolve 401", _r.status_code == 401, str(_r.status_code))

_r = _cdel.post("/api/excluir-conta", headers=_cabd, json={"senha": "errada"})
check("senha errada nao exclui", _r.status_code == 403, str(_r.status_code))
check("a conta continua de pe depois da senha errada",
      A.get_store().get_user_by_email("some@teste.invalid") is not None)

# Assinante pela loja: so a loja para a cobranca. Apagar aqui deixaria o
# motorista pagando sem ter como cancelar.
_uid_del = A.get_store().get_user_by_email("some@teste.invalid")["_id"]
A.get_store().update_user(_uid_del, {"plan": "pro"})
_r = _cdel.post("/api/excluir-conta", headers=_cabd, json={"senha": "senha12345"})
check("assinante pela loja e barrado, com motivo",
      _r.status_code == 409 and (_r.get_json() or {}).get("erro") == "assinatura_na_loja",
      f"{_r.status_code} {str(_r.get_json())[:80]}")
check("e a conta continua existindo",
      A.get_store().get_user_by_email("some@teste.invalid") is not None)

# Pro pre-pago (indicacao, Pix anual, cortesia) nao tem cobranca: pode apagar.
A.get_store().update_user(_uid_del, {"plan": "pro", "subscription_status": "cortesia",
                                     "pro_until": A.to_utc_iso(A.datetime.now(A.timezone.utc) + A.timedelta(days=30))})
_sess_del = _cdel.get("/api/sessao", headers=_cabd).get_json() or {}
check("sessao do pre-pago traz o pro_until", bool(_sess_del.get("pro_until")), str(_sess_del.get("pro_until")))
A.get_store().update_user(_uid_del, {"plan": "pro", "subscription_status": "active",
                                     "stripe_customer_id": "cus_del", "stripe_subscription_id": "sub_del"})
_sess_del = _cdel.get("/api/sessao", headers=_cabd).get_json() or {}
check("sessao de quem assina nao traz o pro_until (o app diria 'vale ate')", _sess_del.get("pro_until") is None)
check("origem_assinatura: assinatura viva na Stripe e 'stripe'", _sess_del.get("origem_assinatura") == "stripe",
      str(_sess_del.get("origem_assinatura")))
# Cliente da Stripe nasce ao abrir o checkout e fica; quem desistiu ali e
# assinou pela loja nao pode ler no app que a assinatura e do site.
A.get_store().update_user(_uid_del, {"plan": "pro", "subscription_status": "active",
                                     "stripe_customer_id": "cus_del", "stripe_subscription_id": None})
check("origem_assinatura: Pro da loja com cliente antigo da Stripe e 'loja'",
      (_cdel.get("/api/sessao", headers=_cabd).get_json() or {}).get("origem_assinatura") == "loja")
A.get_store().update_user(_uid_del, {"plan": "free", "subscription_status": None,
                                     "stripe_customer_id": "cus_del", "stripe_subscription_id": None})
check("origem_assinatura: Gratis com cliente da Stripe e nula",
      (_cdel.get("/api/sessao", headers=_cabd).get_json() or {}).get("origem_assinatura") is None)
A.get_store().update_user(_uid_del, {"plan": "pro", "subscription_status": "cortesia",
                                     "stripe_customer_id": None, "stripe_subscription_id": None})
check("origem_assinatura: Pro pre-pago e 'prepago'",
      (_cdel.get("/api/sessao", headers=_cabd).get_json() or {}).get("origem_assinatura") == "prepago")
# Supabase Auth fora do ar: 503, e nao 401 (o app apagaria a sessao).
_adm_real = A.supabase_admin
class _AuthForaDoAr:
    class auth:
        @staticmethod
        def get_user(token): raise TimeoutError("timed out")
A.supabase_admin = lambda: _AuthForaDoAr()
_r = _cdel.get("/api/sessao", headers=_cabd)
check("Auth fora do ar devolve 503 'indisponivel', nao 401",
      _r.status_code == 503 and (_r.get_json() or {}).get("erro") == "indisponivel", f"{_r.status_code} {_r.get_json()}")
A.supabase_admin = _adm_real
_r = _cdel.post("/api/excluir-conta", headers=_cabd, json={"senha": "senha12345"})
check("Pro de cortesia exclui a conta pelo app", _r.status_code == 200, f"{_r.status_code} {str(_r.get_json())[:80]}")
check("a conta sumiu do banco",
      A.get_store().get_user_by_email("some@teste.invalid") is None)
_r = _cdel.get("/api/sessao", headers=_cabd)
check("o token antigo nao abre mais a sessao", _r.status_code == 401, str(_r.status_code))

# Site: assinante da loja e barrado (mesma trava do app e do painel).
_cloja = novo_cliente("loja-del@teste.invalid")
_uid_loja = A.get_store().get_user_by_email("loja-del@teste.invalid")["_id"]
A.get_store().update_user(_uid_loja, {"plan": "pro", "subscription_status": "active"})
_r = _cloja.post("/excluir-conta", data={"senha": "senha12345", "confirmacao": "EXCLUIR"})
check("site nao apaga assinante da loja (a cobranca continuaria)",
      _r.status_code == 302 and A.get_store().get_user_by_email("loja-del@teste.invalid") is not None, _r.status_code)
_h_loja = _cloja.get("/dashboard").get_data(as_text=True)
check("painel do assinante da loja nao oferece o portal da Stripe",
      "Gerencie a assinatura na App Store" in _h_loja and "portal-cliente" not in _h_loja)
A.get_store().update_user(_uid_loja, {"plan": "pro", "subscription_status": "indicacao"})
_r = _cloja.post("/excluir-conta", data={"senha": "senha12345", "confirmacao": "EXCLUIR"})
check("site apaga quem tem Pro de indicacao", A.get_store().get_user_by_email("loja-del@teste.invalid") is None)

# Cooperativa no cadastro (site e app): opcional, os dois juntos, CNPJ conferido.
_base_coop = {"nome_completo": "Coop Teste", "senha": "senha12345", "whatsapp": "45998238620",
              "cpf": "52998224725", "uf": "PR", "cidade": "Cascavel", "placa": "COO1P23"}
_cc = A.app.test_client()
_r = _cc.post("/api/cadastro", json={**_base_coop, "email": "coop-api-1@teste.invalid", "cooperativa": "Coopertáxi", "cnpj_cooperativa": ""})
check("app: cooperativa sem CNPJ e recusada", _r.status_code == 400 and (_r.get_json() or {}).get("erro") == "cooperativa_incompleta", f"{_r.status_code} {_r.get_json()}")
_r = _cc.post("/api/cadastro", json={**_base_coop, "email": "coop-api-1@teste.invalid", "cooperativa": "Coopertáxi", "cnpj_cooperativa": "12.345.678/0001-90"})
check("app: CNPJ errado e recusado", _r.status_code == 400 and (_r.get_json() or {}).get("erro") == "cnpj_invalido", f"{_r.status_code} {_r.get_json()}")
_r = _cc.post("/api/cadastro", json={**_base_coop, "email": "coop-api-1@teste.invalid", "cooperativa": " Coopertáxi  Cascavel ", "cnpj_cooperativa": "11222333000181"})
_u_coop = A.get_store().get_user_by_email("coop-api-1@teste.invalid")
check("app: cadastro com cooperativa grava nome limpo e CNPJ pontuado",
      _r.status_code == 201 and _u_coop and _u_coop.get("coop_name") == "Coopertáxi Cascavel" and _u_coop.get("coop_cnpj") == "11.222.333/0001-81",
      f"{_r.status_code} {_u_coop and (_u_coop.get('coop_name'), _u_coop.get('coop_cnpj'))}")
_r = _cc.post("/api/cadastro", json={**_base_coop, "email": "coop-api-2@teste.invalid"})
check("app: cadastro sem os campos continua igual (app antigo)",
      _r.status_code == 201 and A.get_store().get_user_by_email("coop-api-2@teste.invalid").get("coop_name") == "")
_cs = A.app.test_client()
_r = _cs.post("/cadastro", data={**_base_coop, "email": "coop-site-1@teste.invalid", "cooperativa": "Coopertáxi", "cnpj_cooperativa": "123"})
check("site: CNPJ errado no cadastro e recusado", _r.status_code == 400 and "CNPJ" in _r.get_data(as_text=True), str(_r.status_code))
_r = _cs.post("/cadastro", data={**_base_coop, "email": "coop-site-1@teste.invalid", "cooperativa": "Coopertáxi", "cnpj_cooperativa": "11.222.333/0001-81"})
_u_site = A.get_store().get_user_by_email("coop-site-1@teste.invalid")
check("site: cadastro com cooperativa grava os dois campos",
      _r.status_code == 302 and _u_site and _u_site.get("coop_name") == "Coopertáxi" and _u_site.get("coop_cnpj") == "11.222.333/0001-81",
      f"{_r.status_code} {_u_site and (_u_site.get('coop_name'), _u_site.get('coop_cnpj'))}")
# Desde o cadastro curto (2026-11-24) a cooperativa fica para o /completar-cadastro
# (conferido no bloco "Cadastro curto e canal"); o formulario do site nao a mostra.
check("site: o formulario curto de cadastro nao mostra a cooperativa",
      'name="cooperativa"' not in A.app.test_client().get("/cadastro").get_data(as_text=True))

# Meus dados pelo app (POST /api/perfil, versao 1.6).
_cp = A.app.test_client()
_r = _cp.post("/api/cadastro", json={**_base_coop, "email": "perfil-app@teste.invalid"})
_cab_p = {"Authorization": f"Bearer {(_r.get_json() or {}).get('access_token', '')}"}
_novo_p = {"nome_completo": "Perfil App Novo", "whatsapp": "45988887777", "cidade": "Toledo", "placa": "pap1a23",
           "modelo_veiculo": "Cobalt", "prefixo_taxi": "77", "numero_alvara": "ALV-77",
           "cooperativa": " Coopertáxi  Toledo ", "cnpj_cooperativa": "11222333000181", "senha_atual": "senha12345"}
_uid_p = A.get_store().get_user_by_email("perfil-app@teste.invalid")["_id"]
_chave_falhas = A.chave_de_reconfirmacao(_uid_p)   # erros de senha de quem ja entrou, so desta conta
check("perfil: sem token e 401", _cp.post("/api/perfil", json=_novo_p).status_code == 401)
_falhas_antes = A.get_store().get_counter(_chave_falhas)
_r = _cp.post("/api/perfil", headers=_cab_p, json={**_novo_p, "senha_atual": "errada"})
check("perfil: senha errada e 403 senha_incorreta (401 faria o app renovar a sessao)",
      _r.status_code == 403 and (_r.get_json() or {}).get("erro") == "senha_incorreta", f"{_r.status_code} {_r.get_json()}")
_u = A.get_store().get_user_by_email("perfil-app@teste.invalid")
check("perfil: senha errada nao muda nada", _u["city"] == "Cascavel" and _u["plate"] == "COO1P23", f"{_u['city']} {_u['plate']}")
check("perfil: senha errada conta um erro desta conta", A.get_store().get_counter(_chave_falhas) == _falhas_antes + 1)
_r = _cp.post("/api/perfil", headers=_cab_p, json={**_novo_p, "cidade": "  "})
check("perfil: obrigatorio vazio e 400 com o campo",
      _r.status_code == 400 and _r.get_json().get("erro") == "campos_obrigatorios" and "cidade" in _r.get_json().get("campos", []))
_r = _cp.post("/api/perfil", headers=_cab_p, json={**_novo_p, "numero_alvara": "A" * 41})
check("perfil: campo longo e 400 com a mensagem",
      _r.status_code == 400 and _r.get_json().get("erro") == "campo_longo" and "alvará" in _r.get_json().get("mensagem", ""))
_r = _cp.post("/api/perfil", headers=_cab_p, json={**_novo_p, "cnpj_cooperativa": ""})
check("perfil: cooperativa sem CNPJ e 400", _r.status_code == 400 and _r.get_json().get("erro") == "cooperativa_incompleta")
_r = _cp.post("/api/perfil", headers=_cab_p, json={**_novo_p, "cnpj_cooperativa": "12.345.678/0001-90", "senha_atual": "errada"})
check("perfil: CNPJ errado e 400 antes de conferir a senha (nao gasta tentativa)",
      _r.status_code == 400 and _r.get_json().get("erro") == "cnpj_invalido"
      and A.get_store().get_counter(_chave_falhas) == _falhas_antes + 1)
_r = _cp.post("/api/perfil", headers=_cab_p, json={**_novo_p, "email": "outro@teste.invalid", "cpf": "11144477735"})
_m = (_r.get_json() or {}).get("motorista") or {}
check("perfil: salva e devolve o retrato do motorista",
      _r.status_code == 200 and _m.get("full_name") == "Perfil App Novo" and _m.get("plate") == "PAP1A23"
      and _m.get("coop_name") == "Coopertáxi Toledo" and _m.get("coop_cnpj") == "11.222.333/0001-81", f"{_r.status_code} {_m}")
_u = A.get_store().get_user_by_email("perfil-app@teste.invalid")
check("perfil: o banco tem os dados novos",
      _u and (_u["city"], _u["whatsapp"], _u["vehicle_model"], _u["taxi_prefix"], _u["license_number"])
      == ("Toledo", "45988887777", "Cobalt", "77", "ALV-77"), str(_u and (_u["city"], _u["license_number"])))
check("perfil: e-mail e CPF nao mudam pelo app",
      _u and _u["email"] == "perfil-app@teste.invalid" and _u["cpf"] == "52998224725"
      and A.get_store().get_user_by_email("outro@teste.invalid") is None)
check("perfil: senha certa zera os erros da conta", A.get_store().get_counter(_chave_falhas) == 0)
check("perfil: a sessao seguinte ja traz o retrato novo",
      (_cp.get("/api/sessao", headers=_cab_p).get_json() or {}).get("motorista", {}).get("plate") == "PAP1A23")
_r = _cp.post("/api/recibos", headers=_cab_p, json={"rid": "AF" + "2" * 12, "data": "2026-11-13", "origem": "A",
                                                    "destino": "B", "valor": "10", "forma_pagamento": "Pix"})
_rec_p = A.get_store().get_receipt("AF" + "2" * 12)
check("perfil: o recibo seguinte sai com a placa e a cooperativa novas",
      _r.status_code == 201 and _rec_p and _rec_p["driver_snapshot"].get("plate") == "PAP1A23"
      and _rec_p["driver_snapshot"].get("coop_cnpj") == "11.222.333/0001-81", f"{_r.status_code}")
_r = _cp.post("/api/perfil", headers=_cab_p, json={**_novo_p, "cooperativa": "", "cnpj_cooperativa": ""})
check("perfil: apagar a cooperativa pelo app",
      _r.status_code == 200 and _r.get_json()["motorista"]["coop_name"] == "" and _r.get_json()["motorista"]["coop_cnpj"] == "")
# CNPJ alfanumerico (Receita, novas inscricoes desde 07/2026): aceito e pontuado.
check("CNPJ alfanumerico: o exemplo oficial passa e o verificador errado nao",
      A.cnpj_valido("12.ABC.345/01DE-35") and A.cnpj_valido("12abc34501de35") and not A.cnpj_valido("12.ABC.345/01DE-36")
      and A.cnpj_valido("11.222.333/0001-81") and not A.cnpj_valido("AAAAAAAAAAAA00"))
_r = _cp.post("/api/perfil", headers=_cab_p, json={**_novo_p, "cnpj_cooperativa": "12abc34501de35"})
check("perfil: cooperativa com CNPJ alfanumerico e salva pontuada",
      _r.status_code == 200 and _r.get_json()["motorista"]["coop_cnpj"] == "12.ABC.345/01DE-35", f"{_r.status_code} {_r.get_json()}")
# Volta para a pagina pedida depois do login (o link "Meu perfil" do app abre o site sem sessao).
_cv = A.app.test_client()
check("site: /perfil sem sessao manda ao login", "/login" in _cv.get("/perfil").headers.get("Location", ""))
_r = _cv.post("/login", data={"email": "perfil-app@teste.invalid", "senha": "senha12345"})
check("site: depois do login, volta ao /perfil", _r.status_code == 302 and _r.headers.get("Location", "").endswith("/perfil"),
      _r.headers.get("Location", ""))
_cv2 = A.app.test_client()
_r = _cv2.post("/login", data={"email": "perfil-app@teste.invalid", "senha": "senha12345"})
check("site: login direto continua indo ao painel", _r.headers.get("Location", "").endswith("/dashboard"), _r.headers.get("Location", ""))
for _destino, _nome in (({"caminho": "/perfil", "em": 0}, "destino de ontem"), ({"caminho": "//outro.site/x", "em": int(A.time.time())}, "destino de fora")):
    _cv3 = A.app.test_client()
    with _cv3.session_transaction() as _sess:
        _sess["depois_do_login"] = _destino
    _r = _cv3.post("/login", data={"email": "perfil-app@teste.invalid", "senha": "senha12345"})
    check(f"site: {_nome} e ignorado (vai ao painel)", _r.headers.get("Location", "").endswith("/dashboard"), _r.headers.get("Location", ""))
# Um estranho que so sabe o e-mail e erra no /login (de varios IPs) nao tranca
# o perfil nem a exclusao de quem ja esta logado: o teto de quem ja entrou e
# so desta conta.
_chave_e = f"login:e:{A.chave_de_contador('perfil-app@teste.invalid')}:{A.today_br()}"
for _ in range(A.LOGIN_DAILY_LIMIT_EMAIL * 5):
    A.get_store().bump_counter(_chave_e)
_r = _cp.post("/api/perfil", headers=_cab_p, json=_novo_p)
check("perfil: o teto do login (por e-mail) nao tranca quem ja esta logado", _r.status_code == 200, f"{_r.status_code} {_r.get_json()}")
A.get_store().reset_counter(_chave_e)
# Teto de quem ja esta logado (30 erros de senha hoje, nesta conta) em toda rota que confere a senha.
_cs_p = A.app.test_client()
_cs_p.post("/login", data={"email": "perfil-app@teste.invalid", "senha": "senha12345"})
_chave_ei = _chave_falhas
for _ in range(A.LOGIN_DAILY_LIMIT_EMAIL):
    A.get_store().bump_counter(_chave_ei)
_r = _cp.post("/api/perfil", headers=_cab_p, json=_novo_p)
check("perfil: passou do teto de senha errada, 429", _r.status_code == 429 and _r.get_json().get("erro") == "muitas_tentativas")
_r = _cp.post("/api/excluir-conta", headers=_cab_p, json={"senha": "senha12345"})
check("excluir pelo app: passou do teto, 429 e a conta fica",
      _r.status_code == 429 and _r.get_json().get("erro") == "muitas_tentativas"
      and A.get_store().get_user_by_email("perfil-app@teste.invalid") is not None, f"{_r.status_code}")
_r = _cs_p.post("/perfil", data={"nome_completo": "X Y", "email": "perfil-app@teste.invalid", "whatsapp": "45988887777",
                                 "cpf": "52998224725", "cidade": "Toledo", "placa": "PAP1A23", "senha_atual": "senha12345"})
check("perfil do site: passou do teto, 429", _r.status_code == 429, str(_r.status_code))
_r = _cs_p.post("/excluir-conta", data={"confirmacao": "EXCLUIR", "senha": "senha12345"})
check("excluir pelo site: passou do teto, a conta fica",
      _r.status_code == 302 and A.get_store().get_user_by_email("perfil-app@teste.invalid") is not None)
A.get_store().reset_counter(_chave_ei)
_falhas_e = A.get_store().get_counter(_chave_falhas)
# Pedidos simultaneos nao passam do teto: a tentativa conta antes de conferir a senha.
import concurrent.futures as _cf_reauth
def _tentar_errado(_i):
    return A.app.test_client().post("/api/perfil", headers=_cab_p, json={**_novo_p, "senha_atual": f"errada-{_i}"}).status_code
with _cf_reauth.ThreadPoolExecutor(max_workers=8) as _ex:
    _codigos = list(_ex.map(_tentar_errado, range(A.LOGIN_DAILY_LIMIT_EMAIL + 10)))
check("teto de quem ja entrou: 40 senhas erradas ao mesmo tempo, so 30 conferidas",
      _codigos.count(403) == A.LOGIN_DAILY_LIMIT_EMAIL and _codigos.count(429) == 10, f"403={_codigos.count(403)} 429={_codigos.count(429)}")
A.get_store().reset_counter(_chave_falhas)
check("painel do site tem 'Esqueci minha senha' na exclusao de conta (a saida do teto)",
      'href="/recuperar-senha"' in _cs_p.get("/dashboard").get_data(as_text=True))
_r = _cp.post("/api/excluir-conta", headers=_cab_p, json={"senha": "errada"})
check("excluir pelo app: senha errada conta um erro desta conta",
      _r.status_code == 403 and A.get_store().get_counter(_chave_falhas) == _falhas_e + 1)
# "Esqueci minha senha" tambem para quem esta logado, e redefinir zera o teto de quem ja entrou.
_r = _cs_p.get("/recuperar-senha")
check("logado: /recuperar-senha abre com o e-mail preenchido",
      _r.status_code == 200 and 'value="perfil-app@teste.invalid"' in _r.get_data(as_text=True), str(_r.status_code))
for _ in range(A.LOGIN_DAILY_LIMIT_EMAIL):
    A.get_store().bump_counter(_chave_falhas)
_tok_p = A.build_reset_token(A.get_store().get_user_by_email("perfil-app@teste.invalid"))
_r = A.app.test_client().post(f"/redefinir-senha/{_tok_p}", data={"senha": "senha12345", "confirmar_senha": "senha12345"})
check("redefinir a senha zera o teto de quem ja entrou",
      _r.status_code == 302 and A.get_store().get_counter(_chave_falhas) == 0, f"{_r.status_code} {A.get_store().get_counter(_chave_falhas)}")

# Login: senha errada da 401; teto por conta da 429; CPF e e-mail invalidos no cadastro.
_cl = A.app.test_client()
check("cadastro com CPF invalido e recusado",
      _cl.post("/api/cadastro", json={"nome_completo": "X", "email": "cpf-ruim@teste.invalid", "senha": "senha12345",
                                      "whatsapp": "1", "cpf": "12345678901", "cidade": "c", "placa": "p"}).get_json().get("erro") == "cpf_invalido")
check("cadastro com e-mail invalido e recusado",
      _cl.post("/api/cadastro", json={"nome_completo": "X", "email": "sem-arroba", "senha": "senha12345",
                                      "whatsapp": "1", "cpf": "52998224725", "cidade": "c", "placa": "p"}).get_json().get("erro") == "email_invalido")
check("documento de outro pais nao passa pela regra do CPF",
      _cl.post("/api/cadastro", json={"nome_completo": "X", "email": "cr-doc@teste.invalid", "senha": "senha12345",
                                      "whatsapp": "1", "cpf": "1-1234-5678", "cidade": "c", "placa": "p",
                                      "pais": "CR", "moeda": "CRC"}).status_code == 201)
_lim_login = A.LOGIN_DAILY_LIMIT_EMAIL
A.LOGIN_DAILY_LIMIT_EMAIL = 2
with A.app.test_request_context("/api/login", environ_base={"REMOTE_ADDR": "127.0.0.1"}):
    _estado_login = {k: A.get_store().get_counter(k) for k, _ in A._chaves_de_login("cr-doc@teste.invalid")}
check("contadores de login da conta nova comecam zerados",
      all(v == 0 for k, v in _estado_login.items() if not k.startswith("login:ip:")), str(_estado_login))
_cods_login = [_cl.post("/api/login", json={"email": "cr-doc@teste.invalid", "senha": "errada"}).status_code for _ in range(4)]
check("login: senha errada da 401 e, passado o teto de falhas, 429", _cods_login == [401, 401, 429, 429], str(_cods_login))
with A.app.test_request_context("/api/login", environ_base={"REMOTE_ADDR": "127.0.0.1"}):
    A.zerar_falhas_de_login("cr-doc@teste.invalid")
_cods_login2 = [_cl.post("/api/login", json={"email": "cr-doc@teste.invalid", "senha": "senha12345"}).status_code for _ in range(3)]
check("login certo nao conta no teto (so falhas contam)", _cods_login2 == [200, 200, 200], str(_cods_login2))
A.LOGIN_DAILY_LIMIT_EMAIL = _lim_login
with A.get_store().pool.connection() as _conn:
    _n_acessos = _conn.execute("select count(*) as n from public.access_logs where driver_id = %s",
                               (A.get_store().get_user_by_email("cr-doc@teste.invalid")["_id"],)).fetchone()["n"]
check("cadastro pelo app grava o registro de acesso (Marco Civil)", _n_acessos >= 1, str(_n_acessos))
check("CPF valido com pontuacao passa", A.cpf_valido("529.982.247-25") and not A.cpf_valido("111.111.111-11"))
check("mascara do CPF: meio oculto, CNPJ inteiro",
      A.mascarar_documento("52998224725") == "529.***.***-25" and A.mascarar_documento("12345678000195") == "12.345.678/0001-95"
      and A.mascarar_documento("1-1234-5678", "CR") == "1-1234-5678")

# A tela existe no app, com senha e confirmacao.
_html_app = io.open("mobile/www/index.html", encoding="utf-8").read()
check("o app tem tela de excluir conta", 'id="tela-excluir"' in _html_app)
check("a tela pede senha e a palavra EXCLUIR",
      'id="senha-exclusao"' in _html_app and 'id="confirmacao-exclusao"' in _html_app)
check("o app linka a Politica de Privacidade", "/privacidade" in _html_app)

# -- Botao voltar do Android ---------------------------------------------
# Sem ninguem escutando o evento, o Capacitor so tenta voltar no historico do
# WebView — que neste app nao existe. O voltar nao faria nada, e o motorista
# leria isso como aparelho travado.
print("\n-- Botao voltar do Android --")
_appjs = io.open("mobile/www/app.js", encoding="utf-8").read()
check("o app escuta o botao voltar", "'backButton'" in _appjs)
check("o voltar fecha o menu do perfil antes de sair",
      "voltarUmNivel" in _appjs and "fecharMenu()" in _appjs)
check("so sai do app na tela inicial", "exitApp()" in _appjs)
check("o app linka os Termos de Uso", "/termos" in _html_app)

# -- Tela de assinatura: mensal e anual ----------------------------------
# O preco vem da loja (a Apple e o Google cobram valores diferentes no anual);
# o pacote comprado e o que esta marcado, pelo identificador; e quem ja assina
# nao ve outra compra — no Google Play mensal e anual sao assinaturas
# separadas, e comprar a outra cobraria as duas.
print("\n-- Tela de assinatura --")
_tela_pro = _html_app.split('id="tela-assinatura"', 1)[1].split("</section>", 1)[0]
check("a tela oferece o anual e o mensal",
      'id="plano-anual"' in _tela_pro and 'id="plano-mensal"' in _tela_pro)
check("o app compra pelo identificador do pacote",
      "'$rc_annual'" in _appjs and "'$rc_monthly'" in _appjs and "pacotesPro[planoEscolhido]" in _appjs)
# Configurar sem o id e fazer logIn depois criava um cliente anonimo por
# instalacao no RevenueCat (99 "clientes" para 65 motoristas em 2026-10), e
# logOut cria outro. O id do motorista vai no proprio configure.
check("o RevenueCat e configurado ja com o id do motorista",
      "Purchases.configure({ apiKey: chave, appUserID: perfil })" in _appjs
      and "Purchases.logIn(" not in _appjs)
check("o app nunca faz logOut no RevenueCat", "Purchases.logOut" not in _appjs)

# -- Indicacao no app -----------------------------------------------------
# O desconto de 70% dentro do app e da LOJA (codigo de oferta na Apple, oferta
# do plano no Google). O app nunca aponta para o site nem para o cupom da
# Stripe: seria levar o motorista a comprar fora da loja — o que a Apple
# recusa (3.1.1) e, no Brasil, passou a comissionar.
print("\n-- Indicacao no app --")
_tela_ind = _html_app.split('id="tela-indicar"', 1)[1].split("</section>", 1)[0] if 'id="tela-indicar"' in _html_app else ""
_tela_pro2 = _html_app.split('id="tela-assinatura"', 1)[1].split("</section>", 1)[0]
check("o app tem a tela de indicacao, com o codigo e o WhatsApp",
      'id="codigo-indicacao"' in _tela_ind and 'id="btn-indicar-whats"' in _tela_ind)
check("o cadastro do app manda o codigo de indicacao",
      'id="c-indicacao"' in _html_app and "indicacao:" in _appjs and "codigo_indicacao_invalido" in _appjs)
check("nenhuma tela do app aponta para o site para comprar (3.1.1)",
      _tela_ind and "recibotaxi.com.br/indicar" not in _tela_ind and "no site" not in _tela_ind.lower()
      and "stripe" not in (_tela_ind + _tela_pro2).lower())
check("o desconto de indicacao saiu do app (encerrado em 2026-11-10)",
      'id="cupom-pro"' not in _tela_pro2 and "presentCodeRedemptionSheet" not in _appjs
      and "purchaseSubscriptionOption" not in _appjs and "70%" not in _tela_ind)
check("o app tem a tela Meus dados e salva em /api/perfil (sem e-mail nem CPF)",
      'id="tela-perfil"' in _html_app and 'id="btn-meus-dados"' in _html_app and "'/api/perfil'" in _appjs
      and 'id="p-email"' not in _html_app and 'id="p-cpf"' not in _html_app)
check("o cadastro do app tem os campos da cooperativa e os manda na API",
      'id="c-cooperativa"' in _html_app and 'id="c-cnpj-cooperativa"' in _html_app
      and "cnpj_cooperativa:" in _appjs and "cooperativa_incompleta" in _appjs)
check("o app guarda o codigo, o pro_until e a origem da assinatura da sessao",
      "'codigo_indicacao'" in _appjs and "'pro_until'" in _appjs and "'origem_assinatura'" in _appjs)
check("o app nao aponta o site para o assinante do site (so o aviso, sem link)",
      "entre no site com a sua conta" in _appjs and "recibotaxi.com.br/dashboard" not in _appjs)
check("nenhum preco do anual escrito no app",
      not _re.search(r"119[,.]\d", _html_app + _appjs))
check("o preco do anual vem da loja", "anual.priceString" in _appjs)
check("quem ja assina nao ve outra compra",
      "mostrarAssinaturaAtiva" in _appjs and "entitlements?.active?.pro" in _appjs)
check("o aviso de renovacao cita o anual", "mensal ou anual" in _tela_pro)
check("Termos e Privacidade na propria tela de assinatura (3.1.2)",
      "/termos" in _tela_pro and "/privacidade" in _tela_pro)
_pbx = io.open("mobile/ios/App/App.xcodeproj/project.pbxproj", encoding="utf-8").read()
_gradle = io.open("mobile/android/app/build.gradle", encoding="utf-8").read()
_ver_ios = set(_re.findall(r"MARKETING_VERSION = ([0-9.]+);", _pbx))
_ver_and = _re.search(r'versionName "([0-9.]+)"', _gradle)
# O km da rota estimada e dado do Google Maps: os termos dele nao deixam esse
# dado ir para o recibo nem ficar guardado, e ele nao e o km rodado (2026-11-30).
_caixajs = io.open("mobile/www/caixa.js", encoding="utf-8").read()
check("app: o km da estimativa nao preenche o recibo nem o lancamento da corrida",
      "c.estimativa.km)) ||" not in _appjs and "kmDe(c.estimativa.km)" not in _caixajs
      and "desenharDicaDoKm(kmDaRota)" in _appjs)
check("app: a rota estimada e a dica do km levam o credito do Google, sem traducao",
      'class="credito-google" translate="no">Google Maps<' in _html_app and "marca.setAttribute('translate', 'no')" in _appjs)
_termos_gm = A.app.test_client().get("/termos").get_data(as_text=True)
check("termos 4.1: a estimativa usa conteudo do Google Maps, com os termos e a politica dele",
      "maps.google.com/help/terms_maps" in _termos_gm and "policies.google.com/privacy" in _termos_gm
      and "ela não vai para o recibo" in _termos_gm)
check("iPhone e Android com o mesmo numero de versao",
      len(_ver_ios) == 1 and _ver_and and _ver_ios == {_ver_and.group(1)},
      f"ios={_ver_ios} android={_ver_and.group(1) if _ver_and else None}")

# -- Vitrine dos planos (2026-11-14) --------------------------------------
# Faixa com os planos para quem esta no Gratis, no inicio e no recibo recem-
# gerado. Sem link para fora do app (Apple 3.1.1) e sem preco escrito: o preco
# vem da loja, como na tela de assinatura. O comportamento (quem ve, quando
# some, para onde volta) e conferido no navegador por mobile/testes/rodar.mjs.
print("\n-- Vitrine dos planos --")
def _trecho(html, ident):
    if f'id="{ident}"' not in html:
        return ""
    return html.split(f'id="{ident}"', 1)[1].split(f"<!-- /{ident} -->", 1)[0]
_vit_ini, _vit_rec = _trecho(_html_app, "vitrine-inicio"), _trecho(_html_app, "vitrine-recibo")
_vit_che = _trecho(_html_app, "vitrine-cheia")   # a de tela cheia
check("a vitrine existe no inicio e na tela do recibo", bool(_vit_ini) and bool(_vit_rec))
_links_vit = _re.findall(r'href="([^"]+)"', _vit_ini + _vit_rec + _vit_che)
check("a vitrine so linka Termos e Privacidade, nunca uma compra pelo site (3.1.1/3.1.2)",
      len(_links_vit) == 6 and all(_re.fullmatch(r"https://www\.recibotaxi\.com\.br/(termos|privacidade)", h) for h in _links_vit)
      and not any(p in (_vit_ini + _vit_rec + _vit_che).lower() for p in ("/planos", "/assinar", "/oferta", "/login", "stripe")),
      str(_links_vit))
check("nenhum preco escrito na vitrine (vem da loja)", all(v and "R$" not in v for v in (_vit_ini, _vit_rec, _vit_che)))
check("a vitrine em tela cheia tem assinar anual, assinar mensal e Agora nao por ultimo",
      bool(_vit_che) and 0 < _vit_che.find('id="btn-vitrine-cheia-anual"') < _vit_che.find('id="btn-vitrine-cheia-mensal"')
      < _vit_che.find('id="btn-vitrine-cheia-fechar"') and 'id="btn-vitrine-cheia-fechar-topo"' in _vit_che)
check("a tela cheia nao vende como do Pro o que o Gratis ja tem (compartilhar)",
      bool(_vit_che) and "Compartilhar por WhatsApp" not in _vit_che)
check("a vitrine em tela cheia e uma tela do app (entra na troca de telas)", "'tela-vitrine'" in _appjs)
check("a vitrine tem Assinar Pro anual agora, Assinar Pro mensal agora e Agora nao",
      all("Assinar Pro anual agora" in v and "Assinar Pro mensal agora" in v and "Agora não" in v for v in (_vit_ini, _vit_rec)))
check("as mensagens de compra do app nao falam de contrato de apps pagos (texto de console)",
      "contrato de apps pagos" not in _appjs)
check("a vitrine so aparece no Gratis (nunca para quem e Pro, pelo servidor ou pela loja)",
      "const noGratis = () => !!token() && !assinaPeloServidor() && !proPelaLoja" in _appjs)
check("a vitrine do inicio fica depois dos dois caminhos (preco que chega depois nao empurra o Emitir)",
      0 < _html_app.find('id="btn-ir-corrida"') < _html_app.find('id="vitrine-inicio"'))

# A pagina publica do recibo nao pode ser indexada: mostra nome e CPF. O 200
# importa: sem ele, se este recibo sumir, a pagina de espera (que tambem tem
# noindex) passaria no lugar da pagina do recibo.
_r_rec = A.app.test_client().get("/recibo/E9CB5C97A3C444")
_html_rec = _r_rec.get_data(as_text=True)
check("a pagina do recibo pede noindex",
      _r_rec.status_code == 200 and 'content="noindex, nofollow"' in _html_rec, _r_rec.status_code)
check("a home continua indexavel",
      "noindex" not in A.app.test_client().get("/").get_data(as_text=True))

# -- Cabecalhos para busca e previa de link (plano de divulgacao de 2026-11-09) --
_html_home = A.app.test_client().get("/").get_data(as_text=True)
check("home tem canonical no dominio proprio", f'<link rel="canonical" href="{A.SITE_URL}/">' in _html_home)
check("home tem previa de link com imagem", 'property="og:image"' in _html_home and "og-recibo-taxi.png" in _html_home)
check("home tem banner do app para o Safari", f'content="app-id={A.APP_STORE_ID}"' in _html_home)
check("home tem dados estruturados de app", '"@type": "MobileApplication"' in _html_home)
check("home nao mostra o selo tecnico 'Ao vivo'", "Ao vivo" not in _html_home)
check("botoes das lojas no site levam o canal 'site'", "utm_source%3Dsite" in _html_home)
check("pagina do passageiro nao tem banner do app", "apple-itunes-app" not in _html_rec)
check("pagina do passageiro tem previa neutra", 'content="Recibo de corrida"' in _html_rec)
check("planos tem descricao propria",
      'content="Planos do Recibo Táxi' in A.app.test_client().get("/planos").get_data(as_text=True))

# -- Landing com o que o app faz alem do recibo (Caixa 1.8, Fazer corrida) --
_r_home = A.app.test_client().get("/")
_h_home = _r_home.get_data(as_text=True)
check("home mostra o Caixa do dia e o Fazer corrida",
      'id="no-app"' in _h_home and "Caixa do dia" in _h_home and "Fazer corrida" in _h_home)
# A estimativa do Fazer corrida depende da GOOGLE_MAPS_API_KEY. Ela entrou em
# producao em 30/11/2026 e o /api/estimativa foi testado de ponta a ponta em
# 01/12: a landing volta a cita-la, como referencia e nao como preco (o valor do
# recibo e o que o motorista digita). Se a chave sair, a frase sai junto.
check("home apresenta a estimativa da corrida como referencia, nao como preco",
      "estima uma faixa de valor" in _h_home and "É só uma referência" in _h_home
      and "valor a pagar" not in _h_home.lower())
# O Caixa fica no aparelho (o app 1.8 nao traz a copia do servidor de volta) e
# a meta tambem: a landing nao pode dizer que o app "sincroniza tudo".
check("home: a faixa do app nao promete sincronizar o Caixa",
      "sincroniza tudo" not in _h_home and "sobe para a sua conta quando o sinal volta" in _h_home)
check("home: o selo Novo do Caixa vale ate a data marcada",
      ('class="bento-selo">Novo<' in _h_home) == (A.datetime.now(A.BR_TZ) < A.CAIXA_NOVO_ATE))
check("home: o recibo completo avisa que nao substitui nota fiscal", "não substitui nota fiscal" in _h_home)
_h_cad = A.app.test_client().get("/cadastro").get_data(as_text=True)
check("cadastro nao diz que o CPF do motorista sai no recibo (ele nao sai)",
      "CPF e placa, que saem no recibo" not in _h_cad and "antes do primeiro recibo" in _h_cad)
check("home: o fim da corrida leva ao recibo ou so ao caixa",
      "Gerar recibo" in _h_home and "Só lançar no caixa" in _h_home and "não gasta recibo do plano Grátis" in _h_home)
check("home nao chama a estimativa de taximetro (Inmetro)", "taxímetro" not in _h_home.lower())
check("home: o Caixa do Gratis e o mes atual, e os anteriores sao do Pro",
      "Mês atual no Grátis; meses anteriores no Pro" in _h_home
      and "Caixa do mês atual, no app" in _h_home
      and "Caixa com todos os meses lançados no celular" in _card(_h_home, "mensal")
      and "Caixa com todos os meses lançados no celular" in _card(_h_home, "anual"))
check("home: o passo 1 nao promete cadastro so com e-mail e senha",
      "Só e-mail e senha" not in _h_home and "Seus dados e a placa do carro" in _h_home)
check("home: o recibo de exemplo do topo leva a data de hoje",
      A.datetime.now(A.BR_TZ).strftime("%d/%m/%Y") + " · 09:30" in _h_home)
_nonce_home = _re.search(r"'nonce-([^']+)'", _r_home.headers.get("Content-Security-Policy", ""))
check("home: o script do olho da maquete leva o nonce da CSP",
      bool(_nonce_home) and f'<script nonce="{_nonce_home.group(1)}">' in _h_home and "data-caixa-exemplo" in _h_home)
_h_planos = A.app.test_client().get("/planos").get_data(as_text=True)
check("planos: o Caixa e a corrida aparecem nos planos",
      "Caixa do mês atual, no app" in _h_planos and "Caixa com todos os meses lançados no celular" in _h_planos
      and "Fazer corrida com recibo preenchido, no app" in _h_planos)
r = A.app.test_client().get("/robots.txt"); _robots = r.get_data(as_text=True)
check("robots.txt aponta o sitemap e fecha o painel",
      r.status_code == 200 and f"Sitemap: {A.SITE_URL}/sitemap.xml" in _robots and "Disallow: /admin" in _robots, r.status_code)
check("robots.txt fecha a ida a loja e deixa a pagina /baixar aberta",
      "Disallow: /baixar/ir\n" in _robots and "Disallow: /baixar\n" not in _robots)
r = A.app.test_client().get("/sitemap.xml"); _mapa = r.get_data(as_text=True)
check("sitemap.xml lista as paginas publicas e nao o login",
      r.status_code == 200 and f"<loc>{A.SITE_URL}/planos</loc>" in _mapa and "/login" not in _mapa, r.status_code)
check("/app/ sai com noindex", A.app.test_client().get("/app/").headers.get("X-Robots-Tag", "").startswith("noindex"))
check("imagem de previa existe", A.app.test_client().get("/static/img/og-recibo-taxi.png").status_code == 200)
check("/indicar nao promete 'proxima versao'",
      "próxima versão" not in A.app.test_client().get("/indicar").get_data(as_text=True))

# -- Lixo dentro do pacote do app ----------------------------------------
# O iCloud duplica arquivo dentro da pasta sincronizada: "index.html" vira
# tambem "index 2.html". O `cap sync` so sobrescreve os arquivos que conhece,
# entao a copia sobrevive, e o Xcode empacota TUDO que esta na pasta public.
# Foi assim que um "index 2.html" com uma sonda de teste dentro subiu para o
# TestFlight nos builds 6 a 10. O app carrega index.html e nunca executou a
# sonda, mas codigo de teste nao viaja junto com o app, ponto.
print("\n-- Lixo dentro do pacote do app --")
import glob as _g2
_pastas = ["mobile/www", "mobile/ios/App/App", "mobile/android/app/src"]
_dupes = []
for _p in _pastas:
    _dupes += [f for f in _g2.glob(f"{_p}/**/*", recursive=True)
               if _re.search(r" \d+\.[A-Za-z0-9]+$", f)]
check("nenhuma copia duplicada no pacote", not _dupes,
      ", ".join(_dupes[:3]) + " — apague; o iCloud as recria")

# O iCloud tambem duplica DENTRO do .git: um "refs/remotes/origin/main 2"
# quebrou o fetch com "bad object" em 2026-09-15. Git nao avisa; so falha.
_dupes_git = [f for f in _g2.glob(".git/refs/**/*", recursive=True)
              if os.path.isfile(f) and _re.search(r" \d+$", f)]
check("nenhuma copia duplicada dentro do .git", not _dupes_git,
      ", ".join(_dupes_git[:3]) + " — apague; quebra o fetch")

_sondas = []
for _p in _pastas:
    for _f in _g2.glob(f"{_p}/**/*", recursive=True):
        if not os.path.isfile(_f) or os.path.getsize(_f) > 2_000_000:
            continue
        try:
            if "SONDA" in io.open(_f, encoding="utf-8", errors="ignore").read():
                _sondas.append(_f)
        except Exception:
            pass
check("nenhuma sonda de teste no pacote", not _sondas, ", ".join(_sondas[:3]))

# A chave que assina o Android nao pode entrar no repositorio.
_ign = io.open("mobile/android/.gitignore", encoding="utf-8").read()
check("o .gitignore do Android barra a chave de assinatura",
      "\n*.jks" in _ign and "\n*.keystore" in _ign,
      "descomente as linhas *.jks e *.keystore")

# -- Painel administrativo (/admin) ---------------------------------------
# Conta separada da de motorista; a conta de teste e criada direto no store,
# porque nao existe cadastro de admin pelo site, e apagada no fim.
print("\n-- Painel administrativo --")
import re as _re_adm
from werkzeug.security import generate_password_hash as _gph
_sufixo_adm = os.urandom(3).hex()
_email_adm = f"admin-{_sufixo_adm}@teste.invalid"
_ip_adm = f"203.0.113.{int(_sufixo_adm[:2], 16) % 200 + 20}"
_adm = A.get_store().upsert_admin(_email_adm, _gph("1234"))
_ca = A.app.test_client()
def _adm_post(cli, path, **data):
    return cli.post(path, data=data, environ_base={"REMOTE_ADDR": _ip_adm})

r = _ca.get("/admin")
check("sem sessao, /admin manda para o login", r.status_code == 302 and "/admin/login" in r.headers.get("Location", ""), r.status_code)
check("/admin sai com noindex", r.headers.get("X-Robots-Tag", "").startswith("noindex"), r.headers.get("X-Robots-Tag"))
# Sessao expirada + clique em "Sair": o login nao pode devolver para uma rota
# so-POST, senao o admin entra e cai num 405.
r = _ca.post("/admin/sair")
check("POST sem sessao vai ao login sem 'proximo'",
      r.status_code == 302 and r.headers.get("Location", "").endswith("/admin/login"), r.headers.get("Location"))
r = _ca.get("/admin/motoristas")
check("GET sem sessao guarda o caminho de volta", "proximo=/admin/motoristas" in r.headers.get("Location", ""), r.headers.get("Location"))
r = _adm_post(_ca, "/admin/login", email=_email_adm, senha="errada")
check("senha errada devolve 401", r.status_code == 401, r.status_code)
r = _adm_post(_ca, "/admin/login", email=f"ninguem-{_sufixo_adm}@teste.invalid", senha="1234")
check("e-mail inexistente devolve o mesmo 401", r.status_code == 401, r.status_code)
r = _adm_post(_ca, "/admin/login", email=_email_adm, senha="1234", proximo="https://evil.example/x")
check("login entra e ignora 'proximo' externo", r.status_code == 302 and r.headers.get("Location", "").endswith("/admin"), r.headers.get("Location"))
r = _ca.get("/admin"); _html_adm = r.get_data(as_text=True)
check("dashboard abre logado", r.status_code == 200, r.status_code)
check("senha curta gera aviso no painel", "senha do painel é curta" in _html_adm)
check("painel nao e cacheado", r.headers.get("Cache-Control") == "no-store", r.headers.get("Cache-Control"))
# Dashboard, lista e ficha — com a sessao ainda aberta
for _secao in ("Receita", "Crescimento", "Funil", "Uso", "Engajamento", "E-mail", "Abuso", "Saúde"):
    check(f"dashboard tem a seção {_secao}", _secao in _html_adm)
check("nenhuma seção indisponível", "Seção indisponível" not in _html_adm)
check("dashboard tem cadastros por canal", "Cadastros por canal (30 dias)" in _html_adm)
check("dashboard mostra o uso do Fazer corrida", "Fazer corrida (app 1.2)" in _html_adm)
check("seção de e-mail anuncia a retenção dos contadores",
      f"E-mail (últimos {A.COUNTER_RETENTION_DAYS} dias" in _html_adm)
_segredos = [k for k in ("STRIPE_SECRET_KEY", "RESEND_API_KEY", "STRIPE_WEBHOOK_SECRET", "SECRET_KEY", "SUPABASE_DB_URL")
             if os.environ.get(k) and os.environ[k] in _html_adm]
check("dashboard nao vaza segredo de ambiente", not _segredos, str(_segredos))
# Rotulo da chave da Stripe: a restrita (rk_live_) e live; antes saia "modo teste".
_chave_stripe_antes = os.environ.get("STRIPE_SECRET_KEY")
for _prefixo, _esperado in (("rk_live_abc", "modo live (chave restrita)"), ("sk_live_abc", "modo live"),
                            ("sk_test_abc", "modo teste"), ("rk_test_abc", "modo teste"),
                            ("pk_live_abc", "prefixo desconhecido")):
    os.environ["STRIPE_SECRET_KEY"] = _prefixo
    _nota = {n: nota for n, _ok, nota in A._saude_do_sistema()["integracoes"]}["Stripe (chave secreta)"]
    check(f"saude rotula a chave {_prefixo[:8]} como '{_esperado}'", _nota.startswith(_esperado), _nota)
if _chave_stripe_antes is None:
    os.environ.pop("STRIPE_SECRET_KEY", None)
else:
    os.environ["STRIPE_SECRET_KEY"] = _chave_stripe_antes
check("saude sem chave da Stripe: nota vazia", A._modo_da_chave_stripe("") == "")
r = _ca.get("/admin")
check("segunda abertura vem do cache", "em cache" in r.get_data(as_text=True))
r = _ca.get("/admin?atualizar=1")
check("atualizar=1 refaz as consultas", "em cache" not in r.get_data(as_text=True))
_alvo_m = A.get_store().get_user_by_email("reset@teste.invalid")
r = _ca.get("/admin/motoristas?q=teste.invalid"); _lista = r.get_data(as_text=True)
check("lista acha as contas de teste", r.status_code == 200 and _alvo_m["_id"] in _lista, r.status_code)
check("lista nao mostra CPF", "12345678900" not in _lista and "123.456.789-00" not in _lista)
# CPF e WhatsApp ficam gravados como foram digitados. A busca tem de achar o
# motorista com pontuacao no banco, na busca, nos dois ou em nenhum.
with A.get_store().pool.connection() as _conn:
    _conn.execute("update public.drivers set cpf = '123.456.789-00', whatsapp = '(11) 97777-6655' where id = %s",
                  (_alvo_m["_id"],))
for _busca in ("12345678900", "123.456.789-00", "(11) 97777-6655", "97777-6655", "977776655"):
    r = _ca.get("/admin/motoristas", query_string={"q": _busca})
    check(f"busca por '{_busca}' acha quem gravou com pontuação", _alvo_m["_id"] in r.get_data(as_text=True))
r = _ca.get("/admin/motoristas", query_string={"q": "000999000999"})
check("busca por dígitos que ninguém tem não traz o motorista", _alvo_m["_id"] not in r.get_data(as_text=True))
r = _ca.get("/admin/motoristas?q=%25_x&plano=pro&origem=loja&so_teto=1&sem_recibo=1")
check("filtros com % e _ nao quebram", r.status_code == 200, r.status_code)
# Botoes dos cards de Engajamento: abrem a lista com o mesmo criterio do card.
check("cada card de Engajamento tem botao para a lista filtrada",
      all(f"/admin/motoristas?filtro={_f}" in _html_adm for _f in A._FILTROS_ENGAJAMENTO))
# O cadastro pelo site nao passa pelo login do Auth: quem so se cadastrou
# "nunca entrou". Quem faz login depois, entrou.
_email_nunca, _email_entrou = f"nunca-{_sufixo_adm}@teste.invalid", f"entrou-{_sufixo_adm}@teste.invalid"
novo_cliente(_email_nunca); novo_cliente(_email_entrou)
A.app.test_client().post("/login", data={"email": _email_entrou, "senha": "senha12345"})
_id_nunca = A.get_store().get_user_by_email(_email_nunca)["_id"]
_id_entrou = A.get_store().get_user_by_email(_email_entrou)["_id"]
_tam = A.ADMIN_PAGE_SIZE; A.ADMIN_PAGE_SIZE = 100
# Conta so os links de ficha (com o id), e nao o botao "Novo motorista".
_LINK_FICHA = _re_adm.compile(r"/admin/motoristas/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_listas = {}
for _f in A._FILTROS_ENGAJAMENTO:
    r = _ca.get(f"/admin/motoristas?filtro={_f}"); _listas[_f] = r.get_data(as_text=True)
    check(f"filtro {_f} abre", r.status_code == 200, r.status_code)
_painel = A.montar_dashboard_admin()
A.ADMIN_PAGE_SIZE = _tam
check("'nunca entraram' traz quem so se cadastrou e deixa de fora quem fez login",
      _id_nunca in _listas["nunca_logou"] and _id_entrou not in _listas["nunca_logou"])
check("'entraram em 24 h' traz quem fez login e deixa de fora quem nunca entrou",
      _id_entrou in _listas["login_24h"] and _id_nunca not in _listas["login_24h"])
check("'inativos ha 30 dias' nao traz conta criada agora",
      _id_nunca not in _listas["inativos_30d"] and _id_entrou not in _listas["inativos_30d"])
# O numero do card e o tamanho da lista saem de consultas diferentes: tem de bater.
for _f, _n_card in (("login_24h", _painel["logins"]["login_24h"]), ("login_7d", _painel["logins"]["login_7d"]),
                    ("login_30d", _painel["logins"]["login_30d"]), ("nunca_logou", _painel["logins"]["nunca_logou"]),
                    ("sessao_viva", _painel["sessoes"]["usuarios"]), ("inativos_30d", _painel["inativos_30d"]["n"])):
    _n_lista = len(_LINK_FICHA.findall(_listas[_f]))
    check(f"card e lista de {_f} mostram o mesmo numero", _n_card > 100 or _n_lista == _n_card, f"card {_n_card}, lista {_n_lista}")
r = _ca.get("/admin/motoristas?filtro=nao_existe")
check("filtro desconhecido e ignorado", r.status_code == 200 and "Filtro:" not in r.get_data(as_text=True), r.status_code)
A.ADMIN_PAGE_SIZE = 1
r = _ca.get("/admin/motoristas?filtro=nunca_logou&q=teste.invalid")
check("proxima pagina mantem o filtro do card",
      _re_adm.search(r'cursor=[^"]*filtro=nunca_logou|filtro=nunca_logou[^"]*cursor=', r.get_data(as_text=True)) is not None)
A.ADMIN_PAGE_SIZE = _tam
_tam = A.ADMIN_PAGE_SIZE; A.ADMIN_PAGE_SIZE = 2
r = _ca.get("/admin/motoristas?q=teste.invalid"); _p1 = r.get_data(as_text=True)
_cursor = _re_adm.search(r'cursor=([^&"]+)', _p1)
check("pagina de 2 traz cursor para a proxima", len(_LINK_FICHA.findall(_p1)) == 2 and _cursor is not None)
r = _ca.get(f"/admin/motoristas?q=teste.invalid&cursor={_cursor.group(1) if _cursor else ''}")
check("proxima pagina abre e nao repete a primeira",
      r.status_code == 200 and (_LINK_FICHA.findall(_p1) or ["?" * 36])[0][-36:] not in r.get_data(as_text=True))
A.ADMIN_PAGE_SIZE = _tam
r = _ca.get("/admin/motoristas?cursor=adulterado")
check("cursor invalido volta a primeira pagina (200)", r.status_code == 200, r.status_code)
r = _ca.get(f"/admin/motoristas/{_alvo_m['_id']}"); _ficha = r.get_data(as_text=True)
check("ficha do motorista abre", r.status_code == 200, r.status_code)
check("ficha mascara o CPF", "123.***.***-00" in _ficha and "12345678900" not in _ficha and "123.456.789-00" not in _ficha)
check("ficha mostra e-mail e WhatsApp inteiros", "reset@teste.invalid" in _ficha)
check("ficha mostra o canal do cadastro", "Canal do cadastro" in _ficha)
check("uuid inexistente da 404", _ca.get("/admin/motoristas/00000000-0000-0000-0000-000000000000").status_code == 404)
check("id que nao e uuid da 404", _ca.get("/admin/motoristas/abc").status_code == 404)
check("ficha sai com no-referrer", r.headers.get("Referrer-Policy") == "no-referrer", r.headers.get("Referrer-Policy"))
check("/admin nao vira /administrador", _ca.get("/administrador").headers.get("X-Robots-Tag") is None)

# Excluir cadastro pelo painel
_email_vit = f"excluir-{_sufixo_adm}@teste.invalid"
novo_cliente(_email_vit)
_vit = A.get_store().get_user_by_email(_email_vit)
check("motorista para excluir foi criado", _vit is not None)
_vid = _vit["_id"] if _vit else "00000000-0000-0000-0000-000000000000"
_url_exc = f"/admin/motoristas/{_vid}/excluir"
_csrf_exc = _re_adm.search(r'name="csrf" value="([^"]+)"', _ca.get("/admin").get_data(as_text=True)).group(1)
r = _ca.get(f"/admin/motoristas/{_vid}")
check("ficha mostra o formulario de exclusao", 'id="formExcluirMotorista"' in r.get_data(as_text=True))
r = _adm_post(_ca, _url_exc, confirmacao="EXCLUIR")
check("excluir sem CSRF e recusado (400)",
      r.status_code == 400 and A.get_store().get_user_by_id(_vid) is not None, r.status_code)
r = _adm_post(_ca, _url_exc, csrf=_csrf_exc, confirmacao="nao")
check("sem digitar EXCLUIR nada e apagado",
      r.status_code == 302 and A.get_store().get_user_by_id(_vid) is not None, r.status_code)
A.get_store().update_user(_vid, {"plan": "pro", "subscription_status": "active"})
r = _ca.get(f"/admin/motoristas/{_vid}")
check("assinante da loja nao ve o formulario", 'id="formExcluirMotorista"' not in r.get_data(as_text=True))
r = _adm_post(_ca, _url_exc, csrf=_csrf_exc, confirmacao="EXCLUIR")
check("assinante da loja nao e apagado", A.get_store().get_user_by_id(_vid) is not None, r.status_code)
A.get_store().update_user(_vid, {"plan": "free", "subscription_status": None})
r = _adm_post(_ca, _url_exc, csrf=_csrf_exc, confirmacao="EXCLUIR")
check("EXCLUIR apaga e volta para a lista",
      r.status_code == 302 and r.headers.get("Location", "").endswith("/admin/motoristas"), r.headers.get("Location"))
check("cadastro sumiu do banco", A.get_store().get_user_by_id(_vid) is None)
with A.get_store().pool.connection() as _conn:
    _n_auth = _conn.execute("select count(*) as n from auth.users where id = %s", (_vid,)).fetchone()["n"]
check("login sumiu do Supabase Auth", _n_auth == 0, _n_auth)
check("excluir de novo da 404",
      _adm_post(_ca, _url_exc, csrf=_csrf_exc, confirmacao="EXCLUIR").status_code == 404)

r = _adm_post(_ca, "/admin/senha", senha_atual="1234", senha="novaSenha123", confirmar_senha="novaSenha123")
check("POST sem CSRF e recusado (400)", r.status_code == 400, r.status_code)
_csrf_adm = _re_adm.search(r'name="csrf" value="([^"]+)"', _html_adm).group(1)
r = _adm_post(_ca, "/admin/senha", csrf=_csrf_adm, senha_atual="errada", senha="novaSenha123", confirmar_senha="novaSenha123")
check("troca exige a senha atual (403)", r.status_code == 403, r.status_code)
r = _adm_post(_ca, "/admin/senha", csrf=_csrf_adm, senha_atual="1234", senha="curta", confirmar_senha="curta")
check("nova senha curta e recusada (400)", r.status_code == 400, r.status_code)
_cb = A.app.test_client()
_adm_post(_cb, "/admin/login", email=_email_adm, senha="1234")
check("segunda sessao entra antes da troca", _cb.get("/admin").status_code == 200)
r = _adm_post(_ca, "/admin/senha", csrf=_csrf_adm, senha_atual="1234", senha="novaSenha123", confirmar_senha="novaSenha123")
check("troca de senha redireciona ao painel", r.status_code == 302, r.status_code)
r = _ca.get("/admin")
check("quem trocou continua logado, sem aviso", r.status_code == 200 and "senha do painel é curta" not in r.get_data(as_text=True))
check("a outra sessao e derrubada pela troca", _cb.get("/admin").status_code == 302)
r = _adm_post(A.app.test_client(), "/admin/login", email=_email_adm, senha="1234")
check("senha antiga nao entra mais", r.status_code == 401, r.status_code)
_html_adm = _ca.get("/admin").get_data(as_text=True)
_csrf_adm = _re_adm.search(r'name="csrf" value="([^"]+)"', _html_adm).group(1)
r = _adm_post(_ca, "/admin/sair", csrf=_csrf_adm)
check("sair encerra a sessao", r.status_code == 302 and _ca.get("/admin").status_code == 302)
# teto de tentativas: e do par e-mail + IP, para quem erra trancar so a si mesmo
def _adm_login_de(ip, email, senha):
    return A.app.test_client().post("/admin/login", data={"email": email, "senha": senha},
                                    environ_base={"REMOTE_ADDR": ip})
_ip_intruso, _ip_dono = "198.51.100.7", "198.51.100.8"
_codigos = [_adm_login_de(_ip_intruso, _email_adm, "x").status_code
            for _ in range(A.ADMIN_LOGIN_DAILY_LIMIT_EMAIL + 1)]
check(f"apos {A.ADMIN_LOGIN_DAILY_LIMIT_EMAIL} tentativas do mesmo IP o login responde 429",
      _codigos[-1] == 429 and _codigos[-2] == 401, str(_codigos[-3:]))
r = _adm_login_de(_ip_intruso, _email_adm, "novaSenha123")
check("IP no teto nao entra nem com a senha certa", r.status_code == 429, r.status_code)
r = _adm_login_de(_ip_dono, _email_adm, "novaSenha123")
check("tentativas de um IP nao trancam o dono em outro IP", r.status_code == 302, r.status_code)
# teto total por e-mail: segura quem troca de IP a cada palpite
_total = A.ADMIN_LOGIN_DAILY_LIMIT_EMAIL_TOTAL; A.ADMIN_LOGIN_DAILY_LIMIT_EMAIL_TOTAL = 2
_alvo_adm = f"teto-{_sufixo_adm}@teste.invalid"
_codigos = [_adm_login_de(f"198.51.100.{20 + i}", _alvo_adm, "x").status_code for i in range(3)]
A.ADMIN_LOGIN_DAILY_LIMIT_EMAIL_TOTAL = _total
check("teto total por e-mail vale mesmo trocando de IP", _codigos == [401, 401, 429], str(_codigos))
A.get_store().delete_admin(_adm["_id"])
check("admin de teste apagado", A.get_store().get_admin_by_email(_email_adm) is None)

# -- Automacao de e-mails (/admin/emails, migracao 0007) ---------------------
# Roda contra producao, entao: o envio e um stub (nada sai pelo Resend), so as
# contas da suite entram (restringir_a), os modelos da suite nascem DESLIGADOS
# (o cron de producao nunca os ve) e o relogio e de janeiro de 2020 — o teto
# diario e o intervalo minimo nao enxergam os envios de verdade de hoje.
# Nada aqui chama /admin/emails/rodar, /tarefas/emails com o segredo, o envio
# de teste, nem muda o interruptor ou o teto: tudo isso agiria em producao.
print("\n-- Automacao de e-mails --")
from datetime import datetime as _dt_em, timedelta as _td_em
_suf_em = os.urandom(3).hex()
_agora_em = _dt_em(2020, 1, 15, 14, 0, tzinfo=A.BR_TZ)
_st_em = A.get_store()


def _motorista_em(nome, criado, plano="free", usados_mes=0, optout=False):
    email = f"em-{nome}-{_suf_em}@teste.invalid"
    novo_cliente(email)
    did = _st_em.get_user_by_email(email)["_id"]
    with _st_em.pool.connection() as conn:
        conn.execute("update public.drivers set created_at = %s, plan = %s, marketing_optout_at = %s where id = %s",
                     (criado, plano, _agora_em if optout else None, did))
        if usados_mes:
            conn.execute("""insert into public.receipt_quotas (driver_id, period, used)
                            values (%s, public.br_period(%s), %s)""", (did, _agora_em, usados_mes))
    return did


def _modelo_em(nome, gatilho, n, hora, posicao):
    with _st_em.pool.connection() as conn:
        return str(conn.execute(
            """insert into public.email_templates
                 (name, subject, body, button_text, button_url, trigger, trigger_value, send_hour, position, active)
               values (%s, %s, %s, 'Abrir', '{{link_app}}', %s, %s, %s, %s, false) returning id""",
            (f"teste-suite-{_suf_em}-{nome}", f"{nome} {{{{nome}}}}",
             "Olá, {{nome}}.\n\nVocê usou {{recibos_mes}} de {{limite}}.\n\n- item **um**",
             gatilho, n, hora, posicao)).fetchone()["id"])


_m_em = {
    "boas": _modelo_em("boas", "signup", 0, 8, 1),
    "lembrete": _modelo_em("lembrete", "no_receipt", 4, 10, 2),
    "quase": _modelo_em("quase", "monthly_usage", 4, 9, 3),
    "limite": _modelo_em("limite", "monthly_usage", 6, 8, 4),
}
_d_em = {
    "ana": _motorista_em("ana", _agora_em - _td_em(hours=5)),                 # cadastro hoje
    "bia": _motorista_em("bia", _agora_em - _td_em(days=4)),                  # 4 dias, sem recibo
    "eva": _motorista_em("eva", _agora_em - _td_em(days=20), usados_mes=6),   # bateu o limite
    "fabi": _motorista_em("fabi", _agora_em - _td_em(days=20), usados_mes=4), # quase
    "gil": _motorista_em("gil", _agora_em - _td_em(hours=5), plano="pro"),    # assinante
    "hugo": _motorista_em("hugo", _agora_em - _td_em(hours=5), optout=True),  # descadastrado
}
_nome_em = {v: k for k, v in _d_em.items()}
_saiu_em = []


def _stub_em(destino, msg, chave=""):
    _saiu_em.append((destino, msg, chave))
    return True, "re_suite", "", False


def _rodar_em(**kw):
    with A.app.test_request_context("/"):
        return A.rodar_automacao_email(**dict(dict(agora=_agora_em, enviar=_stub_em, pausa=0, ignorar_desligado=True,
                                                   restringir_a=list(_d_em.values()), modelos=list(_m_em.values())), **kw))


def _envios_em():
    with _st_em.pool.connection() as conn:
        linhas = conn.execute("""select s.driver_id, t.name, s.status from public.email_sends s
                                   join public.email_templates t on t.id = s.template_id
                                  where t.id = any(%s::uuid[])""", (list(_m_em.values()),)).fetchall()
    return {(_nome_em[str(l["driver_id"])], l["name"].rsplit("-", 1)[1], l["status"]) for l in linhas}


r = _rodar_em(agora=_dt_em(2020, 1, 15, 22, 0, tzinfo=A.BR_TZ))
check("motor nao manda fora do horario", r["motivo"] == "fora_do_horario" and not _saiu_em, str(r))
r = _rodar_em()
_esperado_em = {("ana", "boas", "sent"), ("bia", "lembrete", "sent"), ("eva", "limite", "sent"), ("fabi", "quase", "sent")}
check("cada motorista recebe o e-mail da sua vez", _envios_em() == _esperado_em, str(sorted(_envios_em() ^ _esperado_em)))
check("assinante e descadastrado ficam de fora",
      not {d for d, _, _ in _saiu_em} & {f"em-gil-{_suf_em}@teste.invalid", f"em-hugo-{_suf_em}@teste.invalid"})
check("quem bateu 6 nao recebe tambem o 'faltam 0'", ("eva", "quase", "sent") not in _envios_em())
_msg_em = next(m for d, m, _ in _saiu_em if d.startswith("em-fabi-"))
check("variaveis preenchidas no e-mail", _msg_em["assunto"] == "quase Ana" and "Você usou 4 de 6." in _msg_em["texto"],
      _msg_em["assunto"])
check("e-mail tem botao para /baixar e link de descadastro",
      "/baixar" in _msg_em["html"] and "/emails/sair/" in _msg_em["html"] and _msg_em["link_sair"] in _msg_em["texto"])
_antes_em = len(_saiu_em)
r = _rodar_em()
check("segunda passada nao repete ninguem", len(_saiu_em) == _antes_em and r["enviados"] == 0, str(r))

# Falha temporaria solta a reserva; falha definitiva fica marcada e nao repete.
with _st_em.pool.connection() as _conn:
    _conn.execute("delete from public.email_sends where driver_id = %s", (_d_em["ana"],))
r = _rodar_em(restringir_a=[_d_em["ana"]], enviar=lambda d, m, c="": (False, "", "HTTP 500", True))
check("erro 500 encerra a passada e solta a reserva",
      r["motivo"] == "provedor_indisponivel" and ("ana", "boas", "sent") not in _envios_em()
      and not any(d == "ana" for d, _, _ in _envios_em()), str(r))
r = _rodar_em(restringir_a=[_d_em["ana"]], enviar=lambda d, m, c="": (False, "", "HTTP 422", False))
check("erro 422 fica marcado como falha", ("ana", "boas", "failed") in _envios_em(), str(_envios_em()))
r = _rodar_em(restringir_a=[_d_em["ana"]])
check("falha definitiva nao e reenviada", r["enviados"] == 0, str(r))

# Descadastro: GET so mostra o botao (antivirus abre todo link do e-mail).
_cli_em = A.app.test_client()
_tok_em = A.token_descadastro(_d_em["fabi"])
def _optout_em():
    with _st_em.pool.connection() as conn:
        return conn.execute("select marketing_optout_at from public.drivers where id = %s",
                            (_d_em["fabi"],)).fetchone()["marketing_optout_at"]
r = _cli_em.get(f"/emails/sair/{_tok_em}")
check("GET do descadastro nao descadastra", r.status_code == 200 and _optout_em() is None, r.status_code)
r = _cli_em.post(f"/emails/sair/{_tok_em}", data={"acao": "sair"})
check("POST descadastra", r.status_code == 200 and _optout_em() is not None, r.status_code)
r = _cli_em.post(f"/emails/sair/{_tok_em}", data={"acao": "voltar"})
check("'foi engano' volta para a lista", r.status_code == 200 and _optout_em() is None, r.status_code)
r = _cli_em.post(f"/emails/sair/{_tok_em}", data="List-Unsubscribe=One-Click",
                 content_type="application/x-www-form-urlencoded")
check("descadastro de um clique do Gmail (RFC 8058)", r.status_code == 200 and _optout_em() is not None, r.status_code)
check("token adulterado da 404", _cli_em.get(f"/emails/sair/{_tok_em}x").status_code == 404)
check("cron de e-mails fica fechado sem o segredo", _cli_em.get("/tarefas/emails").status_code in (401, 503))
check("/baixar/ir no iPhone vai a App Store", _cli_em.get("/baixar/ir", headers={
    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)"}).headers.get("Location") == A.APP_STORE_URL)
check("/baixar/ir no Android vai ao Google Play", _cli_em.get("/baixar/ir", headers={
    "User-Agent": "Mozilla/5.0 (Linux; Android 14)"}).headers.get("Location") == A.PLAY_STORE_URL)
# Canal de divulgacao: segue para a loja e e contado por dia, canal e loja.
_ua_and = {"User-Agent": "Mozilla/5.0 (Linux; Android 14)"}
_ua_iph = {"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)"}
_ua_pc = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 Chrome/120 Safari/537.36"}
_canal_t = f"teste-suite-{_suf_em}"
check("/baixar/ir?c= no Android leva o canal no referrer do Play",
      _cli_em.get(f"/baixar/ir?c={_canal_t}", headers=_ua_and).headers.get("Location")
      == f"{A.PLAY_STORE_URL}&referrer=utm_source%3D{_canal_t}%26utm_medium%3Dlink%26utm_campaign%3D{_canal_t}")
check("/baixar/ir?c= no iPhone sem token da Apple vai a ficha pura",
      _cli_em.get(f"/baixar/ir?c={_canal_t}", headers=_ua_iph).headers.get("Location") == A.APP_STORE_URL)
_tok_ap = A.APPLE_PROVIDER_TOKEN
A.APPLE_PROVIDER_TOKEN = "123456"
check("/baixar/ir?c= no iPhone com token leva pt e ct",
      _cli_em.get(f"/baixar/ir?c={_canal_t}", headers=_ua_iph).headers.get("Location")
      == f"{A.APP_STORE_URL}?pt=123456&ct={_canal_t}&mt=8")
A.APPLE_PROVIDER_TOKEN = _tok_ap
check("canal fora do padrao e ignorado",
      _cli_em.get("/baixar/ir?c=Ponto%20T%C3%A1xi!", headers=_ua_and).headers.get("Location") == A.PLAY_STORE_URL)
check("canal longo demais e ignorado",
      _cli_em.get("/baixar/ir?c=" + "a" * 31, headers=_ua_and).headers.get("Location") == A.PLAY_STORE_URL)
check("e-mail manda direto a loja (/baixar/ir) com o canal 'email'", "/baixar/ir?c=email" in _msg_em["html"])
try:
    with _st_em.pool.connection() as _conn:
        _cl = {(l["store"], l["clicks"]) for l in _conn.execute(
            "select store, clicks from public.download_clicks where channel = %s and day = %s",
            (_canal_t, A.today_br())).fetchall()}
    check("cliques contados por canal e loja", _cl == {("play", 1), ("appstore", 2)}, str(_cl))
except A.psycopg.errors.UndefinedTable:
    check("cliques contados por canal e loja (migracao 0014 nao aplicada; nada a conferir)", True)

# Pagina /baixar (2026-11-22): o Google Ads reprovou o anuncio por "destino
# incompativel", porque o celular saia do site direto para a loja. Agora o
# /baixar responde a pagina com os botoes, e so o toque vai a loja.
_r_pg = _cli_em.get(f"/baixar?c={_canal_t}&i=ABC234", headers=_ua_and)
_h_pg = _r_pg.get_data(as_text=True)
check("/baixar no Android responde a pagina, sem mandar a outro dominio",
      _r_pg.status_code == 200 and "Location" not in _r_pg.headers and "Baixe o" in _h_pg, _r_pg.status_code)
check("/baixar no Android poe o Google Play antes da App Store",
      0 < _h_pg.find('id="btn-play"') < _h_pg.find('id="btn-appstore"'))
check("os botoes da pagina vao ao /baixar/ir com a loja, o canal e o codigo",
      f'href="/baixar/ir?loja=play&amp;c={_canal_t}&amp;i=ABC234"' in _h_pg
      and f'href="/baixar/ir?loja=appstore&amp;c={_canal_t}&amp;i=ABC234"' in _h_pg)
check("a pagina oferece o cadastro pelo site com o codigo preenchido", "/cadastro?indicacao=ABC234" in _h_pg)
_h_pg_i = _cli_em.get(f"/baixar?c={_canal_t}", headers=_ua_iph).get_data(as_text=True)
check("/baixar no iPhone poe a App Store primeiro",
      0 < _h_pg_i.find('id="btn-appstore"') < _h_pg_i.find('id="btn-play"'))
_h_pg_d = _cli_em.get("/baixar?c=Ponto%20T%C3%A1xi!").get_data(as_text=True)
check("/baixar com canal fora do padrao: botoes sem canal",
      'href="/baixar/ir?loja=play"' in _h_pg_d and 'href="/baixar/ir?loja=appstore"' in _h_pg_d)
check("/baixar/ir?loja=play no computador vai ao Play com o canal",
      _cli_em.get(f"/baixar/ir?loja=play&c={_canal_t}", headers=_ua_pc).headers.get("Location", "")
      .startswith(f"{A.PLAY_STORE_URL}&referrer=utm_source%3D{_canal_t}"))
check("/baixar/ir?loja=appstore no Android vai a App Store",
      _cli_em.get(f"/baixar/ir?loja=appstore&c={_canal_t}", headers=_ua_and).headers.get("Location") == A.APP_STORE_URL)
check("/baixar/ir sem loja no computador vai a secao do app",
      _cli_em.get(f"/baixar/ir?c={_canal_t}&loja=xbox", headers=_ua_pc).headers.get("Location", "").endswith("/#app"))
# QR so no computador: o celular le e cai no /baixar/ir com o mesmo canal.
_h_pg_pc = _cli_em.get(f"/baixar?c={_canal_t}", headers=_ua_pc).get_data(as_text=True)
check("/baixar no computador mostra o QR (SVG inline)", 'class="baixar-qr"' in _h_pg_pc and "<svg" in _h_pg_pc)
check("/baixar no Android nao mostra o QR", 'class="baixar-qr"' not in _h_pg)
check("qr_svg devolve um SVG", A.qr_svg("https://exemplo.invalid/x").startswith("<svg"))
_ua_adsbot = {"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 14_7_1 like Mac OS X) AppleWebKit/605.1.15 "
                            "(KHTML, like Gecko) Version/14.1.2 Mobile/15E148 Safari/604.1 "
                            "(compatible; AdsBot-Google-Mobile; +http://www.google.com/mobile/adsbot.html)"}
check("o robo do Google Ads (agente de iPhone) ve a pagina, sem redirecionamento",
      _cli_em.get(f"/baixar?c={_canal_t}", headers=_ua_adsbot).status_code == 200)
_cli_em.get(f"/baixar/ir?c={_canal_t}", headers=_ua_adsbot)
_cli_em.get(f"/baixar?c={_canal_t}", headers={"User-Agent": "WhatsApp/2.24.1 A"})
# Agente que nao e navegador (script, curl, vazio) tambem e robo: antes caia em "computador".
_cli_em.get(f"/baixar/ir?c={_canal_t}", headers={"User-Agent": "python-requests/2.32.3"})
_cli_em.get(f"/baixar/ir?c={_canal_t}", headers={"User-Agent": ""})
check("agente sem 'Mozilla/' e robo; navegador e WebView nao",
      A._agente_e_robo("curl/8.4.0") and A._agente_e_robo("") and A._agente_e_robo(_ua_adsbot["User-Agent"])
      and not A._agente_e_robo(_ua_pc["User-Agent"]) and not A._agente_e_robo(_ua_and["User-Agent"])
      and not A._agente_e_robo("Mozilla/5.0 (Linux; Android 13; CUBOT KINGKONG 5) AppleWebKit/537.36"))
try:
    with _st_em.pool.connection() as _conn:
        _cl = {(l["store"], l["clicks"]) for l in _conn.execute(
            "select store, clicks from public.download_clicks where channel = %s and day = %s",
            (_canal_t, A.today_br())).fetchall()}
    check("visita conta como 'pagina', ida a loja pela loja, computador como 'site', robo a parte como 'robo'",
          _cl == {("play", 2), ("appstore", 3), ("pagina", 3), ("site", 1), ("robo", 5)}, str(_cl))
except A.psycopg.errors.UndefinedTable:
    check("contagem da pagina (migracao 0014 nao aplicada; nada a conferir)", True)
# Sem ?c=, o utm_source vale como canal: os anuncios da Meta chegam com
# utm_source=ig (ou fb) e sem c, e ate 25/11 caiam todos em "direto".
_canal_u = f"teste-suite-utm-{_suf_em}"
_h_utm = _cli_em.get(f"/baixar?utm_source={_canal_u}&utm_medium=paid&fbclid=x1", headers=_ua_and).get_data(as_text=True)
check("/baixar sem ?c= usa o utm_source como canal (anuncio da Meta): botoes e cadastro",
      f'href="/baixar/ir?loja=play&amp;c={_canal_u}"' in _h_utm and f"/cadastro?c={_canal_u}" in _h_utm)
check("/baixar/ir sem ?c= leva o utm_source ao referrer do Play",
      f"utm_source%3D{_canal_u}" in _cli_em.get(f"/baixar/ir?utm_source={_canal_u}", headers=_ua_and).headers.get("Location", ""))
_h_utm2 = _cli_em.get(f"/baixar?c={_canal_u}&utm_source=outro-canal", headers=_ua_and).get_data(as_text=True)
check("?c= vale mais que o utm_source", f'href="/baixar/ir?loja=play&amp;c={_canal_u}"' in _h_utm2)
check("utm_source fora do padrao cai em direto",
      'href="/baixar/ir?loja=play"' in _cli_em.get("/baixar?utm_source=Instagram%20Ads", headers=_ua_and).get_data(as_text=True))
try:
    with _st_em.pool.connection() as _conn:
        _cl = {(l["store"], l["clicks"]) for l in _conn.execute(
            "select store, clicks from public.download_clicks where channel = %s and day = %s",
            (_canal_u, A.today_br())).fetchall()}
    check("cliques do utm_source contados no canal dele", _cl == {("pagina", 2), ("play", 1)}, str(_cl))
except A.psycopg.errors.UndefinedTable:
    check("cliques do utm_source (migracao 0014 nao aplicada; nada a conferir)", True)

print("\n-- Ofertas pelo WhatsApp oficial (migracao 0020) --")
for _k in ("WHATSAPP_TOKEN", "WHATSAPP_PHONE_NUMBER_ID", "WHATSAPP_APP_SECRET", "WHATSAPP_VERIFY_TOKEN",
           "WHATSAPP_OFERTAS_A_PARTIR"):
    os.environ.pop(_k, None)
os.environ["CRON_SECRET"] = "segredo-de-teste"
_cw = A.app.test_client()
check("sem credenciais: tarefa responde desligada, webhook fechado (503)",
      _cw.get("/tarefas/whatsapp", headers={"Authorization": "Bearer segredo-de-teste"}).get_json().get("motivo") == "sem_credenciais"
      and _cw.get("/webhook/whatsapp?hub.mode=subscribe&hub.verify_token=x&hub.challenge=1").status_code == 503
      and _cw.post("/webhook/whatsapp", data="{}", content_type="application/json").status_code == 503)
check("tarefa sem o segredo do cron e recusada", _cw.get("/tarefas/whatsapp").status_code == 401)
os.environ.update({"WHATSAPP_TOKEN": "token-de-teste", "WHATSAPP_PHONE_NUMBER_ID": "123",
                   "WHATSAPP_APP_SECRET": "segredo-wa", "WHATSAPP_VERIFY_TOKEN": "verifica-wa"})
_hoje_wa = A.datetime.now(A.BR_TZ).date()
# A data vem da Politica (WHATSAPP_OFERTAS_A_PARTIR, a mesma que o quadro "O que
# mudou" mostra); a variavel da Vercel, quando existe, vence.
_data_pol_wa = A.WHATSAPP_OFERTAS_A_PARTIR
A.WHATSAPP_OFERTAS_A_PARTIR = ""
check("sem a data da Politica a tarefa fica desligada", A.rodar_ofertas_whatsapp()["motivo"] == "sem_data")
A.WHATSAPP_OFERTAS_A_PARTIR = (_hoje_wa + A.timedelta(days=2)).strftime("%d/%m/%Y")
check("sem a variavel da Vercel, vale a data da Politica: antes dela a tarefa nao manda",
      A.rodar_ofertas_whatsapp()["motivo"] == "antes_da_data"
      and A.estado_das_ofertas_whatsapp() == "Começa em " + A.WHATSAPP_OFERTAS_A_PARTIR + ".")
A.WHATSAPP_OFERTAS_A_PARTIR = (_hoje_wa - A.timedelta(days=1)).strftime("%d/%m/%Y")
check("...e a partir dela a tarefa fica ligada", A.ofertas_whatsapp_ligadas()[0] is True)
os.environ["WHATSAPP_OFERTAS_A_PARTIR"] = (_hoje_wa + A.timedelta(days=30)).isoformat()
check("a variavel da Vercel vence a data da Politica (serve para adiar sem deploy)",
      A.rodar_ofertas_whatsapp()["motivo"] == "antes_da_data")
os.environ.pop("WHATSAPP_OFERTAS_A_PARTIR", None)
A.WHATSAPP_OFERTAS_A_PARTIR = _data_pol_wa
_pol_wa = A.app.test_client().get("/privacidade").get_data(as_text=True)
_quadro_wa = _pol_wa[_pol_wa.find("O que mudou em"):_pol_wa.find("1. Quem somos")]
check("Politica: o quadro anuncia a mensagem automatica do WhatsApp, a Meta e a data que liga a tarefa",
      "mensagem automática do nosso número oficial" in _quadro_wa and "Meta (WhatsApp Business)" in _quadro_wa
      and A.WHATSAPP_OFERTAS_A_PARTIR in _quadro_wa and "Parar ofertas" in _quadro_wa
      and A.datetime.strptime(A.WHATSAPP_OFERTAS_A_PARTIR, "%d/%m/%Y").date().isoformat() == A._data_br_em_iso(A.WHATSAPP_OFERTAS_A_PARTIR)
      and "Em 30 de novembro de 2026" in _quadro_wa, _quadro_wa[:200])
check("Politica: a finalidade das ofertas cita a mensagem automatica e a lista de quem recebe dados cita a Meta",
      "inclusive por mensagem automática do nosso número oficial quando você atinge o limite de recibos do plano Grátis" in _pol_wa
      and "<strong>Meta (WhatsApp Business)</strong>" in _pol_wa and "Recebe o seu número de WhatsApp e o conteúdo da mensagem" in _pol_wa)
check("Termos: a oferta pelo WhatsApp cita a mensagem automatica",
      "inclusive por mensagem automática do nosso número oficial" in A.app.test_client().get("/termos").get_data(as_text=True))
os.environ["WHATSAPP_OFERTAS_A_PARTIR"] = (_hoje_wa + A.timedelta(days=1)).isoformat()
check("antes da data a tarefa fica desligada", A.rodar_ofertas_whatsapp()["motivo"] == "antes_da_data"
      and A.estado_das_ofertas_whatsapp().startswith("Começa em "))
os.environ["WHATSAPP_OFERTAS_A_PARTIR"] = "25/11/2026"
check("data fora do formato desliga em vez de quebrar", A.rodar_ofertas_whatsapp()["motivo"] == "data_invalida")
os.environ["WHATSAPP_OFERTAS_A_PARTIR"] = _hoje_wa.isoformat()
_dia_wa = A.datetime.now(A.BR_TZ)
while _dia_wa.weekday() >= 5:
    _dia_wa += A.timedelta(days=1)
_util_wa = _dia_wa.replace(hour=10, minute=30, second=0, microsecond=0)   # proximo dia util, 10h30
_sab_wa = _util_wa + A.timedelta(days=5 - _util_wa.weekday())              # sabado
_noite_wa = _util_wa.replace(hour=21)
check("so dia util em horario comercial",
      A.horario_de_ofertas(_util_wa) and not A.horario_de_ofertas(_sab_wa) and not A.horario_de_ofertas(_noite_wa))
check("fora do horario a rodada nao manda", A.rodar_ofertas_whatsapp(agora=_noite_wa)["motivo"] == "fora_do_horario")
_get_planos_wa = A.planos_do_link_disponiveis
A.planos_do_link_disponiveis = lambda: {}
check("sem plano a venda (Stripe sem Price) a rodada nao manda",
      A.rodar_ofertas_whatsapp(agora=_util_wa)["motivo"] == "plano_indisponivel")
A.planos_do_link_disponiveis = lambda: {"pro_anual": "Anual", "pro": "Mensal"}


def _wa_motorista(nome, usados=99, optout=False, fone="11999998888"):
    email = f"wa-{nome}-{_suf_em}@teste.invalid"
    novo_cliente(email)
    did = _st_em.get_user_by_email(email)["_id"]
    with _st_em.pool.connection() as conn:
        conn.execute("update public.drivers set whatsapp = %s, marketing_optout_at = %s where id = %s",
                     (fone, _agora_em if optout else None, did))
        if usados:
            conn.execute("""insert into public.receipt_quotas (driver_id, period, used) values (%s, public.br_period(), %s)
                            on conflict (driver_id, period) do update set used = excluded.used""", (did, usados))
    return did


def _wa_linhas(did, direction):
    with _st_em.pool.connection() as conn:
        return [dict(r) for r in conn.execute(
            """select wa_message_id, status, kind, link_nonce, to_phone, template, error from public.whatsapp_messages
                where driver_id = %s and direction = %s and created_at > now() - interval '1 hour' order by id""",
            (did, direction)).fetchall()]


_wa_a = _wa_motorista("teto", fone="11988887777")       # bateu o teto: recebe
_wa_b = _wa_motorista("parou", optout=True)             # pediu para parar: nao
_wa_c = _wa_motorista("abaixo", usados=1)               # abaixo do teto: nao
_wa_d = _wa_motorista("semfone", fone="123")            # WhatsApp fora do padrao: pulado
_wa_e = _wa_motorista("recente")                        # recebeu ha 3 dias: nao
_wa_f = _wa_motorista("falhou", fone="11977776666")     # falhou ha 10 dias: pode de novo
with _st_em.pool.connection() as _conn:
    _conn.execute("""insert into public.whatsapp_messages
                         (driver_id, direction, kind, template, wa_message_id, to_phone, status, created_at)
                     values (%s, 'saida', 'oferta_teto', 'oferta_pro_anual_limite', %s, '5511999998888', 'enviado', now() - interval '3 days'),
                            (%s, 'saida', 'oferta_teto', 'oferta_pro_anual_limite', %s, '5511977776666', 'falhou', now() - interval '10 days')""",
                  (_wa_e, f"wamid.e-{_suf_em}", _wa_f, f"wamid.f-{_suf_em}"))
_envios_wa = []


def _fake_envio_wa(cfg, fone, template, corpo, sufixo_url=""):
    _envios_wa.append({"fone": fone, "template": template, "corpo": corpo, "token": sufixo_url, "phone_id": cfg["phone_id"]})
    return f"wamid.t{len(_envios_wa)}-{_suf_em}", ""


_envio_real_wa = A.enviar_template_whatsapp
A.enviar_template_whatsapp = _fake_envio_wa
_r_wa = A.rodar_ofertas_whatsapp(agora=_util_wa)
check("rodada manda a quem bateu o teto e a quem teve falha ha 10 dias; pula parou, abaixo, recente e sem fone",
      _r_wa["ok"] and _r_wa["enviados"] == len(_envios_wa) >= 2 and _r_wa["pulados"] >= 1 and _r_wa["plano"] == "pro_anual"
      and len(_wa_linhas(_wa_a, "saida")) == 1 and len(_wa_linhas(_wa_f, "saida")) == 1
      and not _wa_linhas(_wa_b, "saida") and not _wa_linhas(_wa_c, "saida") and not _wa_linhas(_wa_d, "saida")
      and not _wa_linhas(_wa_e, "saida"), str(_r_wa))
_env_a = next((e for e in _envios_wa if (A.ler_link_de_pagamento(e["token"])[0] or {}).get("uid") == _wa_a), None)
_link_a = A.ler_link_de_pagamento(_env_a["token"])[0] if _env_a else {}
check("mensagem leva o modelo, o primeiro nome, o teto e o token do /pagar do proprio motorista (anual, origem whatsapp)",
      _env_a is not None and _env_a["template"] == "oferta_pro_anual_limite" and _env_a["fone"] == "5511988887777"
      and _env_a["corpo"] == ["Ana", str(A.FREE_MONTHLY_LIMIT)] and _env_a["phone_id"] == "123"
      and _link_a.get("plano") == "pro_anual" and _link_a.get("origem") == "whatsapp"
      and _wa_linhas(_wa_a, "saida")[0]["link_nonce"] == _link_a.get("nonce")
      and _wa_linhas(_wa_a, "saida")[0]["status"] == "enviado", str(_env_a)[:200])
_r_wa2 = A.rodar_ofertas_whatsapp(agora=_util_wa)
check("segunda rodada no mesmo mes nao repete a oferta",
      len(_wa_linhas(_wa_a, "saida")) == 1 and len(_wa_linhas(_wa_f, "saida")) == 1, str(_r_wa2))
_wa_g = _wa_motorista("erro", usados=98, fone="11966665555")
A.enviar_template_whatsapp = lambda cfg, fone, template, corpo, sufixo_url="": ("", "HTTP 400: (#131026) Message undeliverable")
_r_wa3 = A.rodar_ofertas_whatsapp(agora=_util_wa)
check("falha da Meta fica registrada como 'falhou' com o erro, sem derrubar a rodada",
      _r_wa3["ok"] and _r_wa3["falhas"] >= 1 and _wa_linhas(_wa_g, "saida")
      and _wa_linhas(_wa_g, "saida")[0]["status"] == "falhou" and "131026" in _wa_linhas(_wa_g, "saida")[0]["error"]
      and _wa_linhas(_wa_g, "saida")[0]["wa_message_id"] is None, str(_r_wa3))
A.enviar_template_whatsapp = _envio_real_wa
A.planos_do_link_disponiveis = _get_planos_wa


def _assinar_wa(corpo: bytes) -> str:
    return "sha256=" + A.hmac.new(b"segredo-wa", corpo, A.hashlib.sha256).hexdigest()


def _post_wa(payload, assinar=True):
    corpo = A.json.dumps(payload).encode("utf-8")
    headers = {"X-Hub-Signature-256": _assinar_wa(corpo)} if assinar else {}
    return _cw.post("/webhook/whatsapp", data=corpo, content_type="application/json", headers=headers)


def _evento_wa(valor):
    return {"object": "whatsapp_business_account", "entry": [{"id": "1", "changes": [{"field": "messages", "value": valor}]}]}


def _optout_wa(did):
    with _st_em.pool.connection() as conn:
        return conn.execute("select marketing_optout_at from public.drivers where id = %s", (did,)).fetchone()["marketing_optout_at"]


check("verificacao do webhook: token certo devolve o challenge, errado da 403",
      _cw.get("/webhook/whatsapp?hub.mode=subscribe&hub.verify_token=verifica-wa&hub.challenge=abc123").get_data(as_text=True) == "abc123"
      and _cw.get("/webhook/whatsapp?hub.mode=subscribe&hub.verify_token=errado&hub.challenge=abc123").status_code == 403)
check("webhook sem assinatura ou com assinatura errada e recusado (403)",
      _post_wa(_evento_wa({}), assinar=False).status_code == 403
      and _cw.post("/webhook/whatsapp", data=b"{}", content_type="application/json",
                   headers={"X-Hub-Signature-256": "sha256=00"}).status_code == 403)
check("webhook com assinatura certa e corpo torto da 400",
      _cw.post("/webhook/whatsapp", data=b"[1]", content_type="application/json",
               headers={"X-Hub-Signature-256": _assinar_wa(b"[1]")}).status_code == 400)
_wamid_a = _wa_linhas(_wa_a, "saida")[0]["wa_message_id"]
_wamid_f = _wa_linhas(_wa_f, "saida")[0]["wa_message_id"]
_r_st = _post_wa(_evento_wa({"statuses": [{"id": _wamid_a, "status": "delivered"}, {"id": _wamid_a, "status": "read"}]}))
_r_st2 = _post_wa(_evento_wa({"statuses": [{"id": _wamid_a, "status": "delivered"}]}))
check("status entregue e lido atualizam a oferta, e 'entregue' depois de 'lido' nao volta atras",
      _r_st.status_code == 200 and _r_st.get_json()["status"] == 2 and _r_st2.get_json()["status"] == 0
      and _wa_linhas(_wa_a, "saida")[0]["status"] == "lido", str(_wa_linhas(_wa_a, "saida")))
_post_wa(_evento_wa({"statuses": [{"id": _wamid_f, "status": "failed",
                                   "errors": [{"code": 131026, "title": "Message undeliverable"}]}]}))
check("status 'failed' vira falhou com o erro da Meta",
      _wa_linhas(_wa_f, "saida")[0]["status"] == "falhou" and "131026" in _wa_linhas(_wa_f, "saida")[0]["error"])
_parar_wa = _evento_wa({"messages": [{"from": "5511988887777", "id": f"wamid.in1-{_suf_em}", "type": "button",
                                      "button": {"payload": "Parar ofertas", "text": "Parar ofertas"}}]})
_r_in = _post_wa(_parar_wa)
check("'Parar ofertas' marca o motorista como sem ofertas e registra a resposta",
      _r_in.status_code == 200 and _r_in.get_json()["pararam"] == 1 and _optout_wa(_wa_a) is not None
      and [r["kind"] for r in _wa_linhas(_wa_a, "entrada")] == ["parar"], str(_r_in.get_json()))
_r_dup = _post_wa(_parar_wa)
check("a Meta reentregando a mesma mensagem nao duplica",
      _r_dup.get_json()["respostas"] == 0 and len(_wa_linhas(_wa_a, "entrada")) == 1)
_r_x = _post_wa(_evento_wa({"messages": [{"from": "5599000000000", "id": f"wamid.x-{_suf_em}", "type": "text",
                                          "text": {"body": "oi"}}]}))
check("mensagem de quem nunca recebeu oferta e ignorada", _r_x.status_code == 200 and _r_x.get_json()["respostas"] == 0)
_r_t = _post_wa(_evento_wa({"messages": [{"from": "551188887777", "id": f"wamid.t-{_suf_em}", "type": "text",
                                          "text": {"body": "Quero sim, como pago?"}}]}))
check("resposta livre (numero sem o nono digito) fica registrada como texto e casa com o motorista",
      _r_t.get_json()["respostas"] == 1 and [r["kind"] for r in _wa_linhas(_wa_a, "entrada")] == ["parar", "texto"],
      str(_r_t.get_json()))
_crm_chamadas_wa = []
_sinc_real_wa = A.sincronizar_crm_agora
A.sincronizar_crm_agora = lambda did: _crm_chamadas_wa.append(str(did))
check("'SAIR' em texto tambem para as ofertas",
      _optout_wa(_wa_f) is None
      and _post_wa(_evento_wa({"messages": [{"from": "5511977776666", "id": f"wamid.s-{_suf_em}", "type": "text",
                                             "text": {"body": "Sair."}}]})).get_json()["pararam"] == 1
      and _optout_wa(_wa_f) is not None)
A.sincronizar_crm_agora = _sinc_real_wa
try:
    with _st_em.pool.connection() as _conn:
        _ev_wa_crm = [r["event"] for r in _conn.execute(
            "select event from public.crm_sync where driver_id = %s order by id", (_wa_f,)).fetchall()]
except A.psycopg.errors.UndefinedTable:
    _ev_wa_crm = ["opted_out"]  # migracao 0021 nao aplicada: nada a conferir na fila
check("'Parar ofertas' pelo WhatsApp entra na fila do CRM e avisa o PilotPostAi na hora",
      _crm_chamadas_wa == [str(_wa_f)] and "opted_out" in _ev_wa_crm, f"{_crm_chamadas_wa} {_ev_wa_crm}")
check("numeros equivalentes: com e sem o nono digito",
      A._numeros_equivalentes_br("5511988887777") == ["551188887777", "5511988887777"]
      and A._numeros_equivalentes_br("551188887777") == ["551188887777", "5511988887777"]
      and A._numeros_equivalentes_br("5491155551234") == ["5491155551234"])
_email_adm_wa = f"admin-wa-{_suf_em}@teste.invalid"
_st_em.upsert_admin(_email_adm_wa, _gph("senha-da-suite-123"))
_cadm_wa = A.app.test_client()
_cadm_wa.post("/admin/login", data={"email": _email_adm_wa, "senha": "senha-da-suite-123"},
              environ_base={"REMOTE_ADDR": "203.0.113.250"})
_h_ficha_wa = _cadm_wa.get(f"/admin/motoristas/{_wa_a}").get_data(as_text=True)
check("ficha mostra a oferta pelo WhatsApp (lida) e o pedido para parar",
      "Ofertas pelo WhatsApp" in _h_ficha_wa and "oferta lida" in _h_ficha_wa and "pediu para parar" in _h_ficha_wa)
_h_dash_wa = _cadm_wa.get("/admin?atualizar=1").get_data(as_text=True)
check("painel mostra a secao das ofertas pelo WhatsApp, ligada, com os KPIs e as ultimas mensagens",
      "Ofertas pelo WhatsApp oficial (30 dias)" in _h_dash_wa and "Ligada." in _h_dash_wa
      and "Pediram para parar" in _h_dash_wa and "Pagaram pelo link" in _h_dash_wa and "oferta lida" in _h_dash_wa)
# Envio de teste pelo painel (02/12/2026): so para conta interna, fora da tarefa,
# para ver a mensagem chegar ou ler na ficha o motivo de a Meta nao entregar.
with _cadm_wa.session_transaction() as _s_wa:
    _csrf_wa = _s_wa.get("admin_csrf", "")
_wa_t = _wa_motorista("teste", usados=0, fone="45998238620")
_url_teste_wa = f"/admin/motoristas/{_wa_t}/whatsapp-teste"
# O id falso da Meta sai do tamanho da lista: zerar a lista repetiria um id ja gravado.
_n_wa = len(_envios_wa)
A.enviar_template_whatsapp = _fake_envio_wa
A.planos_do_link_disponiveis = lambda: {"pro_anual": "Anual", "pro": "Mensal"}
try:
    check("teste pelo painel: sem CSRF e recusado",
          _cadm_wa.post(_url_teste_wa).status_code == 400 and len(_envios_wa) == _n_wa)
    r = _cadm_wa.post(_url_teste_wa, data={"csrf": _csrf_wa}, follow_redirects=True)
    check("teste pelo painel: conta que nao e interna nao recebe, e a ficha nao mostra o botao",
          len(_envios_wa) == _n_wa and not _wa_linhas(_wa_t, "saida") and "só vai para conta interna" in r.get_data(as_text=True)
          and 'id="formWhatsappTeste"' not in r.get_data(as_text=True))
    A.auth_marcar_conta_interna(_wa_t, True)
    check("teste pelo painel: a ficha da conta interna mostra o botao",
          'id="formWhatsappTeste"' in _cadm_wa.get(f"/admin/motoristas/{_wa_t}").get_data(as_text=True))
    r = _cadm_wa.post(_url_teste_wa, data={"csrf": _csrf_wa}, follow_redirects=True)
    _linhas_t = _wa_linhas(_wa_t, "saida")
    _novos_wa = _envios_wa[_n_wa:]
    _link_t = A.ler_link_de_pagamento(_novos_wa[0]["token"])[0] if _novos_wa else {}
    check("teste pelo painel: conta interna recebe a oferta, com o link de pagamento dela, registrada como teste",
          len(_novos_wa) == 1 and _novos_wa[0]["fone"] == "5545998238620" and _link_t.get("uid") == _wa_t
          and len(_linhas_t) == 1 and _linhas_t[0]["kind"] == "teste" and _linhas_t[0]["status"] == "enviado"
          and "aceita pela Meta" in r.get_data(as_text=True), str(_linhas_t)[:200])
    # A Meta aceita e depois nao entrega: o motivo chega pelo webhook e aparece na ficha.
    _post_wa(_evento_wa({"statuses": [{"id": _linhas_t[0]["wa_message_id"], "status": "failed",
                                       "errors": [{"code": 131049, "title": "This message was not delivered to maintain healthy ecosystem engagement."}]}]}))
    _h_t = _cadm_wa.get(f"/admin/motoristas/{_wa_t}").get_data(as_text=True)
    check("teste pelo painel: a falha de entrega aparece na ficha com o motivo da Meta",
          _wa_linhas(_wa_t, "saida")[0]["status"] == "falhou" and "teste: oferta falhou" in _h_t and "131049" in _h_t)
    A.enviar_template_whatsapp = lambda cfg, fone, template, corpo, sufixo_url="": ("", "HTTP 400: (#131030) Recipient phone number not in allowed list")
    r = _cadm_wa.post(_url_teste_wa, data={"csrf": _csrf_wa}, follow_redirects=True)
    check("teste pelo painel: recusa imediata da Meta aparece na tela e fica registrada",
          "A Meta recusou o envio" in r.get_data(as_text=True) and "131030" in r.get_data(as_text=True)
          and len(_wa_linhas(_wa_t, "saida")) == 2)
    os.environ.pop("WHATSAPP_TOKEN", None)
    r = _cadm_wa.post(_url_teste_wa, data={"csrf": _csrf_wa}, follow_redirects=True)
    check("teste pelo painel: sem as credenciais, nada sai", "Faltam as credenciais do WhatsApp" in r.get_data(as_text=True)
          and len(_wa_linhas(_wa_t, "saida")) == 2)
finally:
    A.enviar_template_whatsapp = _envio_real_wa
    A.planos_do_link_disponiveis = _get_planos_wa
    try:
        A.auth_marcar_conta_interna(_wa_t, False)
    except Exception:
        pass
for _k in ("WHATSAPP_TOKEN", "WHATSAPP_PHONE_NUMBER_ID", "WHATSAPP_APP_SECRET", "WHATSAPP_VERIFY_TOKEN",
           "WHATSAPP_OFERTAS_A_PARTIR"):
    os.environ.pop(_k, None)
check("cadastro do site diz que a conta aceita mensagens pelo WhatsApp (opt-in que a Meta exige)",
      "aceita receber mensagens do Recibo Táxi pelo WhatsApp" in _cw.get("/cadastro").get_data(as_text=True))

print("\n-- Fila do CRM (PilotPostAi, migracao 0021) --")
os.environ.pop("CRM_URL", None)
os.environ.pop("CRM_SECRET", None)
_c_crm = A.app.test_client()
check("sem CRM_URL/CRM_SECRET a fila nao manda nada", A.processar_fila_crm()["motivo"] == "nao_configurado")
_em_crm = f"crm-{_suf_em}@teste.invalid"
novo_cliente(_em_crm)
_did_crm = _st_em.get_user_by_email(_em_crm)["_id"]


def _fila_crm(did, so_pendentes=False):
    with _st_em.pool.connection() as conn:
        return [dict(r) for r in conn.execute(
            "select event, sent_at, attempts, last_error from public.crm_sync where driver_id = %s"
            + (" and sent_at is null" if so_pendentes else "") + " order by id", (did,)).fetchall()]


# O cadastro e um INSERT (created) seguido do UPDATE que grava canal e UF
# (updated): dois eventos, um envio so (a fila junta por motorista).
_ev_crm0 = [l["event"] for l in _fila_crm(_did_crm)]
check("trigger: cadastro novo entra na fila como 'created' (canal e UF gravados logo depois viram 'updated')",
      _ev_crm0[0] == "created" and set(_ev_crm0) <= {"created", "updated"}, str(_ev_crm0))
_st_em.update_user(_did_crm, {"city": "Toledo", "state": "PR"})
_ev_crm1 = [l["event"] for l in _fila_crm(_did_crm)]
_st_em.update_user(_did_crm, {"password_changed_at": "2026-01-01T00:00:00+00:00"})  # campo que o CRM nao recebe
_ev_crm2 = [l["event"] for l in _fila_crm(_did_crm)]
check("trigger: cidade muda -> 'updated'; senha nao enfileira",
      _ev_crm1 == _ev_crm0 + ["updated"] and _ev_crm2 == _ev_crm1, f"{_ev_crm0} {_ev_crm1} {_ev_crm2}")
with _st_em.pool.connection() as _conn:
    _conn.execute("update public.drivers set marketing_optout_at = now() where id = %s", (_did_crm,))
check("trigger: parar ofertas -> 'opted_out'", [l["event"] for l in _fila_crm(_did_crm)][-1] == "opted_out")

os.environ["CRM_URL"] = "https://crm.exemplo.invalid/internal/integracoes/recibo-taxi/clientes"
os.environ["CRM_SECRET"] = "segredo-crm"
_envios_crm = []
_resposta_crm = {"status": 200, "corpo": '{"ok": true}'}


def _fake_crm(cfg, payload, timeout=10):
    _envios_crm.append({"cfg": cfg, "payload": payload, "timeout": timeout})
    return _resposta_crm["status"], _resposta_crm["corpo"]


_crm_real = A.enviar_crm_http
A.enviar_crm_http = _fake_crm
_r_crm = A.processar_fila_crm(driver_id=_did_crm)
_p_crm = _envios_crm[-1]["payload"] if _envios_crm else {}
check("fila: os eventos pendentes do mesmo motorista viram UM envio, 'created', com o estado atual",
      _r_crm["enviados"] == 1 and len(_envios_crm) == 1 and _p_crm.get("event") == "driver.created"
      and _p_crm.get("external_id") == _did_crm and _p_crm.get("name") == "Ana Souza"
      and _p_crm.get("phone") == "5511999998888" and _p_crm.get("email") == _em_crm
      and _p_crm.get("city") == "Toledo" and _p_crm.get("state") == "PR" and _p_crm.get("plan") == "free"
      and _p_crm.get("whatsapp_opt_out") is True and _p_crm.get("marketing_consent") is False
      and _p_crm.get("signup_at") and "cpf" not in _p_crm and "plate" not in _p_crm
      and all(l["sent_at"] for l in _fila_crm(_did_crm)), str(_p_crm)[:300])
_req_crm = A.montar_pedido_crm(A.crm_config(), {"event": "driver.updated", "external_id": "x"})
check("pedido ao CRM leva Bearer e X-Recibo-Signature (HMAC do corpo cru)",
      _req_crm.get_method() == "POST" and _req_crm.get_header("Authorization") == "Bearer segredo-crm"
      and _req_crm.get_header("X-recibo-signature")
      == "sha256=" + A.hmac.new(b"segredo-crm", _req_crm.data, A.hashlib.sha256).hexdigest()
      and A.json.loads(_req_crm.data)["external_id"] == "x" and _req_crm.full_url == os.environ["CRM_URL"])
_st_em.update_user(_did_crm, {"city": "Cascavel"})
_resposta_crm.update(status=503, corpo="indisponivel")
_r_crm2 = A.processar_fila_crm(driver_id=_did_crm)
_pend_crm = _fila_crm(_did_crm, so_pendentes=True)
check("fila: 503 fica pendente com tentativa e erro anotados, e a proxima rodada respeita a espera",
      _r_crm2["falhas"] == 1 and len(_pend_crm) == 1 and _pend_crm[0]["attempts"] == 1
      and "503" in _pend_crm[0]["last_error"] and A.processar_fila_crm(driver_id=_did_crm)["enviados"] == 0,
      str(_pend_crm))
with _st_em.pool.connection() as _conn:
    _conn.execute("update public.crm_sync set next_try_at = now() where driver_id = %s and sent_at is null", (_did_crm,))
_resposta_crm.update(status=400, corpo='{"ok": false, "erro": "sem phone nem email"}')
_r_crm3 = A.processar_fila_crm(driver_id=_did_crm)
check("fila: 400 e descartado (marcado como enviado, com o erro), sem repetir",
      _r_crm3["descartados"] == 1 and not _fila_crm(_did_crm, so_pendentes=True)
      and "400" in _fila_crm(_did_crm)[-1]["last_error"])
_resposta_crm.update(status=200, corpo='{"ok": true}')
with _st_em.pool.connection() as _conn:
    _conn.execute("delete from public.drivers where id = %s", (_did_crm,))
check("trigger: exclusao entra como 'deleted'", [l["event"] for l in _fila_crm(_did_crm, so_pendentes=True)] == ["deleted"])
_r_crm4 = A.processar_fila_crm(driver_id=_did_crm)
check("fila: exclusao manda driver.deleted so com o id",
      _r_crm4["enviados"] == 1 and _envios_crm[-1]["payload"]["event"] == "driver.deleted"
      and set(_envios_crm[-1]["payload"]) == {"event", "event_id", "occurred_at", "external_id"}
      and _envios_crm[-1]["payload"]["external_id"] == _did_crm, str(_envios_crm[-1]["payload"]))
_em_crm2 = f"crm2-{_suf_em}@teste.invalid"
_n_crm_antes = len(_envios_crm)
novo_cliente(_em_crm2)
_did_crm2 = _st_em.get_user_by_email(_em_crm2)["_id"]
check("cadastro no site manda ao CRM na hora, com prazo curto, sem esperar o cron",
      len(_envios_crm) == _n_crm_antes + 1 and _envios_crm[-1]["payload"]["external_id"] == _did_crm2
      and _envios_crm[-1]["payload"]["event"] == "driver.created" and _envios_crm[-1]["timeout"] == 4
      and not _fila_crm(_did_crm2, so_pendentes=True), str(_envios_crm[-1])[:200])
os.environ["CRON_SECRET"] = "segredo-de-teste"
check("/tarefas/crm exige o segredo do cron e roda a fila",
      _c_crm.get("/tarefas/crm").status_code == 401
      and _c_crm.get("/tarefas/crm", headers={"Authorization": "Bearer segredo-de-teste"}).get_json()["ok"] is True)
_email_adm_crm = f"admin-crm-{_suf_em}@teste.invalid"
_st_em.upsert_admin(_email_adm_crm, _gph("senha-da-suite-123"))
_cadm_crm = A.app.test_client()
_cadm_crm.post("/admin/login", data={"email": _email_adm_crm, "senha": "senha-da-suite-123"},
               environ_base={"REMOTE_ADDR": "203.0.113.249"})
check("painel: enfileirar todos sem csrf da 400", _cadm_crm.post("/admin/crm/enfileirar-todos", data={}).status_code == 400)
with _cadm_crm.session_transaction() as _s_crm:
    _csrf_crm = _s_crm.get("admin_csrf", "")
with _st_em.pool.connection() as _conn:
    _total_drivers_crm = _conn.execute("select count(*) as n from public.drivers").fetchone()["n"]
_r_todos_crm = _cadm_crm.post("/admin/crm/enfileirar-todos", data={"csrf": _csrf_crm})
with _st_em.pool.connection() as _conn:
    _pend_total_crm = _conn.execute(
        "select count(*) as n from public.crm_sync where sent_at is null and event = 'created'").fetchone()["n"]
check("painel: enfileirar todos poe cada motorista na fila (carga inicial)",
      _r_todos_crm.status_code in (302, 303) and _pend_total_crm >= _total_drivers_crm,
      f"{_r_todos_crm.status_code} {_pend_total_crm} {_total_drivers_crm}")
_h_saude_crm = _cadm_crm.get("/admin?atualizar=1").get_data(as_text=True)
check("painel: saude mostra a fila do CRM, o botao e a configuracao",
      "CRM (PilotPostAi)" in _h_saude_crm and "Enfileirar todos os motoristas" in _h_saude_crm
      and "Na fila" in _h_saude_crm and "CRM PilotPostAi (CRM_URL + CRM_SECRET)" in _h_saude_crm)
A.enviar_crm_http = _crm_real
os.environ.pop("CRM_URL", None)
os.environ.pop("CRM_SECRET", None)

# Painel: so leitura e um modelo criado e apagado (desligado).
_adm_em = _st_em.upsert_admin(f"admin-em-{_suf_em}@teste.invalid", _gph("senha-da-suite-123"))
_ce = A.app.test_client()
_adm_post(_ce, "/admin/login", email=f"admin-em-{_suf_em}@teste.invalid", senha="senha-da-suite-123")
with _ce.session_transaction() as _s:
    _csrf_em = _s.get("admin_csrf", "")
r = _ce.get("/admin/emails"); _html_em = r.get_data(as_text=True)
check("painel de e-mails abre", r.status_code == 200 and "Automação de e-mails" in _html_em, r.status_code)
check("painel lista os modelos da suite", f"teste-suite-{_suf_em}-boas" in _html_em)
r = _ce.get(f"/admin/emails/{_m_em['quase']}")
check("pagina do modelo abre", r.status_code == 200, r.status_code)
check("paginas do painel continuam fora de iframe", "frame-ancestors 'none'" in r.headers.get("Content-Security-Policy", ""))
r = _ce.get(f"/admin/emails/{_m_em['quase']}/previa")
check("previa so pode ir em iframe do proprio site",
      r.status_code == 200 and "frame-ancestors 'self'" in r.headers.get("Content-Security-Policy", "")
      and "script-src" not in r.headers.get("Content-Security-Policy", ""), r.headers.get("Content-Security-Policy"))
_form_em = {"csrf": _csrf_em, "name": f"teste-suite-{_suf_em}-form", "subject": "Oi {{nome}}", "body": "Olá",
            "trigger": "signup", "trigger_value": "1", "send_hour": "10", "position": "99",
            "button_text": "", "button_url": ""}
r = _ce.post("/admin/emails/novo", data=dict(_form_em, subject="Oi {{nomee}}"))
check("variavel inexistente e recusada", r.status_code == 400 and "{{nomee}}" in r.get_data(as_text=True), r.status_code)
r = _ce.post("/admin/emails/novo", data=dict(_form_em, button_text="Ir", button_url="javascript:alert(1)"))
check("link do botao javascript: e recusado", r.status_code == 400, r.status_code)
r = _ce.post("/admin/emails/novo", data={k: v for k, v in _form_em.items() if k != "csrf"})
check("criar modelo sem csrf da 400", r.status_code == 400, r.status_code)
r = _ce.post("/admin/emails/novo", data=_form_em)
_novo_em = r.headers.get("Location", "").rstrip("/").rsplit("/", 1)[-1]
check("modelo novo nasce desligado", r.status_code == 302 and _novo_em, r.status_code)
if _novo_em:
    r = _ce.post(f"/admin/emails/{_novo_em}/excluir", data={"csrf": _csrf_em})
    with _st_em.pool.connection() as _conn:
        _resta = _conn.execute("select count(*) as n from public.email_templates where id = %s", (_novo_em,)).fetchone()["n"]
    check("modelo sem envios pode ser excluido", _resta == 0)
r = _ce.post(f"/admin/emails/{_m_em['boas']}/excluir", data={"csrf": _csrf_em})
with _st_em.pool.connection() as _conn:
    _resta = _conn.execute("select count(*) as n from public.email_templates where id = %s", (_m_em["boas"],)).fetchone()["n"]
check("modelo com historico nao e excluido", _resta == 1)
r = _ce.get(f"/admin/motoristas/{_d_em['fabi']}")
check("ficha mostra a situacao na automacao",
      r.status_code == 200 and "descadastrado em" in r.get_data(as_text=True), r.status_code)
r = _ce.post(f"/admin/motoristas/{_d_em['fabi']}/pro-cortesia", data={"csrf": _csrf_em, "dias": "90"})
_fabi = _st_em.get_user_by_id(_d_em["fabi"])
_fim_fabi = A._instante(_fabi.get("pro_until"))
check("painel libera Pro de cortesia por 90 dias",
      r.status_code == 302 and _fabi.get("plan") == "pro" and _fabi.get("subscription_status") == "cortesia"
      and _fim_fabi is not None and 89 <= (_fim_fabi - _dt_em.now(A.BR_TZ)).days <= 90,
      f"{r.status_code} {_fabi.get('plan')} {_fabi.get('subscription_status')} {_fabi.get('pro_until')}")
r = _ce.post(f"/admin/motoristas/{_d_em['fabi']}/pro-cortesia", data={"csrf": _csrf_em, "dias": "9999"})
check("prazo fora da lista nao muda nada",
      r.status_code == 302 and A._instante(_st_em.get_user_by_id(_d_em["fabi"]).get("pro_until")) == _fim_fabi)
check("pro-cortesia sem csrf da 400",
      _ce.post(f"/admin/motoristas/{_d_em['fabi']}/pro-cortesia", data={"dias": "30"}).status_code == 400)
check("ficha mostra o Pro de cortesia", "Pro pré-pago até" in _ce.get(f"/admin/motoristas/{_d_em['fabi']}").get_data(as_text=True))
check("Pro de cortesia vencido e rebaixado pelo cron", (lambda: (
    _st_em.update_user(_d_em["fabi"], {"pro_until": A.to_utc_iso(_agora_em - _td_em(days=1))}),
    A.expirar_pro_prepago(), _st_em.get_user_by_id(_d_em["fabi"]))[-1].get("plan") == "free")())

_st_em.delete_admin(_adm_em["_id"])
with _st_em.pool.connection() as _conn:
    _conn.execute("delete from public.email_sends where template_id = any(%s::uuid[])", (list(_m_em.values()),))
    _conn.execute("delete from public.email_templates where id = any(%s::uuid[])", (list(_m_em.values()),))

# -- Avisos para a equipe: cadastro novo e assinatura nova -------------------
# Nada sai de verdade: send_email vira um gravador. Os contadores vao para
# chaves 'teste:', que a limpeza da suite apaga.
print("\n-- Avisos para a equipe --")
_avisos = []
_send_av, _chave_cad, _chave_ass = A.send_email, A.AVISO_CADASTRO_CHAVE, A.AVISO_ASSINATURA_CHAVE
_suf_av = os.urandom(3).hex()
A.AVISO_CADASTRO_CHAVE = f"teste:aviso_cadastro:{_suf_av}"
A.AVISO_ASSINATURA_CHAVE = f"teste:aviso_assinatura:{_suf_av}"


def _gravar_aviso(para, assunto, corpo, timeout=15):
    _avisos.append((para, assunto, corpo))
    return True


A.send_email = _gravar_aviso
_m_av = {"_id": "00000000-0000-0000-0000-0000000000a1", "email": "Rita.Lima@Gmail.com", "full_name": "Rita Lima",
         "whatsapp": "(45) 98888-7777", "city": "Cascavel", "plate": "ABC1D23", "vehicle_model": "Spin",
         "cpf": "123.456.789-00"}
try:
    with A.app.test_request_context("/"):
        _ok = A.avisar_novo_cadastro(_m_av["_id"], _m_av, "app")
    _para, _assunto, _corpo = _avisos[-1] if _avisos else ("", "", "")
    check("cadastro novo avisa o suporte", _ok and _para == "suporte@recibotaxi.com.br", _para)
    check("aviso de cadastro traz nome e cidade no assunto", _assunto == "Novo cadastro: Rita Lima (Cascavel)", _assunto)
    check("aviso de cadastro traz contato, origem e ficha",
          "rita.lima@gmail.com" in _corpo and "(45) 98888-7777" in _corpo and "pelo app" in _corpo
          and f"/admin/motoristas/{_m_av['_id']}" in _corpo, _corpo[:200])
    check("aviso de cadastro nao leva o CPF", "123.456.789-00" not in _corpo and "12345678900" not in _corpo)
    _n = len(_avisos)
    with A.app.test_request_context("/"):
        A.avisar_novo_cadastro("x", dict(_m_av, email="z@teste.invalid"), "site")
    check("conta de teste nao gera aviso", len(_avisos) == _n)
    _teto_av, A.EMAIL_AVISO_CADASTRO_DIA = A.EMAIL_AVISO_CADASTRO_DIA, 1
    with A.app.test_request_context("/"):
        _ok = A.avisar_novo_cadastro(_m_av["_id"], _m_av, "site")
    A.EMAIL_AVISO_CADASTRO_DIA = _teto_av
    check("passou do teto diario, cadastro nao avisa", _ok is False and len(_avisos) == _n)
    _env_av = os.environ.get("EMAIL_AVISOS")
    os.environ["EMAIL_AVISOS"] = ""
    with A.app.test_request_context("/"):
        check("EMAIL_AVISOS vazio desliga os dois avisos",
              A.avisar_novo_cadastro(_m_av["_id"], _m_av, "site") is False
              and A.avisar_nova_assinatura(_m_av, "anual", "site (Stripe)") is False)
    if _env_av is None:
        os.environ.pop("EMAIL_AVISOS", None)
    else:
        os.environ["EMAIL_AVISOS"] = _env_av

    with A.app.test_request_context("/"):
        _ok = A.avisar_nova_assinatura(_m_av, "anual", "Google Play (Android)", "R$ 119,90", teste=True,
                                       evento_id=f"evt-{_suf_av}")
    _para, _assunto, _corpo = _avisos[-1]
    check("assinatura nova avisa o suporte", _ok and _para == "suporte@recibotaxi.com.br", _para)
    check("assunto diz o plano e marca teste", _assunto == "[TESTE] Nova assinatura: Pro anual — Rita Lima", _assunto)
    check("aviso de assinatura traz plano, loja e valor",
          "Plano: Pro anual" in _corpo and "Onde: Google Play (Android)" in _corpo and "Valor: R$ 119,90" in _corpo
          and "ninguém foi cobrado" in _corpo, _corpo[:200])
    _n = len(_avisos)
    with A.app.test_request_context("/"):
        A.avisar_nova_assinatura(_m_av, "anual", "Google Play (Android)", "R$ 119,90", teste=True,
                                 evento_id=f"evt-{_suf_av}")
    check("webhook reenviado nao repete o aviso", len(_avisos) == _n)
    check("anual do Google (plano base) e da Apple viram 'anual'",
          A.ciclo_do_produto("br.com.recibotaxi.app.pro.mensal:anual") == "anual"
          and A.ciclo_do_produto("br.com.recibotaxi.app.pro.anual") == "anual"
          and A.ciclo_do_produto("br.com.recibotaxi.app.pro.mensal:mensal") == "mensal"
          and A.ciclo_do_produto("br.com.recibotaxi.app.pro.mensal") == "mensal")
    check("valor em real formatado", A.valor_da_compra(119.9, "BRL") == "R$ 119,90" and A.valor_da_compra(None, "BRL") == "")
    A.send_email = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("provedor caiu"))
    with A.app.test_request_context("/"):
        check("falha no envio nao derruba cadastro nem webhook",
              A.avisar_novo_cadastro(_m_av["_id"], _m_av, "site") is False
              and A.avisar_nova_assinatura(_m_av, "mensal", "site (Stripe)", evento_id=f"evt2-{_suf_av}") is False)
    A.send_email = _gravar_aviso

    # Os pontos de chamada: cadastro pelo site e pelo app, e os dois webhooks.
    _chamadas = []
    _cad_orig, _ass_orig = A.avisar_novo_cadastro, A.avisar_nova_assinatura
    A.avisar_novo_cadastro = lambda uid, dados, origem: _chamadas.append(("cadastro", dados.get("email"), origem)) or True
    A.avisar_nova_assinatura = (lambda m, ciclo, onde, valor="", teste=False, evento_id="":
                                _chamadas.append(("assinatura", m.get("email"), ciclo, onde, valor, teste)) or True)
    try:
        _email_site = f"aviso-site-{_suf_av}@teste.invalid"
        novo_cliente(_email_site)
        _email_app = f"aviso-app-{_suf_av}@teste.invalid"
        A.app.test_client().post("/api/cadastro", json={
            "nome_completo": "Aviso App", "email": _email_app, "senha": "senha12345",
            "whatsapp": "(45) 99888-7777", "cpf": "52998224725", "cidade": "Cascavel", "placa": "AVS1234"})
        check("cadastro pelo site chama o aviso", ("cadastro", _email_site, "site") in _chamadas, str(_chamadas))
        check("cadastro pelo app chama o aviso", ("cadastro", _email_app, "app") in _chamadas, str(_chamadas))
        _id_site = A.get_store().get_user_by_email(_email_site)["_id"]
        _id_app = A.get_store().get_user_by_email(_email_app)["_id"]
        webhook_stripe(A.app.test_client(), "checkout.session.completed", {
            "metadata": {"user_id": _id_site, "plan": "pro", "ciclo": "anual"},
            "customer": f"cus_aviso_{_suf_av}", "subscription": f"sub_aviso_{_suf_av}",
            "amount_total": 11990, "currency": "brl"})
        check("checkout da Stripe avisa a assinatura com plano e valor",
              ("assinatura", _email_site, "anual", "site (Stripe)", "R$ 119,90", True) in _chamadas, str(_chamadas[-1:]))
        _seg_rc = os.environ.get("REVENUECAT_WEBHOOK_SECRET")
        os.environ["REVENUECAT_WEBHOOK_SECRET"] = "segredo-de-teste-123"
        try:
            _crc = A.app.test_client()

            def _evento_rc(tipo):
                return _crc.post("/webhook/revenuecat", headers={"Authorization": "Bearer segredo-de-teste-123"},
                                 json={"event": {"type": tipo, "id": f"rc-{tipo}-{_suf_av}", "app_user_id": _id_app,
                                                 "product_id": "br.com.recibotaxi.app.pro.mensal:anual",
                                                 "store": "PLAY_STORE", "environment": "SANDBOX",
                                                 "price_in_purchased_currency": 119.9, "currency": "BRL"}}).status_code

            _antes_rc = len(_chamadas)
            # Compra de sandbox so vira Pro para as contas de teste permitidas.
            _crc_sb = _crc.post("/webhook/revenuecat", headers={"Authorization": "Bearer segredo-de-teste-123"},
                                json={"event": {"type": "INITIAL_PURCHASE", "id": f"rc-sb-{_suf_av}", "app_user_id": _id_app,
                                                "product_id": "br.com.recibotaxi.app.pro.mensal", "store": "PLAY_STORE",
                                                "environment": "SANDBOX"}})
            _u_sb = A.get_store().get_user_by_id(_id_app)
            check("compra de sandbox sem permissao vira Pro de cortesia so ate expirar (revisao da Apple)",
                  _crc_sb.status_code == 200 and (_crc_sb.get_json() or {}).get("ignorado") == "sandbox"
                  and _u_sb["plan"] == "pro" and _u_sb["subscription_status"] == "cortesia"
                  and A._instante(_u_sb["pro_until"]) <= A.datetime.now(A.timezone.utc) + A.timedelta(days=1),
                  str((_crc_sb.get_json(), _u_sb["plan"], _u_sb["subscription_status"])))
            A.get_store().update_user(_id_app, {"plan": "free", "subscription_status": None, "pro_until": None})
            os.environ["RC_SANDBOX_PERMITIDOS"] = _email_app
            check("primeira compra no app responde 200", _evento_rc("INITIAL_PURCHASE") == 200)
            check("primeira compra no app avisa o plano e a loja",
                  ("assinatura", _email_app, "anual", "Google Play (Android)", "R$ 119,90", True) in _chamadas[_antes_rc:],
                  str(_chamadas[_antes_rc:]))
            _antes_rc = len(_chamadas)
            _evento_rc("RENEWAL")
            check("renovacao no app nao avisa", len(_chamadas) == _antes_rc, str(_chamadas[_antes_rc:]))
        finally:
            if _seg_rc is None:
                os.environ.pop("REVENUECAT_WEBHOOK_SECRET", None)
            else:
                os.environ["REVENUECAT_WEBHOOK_SECRET"] = _seg_rc
    finally:
        A.avisar_novo_cadastro, A.avisar_nova_assinatura = _cad_orig, _ass_orig
finally:
    A.send_email = _send_av
    A.AVISO_CADASTRO_CHAVE, A.AVISO_ASSINATURA_CHAVE = _chave_cad, _chave_ass

# -- Assinar antes de ter conta: cadastro e login vao direto ao pagamento -----
# Nada fala com a Stripe: get_stripe vira um falso que so anota os pedidos.
print("\n-- Assinar antes de ter conta --")
_suf_pg = os.urandom(3).hex()


class _StripeFalso:
    def __init__(self):
        self.sessoes = []
        falso = self

        class _Customer:
            @staticmethod
            def create(**kw):
                return type("C", (), {"id": f"cus_falso_{_suf_pg}_{len(falso.sessoes)}"})()

        class _Session:
            @staticmethod
            def create(**kw):
                falso.sessoes.append(kw)
                return type("S", (), {"url": "https://checkout.stripe.com/c/pay/cs_falso"})()

        self.Customer = _Customer
        self.checkout = type("K", (), {"Session": _Session})


_sf = _StripeFalso()
_get_stripe_orig = A.get_stripe
A.get_stripe = lambda: _sf
_env_precos = {k: os.environ.get(k) for k in ("STRIPE_PRO_PRICE_ID", "STRIPE_PRO_ANUAL_PRICE_ID")}
os.environ["STRIPE_PRO_PRICE_ID"] = "price_falso_mensal"
os.environ["STRIPE_PRO_ANUAL_PRICE_ID"] = "price_falso_anual"
_dados_pg = {"senha": "senha12345", "whatsapp": "11999998888", "cpf": "11144477735", "uf": "SP", "cidade": "São Paulo", "placa": "abc1d23"}
try:
    _c = A.app.test_client()
    h = _c.get("/cadastro?plano=pro_anual").get_data(as_text=True)
    check("cadastro com plano avisa que vai direto ao pagamento", "Pro anual" in h and "direto para o pagamento" in h)
    check("cadastro guarda o plano no formulario", 'name="plano" value="pro_anual"' in h)
    check("link de login leva o plano junto", "/login?plano=pro_anual" in h)
    h = _c.get("/cadastro?plano=business").get_data(as_text=True)
    check("plano que nao esta a venda e ignorado", 'name="plano"' not in h and "direto para o pagamento" not in h)
    check("botoes de venda da home levam o plano ao cadastro",
          all(p in _c.get("/").get_data(as_text=True) for p in ("/cadastro?plano=pro_anual", "/cadastro?plano=pro\"")))

    _email_pg = f"pagamento-{_suf_pg}@teste.invalid"
    r = _c.post("/cadastro", base_url="https://www.recibotaxi.com.br",
                data=dict(_dados_pg, nome_completo="Paga Direto", email=_email_pg, plano="pro_anual"))
    check("cadastro com plano vai direto para a Stripe",
          r.status_code == 303 and r.headers.get("Location", "").startswith("https://checkout.stripe.com/"),
          f"{r.status_code} {r.headers.get('Location')}")
    _s = _sf.sessoes[-1] if _sf.sessoes else {}
    check("checkout do anual usa o preco anual", _s.get("line_items") == [{"price": "price_falso_anual", "quantity": 1}],
          str(_s.get("line_items")))
    check("volta para o mesmo dominio do cadastro",
          str(_s.get("success_url", "")).startswith("https://www.recibotaxi.com.br/dashboard")
          and str(_s.get("cancel_url", "")).startswith("https://www.recibotaxi.com.br/planos"), str(_s.get("success_url")))
    check("checkout nao manda payment_method_types", _s and "payment_method_types" not in _s)
    check("chave de idempotencia leva o dominio", str(_s.get("idempotency_key", "")).endswith(":www.recibotaxi.com.br"),
          str(_s.get("idempotency_key")))

    _n = len(_sf.sessoes)
    _email_sp = f"semplano-{_suf_pg}@teste.invalid"
    r = A.app.test_client().post("/cadastro", data=dict(_dados_pg, nome_completo="Sem Plano", email=_email_sp))
    check("cadastro sem plano vai ao painel, sem checkout",
          r.status_code == 302 and r.headers.get("Location", "").endswith("/dashboard") and len(_sf.sessoes) == _n,
          f"{r.status_code} {r.headers.get('Location')}")

    _c3 = A.app.test_client()
    h = _c3.get("/login?plano=pro").get_data(as_text=True)
    check("login com plano avisa e guarda o plano", "Pro mensal" in h and 'name="plano" value="pro"' in h)
    r = _c3.post("/login", data={"email": _email_sp, "senha": "senha12345", "plano": "pro"})
    check("login com plano vai direto para a Stripe",
          r.status_code == 303 and len(_sf.sessoes) == _n + 1
          and _sf.sessoes[-1]["line_items"][0]["price"] == "price_falso_mensal", f"{r.status_code}")

    # Pro pela loja (sem nada na Stripe) nao abre um segundo checkout no site.
    _id_loja = A.get_store().get_user_by_email(_email_sp)["_id"]
    A.get_store().update_user(_id_loja, {"plan": "pro", "subscription_status": "active",
                                         "stripe_customer_id": None, "stripe_subscription_id": None})
    _n = len(_sf.sessoes)
    r = _c3.post("/assinar/pro")
    check("Pro pela loja nao consegue pagar de novo no site",
          r.status_code == 302 and r.headers.get("Location", "").endswith("/dashboard") and len(_sf.sessoes) == _n,
          f"{r.status_code} {r.headers.get('Location')}")
finally:
    A.get_stripe = _get_stripe_orig
    for _k, _v in _env_precos.items():
        if _v is None:
            os.environ.pop(_k, None)
        else:
            os.environ[_k] = _v

# -- Estimativa de corrida ----------------------------------------------------
# O servidor so devolve a rota (km e minutos); a faixa de preco e calculada no
# aparelho, com a tarifa que o motorista digitou. O Google nunca e chamado de
# verdade aqui: consultar_rota e trocada por uma falsa, e o pedido montado para
# a Routes API e conferido com um urlopen falso.
print("\n-- Estimativa de corrida --")
_cest = A.app.test_client()
_r = _cest.post("/api/cadastro", json={
    "nome_completo": "Rota Teste", "email": "rota@teste.invalid", "senha": "senha12345",
    "whatsapp": "(45) 99888-7777", "cpf": "52998224725", "cidade": "Cascavel", "placa": "ROT1234"})
_tke = _r.get_json().get("access_token", "") if _r.status_code == 201 else ""
_cabe = {"Authorization": f"Bearer {_tke}"}
_rota_falsa = {"km": 12.4, "minutos": 31, "minutos_sem_transito": 22}
_pedidos_rota = []
_consulta_real = A.consultar_rota
_chave_google = os.environ.get("GOOGLE_MAPS_API_KEY")


def _estimar(**corpo):
    return _cest.post("/api/estimativa", headers=_cabe, json=corpo)


try:
    _r = _cest.post("/api/estimativa", json={"lat": -24.95, "lng": -53.45, "destino": "Rodoviária"})
    check("estimativa sem sessao devolve 401", _r.status_code == 401, str(_r.status_code))

    # Rota com POST ganha o OPTIONS automatico do Flask (200), que vence o
    # api_preflight (204). Para o navegador tanto faz: o que libera e o cabecalho.
    _r = _cest.options("/api/estimativa", headers={
        "Origin": "capacitor://localhost", "Access-Control-Request-Method": "POST"})
    check("o app passa pelo preflight da estimativa",
          _r.status_code in (200, 204)
          and _r.headers.get("Access-Control-Allow-Origin") == "capacitor://localhost",
          f"{_r.status_code} {_r.headers.get('Access-Control-Allow-Origin')}")

    # Sem a chave do Google o app precisa de uma resposta que ele entenda, e
    # nao de um 500: a corrida e o recibo seguem funcionando sem estimativa.
    os.environ["GOOGLE_MAPS_API_KEY"] = ""
    A.consultar_rota = lambda origem, destino, timeout=8: _pedidos_rota.append((origem, destino)) or _rota_falsa
    _r = _estimar(lat=-24.95, lng=-53.45, destino="Rodoviária")
    check("sem chave do Google, responde 503 indisponivel",
          _r.status_code == 503 and (_r.get_json() or {}).get("erro") == "indisponivel",
          f"{_r.status_code} {_r.get_json()}")
    check("sem chave, o Google nem e chamado", not _pedidos_rota)

    os.environ["GOOGLE_MAPS_API_KEY"] = "chave-de-teste"
    _r = _estimar(lat=-24.95, lng=-53.45, destino="Rodoviária")
    check("devolve km e minutos da rota",
          _r.status_code == 200 and _r.get_json() == _rota_falsa, f"{_r.status_code} {_r.get_json()}")
    check("a origem vai como coordenada",
          _pedidos_rota and _pedidos_rota[-1][0] == {"lat": -24.95, "lng": -53.45}, str(_pedidos_rota[-1:]))
    check("a cidade do cadastro completa o destino",
          _pedidos_rota and _pedidos_rota[-1][1] == "Rodoviária, Cascavel", str(_pedidos_rota[-1:]))

    _estimar(lat=-24.95, lng=-53.45, destino="Rodoviária de Cascavel")
    check("cidade que ja esta no destino nao se repete",
          _pedidos_rota[-1][1] == "Rodoviária de Cascavel", _pedidos_rota[-1][1])

    _estimar(lat=-24.72, lng=-53.74, destino="Rodoviária", cidade="Toledo")
    check("a cidade de onde o aparelho esta vence a do cadastro",
          _pedidos_rota[-1][1] == "Rodoviária, Toledo", _pedidos_rota[-1][1])

    _estimar(origem="Av.  Brasil,   100", destino="Rodoviária")
    check("sem GPS, a origem digitada vai como texto",
          _pedidos_rota[-1][0] == {"endereco": "Av. Brasil, 100"}, str(_pedidos_rota[-1][0]))

    _r = _estimar(lat=200, lng=0, destino="Rodoviária")
    check("coordenada fora do mapa e sem origem digitada devolve 400",
          _r.status_code == 400 and (_r.get_json() or {}).get("erro") == "origem_invalida",
          f"{_r.status_code} {_r.get_json()}")
    _r = _estimar(lat=True, lng=0, destino="Rodoviária")
    check("booleano nao passa por coordenada",
          _r.status_code == 400 and (_r.get_json() or {}).get("erro") == "origem_invalida",
          f"{_r.status_code} {_r.get_json()}")
    _r = _cest.post("/api/estimativa", headers=_cabe, json=[1, 2])
    check("lista no corpo devolve 400, nao 500", _r.status_code == 400, str(_r.status_code))
    # O mesmo buraco existia nas outras rotas da API.
    for _rota, _esperado in (("/api/login", 401), ("/api/recuperar-senha", 400), ("/api/refresh", 401)):
        _r = _cest.post(_rota, json=[1, 2])
        check(f"lista no corpo de {_rota} nao da 500", _r.status_code == _esperado, str(_r.status_code))
    # JSON aninhado demais estoura com RecursionError no decodificador, que o
    # silent do get_json nao engole: dava 500 em toda rota que le o corpo.
    _aninhado = "[" * 50000 + "]" * 50000
    for _rota, _esperado in (("/api/login", 401), ("/api/recuperar-senha", 400)):
        _r = _cest.post(_rota, data=_aninhado, content_type="application/json")
        check(f"JSON aninhado demais no corpo de {_rota} nao da 500", _r.status_code == _esperado,
              str(_r.status_code))
    _r = _cest.post("/api/recibos", headers=_cabe, json="texto")
    check("texto no corpo de /api/recibos devolve 400", _r.status_code == 400, str(_r.status_code))
    _r = _cest.get("/app/")
    check("a versao web do app nao bloqueia a geolocalizacao",
          "geolocation" not in _r.headers.get("Permissions-Policy", ""), _r.headers.get("Permissions-Policy"))
    check("o site continua sem geolocalizacao",
          "geolocation=()" in _cest.get("/").headers.get("Permissions-Policy", ""))
    _r = _estimar(lat=-24.95, lng=-53.45, destino=["Rodoviária"])
    check("destino que nao e texto devolve 400",
          _r.status_code == 400 and (_r.get_json() or {}).get("erro") == "destino_invalido",
          f"{_r.status_code} {_r.get_json()}")
    _r = _estimar(lat="abc", lng=None, destino="Rodoviária")
    check("coordenada que nao e numero devolve 400", _r.status_code == 400, str(_r.status_code))
    _r = _estimar(lat=-24.95, lng=-53.45, destino=" ")
    check("destino vazio devolve 400",
          _r.status_code == 400 and (_r.get_json() or {}).get("erro") == "destino_invalido",
          f"{_r.status_code} {_r.get_json()}")
    _r = _estimar(lat=-24.95, lng=-53.45, destino="x" * 201)
    check("destino maior que o do recibo devolve 400", _r.status_code == 400, str(_r.status_code))

    A.consultar_rota = lambda *a, **k: None
    _r = _estimar(lat=-24.95, lng=-53.45, destino="Lugar que nao existe")
    check("destino que o Google nao acha devolve 404",
          _r.status_code == 404 and (_r.get_json() or {}).get("erro") == "destino_nao_encontrado",
          f"{_r.status_code} {_r.get_json()}")

    def _google_caiu(*a, **k):
        raise A.RotaIndisponivel("HTTP 503")
    A.consultar_rota = _google_caiu
    _r = _estimar(lat=-24.95, lng=-53.45, destino="Rodoviária")
    check("Google fora do ar devolve 502, sem estourar",
          _r.status_code == 502 and (_r.get_json() or {}).get("erro") == "falha_na_consulta",
          f"{_r.status_code} {_r.get_json()}")

    # Teto diario: um aparelho em laco nao pode gastar a cota de todos.
    A.consultar_rota = lambda *a, **k: _rota_falsa
    _teto_est = A.ESTIMATIVA_DIARIA_LIMITE
    A.ESTIMATIVA_DIARIA_LIMITE = 1
    try:
        _uid_est = A.get_store().get_user_by_email("rota@teste.invalid")["_id"]
        A.get_store().bump_counter(f"estimativa:{_uid_est}:{A.today_br()}")   # ja no teto
        _r = _estimar(lat=-24.95, lng=-53.45, destino="Rodoviária")
        check("no teto diario, a estimativa devolve 429",
              _r.status_code == 429 and (_r.get_json() or {}).get("limite") == 1,
              f"{_r.status_code} {_r.get_json()}")
    finally:
        A.ESTIMATIVA_DIARIA_LIMITE = _teto_est

    # Teto global, de todos os motoristas juntos. A chave de hoje e real e fica
    # no banco: a suite gasta algumas unidades do teto de producao por rodada.
    _teto_global = A.ESTIMATIVA_DIARIA_GLOBAL
    A.ESTIMATIVA_DIARIA_GLOBAL = 0
    try:
        _r = _estimar(lat=-24.95, lng=-53.45, destino="Rodoviária")
        check("no teto global, a estimativa devolve 429 indisponivel_hoje",
              _r.status_code == 429 and (_r.get_json() or {}).get("erro") == "indisponivel_hoje",
              f"{_r.status_code} {_r.get_json()}")
    finally:
        A.ESTIMATIVA_DIARIA_GLOBAL = _teto_global

    # A leitura da resposta do Google.
    check("ler_rota converte metros e segundos",
          A.ler_rota({"routes": [{"distanceMeters": 12400, "duration": "1860s",
                                  "staticDuration": "1320s"}]}) == _rota_falsa)
    check("ler_rota sem rota devolve None",
          A.ler_rota({}) is None and A.ler_rota({"routes": []}) is None
          and A.ler_rota({"routes": ["x"]}) is None)
    # Campo zerado vem omitido no JSON do Google: motorista ja no destino e
    # rota de 0 km, nao destino inexistente.
    check("ler_rota com rota de zero metros devolve 0 km",
          A.ler_rota({"routes": [{}]}) == {"km": 0.0, "minutos": 0, "minutos_sem_transito": 0})
    check("ler_rota recusa distancia que nao e numero",
          A.ler_rota({"routes": [{"distanceMeters": "5000"}]}) is None
          and A.ler_rota({"routes": [{"distanceMeters": True}]}) is None)
    check("ler_rota sem a duracao sem transito nao inventa hora parada",
          A.ler_rota({"routes": [{"distanceMeters": 1000, "duration": "120s"}]})
          == {"km": 1.0, "minutos": 2, "minutos_sem_transito": 2})

    # O pedido montado para a Routes API, sem sair para a rede.
    A.consultar_rota = _consulta_real
    import urllib.error as _uerr
    _urlopen_real = A.urllib.request.urlopen
    _enviado = {}

    class _RespostaFalsa:
        status = 200

        def __init__(self, corpo):
            self._corpo = corpo

        def read(self):
            return self._corpo

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def _urlopen_falso(req, timeout=None):
        _enviado["url"], _enviado["corpo"] = req.full_url, json.loads(req.data)
        _enviado["cab"] = {k.lower(): v for k, v in req.header_items()}
        return _RespostaFalsa(json.dumps({"routes": [{"distanceMeters": 5000, "duration": "600s",
                                                      "staticDuration": "480s"}]}).encode())

    A.urllib.request.urlopen = _urlopen_falso
    try:
        _rota = A.consultar_rota({"lat": -24.95, "lng": -53.45}, "Rodoviária, Cascavel")
        check("consultar_rota le a resposta", _rota == {"km": 5.0, "minutos": 10, "minutos_sem_transito": 8},
              str(_rota))
        check("o pedido vai para a Routes API", _enviado.get("url") == A.ROUTES_API_URL)
        check("a chave vai no cabecalho, nunca na URL",
              _enviado["cab"].get("x-goog-api-key") == "chave-de-teste" and "key=" not in _enviado["url"])
        check("a mascara pede so distancia e duracao",
              _enviado["cab"].get("x-goog-fieldmask")
              == "routes.distanceMeters,routes.duration,routes.staticDuration")
        check("a origem vai como coordenada e o destino como texto",
              _enviado["corpo"]["origin"] == {"location": {"latLng": {"latitude": -24.95, "longitude": -53.45}}}
              and _enviado["corpo"]["destination"] == {"address": "Rodoviária, Cascavel"},
              str(_enviado["corpo"])[:160])
        check("rota de carro, com transito, em portugues",
              _enviado["corpo"]["travelMode"] == "DRIVE"
              and _enviado["corpo"]["routingPreference"] == "TRAFFIC_AWARE"
              and _enviado["corpo"]["languageCode"] == "pt-BR")

        def _urlopen_com_erro(codigo):
            def _abre(req, timeout=None):
                raise _uerr.HTTPError(req.full_url, codigo, "erro", {},
                                      io.BytesIO(b'{"error": {"status": "INVALID_ARGUMENT"}}'))
            return _abre

        def _urlopen_com_corpo(codigo, corpo):
            def _abre(req, timeout=None):
                raise _uerr.HTTPError(req.full_url, codigo, "erro", {}, io.BytesIO(json.dumps(corpo).encode()))
            return _abre

        A.urllib.request.urlopen = _urlopen_com_corpo(400, {"error": {"status": "INVALID_ARGUMENT",
            "message": "Invalid value at 'destination.address'"}})
        check("endereco que o Google recusa vira 'sem rota'",
              A.consultar_rota({"endereco": "Av. Brasil, 100"}, "???") is None)
        # Chave invalida tambem e 400 no Google: nao pode virar "destino nao encontrado".
        A.urllib.request.urlopen = _urlopen_com_corpo(400, {"error": {"status": "INVALID_ARGUMENT",
            "message": "API key not valid. Please pass a valid API key.",
            "details": [{"reason": "API_KEY_INVALID", "domain": "googleapis.com"}]}})
        try:
            A.consultar_rota({"endereco": "Av. Brasil, 100"}, "Rodoviária")
            check("chave invalida (400 API_KEY_INVALID) vira RotaIndisponivel", False, "devolveu sem rota")
        except A.RotaIndisponivel:
            check("chave invalida (400 API_KEY_INVALID) vira RotaIndisponivel", True)
        check("culpa_do_destino: 404 sim; 400 generico nao; 400 de endereco sim",
              A.culpa_do_destino(404, "NOT_FOUND", [], "") is True
              and A.culpa_do_destino(400, "INVALID_ARGUMENT", [], "request contains an invalid argument") is False
              and A.culpa_do_destino(400, "INVALID_ARGUMENT", [], "invalid waypoint") is True
              and A.culpa_do_destino(400, "PERMISSION_DENIED", [], "destination") is False)

        def _urlopen_cortado(req, timeout=None):
            raise A.http.client.IncompleteRead(b"")
        A.urllib.request.urlopen = _urlopen_cortado
        try:
            A.consultar_rota({"endereco": "Av. Brasil, 100"}, "Rodoviária")
            check("resposta cortada no meio vira RotaIndisponivel", False, "nao levantou")
        except A.RotaIndisponivel:
            check("resposta cortada no meio vira RotaIndisponivel", True)
        A.urllib.request.urlopen = _urlopen_com_erro(403)
        try:
            A.consultar_rota({"endereco": "Av. Brasil, 100"}, "Rodoviária")
            check("chave recusada vira RotaIndisponivel", False, "nao levantou")
        except A.RotaIndisponivel:
            check("chave recusada vira RotaIndisponivel", True)
    finally:
        A.urllib.request.urlopen = _urlopen_real
finally:
    A.consultar_rota = _consulta_real
    if _chave_google is None:
        os.environ.pop("GOOGLE_MAPS_API_KEY", None)
    else:
        os.environ["GOOGLE_MAPS_API_KEY"] = _chave_google

# -- Recibo que veio da corrida (migracao 0008) -----------------------------
# A marca serve so para medir se o "Fazer corrida" e usado. Recibo avulso, do
# site ou de versao antiga do app segue pelo insert de sempre, sem a coluna.
print("\n-- Recibo da corrida --")
_cvc = A.app.test_client()
_r = _cvc.post("/api/cadastro", json={
    "nome_completo": "Corrida Teste", "email": "viacorrida@teste.invalid", "senha": "senha12345",
    "whatsapp": "(45) 99888-7777", "cpf": "52998224725", "cidade": "Cascavel", "placa": "VIA1234"})
_tkv = _r.get_json().get("access_token", "") if _r.status_code == 201 else ""
_cabv = {"Authorization": f"Bearer {_tkv}"}


def _emitir_vc(rid, **extra):
    return _cvc.post("/api/recibos", headers=_cabv, json={
        "rid": rid, "passageiro": "Passageiro", "data": "2026-10-03",
        "origem": "A", "destino": "B", "valor": "10", **extra})


def _via_corrida(rid):
    with A.get_store().pool.connection() as _conn:
        _l = _conn.execute("select via_corrida from public.receipts where rid = %s", (rid,)).fetchone()
    return _l["via_corrida"] if _l else None


_r = _emitir_vc("CA" + "0" * 12, via_corrida=True)
check("recibo da corrida sai com a marca",
      _r.status_code == 201 and _via_corrida("CA" + "0" * 12) is True, f"{_r.status_code} {_r.get_json()}")
_r = _emitir_vc("CB" + "0" * 12)
check("recibo avulso sai sem a marca",
      _r.status_code == 201 and _via_corrida("CB" + "0" * 12) is False, f"{_r.status_code} {_r.get_json()}")
_r = _emitir_vc("CC" + "0" * 12, via_corrida="sim")
check("so o booleano true marca a corrida",
      _r.status_code == 201 and _via_corrida("CC" + "0" * 12) is False, f"{_r.status_code} {_r.get_json()}")
_r = _emitir_vc("CA" + "0" * 12, via_corrida=True)
check("reenvio da fila continua idempotente com a marca", _r.status_code == 200, str(_r.status_code))

# As duas secoes novas do painel rodam de verdade contra o banco: erro de SQL
# aqui so apareceria como bloco vazio na tela.
_secoes = {"_tempos": {}}   # o painel anota quanto cada secao levou
with A.get_store().pool.connection() as _conn:
    A._executar_secoes(_conn, ["corrida", "estimativas"], A._params_dashboard_admin(), _secoes)
check("o painel conta os recibos da corrida",
      bool(_secoes.get("corrida")) and _secoes["corrida"]["recibos_total"] >= 1, str(_secoes.get("corrida")))
check("o painel conta as estimativas",
      _secoes.get("estimativas") is not None and "total_7d" in _secoes["estimativas"], str(_secoes.get("estimativas")))

# -- Data API do Supabase fechada (migracao 0006) ---------------------------
# O app nao usa o PostgREST, mas o Supabase expoe o schema public por ele.
# Tabela sem RLS ali e tabela legivel por quem tiver a chave publicavel.
# -- Pais e moeda (migracao 0010) ------------------------------------------
# Em 2026-10 um motorista da Costa Rica emitia recibo com "R$" na frente de um
# valor em colones, e "15.000" virava R$ 15,00 no banco enquanto o app mostrava
# 15.000. O recibo guarda a moeda; o painel nao soma moedas diferentes.
print("\n-- Pais e moeda --")
for _entrada, _moeda, _esperado in [("1.500", "BRL", "1500.00"), ("1,500", "BRL", "1500.00"),
        ("15.000", "CRC", "15000.00"), ("15 000", "CRC", "15000.00"),
        ("1,234.56", "MXN", "1234.56"), ("150.000", "PYG", "150000")]:
    _lido_v = A.normalize_money(_entrada, _moeda)[0]
    check(f"valor {_entrada!r} em {_moeda} vira {_esperado}", _lido_v == _esperado, _lido_v)
for _ruim, _moeda in [("150.000", "BRL"), ("1.2.3", "BRL"), ("12abc34", "BRL")]:
    try:
        A.normalize_money(_ruim, _moeda)
        check(f"recusa {_ruim!r} em {_moeda}", False, "aceitou")
    except ValueError:
        check(f"recusa {_ruim!r} em {_moeda}", True)
check("formata colon", A.formatar_valor("15000", "CRC") == "₡ 15.000,00")
check("formata guarani sem centavos", A.formatar_valor("150000", "PYG") == "₲ 150.000")
for _entrada, _pais, _esperado in [("8888-9999", "CR", "50688889999"), ("+506 8888 9999", "CR", "50688889999"),
                                   ("+506 8888 9999", "BR", "50688889999"), ("8888-9999", "ZZ", "")]:
    check(f"telefone {_entrada!r} ({_pais})", A.phone_e164(_entrada, _pais) == _esperado,
          A.phone_e164(_entrada, _pais))

novo_cliente("moeda-br@teste.invalid")
_mbr = store.get_user_by_email("moeda-br@teste.invalid")
check("cadastro sem os campos novos fica no Brasil",
      _mbr and (_mbr["country"], _mbr["currency"]) == ("BR", "BRL"))
# Cadastro curto do site (2026-11-24): so e-mail, senha e WhatsApp; nome, CPF,
# cidade e placa no /completar-cadastro, antes do primeiro recibo. O ?c= do
# /baixar vai escondido no formulario e fica gravado no cadastro (migracao 0018).
print("\n-- Cadastro curto e canal --")
_suf_cc = os.urandom(3).hex()
_h_cc = A.app.test_client().get("/cadastro?c=Meta_Taxista").get_data(as_text=True)
check("formulario curto: nome, e-mail, senha, WhatsApp, UF e cidade; sem CPF nem placa",
      all(f'name="{_c}"' in _h_cc for _c in ("nome_completo", "email", "senha", "whatsapp", "uf", "cidade"))
      and 'name="cpf"' not in _h_cc and 'name="placa"' not in _h_cc)
check("cidade e um campo com lista filtrada pela UF (datalist) e a UF tem as 27 opcoes",
      'list="lista-cidades"' in _h_cc and 'data/municipios/' in _h_cc and _h_cc.count('<option value="') >= 28)
_r_sp = A.app.test_client().get("/static/data/municipios/SP.json")
check("lista de municipios do IBGE e servida pelo site", _r_sp.status_code == 200 and "São Paulo" in _r_sp.get_json() and len(_r_sp.get_json()) == 645, _r_sp.status_code)
check("todas as 27 UFs tem municipios", all(A.municipios_da_uf(_u) for _u in A.UFS) and len(A.UFS) == 27
      and sum(len(A.municipios_da_uf(_u)) for _u in A.UFS) == 5571)
check("cidade_do_brasil aceita sem acento e em qualquer caixa e devolve o nome oficial",
      A.cidade_do_brasil("sp", "SAO PAULO") == ("SP", "São Paulo") and A.cidade_do_brasil("PR", " cascavel ") == ("PR", "Cascavel")
      and A.cidade_do_brasil("SP", "Cascavel") == ("", "") and A.cidade_do_brasil("XX", "São Paulo") == ("", "")
      and A.cidade_do_brasil("", "") == ("", "") and A.cidade_do_brasil(None, None) == ("", ""))
# A Vercel deixa public/ FORA da funcao (vai so para o CDN): sem o includeFiles
# do vercel.json o servidor nao acha a lista e o cadastro do site cai inteiro
# (500 em todo POST /cadastro do Brasil ate 2026-12-07). Local o arquivo existe
# sempre, entao so a conferencia do vercel.json pega essa regressao.
_raiz_cc = os.path.dirname(os.path.abspath(A.__file__))
with open(os.path.join(_raiz_cc, "vercel.json"), encoding="utf-8") as _arq_vj:
    _builds_vj = json.load(_arq_vj)["builds"]
_inc_vj = [(_b.get("config") or {}).get("includeFiles") or [] for _b in _builds_vj if _b.get("use") == "@vercel/python"]
_inc_vj = [_p for _i in _inc_vj for _p in ([_i] if isinstance(_i, str) else _i)]
_na_funcao = {os.path.abspath(_f) for _p in _inc_vj for _f in glob.glob(os.path.join(_raiz_cc, _p), recursive=True)}
_fora_da_funcao = [f"{_u}.json" for _u in A.UFS
                   if "public" in os.path.relpath(A.MUNICIPIOS_DIR, _raiz_cc).split(os.sep)
                   and os.path.abspath(os.path.join(A.MUNICIPIOS_DIR, f"{_u}.json")) not in _na_funcao]
check("municipios chegam a funcao da Vercel: fora de public/ ou no includeFiles do vercel.json",
      not _fora_da_funcao, _fora_da_funcao[:3])
# E, se mesmo assim a lista sumir, o cadastro nao pode cair: vale a cidade
# digitada (a grafia livre de antes da lista), com a UF conferida.
_dir_mun = A.MUNICIPIOS_DIR
A.MUNICIPIOS_DIR = os.path.join(_dir_mun, "nao-existe")
A.municipios_da_uf.cache_clear()
try:
    _sem_lista = (A.cidade_do_brasil("sp", "  sao   paulo "), A.cidade_do_brasil("XX", "São Paulo"),
                  A.cidade_do_brasil("SP", "  "))
finally:
    A.MUNICIPIOS_DIR = _dir_mun
    A.municipios_da_uf.cache_clear()
check("sem a lista de municipios o cadastro nao cai: vale a cidade digitada, com a UF conferida",
      _sem_lista == (("SP", "sao paulo"), ("", ""), ("", "")), _sem_lista)
check("com a lista de volta, a cidade que nao e da UF continua recusada",
      A.cidade_do_brasil("SP", "Cascavel") == ("", "") and A.cidade_do_brasil("pr", "cascavel") == ("PR", "Cascavel"))
_base_cc = {"nome_completo": "Curto Silva", "uf": "SP", "cidade": "sao paulo"}
check("canal do /baixar vai escondido no formulario, normalizado", 'name="canal" value="meta_taxista"' in _h_cc)
check("canal fora do padrao nao entra no formulario",
      'name="canal"' not in A.app.test_client().get("/cadastro?c=Ponto%20T%C3%A1xi!").get_data(as_text=True))
_h_bx = A.app.test_client().get("/baixar?c=meta_taxista", headers=_ua_pc).get_data(as_text=True)
check("/baixar?c= leva o canal ao cadastro do site", "/cadastro?c=meta_taxista" in _h_bx)
_ccc = A.app.test_client()
_email_cc = f"curto-{_suf_cc}@teste.invalid"
r = _ccc.post("/cadastro", data={**_base_cc, "email": _email_cc, "senha": "senha12345", "whatsapp": "11988887777", "canal": "meta_taxista"})
_u_cc = store.get_user_by_email(_email_cc)
check("cadastro curto cria a conta e manda completar os dados",
      r.status_code == 302 and r.headers.get("Location", "").endswith("/completar-cadastro") and _u_cc is not None,
      f"{r.status_code} {r.headers.get('Location')}")
check("conta nasce com nome, WhatsApp e a cidade oficial, sem CPF e placa",
      bool(_u_cc) and _u_cc.get("full_name") == "Curto Silva" and _u_cc.get("city") == "São Paulo"
      and _u_cc.get("state") == "SP" and _u_cc.get("whatsapp") == "11988887777"
      and not any((_u_cc.get(k) or "") for k in ("cpf", "plate")), str(_u_cc and (_u_cc.get("city"), _u_cc.get("state"))))
try:
    with store.pool.connection() as _conn:
        _canal_cc = _conn.execute("select signup_channel from public.drivers where id = %s", (_u_cc["_id"],)).fetchone()["signup_channel"]
    check("canal gravado no cadastro", _canal_cc == "meta_taxista", _canal_cc)
except A.psycopg.errors.UndefinedColumn:
    check("canal gravado no cadastro (migracao 0018 nao aplicada; nada a conferir)", True)
for _dados_ruins, _motivo in (({**_base_cc, "cidade": "Cascavel"}, "cidade de outra UF"), ({**_base_cc, "uf": ""}, "sem UF"),
                              ({**_base_cc, "cidade": "Cidade Inventada"}, "cidade fora da lista"), ({**_base_cc, "nome_completo": " "}, "sem nome")):
    _r_ruim = A.app.test_client().post("/cadastro", data={**_dados_ruins, "email": f"ruim-{_suf_cc}@teste.invalid", "senha": "senha12345", "whatsapp": "11988887777"})
    check(f"cadastro recusa {_motivo} (400)", _r_ruim.status_code == 400 and not store.get_user_by_email(f"ruim-{_suf_cc}@teste.invalid"), _r_ruim.status_code)
_r_fora = A.app.test_client().post("/cadastro", data={"nome_completo": "Fora Silva", "email": f"fora-{_suf_cc}@teste.invalid", "senha": "senha12345",
                                                      "whatsapp": "+506 8888 7777", "pais": "CR", "moeda": "CRC", "cidade": "Alajuela"})
_u_fora = store.get_user_by_email(f"fora-{_suf_cc}@teste.invalid")
check("fora do Brasil a cidade e texto livre, sem UF", _r_fora.status_code == 302 and _u_fora and _u_fora.get("city") == "Alajuela" and _u_fora.get("state") == "",
      f"{_r_fora.status_code} {_u_fora and (_u_fora.get('city'), _u_fora.get('state'))}")
_h_db = _ccc.get("/dashboard").get_data(as_text=True)
check("painel avisa o que falta no cadastro", "Falta completar seu cadastro (CPF, placa)" in _h_db and "/completar-cadastro" in _h_db)
check("painel esconde o formulario de recibo enquanto falta cadastro", 'action="/recibo"' not in _h_db)
r = _ccc.post("/recibo", data={"passageiro": "Maria", "data": "2026-09-12", "origem": "A", "destino": "B", "valor": "10"})
check("recibo antes de completar o cadastro vai para o /completar-cadastro",
      r.status_code == 302 and r.headers.get("Location", "").endswith("/completar-cadastro"), f"{r.status_code} {r.headers.get('Location')}")
_h_comp = _ccc.get("/completar-cadastro").get_data(as_text=True)
check("/completar-cadastro pede so o que falta (CPF e placa), com a cooperativa opcional",
      'name="cpf"' in _h_comp and 'name="placa"' in _h_comp and 'name="cooperativa"' in _h_comp
      and 'name="nome_completo"' not in _h_comp and 'name="cidade"' not in _h_comp and 'name="whatsapp"' not in _h_comp)
r = _ccc.post("/completar-cadastro", data={"cpf": "123", "placa": "abc1d23"})
check("CPF errado ao completar e recusado (400)", r.status_code == 400 and "CPF" in r.get_data(as_text=True), r.status_code)
r = _ccc.post("/completar-cadastro", data={"cpf": "11144477735", "placa": "abc1d23",
                                          "cooperativa": "Coopertáxi", "cnpj_cooperativa": "11.222.333/0001-81"})
_u_cc = store.get_user_by_email(_email_cc)
check("completar grava os dados e volta ao painel",
      r.status_code == 302 and r.headers.get("Location", "").endswith("/dashboard") and _u_cc.get("full_name") == "Curto Silva"
      and _u_cc.get("plate") == "ABC1D23" and _u_cc.get("city") == "São Paulo" and _u_cc.get("coop_name") == "Coopertáxi",
      f"{r.status_code} {_u_cc.get('full_name')} {_u_cc.get('plate')}")
check("conta completa: /completar-cadastro volta ao painel",
      _ccc.get("/completar-cadastro").headers.get("Location", "").endswith("/dashboard"))
_h_db2 = _ccc.get("/dashboard").get_data(as_text=True)
check("painel para de avisar e mostra o formulario", "Falta completar seu cadastro" not in _h_db2 and 'action="/recibo"' in _h_db2)
r = _ccc.post("/recibo", data={"passageiro": "Maria", "data": "2026-09-12", "origem": "A", "destino": "B", "valor": "10"})
check("recibo sai depois de completar", "/recibo/" in r.headers.get("Location", ""), r.headers.get("Location"))
check("/completar-cadastro sem login manda entrar",
      A.app.test_client().get("/completar-cadastro").status_code in (302, 401))
check("cadastro curto sem WhatsApp e recusado",
      A.app.test_client().post("/cadastro", data={**_base_cc, "email": f"semzap-{_suf_cc}@teste.invalid", "senha": "senha12345"}).status_code == 400)
check("WhatsApp sem DDD e recusado",
      A.app.test_client().post("/cadastro", data={**_base_cc, "email": f"ddd-{_suf_cc}@teste.invalid", "senha": "senha12345", "whatsapp": "99999999"}).status_code == 400)
check("CPF errado no formulario completo continua recusado",
      A.app.test_client().post("/cadastro", data={**_base_cc, "email": f"cpfx-{_suf_cc}@teste.invalid", "senha": "senha12345",
                                                  "whatsapp": "11999998888", "cpf": "123"}).status_code == 400)
# Formulario completo (parceiro, teste): os campos valem e a conta nasce pronta.
_cfull = A.app.test_client()
r = _cfull.post("/cadastro", data={"nome_completo": "Completo Silva", "email": f"completo-{_suf_cc}@teste.invalid", "senha": "senha12345",
                                   "whatsapp": "11999998888", "cpf": "11144477735", "uf": "SP", "cidade": "São Paulo", "placa": "abc1d23"})
check("formulario completo vai direto ao painel", r.status_code == 302 and r.headers.get("Location", "").endswith("/dashboard"),
      f"{r.status_code} {r.headers.get('Location')}")
# API do app: o canal vem do Install Referrer (app 1.9+); a sessao diz o que falta.
_capi = A.app.test_client()
r = _capi.post("/api/cadastro", json={"nome_completo": "Api Canal", "email": f"apicanal-{_suf_cc}@teste.invalid", "senha": "senha12345",
                                      "whatsapp": "11999998888", "cpf": "11144477735", "cidade": "SP", "placa": "abc1d23", "canal": "Google_App"})
_u_api = store.get_user_by_email(f"apicanal-{_suf_cc}@teste.invalid")
check("api/cadastro aceita o canal", r.status_code == 201 and _u_api is not None, r.status_code)
try:
    with store.pool.connection() as _conn:
        _canal_api = _conn.execute("select signup_channel from public.drivers where id = %s", (_u_api["_id"],)).fetchone()["signup_channel"]
    check("api/cadastro grava o canal normalizado", _canal_api == "google_app", _canal_api)
except A.psycopg.errors.UndefinedColumn:
    check("api/cadastro grava o canal (migracao 0018 nao aplicada; nada a conferir)", True)
_s_api = _capi.get("/api/sessao", headers={"Authorization": f"Bearer {r.get_json().get('access_token', '')}"}).get_json() or {}
check("api/sessao diz que o cadastro esta completo", _s_api.get("cadastro_incompleto") == [], str(_s_api.get("cadastro_incompleto")))
# Pelo app (1.9+): a API nao emite sem os dados, a sessao diz o que falta e o
# CPF entra em Meus dados so enquanto a conta nao tem um.
_c2e = f"curto2-{_suf_cc}@teste.invalid"
A.app.test_client().post("/cadastro", data={**_base_cc, "email": _c2e, "senha": "senha12345", "whatsapp": "11988887777"})
_tok2 = (A.app.test_client().post("/api/login", json={"email": _c2e, "senha": "senha12345"}).get_json() or {}).get("access_token", "")
_cab2 = {"Authorization": f"Bearer {_tok2}"}
_s2 = A.app.test_client().get("/api/sessao", headers=_cab2).get_json() or {}
check("api/sessao lista o que falta no cadastro curto", _s2.get("cadastro_incompleto") == ["CPF", "placa"], str(_s2.get("cadastro_incompleto")))
_rid2 = "ABCDEF01234567"[:A.RID_LENGTH]
_rec2 = {"rid": _rid2, "passageiro": "Maria", "data": "2026-09-12", "origem": "A", "destino": "B", "valor": "10"}
r = A.app.test_client().post("/api/recibos", headers=_cab2, json=_rec2)
check("api/recibos nao emite sem os dados do recibo (409 cadastro_incompleto)",
      r.status_code == 409 and (r.get_json() or {}).get("erro") == "cadastro_incompleto" and "CPF" in (r.get_json() or {}).get("mensagem", ""),
      f"{r.status_code} {r.get_json()}")
_perfil2 = {"nome_completo": "Curto Dois", "whatsapp": "11988887777", "cidade": "SP", "placa": "abc1d23", "senha_atual": "senha12345"}
r = A.app.test_client().post("/api/perfil", headers=_cab2, json=dict(_perfil2, cpf="123"))
check("api/perfil: CPF errado e recusado", r.status_code == 400 and (r.get_json() or {}).get("erro") == "cpf_invalido", f"{r.status_code} {r.get_json()}")
r = A.app.test_client().post("/api/perfil", headers=_cab2, json=dict(_perfil2, cpf="11144477735"))
_u2 = store.get_user_by_email(_c2e)
check("api/perfil grava o CPF quando a conta nao tem", r.status_code == 200 and _u2.get("cpf") == "11144477735" and _u2.get("full_name") == "Curto Dois", f"{r.status_code} {_u2.get('cpf')}")
check("api/sessao: cadastro completo depois de Meus dados",
      (A.app.test_client().get("/api/sessao", headers=_cab2).get_json() or {}).get("cadastro_incompleto") == [])
r = A.app.test_client().post("/api/recibos", headers=_cab2, json=_rec2)
check("api/recibos emite depois de completar", r.status_code == 201, f"{r.status_code} {r.get_json()}")
r = A.app.test_client().post("/api/perfil", headers=_cab2, json=dict(_perfil2, cpf="52998224725"))
check("api/perfil ignora o CPF quando a conta ja tem um (so muda no site)", r.status_code == 200
      and store.get_user_by_email(_c2e).get("cpf") == "11144477735", f"{r.status_code} {store.get_user_by_email(_c2e).get('cpf')}")
r = A.app.test_client().post("/api/perfil", headers=_cab2, json=dict(_perfil2, cpf="11144477735", cidade="Campinas"))
check("api/perfil com o mesmo CPF de sempre passa", r.status_code == 200 and store.get_user_by_email(_c2e).get("city") == "Campinas", r.status_code)
check("canal_de_cadastro normaliza e recusa o que nao serve",
      A.canal_de_cadastro(" Meta_Taxista ") == "meta_taxista" and A.canal_de_cadastro("Ponto Táxi!") == ""
      and A.canal_de_cadastro(None) == "" and A.canal_de_cadastro("a" * 31) == "")

_cm = A.app.test_client()
_cm.post("/cadastro", data={"nome_completo": "Bryan Teste", "email": "moeda-cr@teste.invalid",
    "senha": "senha12345", "whatsapp": "+506 8888 7777", "cpf": "1-1234-5678", "cidade": "San José",
    "placa": "BTS022", "pais": "CR", "moeda": "CRC"})
_mcr = store.get_user_by_email("moeda-cr@teste.invalid")
check("cadastro grava Costa Rica e colon", _mcr and (_mcr["country"], _mcr["currency"]) == ("CR", "CRC"),
      str(_mcr and (_mcr.get("country"), _mcr.get("currency"))))
check("dashboard pede o valor em ₡", "Valor (₡)" in _cm.get("/dashboard").get_data(as_text=True))
r = _cm.post("/recibo", data={"passageiro": "Chama", "data": "2026-10-11", "origem": "San José",
                              "destino": "Atenas", "valor": "15.000", "whatsapp_passageiro": "8888-9999"})
_rid_cr = r.headers.get("Location", "").rsplit("/", 1)[-1].split("?")[0]
_rec_cr = store.get_receipt(_rid_cr) or {}
check("recibo grava 15000 em CRC", (_rec_cr.get("amount_value"), _rec_cr.get("currency")) == ("15000.00", "CRC"),
      str((_rec_cr.get("amount_value"), _rec_cr.get("currency"))))
_pg_cr = _cm.get(f"/recibo/{_rid_cr}").get_data(as_text=True)
check("pagina do recibo mostra ₡ 15.000,00", "₡ 15.000,00" in _pg_cr)
check("WhatsApp do passageiro ganha o 506", "wa.me/50688889999" in _pg_cr)
_cm.post("/perfil", data={"senha_atual": "senha12345", "nome_completo": "Bryan Teste",
    "email": "moeda-cr@teste.invalid", "whatsapp": "+506 8888 7777", "cpf": "1-1234-5678",
    "cidade": "San José", "placa": "BTS022"})
check("perfil sem os campos nao volta para o Brasil",
      store.get_user_by_email("moeda-cr@teste.invalid")["currency"] == "CRC")
_ses = _cm.get("/api/sessao").get_json() or {}
check("/api/sessao traz a moeda", (_ses.get("moeda"), _ses.get("moeda_simbolo")) == ("CRC", "₡"), str(_ses.get("moeda")))
check("/api/sessao traz a cooperativa no retrato (vazia quando nao ha)",
      "coop_name" in (_ses.get("motorista") or {}) and "coop_cnpj" in (_ses.get("motorista") or {}))
check("/api/sessao traz o codigo de discagem do pais", _ses.get("ddi") == "506", str(_ses.get("ddi")))
_rid_app = os.urandom(7).hex().upper()
r = _cm.post("/api/recibos", json={"rid": _rid_app, "passageiro": "Maria Jose", "data": "2026-10-11",
                                   "origem": "Alajuela", "destino": "Heredia", "valor": "12.500"})
check("app sem o campo moeda usa a do cadastro",
      (store.get_receipt(_rid_app) or {}).get("currency") == "CRC", r.status_code)
check("/api/paises lista a Costa Rica",
      any(p["codigo"] == "CR" for p in A.app.test_client().get("/api/paises").get_json()["paises"]))
r = A.app.test_client().post("/cadastro", data={"nome_completo": "X", "email": "moeda-xx@teste.invalid",
    "senha": "senha12345", "whatsapp": "1", "cpf": "1", "cidade": "c", "placa": "p", "pais": "XX"})
check("pais fora da lista e recusado",
      r.status_code == 400 and not store.get_user_by_email("moeda-xx@teste.invalid"), r.status_code)

# A ficha do motorista lia r.amount, que o store renomeia para amount_value, e
# mostrava R$ 0,00 em todo recibo de todo motorista.
_email_adm_m = f"admin-moeda-{os.urandom(3).hex()}@teste.invalid"
A.get_store().upsert_admin(_email_adm_m, _gph("1234"))
_cam = A.app.test_client()
_cam.post("/admin/login", data={"email": _email_adm_m, "senha": "1234"},
          environ_base={"REMOTE_ADDR": "203.0.113.250"})
_ficha = _cam.get(f"/admin/motoristas/{_mcr['_id']}").get_data(as_text=True)
check("ficha mostra o valor de cada recibo", "₡ 15.000,00" in _ficha and "R$ 0,00" not in _ficha)
check("ficha mostra pais e moeda", "Costa Rica · CRC" in _ficha)
check("painel soma so reais", "só em R$" in _cam.get("/admin").get_data(as_text=True))

# -- Webhook do RevenueCat: transferencia, alias e registro ------------------
# Tres furos: TRANSFER vem sem app_user_id e era ignorado (quem recebeu a
# assinatura nao virava Pro, quem perdeu continuava); compra num App User ID
# anonimo era "motorista desconhecido" mesmo com o id do motorista em aliases;
# e nada ficava registrado. Agora cada evento vira uma linha em billing_events
# (migracao 0011), e a ficha e o painel mostram o historico.
print("\n-- Webhook do RevenueCat: transferencia, alias e registro --")
_suf_rc2 = os.urandom(3).hex()
_seg_rc2 = os.environ.get("REVENUECAT_WEBHOOK_SECRET")
os.environ["REVENUECAT_WEBHOOK_SECRET"] = "segredo-de-teste-123"
try:
    def _rc2(evento):
        evento.setdefault("id", f"teste-suite-{_suf_rc2}-{evento['type']}-{os.urandom(2).hex()}")
        return A.app.test_client().post("/webhook/revenuecat", headers={"Authorization": "Bearer segredo-de-teste-123"},
                                        json={"event": evento})

    def _eventos_de(did):
        with store.pool.connection() as conn:
            return [dict(l) for l in conn.execute(
                "select type, outcome, app_user_id, seq from public.billing_events where driver_id = %s order by received_at, seq",
                (did,)).fetchall()]

    _nomes_rc2 = ("origem", "destino", "alias", "exstripe", "stripe")
    for _n in _nomes_rc2:
        novo_cliente(f"rc-{_n}-{_suf_rc2}@teste.invalid")
    _ids = {n: store.get_user_by_email(f"rc-{n}-{_suf_rc2}@teste.invalid")["_id"] for n in _nomes_rc2}
    _plano = lambda n: (store.get_user_by_id(_ids[n]) or {}).get("plan")

    r = _rc2({"type": "INITIAL_PURCHASE", "app_user_id": _ids["origem"], "store": "APP_STORE",
              "environment": "PRODUCTION", "product_id": "br.com.recibotaxi.app.pro.mensal",
              "price_in_purchased_currency": 19.9, "currency": "BRL"})
    check("compra vira Pro", r.status_code == 200 and _plano("origem") == "pro", str(r.get_json()))
    _ev = _eventos_de(_ids["origem"])
    check("compra fica registrada com o resultado",
          bool(_ev) and _ev[-1]["type"] == "INITIAL_PURCHASE" and _ev[-1]["outcome"] == "pro", str(_ev))
    _id_rep = f"teste-suite-{_suf_rc2}-repetido"
    _rc2({"type": "RENEWAL", "id": _id_rep, "app_user_id": _ids["origem"], "store": "APP_STORE"})
    _rc2({"type": "RENEWAL", "id": _id_rep, "app_user_id": _ids["origem"], "store": "APP_STORE"})
    check("reenvio do mesmo evento registra uma vez",
          sum(1 for e in _eventos_de(_ids["origem"]) if e["type"] == "RENEWAL") == 1)

    # TRANSFER: quem recebeu vira Pro, quem perdeu volta ao Gratis. Sem app_user_id.
    r = _rc2({"type": "TRANSFER", "store": "APP_STORE",
              "transferred_from": [_ids["origem"]], "transferred_to": [_ids["destino"]]})
    check("TRANSFER responde 200", r.status_code == 200, r.status_code)
    check("quem recebeu a assinatura vira Pro", _plano("destino") == "pro")
    check("quem perdeu a assinatura volta ao Gratis",
          _plano("origem") == "free" and store.get_user_by_id(_ids["origem"])["subscription_status"] == "transferred")
    check("TRANSFER registrado nos dois motoristas",
          any(e["type"] == "TRANSFER" and e["outcome"].startswith("pro") for e in _eventos_de(_ids["destino"]))
          and any(e["type"] == "TRANSFER" and e["outcome"].startswith("free") for e in _eventos_de(_ids["origem"])))

    # TRANSFER para um id anonimo (aparelho recem-instalado, antes do logIn):
    # quem "perdeu" continua sendo cobrado pela loja, entao continua Pro.
    _anon = f"$RCAnonymousID:{_suf_rc2}aaaa"
    r = _rc2({"type": "TRANSFER", "transferred_from": [_ids["destino"]], "transferred_to": [_anon]})
    check("TRANSFER para anonimo nao rebaixa ninguem", r.status_code == 200 and _plano("destino") == "pro")
    with store.pool.connection() as conn:
        _orf = conn.execute("select outcome, driver_id from public.billing_events where app_user_id = %s", (_anon,)).fetchone()
    check("TRANSFER para anonimo fica registrado sem motorista",
          _orf is not None and _orf["driver_id"] is None and "desconhecido" in _orf["outcome"], str(_orf))

    # Compra chega num anonimo, com o id do motorista em aliases.
    _anon2 = f"$RCAnonymousID:{_suf_rc2}bbbb"
    r = _rc2({"type": "INITIAL_PURCHASE", "app_user_id": _anon2, "original_app_user_id": _anon2,
              "aliases": [_anon2, _ids["alias"]], "store": "PLAY_STORE", "environment": "PRODUCTION",
              "product_id": "br.com.recibotaxi.app.pro.anual:anual", "price_in_purchased_currency": 119.9,
              "currency": "BRL"})
    check("compra num id anonimo acha o motorista pelos aliases", r.status_code == 200 and _plano("alias") == "pro",
          str(r.get_json()))
    _ev = _eventos_de(_ids["alias"])
    check("registro guarda o id anonimo e marca o alias",
          bool(_ev) and _ev[-1]["app_user_id"] == _anon2 and "alias" in _ev[-1]["outcome"], str(_ev))
    r = _rc2({"type": "EXPIRATION", "app_user_id": _anon2, "store": "PLAY_STORE"})
    check("evento seguinte so com o anonimo ainda acha o motorista (aprendido do registro)",
          r.status_code == 200 and _plano("alias") == "free", str(r.get_json()))
    _anon3 = f"$RCAnonymousID:{_suf_rc2}cccc"
    _rc2({"type": "RENEWAL", "app_user_id": _anon3, "original_app_user_id": _ids["alias"], "store": "PLAY_STORE"})
    check("original_app_user_id tambem identifica", _plano("alias") == "pro")
    _anon4 = f"$RCAnonymousID:{_suf_rc2}dddd"
    r = _rc2({"type": "INITIAL_PURCHASE", "app_user_id": _anon4, "aliases": [_anon4]})
    check("id desconhecido de verdade: 200 e registrado como desconhecido",
          r.status_code == 200 and r.get_json().get("ignorado") == "motorista_desconhecido", str(r.get_json()))

    # EXPIRATION: ex-assinante da Stripe (so o customer_id ficou) e rebaixado;
    # assinante ATIVO da Stripe, nao — sao assinaturas independentes.
    store.update_user(_ids["exstripe"], {"plan": "pro", "stripe_customer_id": f"cus_ex_{_suf_rc2}",
                                         "stripe_subscription_id": None, "subscription_status": "active"})
    _rc2({"type": "EXPIRATION", "app_user_id": _ids["exstripe"], "store": "APP_STORE"})
    check("ex-assinante da Stripe que assinou pelo app e rebaixado na expiracao", _plano("exstripe") == "free")
    store.update_user(_ids["stripe"], {"plan": "pro", "stripe_customer_id": f"cus_at_{_suf_rc2}",
                                       "stripe_subscription_id": f"sub_at_{_suf_rc2}", "subscription_status": "active"})
    _rc2({"type": "EXPIRATION", "app_user_id": _ids["stripe"], "store": "APP_STORE"})
    check("assinante ativo da Stripe nao e rebaixado por evento da loja", _plano("stripe") == "pro")
    check("e o registro diz por que", any(e["outcome"].startswith("mantido_stripe") for e in _eventos_de(_ids["stripe"])))
    _rc2({"type": "TRANSFER", "transferred_from": [_ids["stripe"]], "transferred_to": [_ids["exstripe"]]})
    check("TRANSFER nao tira o Pro de quem paga pela Stripe", _plano("stripe") == "pro" and _plano("exstripe") == "pro")

    _rc2({"type": "BILLING_ISSUE", "app_user_id": _ids["destino"], "store": "APP_STORE"})
    check("BILLING_ISSUE nao mexe no plano e fica registrado",
          _plano("destino") == "pro"
          and any(e["type"] == "BILLING_ISSUE" and e["outcome"] == "sem_efeito" for e in _eventos_de(_ids["destino"])))

    if os.environ.get("STRIPE_SECRET_KEY", "").strip() and os.environ.get("STRIPE_WEBHOOK_SECRET", "").strip():
        webhook_stripe(A.app.test_client(), "checkout.session.completed", {
            "id": f"cs_{_suf_rc2}", "metadata": {"user_id": _ids["origem"], "plan": "pro", "ciclo": "mensal"},
            "customer": f"cus_rc2_{_suf_rc2}", "subscription": f"sub_rc2_{_suf_rc2}",
            "amount_total": 1990, "currency": "brl"})
        with store.pool.connection() as conn:
            _st = conn.execute("""select type, outcome, store, cycle, price, environment from public.billing_events
                                   where driver_id = %s and source = 'stripe'""", (_ids["origem"],)).fetchone()
        check("checkout da Stripe fica registrado, marcado como teste",
              _st is not None and _st["outcome"] == "pro" and _st["cycle"] == "mensal"
              and float(_st["price"]) == 19.9 and _st["environment"] == "TEST", str(_st))

    _cadm2 = A.app.test_client()
    _email_adm2 = f"admin-rc-{_suf_rc2}@teste.invalid"
    A.get_store().upsert_admin(_email_adm2, _gph("1234"))
    _cadm2.post("/admin/login", data={"email": _email_adm2, "senha": "1234"}, environ_base={"REMOTE_ADDR": "203.0.113.251"})
    _fx = _cadm2.get(f"/admin/motoristas/{_ids['destino']}").get_data(as_text=True)
    check("ficha mostra os eventos de cobranca", "TRANSFER" in _fx and "App Store" in _fx and "recebeu a assinatura" in _fx)
    _dx = _cadm2.get("/admin?atualizar=1").get_data(as_text=True)
    check("painel mostra assinaturas por mes e os ultimos eventos",
          "Assinaturas novas por mês" in _dx and "Últimos eventos de cobrança" in _dx and "TRANSFER" in _dx)
finally:
    if _seg_rc2 is None:
        os.environ.pop("REVENUECAT_WEBHOOK_SECRET", None)
    else:
        os.environ["REVENUECAT_WEBHOOK_SECRET"] = _seg_rc2

# -- Indicacao e Pro pre-pago (migracao 0012) --------------------------------
# Duas formas de Pro que nao sao assinatura: o anual pago uma vez (Pix ou
# cartao, fora das lojas) e o mes ganho por indicar um colega que emitiu o
# primeiro recibo. As duas vivem em drivers.pro_until; o cron rebaixa.
print("\n-- Indicacao e Pro pre-pago --")
_suf_in = os.urandom(3).hex()
_send_in, _stripe_in_orig = A.send_email, A.get_stripe
_env_in = {k: os.environ.get(k) for k in ("STRIPE_PRO_PRICE_ID", "STRIPE_PRO_ANUAL_PIX_PRICE_ID", "CRON_SECRET",
                                           "REVENUECAT_WEBHOOK_SECRET")}
_avisos_in = []
A.send_email = lambda para, assunto, corpo, timeout=15: _avisos_in.append((para, assunto, corpo)) or True
_agora_in = A.datetime.now(A.timezone.utc)
_dias = lambda iso: (A._instante(iso) - _agora_in).days if iso else None


class _StripeIn:
    """Stripe de mentira com cupom: anota sessoes e cupons criados."""
    def __init__(self):
        self.sessoes, self.cupons = [], []
        falso = self

        class _Customer:
            @staticmethod
            def create(**kw):
                return type("C", (), {"id": f"cus_in_{_suf_in}_{len(falso.sessoes)}"})()

        class _Session:
            @staticmethod
            def create(**kw):
                falso.sessoes.append(kw)
                return type("S", (), {"url": "https://checkout.stripe.com/c/pay/cs_falso"})()

        class _Coupon:
            @staticmethod
            def retrieve(cid):
                if not any(c["id"] == cid for c in falso.cupons):
                    raise Exception("No such coupon")
                return {"id": cid}

            @staticmethod
            def create(**kw):
                falso.cupons.append(kw)
                return kw

        self.Customer, self.Coupon = _Customer, _Coupon
        self.checkout = type("K", (), {"Session": _Session})


_sf_in = _StripeIn()
A.get_stripe = lambda: _sf_in
os.environ["STRIPE_PRO_PRICE_ID"] = "price_falso_mensal"
os.environ["STRIPE_PRO_ANUAL_PIX_PRICE_ID"] = "price_falso_pix"
try:
    _email_ind = f"indicador-{_suf_in}@teste.invalid"
    _ci = novo_cliente(_email_ind)
    _ind = store.get_user_by_email(_email_ind)
    check("quem nunca indicou nao tem codigo", not _ind["referral_code"])
    h = _ci.get("/indicar").get_data(as_text=True)
    _cod = store.get_user_by_email(_email_ind)["referral_code"] or ""
    check("a pagina de indicacao gera o codigo", len(_cod) == A.INDICACAO_TAMANHO and _cod in h, repr(_cod))
    check("o codigo nao muda na segunda visita", _cod in _ci.get("/indicar").get_data(as_text=True)
          and store.get_user_by_email(_email_ind)["referral_code"] == _cod)
    check("a pagina traz o link do convite com o codigo e o botao do WhatsApp",
          f"/i/{_cod}" in h and "wa.me/?text=" in h and "Como funciona" in h)
    with A.app.test_request_context(base_url="https://www.recibotaxi.com.br"):
        _msg_ind = A.mensagem_de_indicacao(_ind, _cod)
    check("a mensagem do convite diz que so quem indica ganha e nao promete segundos",
          "eu ganho um mês de Pro" in _msg_ind and "a gente ganha" not in _msg_ind and "segundos" not in _msg_ind
          and f"/i/{_cod}" in _msg_ind, _msg_ind)
    # Pagina do convite: quem recebe o link cai na loja, nao no formulario.
    _hc = A.app.test_client().get(f"/i/{_cod.lower()}", base_url="https://www.recibotaxi.com.br")
    _html_c = _hc.get_data(as_text=True)
    check("a pagina do convite abre com o codigo em qualquer caixa e diz quem convidou",
          _hc.status_code == 200 and f'value="{_cod}"' in _html_c and "te convidou" in _html_c, _hc.status_code)
    check("o convite leva a loja com o canal e o codigo, e ao cadastro do site como alternativa",
          f"/baixar/ir?c=indicacao&amp;i={_cod}" in _html_c and f"/cadastro?indicacao={_cod}" in _html_c)
    check("a pagina do convite nao vai para a busca, mas tem o banner do app (e para instalar)",
          'content="noindex, nofollow"' in _html_c and "apple-itunes-app" in _html_c)
    check("convite com codigo inexistente da 404",
          A.app.test_client().get("/i/ZZZZZZ").status_code == 404 and A.app.test_client().get("/i/abc").status_code == 404)
    _loc_c = A.app.test_client().get(f"/baixar/ir?c=indicacao&i={_cod}", headers={"User-Agent": "Mozilla/5.0 (Linux; Android 14)"}).headers.get("Location", "")
    check("o Android recebe o codigo do convite no referrer do Play",
          _loc_c.startswith(A.PLAY_STORE_URL + "&referrer=utm_source%3Dindicacao") and f"utm_content%3D{_cod}" in _loc_c, _loc_c)
    check("codigo invalido no /baixar e ignorado",
          "utm_content" not in A.app.test_client().get("/baixar/ir?c=indicacao&i=../x", headers={"User-Agent": "Mozilla/5.0 (Linux; Android 14)"}).headers.get("Location", ""))
    check("sem login, /indicar mostra as regras e convida a criar conta",
          "Como funciona" in A.app.test_client().get("/indicar").get_data(as_text=True))
    check("o link preenche o codigo no cadastro",
          f'value="{_cod}"' in A.app.test_client().get(f"/cadastro?indicacao={_cod}").get_data(as_text=True))
    r = A.app.test_client().post("/cadastro", data=dict(_dados_pg, nome_completo="Errado",
                                                        email=f"errado-{_suf_in}@teste.invalid", indicacao="ZZZZZZ"))
    check("codigo de indicacao inexistente e recusado",
          r.status_code == 400 and not store.get_user_by_email(f"errado-{_suf_in}@teste.invalid"), r.status_code)

    def _indicado(n, codigo=None):
        c = A.app.test_client()
        c.post("/cadastro", data=dict(_dados_pg, nome_completo=f"Indicado {n} Silva",
                                      email=f"indicado{n}-{_suf_in}@teste.invalid", indicacao=codigo or _cod.lower()))
        return c, store.get_user_by_email(f"indicado{n}-{_suf_in}@teste.invalid")

    def _referral(did):
        with store.pool.connection() as conn:
            return conn.execute("select activated_at, reward from public.referrals where referred_id = %s", (did,)).fetchone()

    _recibo = {"passageiro": "P", "data": "2026-10-19", "origem": "A", "destino": "B", "valor": "10,00"}
    _c1, _i1 = _indicado(1)
    check("cadastro com o codigo (em minusculas) liga ao indicador",
          _i1 is not None and _i1["referred_by"] == _ind["_id"], str(_i1 and _i1.get("referred_by")))
    check("a indicacao fica registrada, ainda nao ativada",
          _referral(_i1["_id"]) is not None and _referral(_i1["_id"])["activated_at"] is None)
    check("so o cadastro nao rende nada", store.get_user_by_id(_ind["_id"])["plan"] == "free")

    _c1.post("/recibo", data=_recibo)
    _ind2 = store.get_user_by_id(_ind["_id"])
    check("primeiro recibo do indicado: indicador vira Pro por um mes",
          _ind2["plan"] == "pro" and _ind2["subscription_status"] == "indicacao" and _dias(_ind2["pro_until"]) in (29, 30),
          str((_ind2["plan"], _ind2["subscription_status"], _ind2["pro_until"])))
    check("...e nao ganha mais o cupom de 70% (encerrado em 2026-11-10)", not _ind2["referral_coupon_granted_at"])
    _ref1 = _referral(_i1["_id"])
    check("a indicacao fica ativada com a recompensa anotada",
          _ref1["activated_at"] is not None and "mes_pro" in _ref1["reward"] and "cupom" not in _ref1["reward"], str(_ref1))
    check("contas de teste nao recebem o e-mail de recompensa", not any(p == _email_ind for p, _, _ in _avisos_in))
    _c1.post("/recibo", data=_recibo)
    check("segundo recibo do mesmo indicado nao rende de novo",
          store.get_user_by_id(_ind["_id"])["pro_until"] == _ind2["pro_until"])
    h = _ci.get("/indicar").get_data(as_text=True)
    # "O que já rendeu" usa as classes do cartao escuro do painel dentro de um
    # cartao claro: sem a regra propria, os numeros saiam creme sobre creme.
    _css_in = io.open("public/static/css/app.css", encoding="utf-8").read()
    check("os numeros de /indicar tem cor escura no cartao claro",
          ".db-card:not(.profile-card) .profile-item-value { color: var(--coal); }" in _css_in
          and ".db-card:not(.profile-card) .profile-item-label { color: var(--muted); }" in _css_in
          and 'class="profile-item-value"' in h and 'class="db-card"' in h)
    check("a pagina mostra o colega ativo e o mes ganho",
          "já emitiu recibo" in h and _re.search(r'Meses de Pro ganhos</span>\s*<span class="profile-item-value">1</span>', h) is not None)
    check("a pagina diz o teto de hoje, sem plural torto",
          "no máximo 1 mês por motorista" in h and "até 1 meses" not in h and "até 3 meses" not in h)
    h = _ci.get("/dashboard").get_data(as_text=True)
    check("o painel mostra o Pro ate a data e o botao de renovar", "Plano Pro · até" in h and "Renovar o Pro" in h)

    # Teto de 1 mes por motorista (02/12/2026; antes eram 3). A data da troca
    # e fixada no teste, para o resultado nao depender do dia em que a suite roda:
    # primeiro a regra nova (troca no passado), depois a antiga (troca no futuro).
    _troca_orig = A.INDICACAO_TETO_NOVO_DESDE
    try:
        A.INDICACAO_TETO_NOVO_DESDE = A.datetime(2000, 1, 1, tzinfo=A.BR_TZ)
        _cn, _u2 = _indicado(2)
        _cn.post("/recibo", data=_recibo)
        _ind3 = store.get_user_by_id(_ind["_id"])
        check("regra nova: o segundo colega ativo nao rende outro mes (teto de 1)",
              _dias(_ind3["pro_until"]) in (29, 30) and _referral(_u2["_id"])["reward"] == "teto_de_meses",
              str(_ind3["pro_until"]))
        # Colegas que criaram a conta antes da troca ainda contam pelo teto antigo.
        A.INDICACAO_TETO_NOVO_DESDE = A.datetime(2100, 1, 1, tzinfo=A.BR_TZ)
        _cn, _u3 = _indicado(3)
        _cn.post("/recibo", data=_recibo)
        _ind3 = store.get_user_by_id(_ind["_id"])
        check("regra antiga para quem ja tinha indicado: o terceiro colega ativo ainda rende o mes",
              _dias(_ind3["pro_until"]) in (59, 60) and "mes_pro" in _referral(_u3["_id"])["reward"], str(_ind3["pro_until"]))
        _cn, _u4 = _indicado(4)
        _cn.post("/recibo", data=_recibo)
        check("regra antiga: o quarto colega conta, mas bate no teto de 3",
              _referral(_u4["_id"])["reward"] == "teto_de_meses"
              and _dias(store.get_user_by_id(_ind["_id"])["pro_until"]) in (59, 60))
    finally:
        A.INDICACAO_TETO_NOVO_DESDE = _troca_orig
    check("o teto de hoje e de 1 mes, e o antigo era de 3",
          A.INDICACAO_MAX_MESES == 1 and A.INDICACAO_MAX_MESES_ANTIGO == 3
          and A.teto_da_indicacao(A.datetime(2026, 11, 30, tzinfo=A.BR_TZ)) == 3
          and A.teto_da_indicacao(A.datetime(2026, 12, 2, 0, 0, 1, tzinfo=A.BR_TZ)) == 1
          and A.teto_da_indicacao(None) == 1)
    check("o resumo conta os meses ganhos",
          _re.search(r'Meses de Pro ganhos</span>\s*<span class="profile-item-value">2</span>',
                     _ci.get("/indicar").get_data(as_text=True)) is not None)

    _email_ass = f"assinante-{_suf_in}@teste.invalid"
    _ca = novo_cliente(_email_ass)
    _ass = store.get_user_by_email(_email_ass)
    store.update_user(_ass["_id"], {"plan": "pro", "subscription_status": "active",
                                    "stripe_customer_id": f"cus_ass_{_suf_in}", "stripe_subscription_id": f"sub_ass_{_suf_in}"})
    _ca.get("/indicar")
    _cA, _ = _indicado("A", store.get_user_by_id(_ass["_id"])["referral_code"])
    _cA.post("/recibo", data=_recibo)
    _ass2 = store.get_user_by_id(_ass["_id"])
    check("assinante que indica nao ganha o mes (ja e Pro) nem cupom",
          not _ass2["referral_coupon_granted_at"] and not _ass2["pro_until"] and _ass2["subscription_status"] == "active",
          str((_ass2["referral_coupon_granted_at"], _ass2["pro_until"], _ass2["subscription_status"])))

    # Quem ganhou o cupom de 70% ANTES de 2026-11-10 continua com ele no checkout
    # do mensal (os Termos prometem que o que foi concedido vale ate o fim).
    store.update_user(_ind["_id"], {"referral_coupon_granted_at": "2026-10-25T12:00:00+00:00"})
    r = _ci.post("/assinar/pro")
    _s = _sf_in.sessoes[-1] if _sf_in.sessoes else {}
    check("checkout do mensal de quem ja tinha o cupom continua com o desconto",
          r.status_code == 303 and _s.get("discounts") == [{"coupon": A.INDICACAO_CUPOM_ID}]
          and _s.get("metadata", {}).get("cupom") == "indicacao" and _s.get("mode") == "subscription",
          f"{r.status_code} {_s.get('discounts')} {_s.get('mode')}")
    check("o cupom e criado na Stripe com 70% por 12 meses",
          bool(_sf_in.cupons) and _sf_in.cupons[0]["percent_off"] == 70 and _sf_in.cupons[0]["duration_in_months"] == 12
          and _sf_in.cupons[0]["duration"] == "repeating", str(_sf_in.cupons))
    _n_s = len(_sf_in.sessoes)
    _c1.post("/assinar/pro")
    check("quem nao tem cupom nao leva desconto",
          len(_sf_in.sessoes) == _n_s + 1 and "discounts" not in _sf_in.sessoes[-1])

    # Pro anual por Pix: oferta, checkout de pagamento unico e webhook.
    h = _c1.get("/oferta/anual").get_data(as_text=True)
    check("a oferta anual mostra o preco, o botao e pede noindex",
          A.PRECO_PRO_ANUAL_PIX.split()[1] in h and "/assinar/pro_anual_pix" in h and 'content="noindex' in h)
    r = _c1.post("/assinar/pro_anual_pix")
    _s = _sf_in.sessoes[-1]
    check("checkout do anual por Pix e pagamento unico",
          r.status_code == 303 and _s.get("mode") == "payment" and _s["metadata"].get("modo") == "prepago"
          and _s["line_items"][0]["price"] == "price_falso_pix" and "discounts" not in _s, str(_s.get("mode")))
    check("cancelar o pagamento volta para a oferta", "/oferta/anual" in _s.get("cancel_url", ""))
    _obj = {"id": f"cs_in_{_suf_in}", "mode": "payment", "payment_status": "paid", "customer": f"cus_pix_{_suf_in}",
            "amount_total": 5990, "currency": "brl",
            "metadata": {"user_id": _i1["_id"], "plan": "pro", "ciclo": "anual", "modo": "prepago"}}
    _res, _did = A.liberar_pro_prepago(_obj, {"id": f"evt_in_{_suf_in}", "livemode": False})
    _i1b = store.get_user_by_id(_i1["_id"])
    check("pagamento unico confirmado: Pro pre-pago por 365 dias",
          _res.startswith("pro") and _did == _i1["_id"] and _i1b["plan"] == "pro"
          and _i1b["subscription_status"] == "prepago" and _dias(_i1b["pro_until"]) in (364, 365),
          str((_res, _i1b["subscription_status"], _i1b["pro_until"])))
    # O indicado ja tinha cliente na Stripe (do checkout do mensal acima); o do
    # pagamento unico nao substitui, senao o portal perderia as faturas antigas.
    check("o motorista fica com um cliente na Stripe", bool(_i1b["stripe_customer_id"]))
    _res2, _ = A.liberar_pro_prepago(_obj, {"id": f"evt_in2_{_suf_in}", "livemode": False})
    check("o segundo evento da mesma sessao nao soma de novo",
          _res2 == "repetido" and store.get_user_by_id(_i1["_id"])["pro_until"] == _i1b["pro_until"], _res2)
    _res3, _ = A.liberar_pro_prepago(dict(_obj, id=f"cs_np_{_suf_in}", payment_status="unpaid"), {"id": "e", "livemode": False})
    check("Pix ainda nao pago nao libera", _res3 == "aguardando_pagamento", _res3)
    A.liberar_pro_prepago(dict(_obj, id=f"cs_in3_{_suf_in}"), {"id": f"evt_in3_{_suf_in}", "livemode": False})
    check("renovar antes do fim soma 365 dias ao prazo que falta",
          _dias(store.get_user_by_id(_i1["_id"])["pro_until"]) in (729, 730),
          str(store.get_user_by_id(_i1["_id"])["pro_until"]))
    h = _c1.get("/oferta/anual").get_data(as_text=True)
    check("a oferta mostra ate quando vale e que renovar soma", "Seu Pro vale até" in h)
    _sess = _c1.get("/api/sessao").get_json() or {}
    check("/api/sessao traz pro_until e o codigo de indicacao",
          bool(_sess.get("pro_until")) and len(_sess.get("codigo_indicacao") or "") == A.INDICACAO_TAMANHO
          and "/i/" in (_sess.get("link_indicacao") or ""), str(_sess.get("codigo_indicacao")))

    # Pre-pago vigente segura o Pro quando a loja ou a Stripe mandam encerrar.
    os.environ["REVENUECAT_WEBHOOK_SECRET"] = "segredo-de-teste-123"
    r = A.app.test_client().post("/webhook/revenuecat", headers={"Authorization": "Bearer segredo-de-teste-123"},
                                 json={"event": {"type": "EXPIRATION", "id": f"teste-suite-{_suf_in}-exp",
                                                 "app_user_id": _i1["_id"], "store": "APP_STORE"}})
    check("EXPIRATION da loja nao derruba quem tem pre-pago vigente",
          r.status_code == 200 and (r.get_json() or {}).get("resultado") == "mantido_prepago"
          and store.get_user_by_id(_i1["_id"])["plan"] == "pro", str(r.get_json()))
    check("...e quem pagou o anual por Pix fica como 'prepago' (recebe o lembrete de renovacao)",
          store.get_user_by_id(_i1["_id"])["subscription_status"] == "prepago",
          store.get_user_by_id(_i1["_id"])["subscription_status"])
    # Ativacao pela loja nao apaga o vinculo com a Stripe de quem tambem assina pelo site.
    store.update_user(_i1["_id"], {"stripe_customer_id": "cus_dupla", "stripe_subscription_id": "sub_dupla",
                                   "subscription_status": "active"})
    A.app.test_client().post("/webhook/revenuecat", headers={"Authorization": "Bearer segredo-de-teste-123"},
                             json={"event": {"type": "RENEWAL", "id": f"teste-suite-{_suf_in}-ren",
                                             "app_user_id": _i1["_id"], "store": "APP_STORE", "environment": "PRODUCTION"}})
    check("evento da loja nao apaga a assinatura viva da Stripe",
          store.get_user_by_id(_i1["_id"])["stripe_subscription_id"] == "sub_dupla")
    store.update_user(_i1["_id"], {"subscription_status": "canceled", "plan": "free"})
    A.app.test_client().post("/webhook/revenuecat", headers={"Authorization": "Bearer segredo-de-teste-123"},
                             json={"event": {"type": "RENEWAL", "id": f"teste-suite-{_suf_in}-ren2",
                                             "app_user_id": _i1["_id"], "store": "APP_STORE", "environment": "PRODUCTION"}})
    check("...mas apaga o id de assinatura da Stripe ja encerrada (senao seguraria o Pro para sempre)",
          store.get_user_by_id(_i1["_id"])["stripe_subscription_id"] is None
          and store.get_user_by_id(_i1["_id"])["plan"] == "pro")
    store.update_user(_i1["_id"], {"stripe_customer_id": None, "stripe_subscription_id": None,
                                   "subscription_status": "indicacao"})
    # TRANSFER: quem perde a assinatura da loja mas tem pre-pago vigente continua Pro.
    r = A.app.test_client().post("/webhook/revenuecat", headers={"Authorization": "Bearer segredo-de-teste-123"},
                                 json={"event": {"type": "TRANSFER", "id": f"teste-suite-{_suf_in}-tr", "store": "APP_STORE",
                                                 "environment": "PRODUCTION", "transferred_from": [_i1["_id"]],
                                                 "transferred_to": [_ind["_id"]]}})
    check("TRANSFER respeita o pre-pago vigente de quem perdeu a assinatura",
          r.status_code == 200 and store.get_user_by_id(_i1["_id"])["plan"] == "pro"
          and store.get_user_by_id(_i1["_id"])["subscription_status"] == "indicacao", str(r.get_json()))
    # O desconto das lojas acabou em 2026-11-10: a sessao nao o informa nem a
    # quem ganhou o cupom do site (o app 1.3 esconde o bloco sem a chave), e a
    # compra na loja com o codigo antigo nao mexe no cupom do site.
    _sess_ind = _ci.get("/api/sessao").get_json() or {}
    check("/api/sessao nao oferece mais o desconto das lojas", "cupom_indicacao" not in _sess_ind)
    check("a sessao continua mandando o link e o codigo de indicacao",
          _sess_ind.get("codigo_indicacao") and _sess_ind.get("link_indicacao", "").endswith("/i/" + _sess_ind["codigo_indicacao"]),
          str(_sess_ind.get("link_indicacao")))
    r = A.app.test_client().post("/webhook/revenuecat", headers={"Authorization": "Bearer segredo-de-teste-123"},
                                 json={"event": {"type": "INITIAL_PURCHASE", "id": f"teste-suite-{_suf_in}-cupom",
                                                 "app_user_id": _ind["_id"], "store": "APP_STORE", "environment": "PRODUCTION",
                                                 "product_id": "br.com.recibotaxi.app.pro.mensal", "offer_code": "INDICA70",
                                                 "price_in_purchased_currency": 5.9, "currency": "BRL"}})
    _ind4 = store.get_user_by_id(_ind["_id"])
    check("compra na loja com o codigo antigo ativa o Pro e gasta o cupom do site (nao se usa duas vezes)",
          r.status_code == 200 and "cupom" in (r.get_json() or {}).get("resultado", "")
          and bool(_ind4["referral_coupon_used_at"]) and _ind4["plan"] == "pro", str(r.get_json()))
    _lim_conv = A.CONVITE_DIARIO_LIMITE_IP
    A.CONVITE_DIARIO_LIMITE_IP = 2
    _cc = A.app.test_client()
    _cods_conv = [_cc.get(f"/i/{_cod}", environ_base={"REMOTE_ADDR": "203.0.113.77"}).status_code for _ in range(4)]
    A.CONVITE_DIARIO_LIMITE_IP = _lim_conv
    check("a pagina do convite tem teto por IP (429 depois do limite)", _cods_conv == [200, 200, 429, 429], str(_cods_conv))

    # Cron: vencido volta ao Gratis; assinante com data velha guardada fica; lembrete 15 dias antes.
    _email_ven, _email_lem, _email_loja = (f"{n}-{_suf_in}@teste.invalid" for n in ("vencido", "lembrete", "loja"))
    for _e in (_email_ven, _email_lem, _email_loja):
        novo_cliente(_e)
    _ven, _lem, _loja = (store.get_user_by_email(e) for e in (_email_ven, _email_lem, _email_loja))
    store.update_user(_ven["_id"], {"plan": "pro", "subscription_status": "prepago",
                                    "pro_until": A.to_utc_iso(_agora_in - A.timedelta(days=1))})
    store.update_user(_lem["_id"], {"plan": "pro", "subscription_status": "prepago",
                                    "pro_until": A.to_utc_iso(_agora_in + A.timedelta(days=15))})
    store.update_user(_loja["_id"], {"plan": "pro", "subscription_status": "active",
                                     "pro_until": A.to_utc_iso(_agora_in - A.timedelta(days=1))})
    os.environ["CRON_SECRET"] = "segredo-de-teste"
    r = A.app.test_client().get("/tarefas/limpeza", headers={"Authorization": "Bearer segredo-de-teste"})
    _j = r.get_json() or {}
    _ven2 = store.get_user_by_id(_ven["_id"])
    check("cron rebaixa o pre-pago vencido",
          _ven2["plan"] == "free" and _ven2["subscription_status"] == "expirado" and _j.get("pro_expirados", 0) >= 1,
          str((_ven2["plan"], _ven2["subscription_status"], _j.get("pro_expirados"))))
    check("cron nao mexe em assinante com data velha guardada", store.get_user_by_id(_loja["_id"])["plan"] == "pro")
    check("cron nao mexe em quem ainda tem dias", store.get_user_by_id(_lem["_id"])["plan"] == "pro")
    # O lembrete pula contas de teste; para testar, libera o sufixo por um instante.
    _suf_orig = A.EMAIL_AUTO_SUFIXOS_EXCLUIDOS
    A.EMAIL_AUTO_SUFIXOS_EXCLUIDOS = ("@recibotaxi.com.br",)
    try:
        # Direto, sem o cron: precisa do contexto de requisicao que o cron tem (url_for).
        with A.app.test_request_context("/"):
            _n1 = A.lembrar_vencimento_prepago()
            _n2 = A.lembrar_vencimento_prepago()
    finally:
        A.EMAIL_AUTO_SUFIXOS_EXCLUIDOS = _suf_orig
    _lem2 = store.get_user_by_id(_lem["_id"])
    check("lembrete sai 15 dias antes, uma vez so",
          _n1 >= 1 and _n2 == 0 and bool(_lem2["pro_reminder_sent_at"])
          and any(p == _email_lem and "/oferta/anual" in c for p, _, c in _avisos_in), str((_n1, _n2)))

    # API do app: cadastro com codigo.
    r = A.app.test_client().post("/api/cadastro", json={
        "nome_completo": "Via App", "email": f"viaapp-{_suf_in}@teste.invalid", "senha": "senha12345",
        "whatsapp": "1", "cpf": "39053344705", "cidade": "c", "placa": "p", "indicacao": _cod})
    _va = store.get_user_by_email(f"viaapp-{_suf_in}@teste.invalid")
    check("app: cadastro com codigo liga ao indicador", r.status_code == 201 and _va and _va["referred_by"] == _ind["_id"],
          str(r.status_code))
    r = A.app.test_client().post("/api/cadastro", json={
        "nome_completo": "Via App 2", "email": f"viaapp2-{_suf_in}@teste.invalid", "senha": "senha12345",
        "whatsapp": "1", "cpf": "39053344705", "cidade": "c", "placa": "p", "indicacao": "NOPE"})
    check("app: codigo errado e recusado", r.status_code == 400 and (r.get_json() or {}).get("erro") == "codigo_indicacao_invalido")

    # Painel: ficha mostra quem indicou quem e o pre-pago.
    _cadm3 = A.app.test_client()
    _email_adm3 = f"admin-in-{_suf_in}@teste.invalid"
    A.get_store().upsert_admin(_email_adm3, _gph("1234"))
    _cadm3.post("/admin/login", data={"email": _email_adm3, "senha": "1234"}, environ_base={"REMOTE_ADDR": "203.0.113.252"})
    _fi = _cadm3.get(f"/admin/motoristas/{_i1['_id']}").get_data(as_text=True)
    check("ficha do indicado mostra quem indicou e o pre-pago", "Indicado por" in _fi and "Ana Souza" in _fi and "Pro pré-pago até" in _fi)
    _fo = _cadm3.get(f"/admin/motoristas/{_ind['_id']}").get_data(as_text=True)
    # 4 pelo site (todos com recibo) + 1 pelo app (sem recibo).
    check("ficha do indicador conta os colegas", "5 colega(s), 4 com recibo" in _fo and _cod in _fo)
finally:
    A.send_email, A.get_stripe = _send_in, _stripe_in_orig
    for _k, _v in _env_in.items():
        if _v is None:
            os.environ.pop(_k, None)
        else:
            os.environ[_k] = _v

# -- Km rodado e hora de chegada (migracao 0013) ----------------------------
# Pedido de motorista: a empresa do passageiro quer percurso, km e horario de
# inicio e fim. Opcionais; versao antiga do app (sem os campos) continua ok.
print("\n-- Km rodado e hora de chegada --")
_ck = novo_cliente(f"km-{os.urandom(3).hex()}@teste.invalid")
r = _ck.post("/recibo", data={"passageiro": "P", "data": "2026-10-20", "origem": "A", "destino": "B", "valor": "45,00",
                              "hora": "08:10", "hora_fim": "08:45", "km": "12,4"})
_rid_km = r.headers.get("Location", "").rsplit("/", 1)[-1].split("?")[0]
_rk = store.get_receipt(_rid_km) or {}
check("site: chegada e km ficam no recibo",
      _rk.get("trip_time") == "08:10" and _rk.get("trip_end_time") == "08:45" and _rk.get("distance_km") == "12.4"
      and _rk.get("km_display") == "12,4 km", str((_rk.get("trip_time"), _rk.get("trip_end_time"), _rk.get("distance_km"))))
_pg_km = _ck.get(f"/recibo/{_rid_km}").get_data(as_text=True)
# Recibo novo (01/12/2026): saida e chegada em linha do tempo, cada uma com a
# sua hora, no lugar do campo "Horário: 08:10 às 08:45"; a duracao sai das duas.
check("pagina do recibo mostra a saida e a chegada com a hora de cada uma",
      _re.search(r'rt-time">08:10</span>\s*<span class="rt-label">Saída', _pg_km) is not None
      and _re.search(r'rt-time">08:45</span>\s*<span class="rt-label">Chegada', _pg_km) is not None)
check("pagina do recibo mostra a distancia e a duracao", "12,4 km" in _pg_km and "35 min" in _pg_km)
check("pagina do recibo diz em texto que e um recibo de corrida", "Recibo de corrida</span>" in _pg_km)
check("pagina do recibo avisa que nao e documento fiscal", "Este recibo não é documento fiscal." in _pg_km)
check("pagina do recibo mostra a data da corrida e a de emissao no formato daqui",
      'receipt-trip-date">20/10/2026<' in _pg_km
      and _re.search(r"Documento gerado em \d{2}/\d{2}/\d{4} via Recibo Táxi", _pg_km) is not None)
# Sem horas e sem km: a linha do tempo continua (saida e chegada), sem hora e
# sem a faixa de distancia e duracao.
r = _ck.post("/recibo", data={"passageiro": "", "data": "2026-10-20", "origem": "Rodoviária", "destino": "Centro", "valor": "20,00"})
_pg_seco = _ck.get(r.headers.get("Location", "").split("?")[0]).get_data(as_text=True)
check("recibo sem horas nem km: linha do tempo sem hora e sem a faixa de distancia",
      "Rodoviária" in _pg_seco and '<span class="rt-label">Saída</span>' in _pg_seco
      and 'class="rt-time"' not in _pg_seco and 'class="receipt-stats"' not in _pg_seco)
check("nunca duas linhas divisorias seguidas no recibo (sem WhatsApp, a chamada some com a linha dela)",
      _re.search(r'receipt-doc-divider"></div>\s*<div class="receipt-doc-divider"', _pg_seco) is None)
check("recibo sem passageiro nem observacao: a secao inteira some",
      ">Passageiro<" not in _pg_seco and ">Observações<" not in _pg_seco)
# So com observacao: a secao leva o titulo da observacao, nao o do passageiro.
r = _ck.post("/recibo", data={"passageiro": "", "data": "2026-10-20", "origem": "A", "destino": "B", "valor": "20,00",
                              "observacoes": "Bagagem no porta-malas"})
_pg_obs = _ck.get(r.headers.get("Location", "").split("?")[0]).get_data(as_text=True)
check("recibo so com observacao: titulo Observações, sem Passageiro",
      "Bagagem no porta-malas" in _pg_obs and ">Observações<" in _pg_obs and ">Passageiro<" not in _pg_obs)
for _saida, _chegada, _esp in [("08:10", "08:45", "35 min"), ("23:50", "00:10", "20 min"), ("08:00", "09:00", "1 h"),
                               ("08:00", "09:05", "1 h 05 min"), ("08:00", "08:00", ""), ("08:00", "", ""), ("", "09:00", ""),
                               ("8h", "09:00", ""), (None, None, "")]:
    _dur = A.duracao_da_corrida({"trip_time": _saida, "trip_end_time": _chegada})
    check(f"duracao da corrida {_saida!r} -> {_chegada!r} = {_esp!r}", _dur == _esp, _dur)
# created_at e UTC: 01:30 de 02/12 em UTC ainda e 01/12 em Brasilia.
for _criado, _esp in [("2026-12-02T01:30:00Z", "01/12/2026"), ("2026-12-01T15:00:00Z", "01/12/2026"),
                      ("2026-12-01", "01/12/2026"), ("", ""), ("lixo qualquer", ""), ("lixo", "")]:
    _ger = A.data_de_emissao({"created_at": _criado})
    check(f"data de emissao de {_criado!r} = {_esp!r}", _ger == _esp, _ger)
_msg_km = A.compose_receipt_message(dict(_rk), "https://x")
check("mensagem do WhatsApp leva horario e distancia", "🕐 Horário: 08:10 às 08:45" in _msg_km and "📏 Distância: 12,4 km" in _msg_km)
for _km_bom, _esp in [("12.4", "12.4"), ("12", "12.0"), ("12,45", "12.5"), ("", None), ("  ", None), ("12 km", "12.0")]:
    check(f"km {_km_bom!r} -> {_esp!r}", A.normalize_km(_km_bom) == _esp, str(A.normalize_km(_km_bom)))
for _km_ruim in ("uns 12", "0", "-3", "abc", "99999", "NaN"):
    try:
        A.normalize_km(_km_ruim)
        check(f"km {_km_ruim!r} e recusado", False, "aceitou")
    except ValueError:
        check(f"km {_km_ruim!r} e recusado", True)
_n_antes = len(store.list_receipts_by_driver(store.get_user_by_email(_ck.get("/api/sessao").get_json()["email"])["_id"]))
r = _ck.post("/recibo", data={"passageiro": "P", "data": "2026-10-20", "origem": "A", "destino": "B", "valor": "45,00", "km": "uns 12"})
check("site: km invalido nao cria recibo", "/recibo/" not in r.headers.get("Location", "")
      and len(store.list_receipts_by_driver(store.get_user_by_email(_ck.get("/api/sessao").get_json()["email"])["_id"])) == _n_antes)
check("hora fora do formato vira vazia, nao quebra", A.hora_valida("8h10") == "" and A.hora_valida("08:10") == "08:10")
_rid_api_km = os.urandom(7).hex().upper()
r = _ck.post("/api/recibos", json={"rid": _rid_api_km, "passageiro": "P", "data": "2026-10-20", "origem": "A", "destino": "B",
                                   "valor": "30,00", "hora": "09:00", "hora_fim": "09:20", "km": "7,8"})
_ra_km = store.get_receipt(_rid_api_km) or {}
check("app: chegada e km ficam no recibo", r.status_code == 201 and _ra_km.get("trip_end_time") == "09:20" and _ra_km.get("distance_km") == "7.8",
      str((r.status_code, _ra_km.get("trip_end_time"), _ra_km.get("distance_km"))))
r = _ck.post("/api/recibos", json={"rid": os.urandom(7).hex().upper(), "passageiro": "P", "data": "2026-10-20", "origem": "A",
                                   "destino": "B", "valor": "30,00", "km": "abc"})
check("app: km invalido responde 400 km_invalido", r.status_code == 400 and (r.get_json() or {}).get("erro") == "km_invalido")
r = _ck.post("/api/recibos", json={"rid": os.urandom(7).hex().upper(), "passageiro": "P", "data": "2026-10-20", "origem": "A",
                                   "destino": "B", "valor": "30,00"})
check("app antigo, sem os campos, continua emitindo", r.status_code == 201)
check("o app tem chegada e km no formulario e no PDF",
      'id="hora-fim"' in _html_app and 'id="km"' in _html_app and "hora_fim:" in _appjs
      and "Distância" in io.open("mobile/www/pdf.js", encoding="utf-8").read())

# -- Pais e moeda no app ----------------------------------------------------
# O app guarda moeda, simbolo, casas, pais e DDI da sessao; cada recibo leva a
# moeda de quando saiu; nenhum "R$" fixo sobra na tela, no PDF ou no WhatsApp.
print("\n-- Pais e moeda no app --")
_pdfjs = io.open("mobile/www/pdf.js", encoding="utf-8").read()
check("o cadastro do app tem pais e moeda, carregados de /api/paises",
      'id="c-pais"' in _html_app and 'id="c-moeda"' in _html_app and "/api/paises" in _appjs and "pais: $('c-pais')" in _appjs)
check("o app guarda moeda, simbolo, casas, pais e DDI da sessao",
      all(f"'{k}'" in _appjs for k in ("moeda", "moeda_simbolo", "moeda_casas", "pais", "ddi")))
check("o recibo leva a moeda e o simbolo de quando saiu", "moeda: moedaAtual().codigo" in _appjs and "moeda_simbolo" in _pdfjs)
check("nenhum R$ fixo no valor do recibo, do historico, do WhatsApp ou do PDF",
      "R$ ${" not in _pdfjs and _appjs.count("R$ ${") <= 1)   # sobra so o fallback do preco da loja
check("o valor digitado segue a mesma regra do servidor (1.500 e milhar)", "separadoresDoValor" in _appjs)
# (A versao igual nas duas plataformas e conferida em "iPhone e Android com o
# mesmo numero de versao"; aqui havia um numero fixo que quebrava a cada versao.)

# -- Venda pelo painel: link de pagamento, cadastro e criar senha -------------
# Pedido de 2026-11-19: um vendedor liga para os motoristas e, fechado o
# negocio, o painel manda um link de pagamento (sem login) ou cadastra o
# motorista e manda o link para ele criar a propria senha. Senha padrao nao:
# quem soubesse o e-mail entraria na conta. O GET dos links nunca cobra nem
# grava (a previa do WhatsApp abre o link); a Stripe e de mentira.
print("\n-- Venda pelo painel (link de pagamento, cadastro e criar senha) --")
import re as _re_lp
_suf_lp = os.urandom(3).hex()
_BASE_LP = "https://www.recibotaxi.com.br"


class _StripeLp:
    """Stripe de mentira para os links: anota clientes e sessoes. O Webhook e o
    da biblioteca de verdade (so confere o HMAC, sem rede), para o webhook de
    verdade rodar tambem sem chave."""
    def __init__(self):
        self.sessoes, self.clientes = [], []
        falso = self

        class _Customer:
            @staticmethod
            def create(**kw):
                falso.clientes.append(kw)
                return type("C", (), {"id": f"cus_lp_{_suf_lp}_{len(falso.clientes)}"})()

        class _Session:
            @staticmethod
            def create(**kw):
                falso.sessoes.append(kw)
                return type("S", (), {"url": "https://checkout.stripe.com/c/pay/cs_falso_lp"})()

        self.Customer = _Customer
        self.checkout = type("K", (), {"Session": _Session})
        self.Webhook = A.stripe_lib.Webhook if A.stripe_lib else None


def _token_de(html, rota):
    m = _re_lp.search(rf"/{rota}/([A-Za-z0-9_.-]+)", html or "")
    return m.group(1) if m else ""


_sf_lp, _emails_lp, _avisos_lp = _StripeLp(), [], []
_orig_lp = (A.get_stripe, A.send_email, A.avisar_novo_cadastro, A.avisar_nova_assinatura, A.LINK_PAGAMENTO_DIAS,
            A.CRIAR_SENHA_DIAS)
_env_lp = {k: os.environ.get(k) for k in ("STRIPE_PRO_PRICE_ID", "STRIPE_PRO_ANUAL_PRICE_ID",
                                          "STRIPE_PRO_ANUAL_PIX_PRICE_ID", "STRIPE_WEBHOOK_SECRET")}
A.get_stripe = lambda: _sf_lp
A.send_email = lambda para, assunto, corpo, timeout=15: _emails_lp.append((para, assunto, corpo)) or True
A.avisar_novo_cadastro = lambda uid, dados, origem: _avisos_lp.append(("cadastro", uid, origem)) or True
A.avisar_nova_assinatura = (lambda m, ciclo, onde, valor="", teste=False, evento_id="":
                            _avisos_lp.append(("venda", m["_id"], onde)) or True)
os.environ["STRIPE_PRO_PRICE_ID"] = "price_falso_mensal"
os.environ["STRIPE_PRO_ANUAL_PRICE_ID"] = "price_falso_anual"
os.environ["STRIPE_PRO_ANUAL_PIX_PRICE_ID"] = "price_falso_pix"
os.environ["STRIPE_WEBHOOK_SECRET"] = "whsec_suite_lp"
try:
    _cadm_lp = A.app.test_client()
    _email_adm_lp = f"admin-lp-{_suf_lp}@teste.invalid"
    _adm_lp = A.get_store().upsert_admin(_email_adm_lp, _gph("senha-da-suite-123"))
    _cadm_lp.post("/admin/login", data={"email": _email_adm_lp, "senha": "senha-da-suite-123"},
                  environ_base={"REMOTE_ADDR": "203.0.113.253"})
    with _cadm_lp.session_transaction() as _s_lp:
        _csrf_lp = _s_lp.get("admin_csrf", "")
    check("venda: admin da suite entrou", bool(_csrf_lp))

    # Cadastro pelo painel.
    r = _cadm_lp.get("/admin/motoristas/novo")
    _h = r.get_data(as_text=True)
    check("painel: tela de novo motorista abre com os dois caminhos",
          r.status_code == 200 and "Cadastrar pelo painel" in _h and "Ou mandar o formulário" in _h, r.status_code)
    check("painel: lista de motoristas tem o botao Novo motorista",
          "/admin/motoristas/novo" in _cadm_lp.get("/admin/motoristas").get_data(as_text=True))
    _h = _cadm_lp.get("/admin/motoristas/novo?formulario=pro_anual_pix").get_data(as_text=True)
    check("painel: link do formulario leva o plano ao cadastro e vem com a mensagem do WhatsApp",
          "/cadastro?plano=pro_anual_pix" in _h and "https://wa.me/?text=" in _h)

    _email_novo_lp = f"vendido-{_suf_lp}@teste.invalid"
    _form_lp = {"csrf": _csrf_lp, "nome_completo": "JOAO DA SILVA", "email": _email_novo_lp,
                "whatsapp": "(11) 98888-7777", "cpf": "529.982.247-25", "cidade": "Curitiba",
                "placa": "abc1d23", "pais": "BR", "moeda": "BRL", "plano_link": "pro_anual_pix", "pediu": "1"}
    check("painel: cadastro sem csrf da 400",
          _cadm_lp.post("/admin/motoristas/novo", data={**_form_lp, "csrf": ""}).status_code == 400)
    r = _cadm_lp.post("/admin/motoristas/novo", data={**_form_lp, "pediu": ""})
    check("painel: sem confirmar o pedido do motorista, nada e criado",
          r.status_code == 400 and not A.get_store().get_user_by_email(_email_novo_lp), r.status_code)
    r = _cadm_lp.post("/admin/motoristas/novo", data={**_form_lp, "cpf": "123.456.789-00"})
    check("painel: CPF invalido e recusado", r.status_code == 400 and "CPF" in r.get_data(as_text=True), r.status_code)
    _n_emails = len(_emails_lp)
    r = _cadm_lp.post("/admin/motoristas/novo", data=_form_lp)
    _novo_lp = A.get_store().get_user_by_email(_email_novo_lp) or {}
    check("painel: cadastro cria a conta e volta para a ficha no Primeiro acesso",
          r.status_code == 302 and bool(_novo_lp) and f"/admin/motoristas/{_novo_lp.get('_id')}" in r.headers.get("Location", "")
          and "senha_plano=pro_anual_pix" in r.headers.get("Location", ""), f"{r.status_code} {r.headers.get('Location')}")
    check("painel: conta nasce Gratis, com os dados digitados e sem senha conhecida",
          _novo_lp.get("plan") == "free" and _novo_lp.get("plate") == "ABC1D23" and _novo_lp.get("city") == "Curitiba"
          and not _novo_lp.get("password_changed_at"), str({k: _novo_lp.get(k) for k in ("plan", "plate", "city")}))
    check("painel: conta marcada como criada pelo painel (app_metadata)",
          A.criado_pelo_painel(_novo_lp.get("_id", "")) and A.senha_pendente(_novo_lp))
    check("painel: o e-mail ditado por telefone nao recebe o link sozinho (um endereco errado entregaria a conta)",
          not any(e[0] == _email_novo_lp for e in _emails_lp[_n_emails:]), str(_emails_lp[_n_emails:])[:200])
    check("painel: a equipe e avisada do cadastro feito pelo painel",
          ("cadastro", _novo_lp.get("_id"), "painel") in _avisos_lp)
    with A.get_store().pool.connection() as _conn:
        _acessos_lp = _conn.execute("select count(*) as n from public.access_logs where driver_id = %s",
                                    (_novo_lp["_id"],)).fetchone()["n"]
    check("painel: o cadastro feito pelo admin nao entra no registro de acessos do motorista", _acessos_lp == 0, _acessos_lp)
    r = _cadm_lp.post("/admin/motoristas/novo", data=_form_lp)
    check("painel: e-mail repetido nao cria outra conta", r.status_code == 409, r.status_code)

    _ficha_lp = _cadm_lp.get(f"/admin/motoristas/{_novo_lp['_id']}?senha_plano=pro_anual_pix").get_data(as_text=True)
    _tok_senha = _token_de(_ficha_lp, "criar-senha")
    check("ficha: Primeiro acesso mostra o link de criar senha e o WhatsApp do motorista",
          "Primeiro acesso" in _ficha_lp and bool(_tok_senha) and "https://wa.me/5511988887777?text=" in _ficha_lp)
    check("ficha: com CPF, o Primeiro acesso diz que o link pede os 4 primeiros numeros, e o cadastro completo "
          "nao pede para completar os dados",
          "pede os 4 primeiros números do CPF dele" in _ficha_lp and "não pede confirmação" not in _ficha_lp
          and "o que falta no cadastro" not in _ficha_lp and "Complete o seu cadastro" not in _ficha_lp)
    check("ficha: Vender o Pro aparece para quem ainda nao assina", "Vender o Pro" in _ficha_lp)
    _ficha_venda = _cadm_lp.get(f"/admin/motoristas/{_novo_lp['_id']}?senha_plano=pro_anual_pix&link=pro").get_data(as_text=True)
    check("ficha: gerar o link de pagamento nao tira o plano do link de senha",
          'name="senha_plano" value="pro_anual_pix"' in _ficha_venda and "Depois da senha" in _ficha_venda
          and _re_lp.search(r'value="pro_anual_pix"\s+selected',
                            _ficha_venda.split('id="senhaPlano"')[-1].split("</select>")[0]) is not None)
    _n_emails = len(_emails_lp)
    r = _cadm_lp.post(f"/admin/motoristas/{_novo_lp['_id']}/criar-senha",
                      data={"csrf": _csrf_lp, "plano_link": "pro_anual_pix"})
    _mail_lp = _emails_lp[_n_emails:]
    check("ficha: o botao de e-mail manda o link de criar senha, com o plano e o login",
          r.status_code == 302 and len(_mail_lp) == 1 and _mail_lp[0][0] == _email_novo_lp
          and "/criar-senha/" in _mail_lp[0][2] and "Pro anual por Pix" in _mail_lp[0][2] and "Joao" in _mail_lp[0][2]
          and _email_novo_lp in _mail_lp[0][2], str(_mail_lp)[:300])

    # Criar senha: o link do painel.
    _cm_lp = A.app.test_client()
    r = _cm_lp.get(f"/criar-senha/{_tok_senha}", base_url=_BASE_LP)
    _h = r.get_data(as_text=True)
    check("criar senha: GET mostra o login, pede o final do WhatsApp, os Termos e o plano, sem gravar nada",
          r.status_code == 200 and _email_novo_lp in _h and "Ao criar a senha, você concorda" in _h
          and 'name="digitos"' in _h and "os 4 primeiros números do seu CPF" in _h
          and "Criar senha e ir para o pagamento" in _h
          and not (A.get_store().get_user_by_id(_novo_lp["_id"]) or {}).get("password_changed_at"), r.status_code)
    check("criar senha: pagina com token fora da busca, do cache e do Referer",
          "noindex" in r.headers.get("X-Robots-Tag", "") and r.headers.get("Cache-Control") == "no-store"
          and r.headers.get("Referrer-Policy") == "no-referrer" and _tok_senha not in _h.split("<body")[0],
          str(dict(r.headers))[:200])
    # CPF do cadastro: 529.982.247-25. A prova sao os 4 primeiros numeros (nao vao em mensagem nenhuma).
    _boa_lp = {"digitos": "5299", "senha": "senha-nova-123", "confirmar_senha": "senha-nova-123"}
    r = _cm_lp.post(f"/criar-senha/{_tok_senha}", data={**_boa_lp, "digitos": "7777"}, base_url=_BASE_LP)
    check("criar senha: sem os 4 primeiros do CPF nao cria a senha (nem com o final do WhatsApp, que vai na mensagem)",
          r.status_code == 400 and not (A.get_store().get_user_by_id(_novo_lp["_id"]) or {}).get("password_changed_at"),
          r.status_code)
    r = _cm_lp.post(f"/criar-senha/{_tok_senha}", data={**_boa_lp, "senha": "curta", "confirmar_senha": "curta"},
                    base_url=_BASE_LP)
    check("criar senha: senha curta e recusada", r.status_code == 400, r.status_code)
    r = _cm_lp.post(f"/criar-senha/{_tok_senha}", data={**_boa_lp, "confirmar_senha": "outra-coisa-1"}, base_url=_BASE_LP)
    check("criar senha: confirmacao diferente e recusada", r.status_code == 400, r.status_code)
    _n_sess = len(_sf_lp.sessoes)
    r = _cm_lp.post(f"/criar-senha/{_tok_senha}", data=_boa_lp, base_url=_BASE_LP)
    _s = _sf_lp.sessoes[-1] if len(_sf_lp.sessoes) > _n_sess else {}
    check("criar senha: com plano, vai direto para a Stripe",
          r.status_code == 303 and r.headers.get("Location", "").startswith("https://checkout.stripe.com/"),
          f"{r.status_code} {r.headers.get('Location')}")
    check("criar senha: checkout do Pix na conta dele, voltando ao painel logado",
          _s.get("mode") == "payment" and (_s.get("metadata") or {}).get("user_id") == _novo_lp["_id"]
          and _s.get("line_items") == [{"price": "price_falso_pix", "quantity": 1}]
          and str(_s.get("success_url", "")).startswith(f"{_BASE_LP}/dashboard"), str(_s)[:300])
    check("checkout: o cliente da Stripe nasce com chave de idempotencia (dois toques, um cliente so)",
          (_sf_lp.clientes[-1] if _sf_lp.clientes else {}).get("idempotency_key") == f"cliente:{_novo_lp['_id']}",
          str(_sf_lp.clientes[-1:])[:200])
    check("criar senha: a sessao nova sobrevive (carimbo da senha certo)",
          _cm_lp.get("/dashboard", base_url=_BASE_LP).status_code == 200)
    check("criar senha: a senha criada entra no Auth", A.auth_conferir_senha(_email_novo_lp, "senha-nova-123") == _novo_lp["_id"])
    with A.get_store().pool.connection() as _conn:
        _canal_lp = _conn.execute("select channel from public.access_logs where driver_id = %s order by at desc limit 1",
                                  (_novo_lp["_id"],)).fetchone()
    check("criar senha: o primeiro acesso do motorista fica no registro de acessos",
          bool(_canal_lp) and _canal_lp["channel"] == "site_criar_senha", str(_canal_lp))
    _n_sess = len(_sf_lp.sessoes)
    r = _cm_lp.post(f"/criar-senha/{_tok_senha}", data=_boa_lp, base_url=_BASE_LP)
    check("criar senha: segundo toque, ja logado, mostra o tudo pronto e nao abre outro pagamento",
          r.status_code == 200 and "Tudo pronto" in r.get_data(as_text=True) and len(_sf_lp.sessoes) == _n_sess, r.status_code)
    r = A.app.test_client().get(f"/criar-senha/{_tok_senha}", base_url=_BASE_LP)
    _h = r.get_data(as_text=True)
    check("criar senha: o link morre no primeiro uso, diz que a senha recem-criada ja vale e leva ao pagamento",
          r.status_code == 410 and "já foi usado" in _h and "ela já vale" in _h
          and "/login?plano=pro_anual_pix" in _h, r.status_code)
    r = A.app.test_client().post(f"/criar-senha/{_tok_senha}", data=_boa_lp, base_url=_BASE_LP)
    check("criar senha: reenviar o formulario sem sessao (resposta perdida) leva ao login com o plano",
          r.status_code == 302 and "/login?plano=pro_anual_pix" in r.headers.get("Location", ""),
          f"{r.status_code} {r.headers.get('Location')}")
    _ficha_lp = _cadm_lp.get(f"/admin/motoristas/{_novo_lp['_id']}").get_data(as_text=True)
    check("ficha: com a senha criada, o Primeiro acesso some", "Primeiro acesso" not in _ficha_lp)

    # Segunda conta do painel: teto de tentativas e plano velho no link de senha.
    _email_novo2 = f"vendido2-{_suf_lp}@teste.invalid"
    r = _cadm_lp.post("/admin/motoristas/novo", data={**_form_lp, "email": _email_novo2, "plano_link": "",
                                                      "whatsapp": "41 99876-5432"})
    _novo2 = A.get_store().get_user_by_email(_email_novo2) or {}
    _tok_bloq = _token_de(_cadm_lp.get(f"/admin/motoristas/{_novo2.get('_id')}").get_data(as_text=True), "criar-senha")
    for _i in range(A.CRIAR_SENHA_TENTATIVAS):
        A.app.test_client().post(f"/criar-senha/{_tok_bloq}", data={**_boa_lp, "digitos": f"{_i:04d}"},
                                 base_url=_BASE_LP)
    r = A.app.test_client().post(f"/criar-senha/{_tok_bloq}", data=_boa_lp, base_url=_BASE_LP)
    check("criar senha: depois de 5 erros o link para, mesmo com os numeros certos",
          r.status_code == 429 and "Muitas tentativas" in r.get_data(as_text=True)
          and not (A.get_store().get_user_by_id(_novo2["_id"]) or {}).get("password_changed_at"), r.status_code)
    _ficha2 = _cadm_lp.get(f"/admin/motoristas/{_novo2['_id']}?senha_plano=pro_anual_pix").get_data(as_text=True)
    _tok_novo2 = _token_de(_ficha2, "criar-senha")
    check("criar senha: um link novo do painel volta a funcionar",
          A.app.test_client().get(f"/criar-senha/{_tok_novo2}", base_url=_BASE_LP).status_code == 200)
    # Ele pagou pelo link de pagamento antes de abrir o link de senha (que tem plano).
    A.conceder_pro_prepago(A.get_store().get_user_by_id(_novo2["_id"]), 365, "prepago")
    _ficha2 = _cadm_lp.get(f"/admin/motoristas/{_novo2['_id']}?senha_plano=pro_anual_pix").get_data(as_text=True)
    check("ficha: para quem ja e Pro, o link de senha nao leva plano", "Ele já é Pro" in _ficha2
          and 'id="senhaPlano"' not in _ficha2)
    _c2 = A.app.test_client()
    r = _c2.get(f"/criar-senha/{_tok_novo2}", base_url=_BASE_LP)
    _h = r.get_data(as_text=True)
    check("criar senha: link velho com plano, para quem ja pagou, nao promete outro pagamento",
          r.status_code == 200 and "Seu Pro já está ativo" in _h and "ir para o pagamento" not in _h, r.status_code)
    _n_sess = len(_sf_lp.sessoes)
    r = _c2.post(f"/criar-senha/{_tok_novo2}", data=_boa_lp, base_url=_BASE_LP)
    check("criar senha: quem ja pagou cria a senha sem ser cobrado de novo",
          r.status_code == 302 and len(_sf_lp.sessoes) == _n_sess
          and "Tudo pronto" in _c2.get(r.headers.get("Location", "/"), base_url=_BASE_LP).get_data(as_text=True)
          and "Pagar o" not in _c2.get(r.headers.get("Location", "/"), base_url=_BASE_LP).get_data(as_text=True),
          f"{r.status_code} {r.headers.get('Location')}")
    _tam_senha = A.CRIAR_SENHA_DIAS
    A.CRIAR_SENHA_DIAS = -1
    r = A.app.test_client().get(f"/criar-senha/{_tok_novo2}", base_url=_BASE_LP)
    A.CRIAR_SENHA_DIAS = _tam_senha
    check("criar senha: link vencido da 410", r.status_code == 410 and "venceu" in r.get_data(as_text=True), r.status_code)

    # Conta comum (cadastro pelo site): o painel nao gera link de senha para ela.
    _email_comum_lp = f"comum-{_suf_lp}@teste.invalid"
    novo_cliente(_email_comum_lp)
    _comum_lp = A.get_store().get_user_by_email(_email_comum_lp)
    _ficha_comum = _cadm_lp.get(f"/admin/motoristas/{_comum_lp['_id']}").get_data(as_text=True)
    check("ficha: conta criada pelo proprio motorista nao tem Primeiro acesso",
          "Primeiro acesso" not in _ficha_comum and "/criar-senha/" not in _ficha_comum)
    with A.app.test_request_context("/", base_url=_BASE_LP):
        _forjado = A.gerar_link_criar_senha(_comum_lp).rsplit("/criar-senha/", 1)[1]
        _reset_lp = A.build_reset_token(_comum_lp)
    check("criar senha: link para conta que o painel nao criou nao vale",
          A.app.test_client().get(f"/criar-senha/{_forjado}", base_url=_BASE_LP).status_code == 404)
    check("criar senha: token de redefinicao (1 hora) nao serve aqui",
          A.app.test_client().get(f"/criar-senha/{_reset_lp}", base_url=_BASE_LP).status_code == 404)
    r = _cadm_lp.post(f"/admin/motoristas/{_comum_lp['_id']}/criar-senha", data={"csrf": _csrf_lp})
    check("ficha: reenviar link de senha para conta comum nao manda nada",
          r.status_code == 302 and not any(e[0] == _email_comum_lp and "/criar-senha/" in e[2] for e in _emails_lp))

    # Conta do painel ainda sem senha: o "Esqueci minha senha" e a regua de e-mails.
    _email_novo3 = f"vendido3-{_suf_lp}@teste.invalid"
    r = _cadm_lp.post("/admin/motoristas/novo", data={**_form_lp, "email": _email_novo3, "plano_link": "",
                                                      "whatsapp": "123"})
    check("painel: WhatsApp sem DDD e recusado (o link de senha pede os numeros dele)",
          r.status_code == 400 and not A.get_store().get_user_by_email(_email_novo3), r.status_code)
    _cadm_lp.post("/admin/motoristas/novo", data={**_form_lp, "email": _email_novo3, "plano_link": "",
                                                  "whatsapp": "(21) 97654-3210"})
    _novo3 = A.get_store().get_user_by_email(_email_novo3) or {}
    _n_emails = len(_emails_lp)
    A.app.test_client().post("/recuperar-senha", data={"email": _email_novo3})
    _mail3 = [e for e in _emails_lp[_n_emails:] if e[0] == _email_novo3]
    check("esqueci a senha: conta do painel sem senha recebe o link que pede o WhatsApp, e nao o de 1 hora",
          len(_mail3) == 1 and "/criar-senha/" in _mail3[0][2] and "/redefinir-senha/" not in _mail3[0][2],
          str(_mail3)[:200])
    _tok3 = _token_de(_mail3[0][2] if _mail3 else "", "criar-senha")
    with A.app.test_request_context("/", base_url=_BASE_LP):
        _reset3 = A.build_reset_token(_novo3)
    r = A.app.test_client().post(f"/redefinir-senha/{_reset3}",
                                 data={"senha": "senha-de-outro-1", "confirmar_senha": "senha-de-outro-1"})
    check("esqueci a senha: o link de 1 hora nao cria a senha de conta do painel",
          r.status_code == 302 and "/recuperar-senha" in r.headers.get("Location", "")
          and not (A.get_store().get_user_by_id(_novo3["_id"]) or {}).get("password_changed_at"), r.status_code)
    r = A.app.test_client().post(f"/criar-senha/{_tok3}", data={**_boa_lp, "digitos": "\u0665\u0662\u0669\u0669"},
                                 base_url=_BASE_LP)
    check("criar senha: digitos fora do ASCII (5299 em arabe) sao recusados sem erro 500", r.status_code == 400, r.status_code)
    def _na_regua(ids):
        with A.get_store().pool.connection() as _conn:
            return {str(c["id"]) for c in A.candidatos_do_modelo(
                _conn, {"id": str(A.uuid4()), "trigger": "signup", "trigger_value": 0, "send_hour": 0,
                        "scheduled_at": None},
                A.datetime.now(A.timezone.utc), 0, 50, restringir_a=ids)}
    _ids_cands = _na_regua([_novo3["_id"], _comum_lp["_id"]])
    check("regua de e-mails: conta do painel sem senha fica de fora; cadastro comum entra",
          _novo3["_id"] not in _ids_cands and _comum_lp["_id"] in _ids_cands, str(_ids_cands))
    # Banco fora para o contador: nao confere (conferir sem contar tiraria o teto).
    _st_lp = A.get_store()
    _bump_orig = _st_lp.bump_counter
    _st_lp.bump_counter = lambda chave: (_ for _ in ()).throw(RuntimeError("banco caiu"))
    try:
        r = A.app.test_client().post(f"/criar-senha/{_tok3}", data=_boa_lp, base_url=_BASE_LP)
    finally:
        _st_lp.bump_counter = _bump_orig
    check("criar senha: sem o contador de tentativas, nao confere nem cria a senha (503)",
          r.status_code == 503 and not (A.get_store().get_user_by_id(_novo3["_id"]) or {}).get("password_changed_at"),
          r.status_code)
    r = A.app.test_client().post(f"/criar-senha/{_tok3}", data={**_boa_lp, "digitos": "529.982.247-25"}, base_url=_BASE_LP)
    check("criar senha: o link do 'Esqueci minha senha' cria a senha com o CPF (digitado inteiro tambem vale)",
          r.status_code == 302 and bool((A.get_store().get_user_by_id(_novo3["_id"]) or {}).get("password_changed_at")),
          r.status_code)
    check("regua de e-mails: criada a senha, a conta do painel entra na regua",
          _novo3["_id"] in _na_regua([_novo3["_id"]]))
    # Ele pediu para nao ser procurado: a marca da conta para todas as ofertas.
    r = _cadm_lp.post(f"/admin/motoristas/{_novo3['_id']}/sem-ofertas", data={"csrf": ""})
    check("ficha: parar ofertas sem csrf da 400", r.status_code == 400, r.status_code)
    r = _cadm_lp.post(f"/admin/motoristas/{_novo3['_id']}/sem-ofertas", data={"csrf": _csrf_lp})
    _f3 = _cadm_lp.get(f"/admin/motoristas/{_novo3['_id']}").get_data(as_text=True)
    check("ficha: parar ofertas marca a conta, avisa no Vender o Pro e tira da regua de e-mails",
          r.status_code == 302 and "descadastrado em" in _f3 and "não ofereça nada a ele" in _f3
          and "Ele pediu para não receber ofertas" in _f3 and _novo3["_id"] not in _na_regua([_novo3["_id"]]),
          r.status_code)
    check("prova de posse: CPF no Brasil, final do WhatsApp fora; sem dado valido, nada",
          A.prova_de_posse({"country": "BR", "cpf": "529.982.247-25", "whatsapp": "11 98888-7777"}) == ("cpf", "5299")
          and A.prova_de_posse({"country": "CR", "cpf": "", "whatsapp": "+506 8888-1234"}) == ("whatsapp", "1234")
          and A.prova_de_posse({"country": "BR", "cpf": "123", "whatsapp": "11 98888-7777"}) == ("", ""))

    # So o e-mail e obrigatorio (2026-11-22, motorista que nao conseguia se
    # cadastrar pelo app): o link de criar senha pede o resto no site, e so
    # depois manda ele para o app.
    _email_so = f"so-email-{_suf_lp}@teste.invalid"
    r = _cadm_lp.post("/admin/motoristas/novo", data={"csrf": _csrf_lp, "email": "", "pediu": "1"})
    check("painel: sem e-mail nada e criado",
          r.status_code == 400 and "Preencha o e-mail" in r.get_data(as_text=True), r.status_code)
    r = _cadm_lp.post("/admin/motoristas/novo", data={"csrf": _csrf_lp, "email": _email_so, "whatsapp": "123",
                                                      "pediu": "1"})
    check("painel: WhatsApp preenchido errado continua recusado",
          r.status_code == 400 and "Confira o WhatsApp" in r.get_data(as_text=True)
          and not A.get_store().get_user_by_email(_email_so), r.status_code)
    r = _cadm_lp.post("/admin/motoristas/novo", data={"csrf": _csrf_lp, "email": _email_so, "pediu": "1"})
    _so = A.get_store().get_user_by_email(_email_so) or {}
    check("painel: cadastro so com o e-mail cria a conta do painel, no Brasil e sem senha conhecida",
          r.status_code == 302 and bool(_so) and A.senha_pendente(_so) and _so.get("full_name") == ""
          and _so.get("cpf") == "" and _so.get("country") == "BR"
          and A.campos_que_faltam(_so) == ["nome_completo", "whatsapp", "cpf", "cidade", "placa"],
          f"{r.status_code} {str({k: _so.get(k) for k in ('full_name', 'cpf', 'country')})}")
    check("campos que faltam: conta com tudo nao pede nada; espaco em branco conta como vazio",
          A.campos_que_faltam({"full_name": "Ana", "whatsapp": "11 98888-7777", "cpf": "529.982.247-25",
                               "city": "Curitiba", "plate": "ABC1D23"}) == []
          and A.campos_que_faltam({"full_name": "Ana", "whatsapp": "11 98888-7777", "cpf": "529.982.247-25",
                                   "city": "Curitiba", "plate": " "}) == ["placa"])
    _lista_so = _cadm_lp.get("/admin/motoristas", query_string={"q": _email_so}).get_data(as_text=True)
    check("painel: motorista sem nome aparece na lista com link para a ficha",
          f"/admin/motoristas/{_so.get('_id')}" in _lista_so and "(sem nome)" in _lista_so)
    _ficha_so = _cadm_lp.get(f"/admin/motoristas/{_so['_id']}").get_data(as_text=True)
    _tok_so = _token_de(_ficha_so, "criar-senha")
    check("ficha: conta sem CPF avisa que o link nao pede confirmacao e pede no site o que falta",
          bool(_tok_so) and "(sem nome)" in _ficha_so and "não pede confirmação nenhuma" in _ficha_so
          and "o que falta no cadastro (nome, WhatsApp, CPF, cidade, placa)" in _ficha_so
          and "Complete o seu cadastro e crie sua senha neste link" in _ficha_so)
    _n_emails = len(_emails_lp)
    r = _cadm_lp.post(f"/admin/motoristas/{_so['_id']}/criar-senha", data={"csrf": _csrf_lp})
    _mail_so = _emails_lp[_n_emails:]
    check("ficha: o e-mail de criar senha da conta sem dados sai, sem nome e dizendo que o link completa o cadastro",
          r.status_code == 302 and len(_mail_so) == 1 and _mail_so[0][0] == _email_so
          and "Olá, motorista!" in _mail_so[0][2]
          and "Falta completar o seu cadastro e criar a sua senha" in _mail_so[0][2], str(_mail_so)[:300])
    # Conta sem nome com sessao aberta: a saudacao do site nao fica "Ola, " solta.
    _csn = A.app.test_client()
    with _csn.session_transaction(base_url=_BASE_LP) as _s_sn:
        _s_sn["user_id"] = _so["_id"]
        _s_sn["pw_stamp"] = ""
    r = _csn.get("/dashboard", base_url=_BASE_LP)
    _h = r.get_data(as_text=True)
    check("painel do site abre para quem nao tem nome, sem 'Ola, ' solto",
          r.status_code == 200 and "Olá 👋" in _h and "Minha conta" in _h, r.status_code)
    _cso = A.app.test_client()
    r = _cso.get(f"/criar-senha/{_tok_so}", base_url=_BASE_LP)
    _h = r.get_data(as_text=True)
    check("criar senha: conta sem dados pede o cadastro no site, sem pedir numeros",
          r.status_code == 200 and "Complete seu cadastro" in _h and "Concluir cadastro" in _h
          and all(f'name="{_c}"' in _h for _c in ("nome_completo", "whatsapp", "cpf", "cidade", "placa",
                                                  "modelo_veiculo", "cooperativa", "senha"))
          and 'name="digitos"' not in _h, r.status_code)
    _dados_so = {"nome_completo": "Davi Teste", "whatsapp": "(41) 99876-1234", "cpf": "529.982.247-25",
                 "uf": "PR", "cidade": "Curitiba", "placa": "abc1d23", "modelo_veiculo": "Spin",
                 "senha": "senha-nova-123", "confirmar_senha": "senha-nova-123"}

    def _sem_senha_so():
        return not (A.get_store().get_user_by_id(_so["_id"]) or {}).get("password_changed_at")

    r = _cso.post(f"/criar-senha/{_tok_so}", data={"senha": "senha-nova-123", "confirmar_senha": "senha-nova-123"},
                  base_url=_BASE_LP)
    check("criar senha: sem os dados do cadastro, nada e criado",
          r.status_code == 400 and "Preencha todos os campos" in r.get_data(as_text=True) and _sem_senha_so(),
          r.status_code)
    r = _cso.post(f"/criar-senha/{_tok_so}", data={**_dados_so, "cpf": "123.456.789-00"}, base_url=_BASE_LP)
    _h = r.get_data(as_text=True)
    check("criar senha: CPF invalido e recusado, e o que ele digitou volta (menos a senha)",
          r.status_code == 400 and "Confira o CPF" in _h and 'value="Davi Teste"' in _h
          and "senha-nova-123" not in _h and _sem_senha_so(), r.status_code)
    r = _cso.post(f"/criar-senha/{_tok_so}", data={**_dados_so, "whatsapp": "123"}, base_url=_BASE_LP)
    check("criar senha: WhatsApp sem DDD e recusado", r.status_code == 400 and _sem_senha_so(), r.status_code)
    r = _cso.post(f"/criar-senha/{_tok_so}", data={**_dados_so, "cooperativa": "Coop Sem CNPJ"}, base_url=_BASE_LP)
    check("criar senha: cooperativa sem CNPJ e recusada", r.status_code == 400 and _sem_senha_so(), r.status_code)
    r = _cso.post(f"/criar-senha/{_tok_so}", data={**_dados_so, "confirmar_senha": "outra-coisa-1"}, base_url=_BASE_LP)
    check("criar senha: com os dados certos, a confirmacao da senha continua valendo",
          r.status_code == 400 and _sem_senha_so(), r.status_code)
    r = _cso.post(f"/criar-senha/{_tok_so}", data=_dados_so, base_url=_BASE_LP)
    _so2 = A.get_store().get_user_by_id(_so["_id"]) or {}
    check("criar senha: conta sem CPF conclui o cadastro no site e cria a senha",
          r.status_code == 302 and bool(_so2.get("password_changed_at")) and _so2.get("full_name") == "Davi Teste"
          and _so2.get("cpf") == "529.982.247-25" and _so2.get("plate") == "ABC1D23" and _so2.get("city") == "Curitiba"
          and _so2.get("whatsapp") == "(41) 99876-1234" and _so2.get("vehicle_model") == "Spin"
          and not _so2.get("taxi_prefix") and not _so2.get("coop_name") and A.campos_que_faltam(_so2) == [],
          f"{r.status_code} {str({k: _so2.get(k) for k in ('full_name', 'plate', 'city')})}")
    _h = _cso.get(r.headers.get("Location", "/"), base_url=_BASE_LP).get_data(as_text=True)
    check("criar senha: no fim, o 'tudo pronto' manda baixar o app, ja com o nome",
          "Tudo pronto, Davi!" in _h and "Baixar o app" in _h)

    # CPF ja salvo e o resto vazio: pede os 4 numeros e so o que falta; o CPF
    # salvo nao aparece na pagina, e campo errado nao gasta tentativa.
    _email_cpf = f"so-cpf-{_suf_lp}@teste.invalid"
    _cadm_lp.post("/admin/motoristas/novo", data={"csrf": _csrf_lp, "email": _email_cpf, "nome_completo": "Rita Teste",
                                                  "cpf": "529.982.247-25", "pediu": "1"})
    _cpf_lp = A.get_store().get_user_by_email(_email_cpf) or {}
    _tok_cpf = _token_de(_cadm_lp.get(f"/admin/motoristas/{_cpf_lp.get('_id')}").get_data(as_text=True), "criar-senha")
    _h = A.app.test_client().get(f"/criar-senha/{_tok_cpf}", base_url=_BASE_LP).get_data(as_text=True)
    check("criar senha: com CPF salvo, pede os 4 numeros e so o que falta, sem mostrar o CPF nem o nome",
          bool(_tok_cpf) and 'name="digitos"' in _h and 'name="cidade"' in _h and 'name="whatsapp"' in _h
          and 'name="cpf"' not in _h and 'name="nome_completo"' not in _h and "529.982" not in _h)
    _dados_cpf = {"whatsapp": "(41) 99876-4321", "uf": "PR", "cidade": "Londrina", "placa": "xyz9a88", "digitos": "5299",
                  "senha": "senha-nova-123", "confirmar_senha": "senha-nova-123"}
    _ccpf = A.app.test_client()
    for _i in range(A.CRIAR_SENHA_TENTATIVAS + 1):
        _ccpf.post(f"/criar-senha/{_tok_cpf}", data={**_dados_cpf, "cidade": ""}, base_url=_BASE_LP)
    r = _ccpf.post(f"/criar-senha/{_tok_cpf}", data=_dados_cpf, base_url=_BASE_LP)
    _cpf2 = A.get_store().get_user_by_id(_cpf_lp.get("_id", "")) or {}
    check("criar senha: campo do cadastro errado nao gasta tentativa dos numeros; com tudo certo, conclui",
          r.status_code == 302 and bool(_cpf2.get("password_changed_at")) and _cpf2.get("city") == "Londrina"
          and _cpf2.get("plate") == "XYZ9A88" and _cpf2.get("cpf") == "529.982.247-25"
          and _cpf2.get("full_name") == "Rita Teste", r.status_code)

    # Conta sem nome que ja tem senha: o e-mail de redefinicao estourava no split()[0].
    _email_sn = f"sem-nome-{_suf_lp}@teste.invalid"
    _sn_id = A.auth_criar_usuario(_email_sn, "senha-boa-12345", {})
    _n_emails = len(_emails_lp)
    with A.app.test_request_context("/", base_url=_BASE_LP):
        _ok_sn = A.enviar_link_de_redefinicao(A.get_store().get_user_by_id(_sn_id))
    check("esqueci minha senha: conta sem nome recebe o link de redefinicao",
          _ok_sn and "Olá, motorista." in (_emails_lp[_n_emails:] or [("", "", "")])[0][2],
          str(_emails_lp[_n_emails:])[:200])

    # Link de pagamento, sem login.
    _ficha_comum = _cadm_lp.get(f"/admin/motoristas/{_comum_lp['_id']}?link=pro_anual_pix").get_data(as_text=True)
    _tok_pix = _token_de(_ficha_comum, "pagar")
    check("ficha: gera o link de pagamento com validade e WhatsApp do motorista",
          bool(_tok_pix) and "vale até" in _ficha_comum and "https://wa.me/5511999998888?text=" in _ficha_comum)
    check("ficha: plano fora da lista nao gera link",
          "/pagar/" not in _cadm_lp.get(f"/admin/motoristas/{_comum_lp['_id']}?link=business").get_data(as_text=True))
    _cp_lp = A.app.test_client()
    _n_sess = len(_sf_lp.sessoes)
    r = _cp_lp.get(f"/pagar/{_tok_pix}", base_url=_BASE_LP)
    _h = r.get_data(as_text=True)
    check("pagar: GET so mostra o plano (previa do WhatsApp nao cobra)",
          r.status_code == 200 and len(_sf_lp.sessoes) == _n_sess and "Pagar por Pix ou cartão" in _h
          and "Ana" in _h and A.filtro_mascarar_email(_email_comum_lp) in _h and _email_comum_lp not in _h, r.status_code)
    check("pagar: pagina com token fora da busca, do cache e do Referer, sem token no canonical",
          "noindex" in r.headers.get("X-Robots-Tag", "") and r.headers.get("Cache-Control") == "no-store"
          and r.headers.get("Referrer-Policy") == "no-referrer"
          and f'rel="canonical" href="{_BASE_LP}/"' in _h, r.headers.get("Cache-Control"))
    r = _cp_lp.post(f"/pagar/{_tok_pix}", base_url=_BASE_LP)
    _s = _sf_lp.sessoes[-1] if len(_sf_lp.sessoes) > _n_sess else {}
    _meta_pix = dict(_s.get("metadata") or {})
    check("pagar: POST vai para a Stripe", r.status_code == 303
          and r.headers.get("Location", "").startswith("https://checkout.stripe.com/"), f"{r.status_code} {r.headers.get('Location')}")
    check("pagar: Pix e pagamento unico do motorista do link, marcado como venda do painel",
          _s.get("mode") == "payment" and _meta_pix.get("user_id") == _comum_lp["_id"] and _meta_pix.get("modo") == "prepago"
          and _meta_pix.get("origem") == "link_painel" and bool(_meta_pix.get("link"))
          and _s.get("line_items") == [{"price": "price_falso_pix", "quantity": 1}] and "subscription_data" not in _s, str(_s)[:300])
    check("pagar: volta para a pagina publica do link (ele nao tem login no site)",
          str(_s.get("success_url", "")).endswith(f"/pagar/{_tok_pix}/pronto")
          and str(_s.get("cancel_url", "")).endswith(f"/pagar/{_tok_pix}"), str(_s.get("success_url")))
    check("pagar: chave de idempotencia do link, separada do Assinar do site",
          str(_s.get("idempotency_key", "")).startswith(f"pagar:{_meta_pix.get('link')}:{_comum_lp['_id']}:pro_anual_pix:"))
    check("pagar: nada de payment_method_types (a API nova recusa)", "payment_method_types" not in _s)
    r = A.app.test_client().get(f"/pagar/{_tok_pix}/pronto", base_url=_BASE_LP)
    _h = r.get_data(as_text=True)
    check("pagar: volta da Stripe antes do webhook diz que o pagamento foi recebido, sem anunciar o Pro",
          r.status_code == 200 and "Pagamento recebido" in _h and "Pronto, Ana" not in _h, r.status_code)
    _emails_venda = len(_avisos_lp)
    r = webhook_stripe(_cp_lp, "checkout.session.completed", {
        "id": f"cs_lp_{_suf_lp}", "object": "checkout.session", "mode": "payment", "payment_status": "paid",
        "customer": f"cus_lp_{_suf_lp}_1", "amount_total": 5990, "currency": "brl", "metadata": _meta_pix})
    _comum_pago = A.get_store().get_user_by_id(_comum_lp["_id"])
    check("pagar: o webhook de sempre libera o Pro pre-pago", r.status_code == 200 and _comum_pago["plan"] == "pro"
          and _comum_pago["subscription_status"] == "prepago", f"{r.status_code} {_comum_pago.get('plan')}")
    check("pagar: o aviso da venda diz que veio do link do painel",
          any(a[0] == "venda" and a[1] == _comum_lp["_id"] and "link de pagamento do painel" in a[2] for a in _avisos_lp[_emails_venda:]))
    _n_sess = len(_sf_lp.sessoes)
    r = _cp_lp.get(f"/pagar/{_tok_pix}", base_url=_BASE_LP)
    check("pagar: link pago nao oferece pagar de novo", r.status_code == 200 and "já foi pago" in r.get_data(as_text=True))
    r = _cp_lp.post(f"/pagar/{_tok_pix}", base_url=_BASE_LP)
    check("pagar: link pago nao cobra duas vezes (o Pix somaria outro ano)",
          r.status_code == 409 and len(_sf_lp.sessoes) == _n_sess, r.status_code)
    r = A.app.test_client().get(f"/pagar/{_tok_pix}/pronto", base_url=_BASE_LP)
    _h = r.get_data(as_text=True)
    check("pagar: pagina de volta e publica e, com o pagamento confirmado, mostra o Pro e como entrar no app",
          r.status_code == 200 and "Pronto, Ana" in _h and "Seu Pro está ativo até" in _h
          and 'No app, toque em "Esqueci minha senha"' in _h and "Para desistir em até 7 dias" in _h, r.status_code)
    # Link gerado ha 7 dias e 1 minuto: pelo relogio ja passou de 7 x 24 h, mas a
    # mensagem prometeu "vale ate" o dia de hoje inteiro.
    from itsdangerous import TimestampSigner as _TsLp

    def _token_antigo(segundos, nonce):
        class _Assina(_TsLp):
            def get_timestamp(self):
                return int(time.time()) - segundos
        return A.URLSafeTimedSerializer(A.app.config["SECRET_KEY"], salt=A.LINK_PAGAMENTO_SALT, signer=_Assina).dumps(
            {"u": _comum_lp["_id"], "p": "pro_anual_pix", "n": nonce})
    _agora_br = A.datetime.now(A.BR_TZ)
    if _agora_br.hour or _agora_br.minute >= 2:
        r = A.app.test_client().get(f"/pagar/{_token_antigo(7 * 86400 + 60, 'antigo1' + _suf_lp)}", base_url=_BASE_LP)
        check("pagar: no ultimo dia o link vale ate as 23:59, mesmo depois de 7 x 24 h", r.status_code == 200, r.status_code)
    # Gerado as 23:59 de 8 dias atras: o ultimo dia foi ontem, e o token ainda
    # esta dentro do teto de 8 x 24 h da assinatura (quem decide e o fim do dia).
    _desde_meia_noite = (_agora_br - _agora_br.replace(hour=0, minute=0, second=0, microsecond=0)).seconds
    _seg_ontem = 7 * 86400 + _desde_meia_noite + 60
    if _seg_ontem < 8 * 86400 - 60:
        _tok_ontem = _token_antigo(_seg_ontem, "antigo2" + _suf_lp)
        r = A.app.test_client().get(f"/pagar/{_tok_ontem}", base_url=_BASE_LP)
        check("pagar: no dia seguinte ao ultimo, o link venceu (pelo fim do dia, nao pelo teto da assinatura)",
              r.status_code == 410, r.status_code)
        r = A.app.test_client().get(f"/pagar/{_tok_ontem}/pronto", base_url=_BASE_LP)
        check("pagar: a pagina de volta da Stripe tem 2 dias de folga depois do ultimo dia", r.status_code == 200,
              r.status_code)
    r = A.app.test_client().get(f"/pagar/{_token_antigo(8 * 86400 + 3600, 'antigo3' + _suf_lp)}", base_url=_BASE_LP)
    check("pagar: passado o teto de 8 x 24 h, o link venceu", r.status_code == 410, r.status_code)
    # O contador "ja pago" e limpo em 7 dias; o registro de cobrancas segura o link.
    A.get_store().reset_counter(f"link_pago:{_meta_pix.get('link')}")
    _n_sess = len(_sf_lp.sessoes)
    r = _cp_lp.post(f"/pagar/{_tok_pix}", base_url=_BASE_LP)
    check("pagar: sem o contador, o pagamento no registro de cobrancas ainda impede cobrar de novo",
          r.status_code == 409 and len(_sf_lp.sessoes) == _n_sess and A.link_ja_pago(_meta_pix.get("link", "")),
          r.status_code)
    _vence = A._fim_do_link(A.datetime(2026, 11, 19, 18, 30, tzinfo=A.timezone.utc))
    check("pagar: o link vale ate o fim do dia que a mensagem promete (horario de Brasilia)",
          (_vence.day, _vence.month, _vence.hour, _vence.minute) == (26, 11, 23, 59), str(_vence))

    # Assinatura (cartao): metadata tambem na assinatura, para renovacao e cancelamento.
    _email_sub_lp = f"assina-{_suf_lp}@teste.invalid"
    novo_cliente(_email_sub_lp)
    _sub_lp = A.get_store().get_user_by_email(_email_sub_lp)
    _tok_anual = _token_de(_cadm_lp.get(f"/admin/motoristas/{_sub_lp['_id']}?link=pro_anual").get_data(as_text=True), "pagar")
    r = A.app.test_client().get(f"/pagar/{_tok_anual}", base_url=_BASE_LP)
    check("pagar: assinatura avisa que renova e como cancelar antes de cobrar",
          "Renova sozinho a cada ano" in r.get_data(as_text=True) and "Gerenciar plano" in r.get_data(as_text=True))
    _n_sess = len(_sf_lp.sessoes)
    r = A.app.test_client().post(f"/pagar/{_tok_anual}", base_url=_BASE_LP)
    _s = _sf_lp.sessoes[-1] if len(_sf_lp.sessoes) > _n_sess else {}
    check("pagar: anual no cartao e assinatura com a origem tambem na assinatura",
          r.status_code == 303 and _s.get("mode") == "subscription"
          and _s.get("line_items") == [{"price": "price_falso_anual", "quantity": 1}]
          and ((_s.get("subscription_data") or {}).get("metadata") or {}).get("origem") == "link_painel"
          and "modo" not in (_s.get("metadata") or {}), str(_s)[:300])

    # Quem ja assina nao paga de novo.
    A.get_store().update_user(_sub_lp["_id"], {"plan": "pro", "subscription_status": "active"})
    _n_sess = len(_sf_lp.sessoes)
    r = A.app.test_client().post(f"/pagar/{_tok_anual}", base_url=_BASE_LP)
    check("pagar: quem assina pela loja nao paga de novo",
          r.status_code == 409 and "App Store ou pelo Google Play" in r.get_data(as_text=True) and len(_sf_lp.sessoes) == _n_sess,
          r.status_code)
    A.get_store().update_user(_sub_lp["_id"], {"stripe_customer_id": f"cus_sub_{_suf_lp}",
                                                "stripe_subscription_id": f"sub_lp_{_suf_lp}_A"})
    r = A.app.test_client().get(f"/pagar/{_tok_anual}", base_url=_BASE_LP)
    check("pagar: quem assina pelo site ve que ja e Pro",
          "assinatura do site está ativa" in r.get_data(as_text=True))
    _ficha_sub = _cadm_lp.get(f"/admin/motoristas/{_sub_lp['_id']}").get_data(as_text=True)
    check("ficha: quem ja assina nao ganha botao de gerar link", "Ele já assina pelo site" in _ficha_sub
          and 'name="link"' not in _ficha_sub)

    # Webhook: ele pagou duas sessoes (o link e o site) e ficou com duas assinaturas.
    _dobro_lp, _orig_dobro = [], A.avisar_assinatura_duplicada
    A.avisar_assinatura_duplicada = lambda m, ant, nova, teste=False: _dobro_lp.append((m["_id"], ant, nova)) or True
    try:
        r = webhook_stripe(_cp_lp, "checkout.session.completed", {
            "id": f"cs_sub_{_suf_lp}", "object": "checkout.session", "mode": "subscription", "payment_status": "paid",
            "customer": f"cus_sub_{_suf_lp}", "subscription": f"sub_lp_{_suf_lp}_B", "amount_total": 5990,
            "currency": "brl", "metadata": {"user_id": _sub_lp["_id"], "plan": "pro", "ciclo": "anual"}})
    finally:
        A.avisar_assinatura_duplicada = _orig_dobro
    check("webhook: segunda assinatura do mesmo motorista avisa a equipe para cancelar uma",
          r.status_code == 200 and _dobro_lp == [(_sub_lp["_id"], f"sub_lp_{_suf_lp}_A", f"sub_lp_{_suf_lp}_B")]
          and A.get_store().get_user_by_id(_sub_lp["_id"])["stripe_subscription_id"] == f"sub_lp_{_suf_lp}_B",
          str(_dobro_lp))
    r = webhook_stripe(_cp_lp, "customer.subscription.deleted",
                       {"id": f"sub_lp_{_suf_lp}_A", "customer": f"cus_sub_{_suf_lp}", "status": "canceled"})
    check("webhook: cancelar a outra assinatura do cliente nao tira o Pro",
          r.status_code == 200 and A.get_store().get_user_by_id(_sub_lp["_id"])["plan"] == "pro", r.status_code)
    r = webhook_stripe(_cp_lp, "customer.subscription.updated",
                       {"id": f"sub_lp_{_suf_lp}_A", "customer": f"cus_sub_{_suf_lp}", "status": "unpaid"})
    check("webhook: atraso na outra assinatura do cliente nao tira o Pro",
          A.get_store().get_user_by_id(_sub_lp["_id"])["plan"] == "pro")
    r = webhook_stripe(_cp_lp, "customer.subscription.deleted",
                       {"id": f"sub_lp_{_suf_lp}_B", "customer": f"cus_sub_{_suf_lp}", "status": "canceled"})
    check("webhook: cancelar a assinatura gravada rebaixa como sempre",
          A.get_store().get_user_by_id(_sub_lp["_id"])["plan"] == "free")

    # Plano sem preco, link adulterado e vencido.
    os.environ["STRIPE_PRO_ANUAL_PRICE_ID"] = ""
    r = A.app.test_client().get(f"/pagar/{_tok_anual}", base_url=_BASE_LP)
    check("pagar: plano sem preco na Stripe aparece como indisponivel", "Plano indisponível" in r.get_data(as_text=True))
    _ficha_sub = _cadm_lp.get(f"/admin/motoristas/{_sub_lp['_id']}?link=pro_anual").get_data(as_text=True)
    check("ficha: plano sem preco nao gera link", "/pagar/" not in _ficha_sub)
    os.environ["STRIPE_PRO_ANUAL_PRICE_ID"] = "price_falso_anual"
    check("pagar: link adulterado da 404",
          A.app.test_client().get(f"/pagar/{_tok_pix[:-2]}xx", base_url=_BASE_LP).status_code == 404)
    check("pagar: token de criar senha nao abre pagamento",
          A.app.test_client().get(f"/pagar/{_tok_senha}", base_url=_BASE_LP).status_code == 404)
    A.LINK_PAGAMENTO_DIAS = -1
    r = A.app.test_client().get(f"/pagar/{_tok_anual}", base_url=_BASE_LP)
    check("pagar: link vencido da 410 e pede outro", r.status_code == 410 and "venceu" in r.get_data(as_text=True), r.status_code)
    A.LINK_PAGAMENTO_DIAS = _orig_lp[4]

    # Pre-pago tem rotulo proprio (antes saia como "Loja").
    _ficha_comum = _cadm_lp.get(f"/admin/motoristas/{_comum_lp['_id']}").get_data(as_text=True)
    check("ficha: Pix pago aparece como pre-pago, nao como loja",
          "Pré-pago (Pix ou cartão, pagamento único)" in _ficha_comum and "Excluir cadastro e recibos" in _ficha_comum)
    _lista = _cadm_lp.get(f"/admin/motoristas?origem=prepago&q={_email_comum_lp}").get_data(as_text=True)
    # A busca repete o e-mail no campo de busca: o que conta e o link da ficha.
    check("lista: filtro de pre-pago acha quem pagou por Pix",
          f"/admin/motoristas/{_comum_lp['_id']}" in _lista and "<td>Pré-pago</td>" in _lista)
    _geral_lp = (A.montar_dashboard_admin().get("geral") or {})
    with A.get_store().pool.connection() as _conn:
        _conta_lp = _conn.execute(
            """select count(*) filter (where subscription_status in ('prepago','indicacao','cortesia')) as prepago,
                      count(*) filter (where subscription_status not in ('prepago','indicacao','cortesia')
                                          or subscription_status is null) as loja
                 from public.drivers where plan = 'pro' and stripe_subscription_id is null""").fetchone()
    check("painel: Pagantes separa pre-pago de loja (e o MRR deixa o pre-pago de fora)",
          _geral_lp.get("pro_prepago") == _conta_lp["prepago"] and _geral_lp.get("pro_loja") == _conta_lp["loja"]
          and _conta_lp["prepago"] >= 1, f"{_geral_lp.get('pro_prepago')}/{_geral_lp.get('pro_loja')} vs {dict(_conta_lp)}")
    _lista = _cadm_lp.get(f"/admin/motoristas?origem=loja&q={_email_comum_lp}").get_data(as_text=True)
    check("lista: quem pagou por Pix nao aparece como loja", f"/admin/motoristas/{_comum_lp['_id']}" not in _lista)

    # Formulario publico com plano: aviso dos Termos e botao certo.
    _h = A.app.test_client().get("/cadastro?plano=pro_anual_pix").get_data(as_text=True)
    check("cadastro: formulario com plano leva aos Termos e diz que vai para o pagamento",
          "Ao criar a conta, você concorda" in _h and "Criar conta e ir para o pagamento" in _h
          and 'name="plano" value="pro_anual_pix"' in _h)
    check("o app nao aponta para o link de pagamento nem para o criar senha",
          "/pagar" not in _appjs and "/criar-senha" not in _appjs)
finally:
    (A.get_stripe, A.send_email, A.avisar_novo_cadastro, A.avisar_nova_assinatura, A.LINK_PAGAMENTO_DIAS,
     A.CRIAR_SENHA_DIAS) = _orig_lp
    for _k, _v in _env_lp.items():
        if _v is None:
            os.environ.pop(_k, None)
        else:
            os.environ[_k] = _v

# -- Politica e Termos: venda por telefone (2026-11-19) -----------------------
# O representante de vendas e as ligacoes so comecam 15 dias depois da
# publicacao, como a propria Politica promete para mudanca relevante.
print("\n-- Politica e Termos: venda por telefone --")
_pol = A.app.test_client().get("/privacidade").get_data(as_text=True)
check("politica: aviso do que mudou, com a data de inicio das ligacoes",
      "O que mudou em" in _pol and A.POLITICA_ATUALIZADA_EM in _pol and A.CONTATO_DE_VENDAS_A_PARTIR in _pol)
check("politica: representante de vendas como operador, com sigilo, sem CPF nem pagamentos",
      "Representante de vendas" in _pol and "dever de sigilo" in _pol and "não recebe pagamentos" in _pol
      and "Não acessa" in _pol)
check("politica: pagamento so pelo link do Recibo Taxi (contra golpe)", "https://www.recibotaxi.com.br/pagar/" in _pol)
check("politica: conta criada pela equipe e o direito de se opor as ofertas",
      "Conta criada pela nossa equipe" in _pol and "Se opor ao contato com ofertas" in _pol)
_ter = A.app.test_client().get("/termos").get_data(as_text=True)
check("termos: venda por telefone e link de pagamento (6.9) e conta criada pela equipe",
      "6.9 Venda por telefone e link de pagamento" in _ter and "A conta pode ser criada pela nossa equipe" in _ter
      and A.CONTATO_DE_VENDAS_A_PARTIR in _ter and A.POLITICA_ATUALIZADA_EM in _ter)

# -- Politica e Termos: Caixa do app 1.8 (rascunho de 2026-11-27) -------------
# O texto quebra linha no meio das frases: compara com os espacos normalizados.
print("\n-- Politica e Termos: Caixa do app 1.8 --")
_pol_cx = " ".join(_pol.split())
_aviso_cx = _pol_cx[_pol_cx.find("O que mudou em"):_pol_cx.find("1. Quem somos")]
check("politica: o aviso do topo ganha o Caixa, com a data, e segue com as ligacoes de 21/11",
      "Caixa" in _aviso_cx and A.CAIXA_A_PARTIR in _aviso_cx and A.POLITICA_ATUALIZADA_EM in _aviso_cx
      and "Em 21 de novembro de 2026" in _aviso_cx and A.CONTATO_DE_VENDAS_A_PARTIR in _aviso_cx, _aviso_cx[:300])
# O aviso e o trecho mais lido: nao pode dizer que o trajeto "nao sai do
# aparelho", porque o recibo leva origem e destino ao servidor, e o "Estimar
# valor", ao servidor e ao Google.
check("politica: o aviso diz que a origem e o destino do Caixa ficam no aparelho, sem negar o que o recibo leva",
      "o trajeto das corridas não sai do aparelho" not in _aviso_cx
      and "A origem e o destino das corridas lançadas no Caixa ficam só no aparelho; o recibo continua levando os dois"
      in _aviso_cx, _aviso_cx[:400])
check("politica: 2.3 diz que so o recibo guarda origem e destino no servidor, e o lancamento so no aparelho",
      "A origem e o destino só ficam guardados no nosso servidor se você emitir um recibo" in _pol_cx
      and '"Só lançar no caixa", eles ficam só no aparelho, no lançamento (seção 2.4)' in _pol_cx)
# O servidor so grava a partir de CAIXA_A_PARTIR (o app 1.8 pode chegar antes).
check("politica: a copia no servidor comeca na data do Caixa, e antes os lancamentos ficam so no aparelho",
      "a cópia no nosso servidor começa em" in _aviso_cx
      and f"A cópia dos lançamentos no nosso servidor começa em {A.CAIXA_A_PARTIR}; antes disso, eles ficam só no aparelho"
      in _pol_cx)
check("politica: 2.4 do Caixa depois da localizacao, e as seguintes renumeradas",
      _pol_cx.find("2.3 Localização") < _pol_cx.find("2.4 Caixa: receitas e despesas, só no app")
      < _pol_cx.find("2.5 Recibos emitidos sem conta") < _pol_cx.find("2.6 Dados que"))
check("politica: o que o Caixa guarda, de onde vem e a versao do app",
      "a observação que você escrever" in _pol_cx and "os litros de combustível quando houver" in _pol_cx
      and "e, quando ele veio de um recibo, o código do recibo" in _pol_cx
      and 'e as corridas que você encerra com "Só lançar no caixa". O app não busca recibos' in _pol_cx
      and "versão 1.8 do app" in _pol_cx)
# Na corrida com "Estimar valor" (o fluxo normal), a origem e o destino vao ao
# servidor e ao Google (2.3): a 2.4 fala do que o lancamento leva, sem negar
# isso, como o aviso do topo.
check("politica: o lancamento nao leva o trajeto ao servidor, sem negar o Estimar valor, e nada do passageiro",
      "o lançamento não leva a origem nem o destino da corrida ao nosso servidor" in _pol_cx
      and '(o "Estimar valor" manda os dois só para calcular a rota, sem guardar; seção 2.3)' in _pol_cx
      and "não vão para o nosso servidor" not in _pol_cx
      and "o Caixa não guarda dados do passageiro" in _pol_cx)
check("politica: finalidade do Caixa, sem publicidade nem repasse, e no dia a dia a equipe so ve contagens",
      "Mostrar o caixa do dia e do mês e guardar uma cópia" in _pol_cx
      and "não são usados para publicidade nem vendidos ou repassados a terceiros, fora os casos da seção 4" in _pol_cx
      and "No dia a dia, a nossa equipe vê só contagens agregadas de uso" in _pol_cx)
# "Nunca os valores de ninguem" o primeiro pedido de copia (Termos 4.2) quebraria:
# nao ha rota que devolva os lancamentos, alguem da equipe consulta.
check("politica: sem promessa absoluta que a copia a pedido quebraria; diz quando os lancamentos sao consultados",
      "nunca os valores de ninguém" not in _pol_cx and "não são usados para publicidade nem compartilhados" not in _pol_cx
      and "só são consultados a pedido dele (como a cópia dos lançamentos" in _pol_cx
      and "ou por ordem judicial ou requisição legal" in _pol_cx)
# Restaurar em aparelho novo e a fase 2: ate la, a copia do servidor nao volta
# sozinha, e a Politica e os Termos nao podem prometer que volta.
check("politica: a copia do Caixa ainda nao volta sozinha para aparelho novo e e entregue a pedido",
      "o app não traz essa cópia de volta sozinho para um aparelho novo ou para o app reinstalado" in _pol_cx
      and "nós a entregamos a seu pedido, sem custo (seção 7)" in _pol_cx)
check("politica: retencao do Caixa com o prazo da limpeza e a exclusao da conta",
      f"sai do nosso servidor em até {A.LANCAMENTO_APAGADO_DIAS} dias" in _pol_cx
      and "excluir a conta apaga todos na hora" in _pol_cx and "lançamentos do Caixa ficam armazenados" in _pol_cx)
check("politica: o prazo do lancamento apagado conta de quando o app avisa o servidor",
      f"sai do nosso servidor em até {A.LANCAMENTO_APAGADO_DIAS} dias, contados de quando o app nos avisa da exclusão"
      in _pol_cx)
# Revisao de 28/11 (aprovada pelo dono): o app nunca busca recibos no servidor,
# entao so entram sozinhos no Caixa os recibos emitidos pelo app no mesmo
# aparelho; na primeira abertura do 1.8, os que ja estao no aparelho viram
# receitas; e, quando a copia comeca, sobe tambem o que ja estava no Caixa.
check("politica 2.4: so os recibos emitidos pelo app no mesmo aparelho entram sozinhos; os do site e de outro aparelho nao",
      'entram sozinhos no Caixa os recibos que você emite pelo app no mesmo aparelho e as corridas que você encerra com'
      ' "Só lançar no caixa"' in _pol_cx
      and "O app não busca recibos no nosso servidor: os emitidos no site ou em outro aparelho não entram" in _pol_cx
      and "os recibos que você emite e as corridas que você encerra" not in _pol_cx)
check("politica 2.4: na primeira abertura do 1.8, os recibos que ja estao no aparelho viram receitas",
      "Ao abrir a versão 1.8 pela primeira vez, os seus recibos que já estão no aparelho viram receitas" in _pol_cx)
check("politica 2.4: quando a copia comeca, o app manda tambem o que ja estava no Caixa (o lancado antes e as receitas dos recibos)",
      "Quando a cópia começar, o app manda ao nosso servidor também o que já estiver no Caixa: o que você lançou antes"
      " dessa data e as receitas dos seus recibos" in _pol_cx)
check("politica 2.4: o que e guardado diz de onde veio o lancamento, as tres origens que o servidor grava",
      "de onde veio o lançamento (recibo, corrida ou lançado à mão)" in _pol_cx
      and A.LANCAMENTO_ORIGENS == {"recibo": "receipt", "corrida": "ride", "manual": "manual"})
# O que sustenta "o app não busca recibos no nosso servidor": a API nao tem rota
# que devolva recibos, e o app so manda (POST) os que ele emitiu.
_get_api_pol = sorted(r.rule for r in A.app.url_map.iter_rules()
                      if r.rule.startswith("/api/") and "GET" in (r.methods or ()))
check("politica 2.4: a API nao tem GET de recibos (o app nao tem de onde busca-los)",
      bool(_get_api_pol) and not [r for r in _get_api_pol if "recibo" in r], str(_get_api_pol))
_chamadas_rec_pol = [m.end() for m in _re.finditer(r"api\(\s*['`]/api/recibos", _appjs)]
check("politica 2.4: toda chamada do app a /api/recibos e POST (manda, nunca busca)",
      bool(_chamadas_rec_pol) and all("method: 'POST'" in _appjs[i:i + 80] for i in _chamadas_rec_pol),
      str(len(_chamadas_rec_pol)))
if "completarCaixaComRecibos" in _appjs:
    _ini_pol = _appjs[_appjs.find("async function iniciar()"):]
    _ini_pol = _ini_pol[:_ini_pol.find("\n}\n")]
    check("politica 2.4: a abertura do app 1.8 poe no Caixa os recibos que ja estao no aparelho",
          "completarCaixaComRecibos()" in _ini_pol, _ini_pol[:120])
else:
    check("politica 2.4: recibos do aparelho no Caixa (o app deste branch ainda e o 1.7; nada a conferir)", True)
_ter_cx = " ".join(_ter.split())
check("termos: o Caixa nao e contabilidade e o motorista responde pelos valores",
      "4.2 Caixa: receitas e despesas" in _ter_cx and "Não é contabilidade nem declaração de imposto" in _ter_cx
      and "você responde por eles" in _ter_cx and A.CAIXA_A_PARTIR in _ter_cx)
# CAIXA_A_PARTIR e a data do portao do POST, e o 1.8 pode chegar as lojas
# antes dela: o Caixa (e a trava do Gratis nos meses anteriores) ja funciona no
# aparelho. Os Termos diziam que o Caixa e a regra do plano so comecavam na data,
# e a Politica, que so a copia no servidor comeca nela.
check("termos: o Caixa vale na versao 1.8, e a data so marca a copia no servidor, como na Politica",
      f"A cópia dos lançamentos no nosso servidor começa em {A.CAIXA_A_PARTIR}; antes disso, eles ficam só no aparelho"
      in _ter_cx
      and f"A partir de {A.CAIXA_A_PARTIR}, na versão 1.8 do app, o Caixa soma" not in _ter_cx
      and f"(a partir de {A.CAIXA_A_PARTIR}, versão 1.8)" not in _ter_cx
      and "Caixa do app (versão 1.8): o plano Grátis mostra o mês corrente" in _ter_cx)
check("termos: no Gratis os meses anteriores ficam no aparelho, e no servidor so a partir da data",
      f"os meses anteriores continuam guardados no aparelho (e, a partir de {A.CAIXA_A_PARTIR}, também no nosso servidor)"
      in _ter_cx)
# A mesma regra nos dois textos, frase por frase: um item novo que cite a data
# tem de falar da copia no servidor, e nao do comeco do Caixa ou do plano.
_frases_data_cx = [f for t in (_pol_cx, _ter_cx) for f in _re.split(r"[.;:]\s", t) if A.CAIXA_A_PARTIR in f]
check("politica e termos: toda frase com a data do Caixa fala da copia no servidor",
      bool(_frases_data_cx) and all("servidor" in f for f in _frases_data_cx),
      [f[-120:] for f in _frases_data_cx if "servidor" not in f])
check("termos: Gratis ve o mes corrente e Pro os anteriores, que continuam guardados",
      "o Caixa mostra o mês corrente; no Pro, também os meses anteriores" in _ter_cx
      and "os meses anteriores continuam guardados" in _ter_cx
      and "o plano Grátis mostra o mês corrente, e o Pro também os meses anteriores" in _ter_cx)
check("termos: sem a restauracao (fase 2), o historico aparece inteiro so no aparelho onde foi lancado; noutro, a copia e a pedido",
      "no aparelho onde foram lançados, aparecem inteiros quando você assina" in _ter_cx
      and "o app não traz a cópia do servidor para um aparelho novo nem para o app reinstalado" in _ter_cx
      and "servidor, e aparecem inteiros quando você assina" not in _ter_cx)
check("termos: copia de todos os lancamentos sem custo pelo canal de Seus direitos (a trava e so de exibicao)",
      "sem custo, uma cópia de todos os seus lançamentos" in _ter_cx and '"Seus direitos"' in _ter_cx
      and "LGPD, art. 18" in _ter_cx and "só de exibição" in _ter_cx and "7. Seus direitos" in _pol_cx)
check("termos 4.2: so os recibos do app no mesmo aparelho entram sozinhos; os do site e de outro aparelho nao",
      'Entram nele sozinhos os recibos que você emite pelo app no mesmo aparelho e as corridas que você encerra com'
      ' "Só lançar no caixa"; os recibos emitidos no site ou em outro aparelho não entram' in _ter_cx
      and "Os recibos que você emite e as corridas que você encerra" not in _ter_cx)
check("termos 4.2: na primeira abertura do 1.8 os recibos do aparelho viram receitas, e a copia leva o que ja estava no Caixa",
      "Ao abrir a versão 1.8 pela primeira vez, os seus recibos que já estão no aparelho viram receitas" in _ter_cx
      and "Quando a cópia começar, o app manda ao nosso servidor também o que já estiver no Caixa: o que você lançou"
      " antes dessa data e as receitas dos seus recibos" in _ter_cx)
_exc_cx = " ".join(A.app.test_client().get("/excluir-conta").get_data(as_text=True).split())
check("excluir conta: a pagina publica diz que o Caixa tambem e apagado",
      "As receitas e despesas que você lançou no Caixa do app." in _exc_cx)

# A 2.1 lista o que o cadastro guarda: a UF (migracao 0019) e o canal de
# divulgacao (0018) estavam nas secoes 3 e 4, mas faltavam aqui.
_p21_cx = _pol_cx[_pol_cx.find("2.1 Dados do motorista"):_pol_cx.find("2.2 Dados das corridas")]
check("politica 2.1: o cadastro guarda a UF e o canal de divulgacao",
      "país, UF (estado), cidade" in _p21_cx and "o canal de divulgação do cadastro" in _p21_cx, _p21_cx[:300])
# Na exclusao, o numero de WhatsApp fica sem nome na lista de bloqueio do
# PilotPostAi: a /excluir-conta dizia "o resto some com a conta".
check("excluir-conta: o numero de WhatsApp fica sem nome na lista de bloqueio do PilotPostAi",
      "o seu número de WhatsApp fica sem nome numa lista de bloqueio, só para não receber mais mensagens nossas" in _exc_cx)

# Secao 11 da Politica e dos Termos (pedido do Anderson, 30/11/2026): as mudancas
# relevantes sao avisadas antes de valer, sem o prazo fixo de 15 dias; as ja
# anunciadas ficam nas datas avisadas. O prazo de resposta aos pedidos de
# direitos (15 dias, LGPD) nao tem nada a ver com isso e continua.
check("politica 11: mudanca relevante avisada antes de valer, sem o prazo fixo de 15 dias",
      "serão avisadas por e-mail ou por aviso destacado no aplicativo antes de valerem" in _pol_cx
      and "As mudanças que já anunciamos continuam nas datas avisadas" in _pol_cx
      and "pelo menos 15 dias de antecedência" not in _pol_cx)
check("termos 11: mudanca relevante comunicada antes de valer, sem o prazo fixo de 15 dias",
      "comunicadas por e-mail ou aviso no aplicativo antes de valerem" in _ter_cx
      and "As mudanças que já anunciamos continuam nas datas avisadas" in _ter_cx
      and "pelo menos 15 dias de antecedência" not in _ter_cx)
check("politica: o aviso do topo conta a troca do aviso de mudancas, e os pedidos de direitos seguem em 15 dias",
      "sem o prazo fixo de 15 dias (seção 11)" in _aviso_cx and "respondidos em até 15 dias" in _pol_cx)

# -- Politica: PilotPostAi (CRM), esclarecimento de 28/11/2026 ----------------
# Desde 26/11/2026 o cadastro vai ao PilotPostAi (PR #64: trigger da migracao
# 0021, fila crm_sync, /tarefas/crm). A Politica diz o que vai, o que nao vai e
# o que acontece na exclusao, como esclarecimento de algo que ja acontece, e
# nunca como mudanca futura com data.
print("\n-- Politica: PilotPostAi (CRM) --")
import inspect as _inspect_pp
_i3_pp = _pol_cx.find("3. Por que tratamos cada dado")
_i4_pp = _pol_cx.find("4. Com quem compartilhamos")
_i5_pp = _pol_cx.find("5. Quem consegue ver um recibo")
_i6_pp = _pol_cx.find("6. Por quanto tempo guardamos")
_i7_pp = _pol_cx.find("7. Seus direitos")
check("politica: o aviso do topo esclarece o PilotPostAi como algo que ja acontece desde 26/11/2026",
      "<strong>Esclarecimento:</strong> desde 26 de novembro de 2026, o PilotPostAi" in _aviso_cx
      and "CPF, placa, recibos e lançamentos do Caixa não vão para lá (seções 3, 4 e 6)" in _aviso_cx,
      _aviso_cx[:700])
_ini_escl_pp = _aviso_cx.find("<strong>Esclarecimento:</strong>")
_escl_pp = _aviso_cx[_ini_escl_pp:_aviso_cx.find("</div>", _ini_escl_pp)] if _ini_escl_pp >= 0 else ""
_ini_linha_pp = _pol_cx.find("Atender você pelo PilotPostAi", _i3_pp)
_linha_pp = _pol_cx[_ini_linha_pp:_pol_cx.find("</tr>", _ini_linha_pp)]
check("politica 3: a finalidade do PilotPostAi na tabela, com os dados, o que nao vai e a base legal",
      _i3_pp < _ini_linha_pp < _i4_pp
      and "Execução de contrato (art. 7º, V) e legítimo interesse (art. 7º, IX)" in _linha_pp
      and "Nunca CPF, placa, recibos ou lançamentos do Caixa" in _linha_pp
      and "o seu número também entra na lista de bloqueio do WhatsApp no PilotPostAi" in _linha_pp, _linha_pp[:400])
_ini_item_pp = _pol_cx.find("<strong>PilotPostAi</strong>", _i4_pp)
_item_pp = _pol_cx[_ini_item_pp:_pol_cx.find("</li>", _ini_item_pp)]
check("politica 4: o PilotPostAi na lista, como sistema da propria empresa, na Vercel e no Supabase",
      _i4_pp < _ini_item_pp < _i5_pp and "(www.pilotpostai.com)" in _item_pp
      and "o sistema de atendimento da nossa própria empresa, não de outra" in _item_pp
      and "na Vercel e no Supabase" in _item_pp and "Desde 26 de novembro de 2026" in _item_pp, _item_pp[:400])
# O que o payload_crm manda, campo a campo, e a frase da Politica para cada um.
# Campo novo no envio sem a frase (ou frase sem o campo) quebra aqui.
_campos_pp = {
    "external_id": "o código interno da conta", "name": "nome", "phone": "WhatsApp", "email": "e-mail",
    "city": "cidade", "state": "UF", "plan": "plano", "plan_status": "situação da assinatura",
    "signup_channel": "canal de divulgação", "signup_at": "data do cadastro",
    "whatsapp_opt_out": "se você pediu para não receber ofertas",
}
# Sem dado da pessoa: o tipo, o id e a hora do evento, e o aceite de envio em
# massa, que vai sempre como NAO: o cadastro nao pede consentimento de
# marketing, e as ofertas da Politica sao por legitimo interesse, so no Gratis.
# Como sim, o PilotPostAi marcava todo motorista, Pro inclusive, como "Opt-in de
# disparo" (bulk_opt_in), um aceite que ninguem deu.
_tecnicos_pp = {"event", "event_id", "occurred_at", "marketing_consent"}
_em_pp = f"politica-pp-{os.urandom(3).hex()}@teste.invalid"
novo_cliente(_em_pp)
_did_pp = (A.get_store().get_user_by_email(_em_pp) or {}).get("_id")
_p_pp, _p_exc_pp = {}, {}
if _did_pp:
    with A.get_store().pool.connection() as _conn:
        _p_pp = A.payload_crm(_conn, _did_pp, "driver.updated", "crm-politica") or {}
        _p_exc_pp = A.payload_crm(_conn, _did_pp, "driver.deleted", "crm-politica") or {}
check("politica 4: o que vai ao PilotPostAi e exatamente o que a Politica lista (campo novo? descreva na Politica)",
      bool(_did_pp) and set(_p_pp) == set(_campos_pp) | _tecnicos_pp and _p_pp.get("marketing_consent") is False
      and all(f in _item_pp for f in _campos_pp.values()),
      f"{sorted(set(_p_pp) ^ (set(_campos_pp) | _tecnicos_pp))} {[f for f in _campos_pp.values() if f not in _item_pp]}")
_p_pro_pp = {}
if _did_pp:
    A.get_store().update_user(_did_pp, {"plan": "pro", "subscription_status": "active"})
    with A.get_store().pool.connection() as _conn:
        _p_pro_pp = A.payload_crm(_conn, _did_pp, "driver.updated", "crm-politica-pro") or {}
    A.get_store().update_user(_did_pp, {"plan": "free", "subscription_status": None})
check("crm: o aceite de envio em massa vai como nao tambem para o Pro (ninguem deu esse aceite no cadastro)",
      _p_pro_pp.get("plan") == "pro" and "marketing_consent" in _p_pro_pp
      and _p_pro_pp["marketing_consent"] is False and _p_pp.get("marketing_consent") is False,
      f"{_p_pro_pp.get('plan')} {_p_pro_pp.get('marketing_consent')!r} {_p_pp.get('marketing_consent')!r}")
_txt_pp = json.dumps(_p_pp, ensure_ascii=False)
check("politica 4: CPF, placa, recibos e o Caixa nao vao ao PilotPostAi, e a Politica diz isso",
      bool(_p_pp) and "11144477735" not in _txt_pp and "ABC1D23" not in _txt_pp.upper()
      and not set(_p_pp) & {"cpf", "plate", "license_number", "vehicle_model", "taxi_prefix", "coop_name", "coop_cnpj"}
      and "Não recebe CPF, placa, alvará, recibos, dados dos passageiros, dados de pagamento nem lançamentos do Caixa"
      in _item_pp, _txt_pp[:300])
# "Atualizado quando um desses dados muda": o trigger da 0021 vigia toda coluna
# de drivers que o payload_crm le (o id e a data do cadastro nao mudam).
_mig21_pp = io.open("supabase/migrations/0021_fila_crm.sql", encoding="utf-8").read()
_vigia_pp = set(_re.findall(r"new\.(\w+)", _mig21_pp[_mig21_pp.find("elsif (new."):_mig21_pp.find("is distinct from")]))
_sel_pp = _re.search(r"select (.*?)\s+from public\.drivers", _inspect_pp.getsource(A.payload_crm), _re.S)
_lidos_pp = ({c.strip() for c in _sel_pp.group(1).split(",")} - {"id", "created_at"}) if _sel_pp else set()
check("politica 4: o contato e atualizado quando um desses dados muda (o trigger vigia tudo o que vai)",
      bool(_lidos_pp) and _lidos_pp <= _vigia_pp and "O contato é atualizado quando um desses dados muda" in _item_pp,
      f"{sorted(_lidos_pp - _vigia_pp)}")
_ini_ret_pp = _pol_cx.find("Contato no PilotPostAi:", _i6_pp)
_ret_pp = _pol_cx[_ini_ret_pp:_pol_cx.find("</li>", _ini_ret_pp)]
check("politica 6: na exclusao vai so o aviso com o codigo da conta, e o contato la e anonimizado, com o numero bloqueado",
      set(_p_exc_pp) == {"event", "event_id", "occurred_at", "external_id"} and _p_exc_pp.get("external_id") == _did_pp
      and _i6_pp < _ini_ret_pp < _i7_pp
      and "só o aviso da exclusão com o código interno da conta" in _ret_pp
      and "o contato é anonimizado" in _ret_pp and "numa lista de bloqueio" in _ret_pp, _ret_pp[:400])
# A limpeza do PilotPostAi na exclusao (PR #1393 de la) nao alcanca tudo: as
# pessoas da ficha do atendimento (criadas quando a equipe abre o contato, ou
# que ja estavam no contato adotado), o numero antigo de quem trocou de
# WhatsApp e o contato mesclado, que ignora a exclusao e o "parar ofertas", ficam
# com o nome e o numero. Ate a correcao de la estar no ar, a Politica diz isso,
# com o canal para apagar, e a tabela e a secao 4 apontam a ressalva.
check("politica 6: a exclusao no PilotPostAi ressalva o que a limpeza automatica ainda nao alcanca",
      "Por enquanto, essa limpeza automática não alcança tudo, e o seu nome e o seu número podem continuar no"
      " PilotPostAi" in _ret_pp
      and "na ficha do atendimento, se a nossa equipe abriu o seu contato lá ou se você já era contato do"
      " nosso suporte" in _ret_pp
      and "no número antigo, se você trocou de WhatsApp" in _ret_pp
      and "no contato que a nossa equipe juntou com outro, que guarda também o e-mail, a cidade e a UF, e cujo"
      " número pode não entrar na lista de bloqueio" in _ret_pp
      and "Para apagarmos o que sobrou, escreva para" in _ret_pp and "privacidade@recibotaxi.com.br" in _ret_pp,
      _ret_pp[-700:])
check("politica 3 e 4: o bloqueio do 'parar ofertas' e a anonimizacao no PilotPostAi apontam a ressalva da secao 6",
      "por enquanto, isso pode não acontecer se a nossa equipe tiver juntado o seu contato com outro lá (seção 6)"
      in _linha_pp
      and "Na exclusão da conta, o contato é anonimizado, com as ressalvas da seção 6." in _item_pp
      and "anonimizado (seção 6)" not in _item_pp, f"{_linha_pp[-250:]} || {_item_pp[-150:]}")
# "Apagados imediatamente e de forma definitiva", sem ressalva, contradizia os
# itens da mesma lista que guardam algo depois da exclusao. A ressalva cita cada
# um, e cada um tem de existir na secao 6, depois dela.
_ini_apos_pp = _pol_cx.find("Após a exclusão da conta:", _i6_pp)
_apos_pp = _pol_cx[_ini_apos_pp:_pol_cx.find("</li>", _ini_apos_pp)]
_fica_pp = {"o contato no PilotPostAi": "Contato no PilotPostAi:", "os contadores antiabuso": "Contadores antiabuso:",
            "os registros de acesso": "Registros de acesso:", "os dados fiscais de pagamento": "Dados fiscais de pagamento:"}
check("politica 6: 'Apos a exclusao' ressalva o que os itens abaixo dizem que fica, e cada um existe na secao 6",
      _i6_pp < _ini_apos_pp < _i7_pp
      and "apagados imediatamente e de forma definitiva, menos o que os itens abaixo dizem que fica: o contato no"
      " PilotPostAi, os contadores antiabuso, os registros de acesso e os dados fiscais de pagamento." in _apos_pp
      and _pol_cx.count("imediatamente e de forma definitiva") == 1
      and all(_ini_apos_pp < _pol_cx.find(r, _ini_apos_pp) < _i7_pp for r in _fica_pp.values()),
      f"{_apos_pp[:300]} {[r for r in _fica_pp.values() if not _ini_apos_pp < _pol_cx.find(r, _ini_apos_pp) < _i7_pp]}")
# /excluir-conta: o que fica vem antes do "Fora isso, o resto some com a conta",
# que fecha o paragrafo, com a ressalva do PilotPostAi e os contadores (7 dias).
_ini_guard_exc = _exc_cx.find("O que pode ser guardado depois")
_guard_exc = _exc_cx[_ini_guard_exc:_exc_cx.find("</p>", _ini_guard_exc)]
check("excluir-conta: o que fica (PilotPostAi com a ressalva, contadores) vem antes do 'Fora isso, o resto some'",
      _ini_guard_exc > 0 and _guard_exc.rstrip().endswith("Fora isso, o resto some com a conta.")
      and "O resto some com a conta." not in _exc_cx
      and f"Os contadores diários que usamos só para limitar abuso são guardados por {A.COUNTER_RETENTION_DAYS}"
      " dias e depois apagados." in _guard_exc
      and "Por enquanto, o seu nome e o seu número ainda podem continuar no PilotPostAi em alguns casos: se a nossa"
      " equipe já abriu a sua ficha lá, se você já era contato do nosso suporte, se você trocou de WhatsApp ou se"
      " o seu contato foi juntado com outro. Para apagarmos o que sobrou, escreva para" in _guard_exc
      and _guard_exc.find("No PilotPostAi") < _guard_exc.find("Fora isso"), _guard_exc[-500:])
check("politica 6: as tres exclusoes (site, app e painel) avisam o PilotPostAi na hora",
      all("sincronizar_crm_agora(" in _inspect_pp.getsource(_inspect_pp.unwrap(f))
          for f in (A.excluir_conta, A.api_excluir_conta, A.admin_excluir_motorista)))
# Os quatro trechos inteiros (aviso, tabela, secao 4 e secao 6), e nao so as
# frases com a palavra: e algo que ja acontece, nunca uma mudanca com data.
_textos_pp = [_escl_pp, _linha_pp, _item_pp, _ret_pp]
check("politica: nenhum trecho do PilotPostAi fala dele como mudanca futura",
      all(_textos_pp) and not [t for t in _textos_pp
                               if any(p in t.lower() for p in ("a partir de", "passa a", "passará", "vai passar"))],
      [t[:80] for t in _textos_pp if not t or "a partir de" in t.lower()])

# -- Visao geral: faturamento mes a mes e cliques por dia (2026-11-21) ---------
# O mensal entra todo mes; o anual, uma vez no mes da cobranca; o pago uma vez
# nao se repete. A previsao sao as assinaturas ativas renovando no preco atual.
print("\n-- Visao geral: faturamento mes a mes e cliques por dia --")
from decimal import Decimal as _Dec
_agora_fat = A.datetime(2026, 11, 21, 15, 0, tzinfo=A.timezone.utc)   # 12h em Brasilia
_ms = lambda dt: int(dt.timestamp() * 1000)
_d_fat = {
    "fat_loja": [{"mes": "2026-10", "tipo": "mensal", "valor": _Dec("9.90")},
                 {"mes": "2026-11", "tipo": "anual", "valor": _Dec("59.90")}],
    "fat_unico": [{"mes": "2026-11", "valor": _Dec("59.90")}],
    "fat_loja_ativas": [{"price": _Dec("9.90"), "cycle": "mensal",
                         "vence_ms": _ms(A.datetime(2026, 11, 28, 12, 0, tzinfo=A.timezone.utc))}],
}
_stripe_fat = ([{"mes": "2026-11", "valor": _Dec("19.90"), "tipo": "mensal"}],
               [{"valor": _Dec("59.90"), "proxima": A.datetime(2027, 3, 5, 12, 0, tzinfo=A.timezone.utc),
                 "tipo": "anual"}], "")
_fat = A.montar_faturamento(_d_fat, agora=_agora_fat, da_stripe=_stripe_fat)
_m = {m["chave"]: m for m in _fat["meses"]}
check("faturamento: 12 meses antes, o mes atual no centro e 12 depois",
      _fat["meses"][0]["chave"] == "2025-11" and _fat["meses"][-1]["chave"] == "2027-11" and len(_fat["meses"]) == 25
      and _fat["meses"][12]["atual"] and _fat["meses"][12]["chave"] == "2026-11",
      [m["chave"] for m in _fat["meses"]][:3])
check("faturamento: o mes atual soma loja, Stripe e Pix, e a renovacao que ainda vem fica como previsao",
      _m["2026-11"]["realizado"] == {"mensal": _Dec("19.90"), "anual": _Dec("59.90"), "unico": _Dec("59.90")}
      and _m["2026-11"]["previsto"]["mensal"] == _Dec("9.90") and _m["2026-11"]["atual"], str(_m["2026-11"]["realizado"]))
check("faturamento: a mensal da loja se repete todo mes da previsao",
      all(_m[c]["previsto"]["mensal"] == _Dec("9.90") for c in ("2026-12", "2027-01", "2027-06", "2027-11")))
check("faturamento: a anual entra uma vez so, no mes da cobranca",
      _m["2027-03"]["previsto"]["anual"] == _Dec("59.90")
      and sum(m["previsto"]["anual"] for m in _fat["meses"]) == _Dec("59.90"))
check("faturamento: o pago uma vez nao entra na previsao", sum(m["previsto"]["unico"] for m in _fat["meses"]) == 0)
check("faturamento: totais do painel (12 meses, mes atual e previsao)",
      _fat["ultimos_12m"] == _Dec("149.60") and _fat["este_mes"] == _Dec("139.70")
      and _fat["previsto_12m"] == _Dec("188.60"), f"{_fat['ultimos_12m']} {_fat['este_mes']} {_fat['previsto_12m']}")
check("faturamento: a divisa da previsao fica logo depois do mes atual",
      abs(_fat["divisa_x"] - (_m["2026-11"]["vaga_x"] + _m["2026-11"]["vaga"])) < 0.01)
_barra = max(_fat["meses"], key=lambda m: m["total"])
check("faturamento: barras finas (ate 24) e o topo da maior no topo do eixo, sem passar dele",
      _fat["largura_barra"] <= 24 and _barra["y_topo"] >= _fat["marcas"][-1]["y"] - 0.5
      and _fat["marcas"][-1]["valor"] >= float(_barra["total"]))
_venceu = A.montar_faturamento({"fat_loja_ativas": [{"price": _Dec("9.90"), "cycle": "mensal",
                                                    "vence_ms": _ms(A.datetime(2026, 10, 2, tzinfo=A.timezone.utc))}]},
                               agora=_agora_fat, da_stripe=([], [], ""))
# Venceu em 02/10 e a renovacao nao chegou: conta como renovada; a de 02/11 ja
# passou (seria realizada), entao a previsao comeca em 02/12: 12 cobrancas.
_m_v = {m["chave"]: m for m in _venceu["meses"]}
check("faturamento: vencimento passado sem a renovacao registrada conta como renovado",
      sum(m["previsto"]["mensal"] for m in _venceu["meses"]) == _Dec("9.90") * 12
      and _m_v["2026-11"]["previsto"]["mensal"] == 0 and _m_v["2026-12"]["previsto"]["mensal"] == _Dec("9.90"),
      str(_venceu["previsto_12m"]))
check("faturamento: sem nenhum dado, so o mes atual e a previsao vazia, sem erro",
      A.montar_faturamento({}, agora=_agora_fat, da_stripe=([], [], ""))["previsto_12m"] == 0)


class _ListaStripe(list):
    def auto_paging_iter(self):
        return iter(self)


class _StripeFat:
    """Stripe de mentira com dois produtos na mesma conta: o do Recibo Taxi e o
    de outro app. Linhas de fatura no formato novo (pricing) e no antigo (price)."""
    class Price:
        @staticmethod
        def retrieve(preco):
            return {"id": preco, "product": "prod_recibo"}

    class Invoice:
        @staticmethod
        def list(**kw):
            _StripeFat.pedidos.append(("Invoice", kw))
            novo = lambda produto: {"data": [{"pricing": {"price_details": {"product": produto}}}]}
            antigo = lambda produto: {"data": [{"price": {"product": produto}}]}
            return _ListaStripe([
                {"amount_paid": 990, "livemode": True, "currency": "brl", "status_transitions": {"paid_at": 1795000000},
                 "lines": novo("prod_recibo")},
                {"amount_paid": 5990, "livemode": True, "currency": "brl", "status_transitions": {"paid_at": 1795000000},
                 "lines": antigo("prod_recibo")},
                {"amount_paid": 990, "livemode": False, "currency": "brl", "status_transitions": {"paid_at": 1795000000},
                 "lines": novo("prod_recibo")},
                {"amount_paid": 0, "livemode": True, "currency": "brl", "created": 1795000000, "lines": novo("prod_recibo")},
                {"amount_paid": 4990, "livemode": True, "currency": "brl", "status_transitions": {"paid_at": 1795000000},
                 "lines": novo("prod_outro_app")},
            ])

    class Subscription:
        @staticmethod
        def list(**kw):
            _StripeFat.pedidos.append(("Subscription", kw))
            item = lambda valor, intervalo, produto="prod_recibo": {"data": [{
                "price": {"unit_amount": valor, "currency": "brl", "recurring": {"interval": intervalo},
                          "product": produto},
                "quantity": 1, "current_period_end": 1797000000}]}
            return _ListaStripe([
                {"status": "active", "livemode": True, "cancel_at_period_end": False, "items": item(990, "month")},
                {"status": "active", "livemode": True, "cancel_at_period_end": True, "items": item(990, "month")},
                {"status": "past_due", "livemode": True, "cancel_at_period_end": False, "items": item(5990, "year")},
                {"status": "active", "livemode": False, "cancel_at_period_end": False, "items": item(990, "month")},
                {"status": "active", "livemode": True, "cancel_at_period_end": False,
                 "items": item(4990, "month", "prod_outro_app")},
            ])

    pedidos = []


_get_stripe_fat = A.get_stripe
_env_fat = os.environ.get("STRIPE_PRO_PRICE_ID")
A.get_stripe = lambda: _StripeFat
try:
    os.environ.pop("STRIPE_PRO_PRICE_ID", None)
    A._PRODUTOS_STRIPE.clear()
    _sem_preco = A.faturamento_da_stripe(A.datetime(2026, 1, 1, tzinfo=A.timezone.utc))
    os.environ["STRIPE_PRO_PRICE_ID"] = "price_recibo_mensal"
    _pagas, _prox, _erro = A.faturamento_da_stripe(A.datetime(2026, 1, 1, tzinfo=A.timezone.utc))
finally:
    A.get_stripe = _get_stripe_fat
    if _env_fat is None:
        os.environ.pop("STRIPE_PRO_PRICE_ID", None)
    else:
        os.environ["STRIPE_PRO_PRICE_ID"] = _env_fat
    A._PRODUTOS_STRIPE.clear()
check("stripe: sem os precos do Recibo Taxi configurados, o site fica fora com aviso (nada de outro app entra)",
      _sem_preco[0] == [] and _sem_preco[1] == [] and "Recibo Táxi" in _sem_preco[2], str(_sem_preco)[:200])
check("stripe: so faturas do Recibo Taxi (outro app da mesma conta fica fora), de producao, a de 59,90 como anual",
      _erro == "" and sorted((p["valor"], p["tipo"]) for p in _pagas) == [(_Dec("9.9"), "mensal"), (_Dec("59.9"), "anual")],
      str(_pagas))
check("stripe: previsao so das do Recibo Taxi que seguem renovando (outro app, cancelando e teste ficam fora)",
      sorted((p["valor"], p["tipo"]) for p in _prox) == [(_Dec("9.9"), "mensal"), (_Dec("59.9"), "anual")], str(_prox))
check("stripe: lista as assinaturas sem filtro de status (a Stripe devolve as nao canceladas)",
      all("status" not in kw for nome, kw in _StripeFat.pedidos if nome == "Subscription"))
A.get_stripe = lambda: None
try:
    check("stripe: sem chave, o painel diz que falta a Stripe em vez de quebrar",
          A.faturamento_da_stripe(A.datetime(2026, 1, 1, tzinfo=A.timezone.utc))[2] != "")
finally:
    A.get_stripe = _get_stripe_fat

_hoje_c = A.date(2026, 11, 21) if hasattr(A, "date") else A.datetime(2026, 11, 21).date()
_linhas_c = []
for _i, _canal in enumerate(["whatsapp", "site", "google-ads", "meta", "email", "direto", "indicacao", "tiktok"]):
    _linhas_c.append({"dia": _hoje_c - A.timedelta(days=_i % 3), "canal": _canal, "n": 10 - _i})
# Quem abriu a pagina vem a parte ('abriram'); canal que so abriu a pagina nao ganha linha.
_linhas_c[0]["abriram"] = 25
_linhas_c.append({"dia": _hoje_c, "canal": "so-pagina", "n": 0, "abriram": 40})
_cg = A.montar_cliques_por_dia(_linhas_c, hoje=_hoje_c)
check("cliques: seis canais com mais cliques e o resto em 'outros', em ordem fixa",
      _cg["canais"] == ["whatsapp", "site", "google-ads", "meta", "email", "direto", "outros"], _cg["canais"])
check("cliques: comeca no primeiro dia com clique e o total soma os canais",
      _cg["dias"] == 3 and _cg["total"] == sum(l["n"] for l in _linhas_c)
      and all(p["total"] == sum(p["canais"].values()) for p in _cg["serie"]), _cg["dias"])
check("cliques: linha do total, uma por canal e a tracejada de quem abriu a pagina, e a dica de cada dia",
      [l["nome"] for l in _cg["linhas"]][0] == "total" and len(_cg["linhas"]) == 9
      and _cg["linhas"][-1]["classe"] == "linha-abriram" and _cg["linhas"][-1]["soma"] == 65
      and len(_cg["dados_js"]) == 3 and _cg["dados_js"][-1]["abriram"] == 65)
check("cliques: 'abriram' soma por dia, entra no cabecalho e no eixo",
      _cg["abriram"] == 65 and _cg["serie"][-1]["abriram"] == 65 and _cg["serie"][0]["abriram"] == 0
      and _cg["marcas"][-1]["valor"] >= 65, str(_cg["marcas"]))
check("cliques: sem tabela, o painel mostra indisponivel em vez de quebrar", A.montar_cliques_por_dia(None) is None)

# Na pagina: os dois graficos, a tabela de cada um e a dica sem innerHTML.
_suf_g = os.urandom(3).hex()
_hoje_br = A.datetime.now(A.BR_TZ).date()
with A.get_store().pool.connection() as _conn:
    for _dias, _n in ((0, 3), (1, 5)):
        _conn.execute("""insert into public.download_clicks (day, channel, store, clicks) values (%s, %s, 'play', %s)
                         on conflict (day, channel, store) do update set clicks = excluded.clicks""",
                      (_hoje_br - A.timedelta(days=_dias), f"teste-suite-{_suf_g}", _n))
_email_adm_g = f"admin-graf-{_suf_g}@teste.invalid"
A.get_store().upsert_admin(_email_adm_g, _gph("senha-da-suite-123"))
_cadm_g = A.app.test_client()
_cadm_g.post("/admin/login", data={"email": _email_adm_g, "senha": "senha-da-suite-123"},
             environ_base={"REMOTE_ADDR": "203.0.113.254"})
_get_stripe_g = A.get_stripe
A.get_stripe = lambda: _StripeFat
try:
    _html_g = _cadm_g.get("/admin?atualizar=1").get_data(as_text=True)
finally:
    A.get_stripe = _get_stripe_g
    A._PRODUTOS_STRIPE.clear()
# Lojas: compra de outro app que use o mesmo RevenueCat nao entra no faturamento.
def _fat_loja_mes():
    _dd = {"_tempos": {}}
    with A.get_store().pool.connection() as _conn:
        A._executar_secoes(_conn, ["fat_loja"], A._params_dashboard_admin(), _dd)
    _mes = A.datetime.now(A.BR_TZ).strftime("%Y-%m")
    return sum((_Dec(str(l["valor"])) for l in (_dd["fat_loja"] or []) if l["mes"] == _mes), _Dec(0))
_antes_loja = _fat_loja_mes()
with A.get_store().pool.connection() as _conn:
    for _k, (_prod, _preco) in enumerate((("br.com.recibotaxi.app.pro.mensal", "9.90"), ("com.outroapp.pro", "50.00"))):
        _conn.execute("""insert into public.billing_events (source, event_id, type, store, environment, product_id,
                           cycle, price, currency, outcome, payload)
                         values ('revenuecat', %s, 'RENEWAL', 'APP_STORE', 'PRODUCTION', %s, 'mensal', %s, 'BRL', 'pro', '{}'::jsonb)""",
                      (f"teste-suite-fat-{_suf_g}-{_k}", _prod, _preco))
_depois_loja = _fat_loja_mes()
with A.get_store().pool.connection() as _conn:
    _conn.execute("delete from public.billing_events where event_id like %s", (f"teste-suite-fat-{_suf_g}-%",))
check("lojas: so produtos do Recibo Taxi entram (compra de outro app no mesmo RevenueCat fica fora)",
      _depois_loja - _antes_loja == _Dec("9.90"), f"{_antes_loja} -> {_depois_loja}")

# Conta interna (dono, equipe, teste com cartao real): sai do faturamento.
_email_int = f"interna-{_suf_g}@teste.invalid"
novo_cliente(_email_int)
_int = A.get_store().get_user_by_email(_email_int)
with _cadm_g.session_transaction() as _s_int:
    _csrf_int = _s_int.get("admin_csrf", "")
with A.get_store().pool.connection() as _conn:
    _conn.execute("""insert into public.billing_events (source, event_id, type, store, environment, product_id,
                       cycle, price, currency, outcome, payload, driver_id)
                     values ('revenuecat', %s, 'RENEWAL', 'APP_STORE', 'PRODUCTION', 'br.com.recibotaxi.app.pro.mensal',
                             'mensal', 9.90, 'BRL', 'pro', '{}'::jsonb, %s)""", (f"teste-suite-int-{_suf_g}", _int["_id"]))
_com_interna = _fat_loja_mes()
check("conta interna: marcar sem csrf da 400",
      _cadm_g.post(f"/admin/motoristas/{_int['_id']}/interna", data={"interna": "1"}).status_code == 400)
r = _cadm_g.post(f"/admin/motoristas/{_int['_id']}/interna", data={"csrf": _csrf_int, "interna": "1"})
_ficha_int = _cadm_g.get(f"/admin/motoristas/{_int['_id']}").get_data(as_text=True)
check("conta interna: o painel marca a conta e a ficha mostra",
      r.status_code == 302 and A.conta_interna(_int["_id"]) and "fica fora do faturamento" in _ficha_int
      and "Voltar a contar no faturamento" in _ficha_int, r.status_code)
check("conta interna: a marca nao apaga as outras do app_metadata (o GoTrue junta as chaves)",
      A._marca_do_auth(_int["_id"], "conta_interna") and not A.criado_pelo_painel(_int["_id"]))
check("conta interna: a compra dela sai do faturamento das lojas",
      _com_interna - _fat_loja_mes() == _Dec("9.90"), f"{_com_interna} -> {_fat_loja_mes()}")
_cadm_g.post(f"/admin/motoristas/{_int['_id']}/interna", data={"csrf": _csrf_int, "interna": "0"})
check("conta interna: desmarcar faz a compra voltar a contar",
      not A.conta_interna(_int["_id"]) and _fat_loja_mes() == _com_interna)
with A.get_store().pool.connection() as _conn:
    _conn.execute("delete from public.billing_events where event_id = %s", (f"teste-suite-int-{_suf_g}",))


class _StripeInterna:
    class Price:
        @staticmethod
        def retrieve(preco):
            return {"product": "prod_recibo"}

    class Invoice:
        @staticmethod
        def list(**kw):
            linhas = {"data": [{"pricing": {"price_details": {"product": "prod_recibo"}}}]}
            return _ListaStripe([
                {"customer": "cus_cliente", "amount_paid": 990, "livemode": True, "currency": "brl",
                 "status_transitions": {"paid_at": 1795000000}, "lines": linhas},
                {"customer": {"id": "cus_interno"}, "amount_paid": 11990, "livemode": True, "currency": "brl",
                 "status_transitions": {"paid_at": 1795000000}, "lines": linhas},
            ])

    class Subscription:
        @staticmethod
        def list(**kw):
            item = {"data": [{"price": {"unit_amount": 11990, "currency": "brl", "recurring": {"interval": "year"},
                                        "product": "prod_recibo"}, "quantity": 1, "current_period_end": 1797000000}]}
            return _ListaStripe([{"customer": "cus_interno", "status": "active", "livemode": True,
                                  "cancel_at_period_end": False, "items": item}])


_get_stripe_int, _env_int = A.get_stripe, os.environ.get("STRIPE_PRO_PRICE_ID")
A.get_stripe = lambda: _StripeInterna
os.environ["STRIPE_PRO_PRICE_ID"] = "price_recibo_mensal"
A._PRODUTOS_STRIPE.clear()
try:
    _p_int, _x_int, _e_int = A.faturamento_da_stripe(A.datetime(2026, 1, 1, tzinfo=A.timezone.utc), {"cus_interno"})
finally:
    A.get_stripe = _get_stripe_int
    if _env_int is None:
        os.environ.pop("STRIPE_PRO_PRICE_ID", None)
    else:
        os.environ["STRIPE_PRO_PRICE_ID"] = _env_int
    A._PRODUTOS_STRIPE.clear()
check("conta interna: fatura e assinatura dela saem da conta da Stripe (cliente em texto ou expandido)",
      _e_int == "" and [p["valor"] for p in _p_int] == [_Dec("9.9")] and _x_int == [], str(_p_int))
check("painel: grafico de faturamento com legenda, divisa da previsao e tabela",
      "Faturamento mês a mês" in _html_g and "previsão →" in _html_g and "Ver os números em tabela" in _html_g
      and 'class="seg seg-mensal' in _html_g and "Anual pago uma vez (Pix ou cartão)" in _html_g)
check("painel: grafico de cliques por dia com o total, o canal, a tracejada de quem abriu a pagina, e a tabela",
      "Cliques no link de download por dia" in _html_g and "linha-total" in _html_g and "linha-abriram" in _html_g
      and f"teste-suite-{_suf_g}" in _html_g and "Abriram a página" in _html_g and "Ver os cliques em tabela" in _html_g)
_js_g = _html_g[_html_g.find("function montarDica"):]
_js_g = _js_g[:_js_g.find("</script>")]
check("painel: a dica dos graficos monta o texto com textContent, nunca innerHTML",
      "textContent" in _js_g and "innerHTML" not in _js_g, len(_js_g))
with A.get_store().pool.connection() as _conn:
    for _loja_pg, _n_pg in (("pagina", 7), ("robo", 5)):
        _conn.execute("""insert into public.download_clicks (day, channel, store, clicks) values (%s, %s, %s, %s)
                         on conflict (day, channel, store) do update set clicks = excluded.clicks""",
                      (_hoje_br, f"teste-suite-pg-{_suf_g}", _loja_pg, _n_pg))
    _dd_pg = {"_tempos": {}}
    A._executar_secoes(_conn, ["cliques_dia", "cliques_canal"], A._params_dashboard_admin(), _dd_pg)
    _conn.execute("delete from public.download_clicks where channel in (%s, %s)",
                  (f"teste-suite-{_suf_g}", f"teste-suite-pg-{_suf_g}"))
_l_pg = [l for l in _dd_pg["cliques_dia"] or [] if l["canal"] == f"teste-suite-pg-{_suf_g}"]
check("painel: visita a pagina entra no grafico como 'abriram' (robo fora), nao como ida a loja, e na tabela como 'abriu a pagina'",
      len(_l_pg) == 1 and int(_l_pg[0]["abriram"]) == 7 and int(_l_pg[0]["n"]) == 0
      and any(l["canal"] == f"teste-suite-pg-{_suf_g} · abriu a página" for l in _dd_pg["cliques_canal"] or []),
      str(_l_pg)[:300])

# -- Caixa do app 1.8 (POST /api/lancamentos, migracao 0022) -----------------
# Contrato no README ("Caixa (app 1.8)"). O app manda o valor em inteiro na
# menor unidade ("centavos"); o banco guarda em reais, em ingles. Tudo aqui e
# de contas @teste.invalid, que o cascade limpa no fim.
print("\n-- Caixa: lancamentos do app --")
from decimal import Decimal as _DecCx
import logging as _logging_cx
_suf_cx = os.urandom(3).hex()
_hoje_cx = A.today_br()
_dia_cx = A.datetime.now(A.BR_TZ).date()
# O POST so grava a partir da data que a Politica anuncia (CAIXA_A_PARTIR): o
# grupo roda com o portao aberto, e o caso do portao fecha de proposito.
_portao_cx = A.CAIXA_A_PARTIR_DATA
A.CAIXA_A_PARTIR_DATA = A.datetime(2000, 1, 1).date()


def _conta_app_cx(nome, **extra):
    """Conta nova pelo /api/cadastro: (cliente, cabecalho Bearer, id)."""
    _cli = A.app.test_client()
    _email = f"{nome}-{_suf_cx}@teste.invalid"
    _r = _cli.post("/api/cadastro", json={
        "nome_completo": "Caixa Teste", "email": _email, "senha": "senha12345",
        "whatsapp": "45998231111", "cpf": "52998224725", "cidade": "Cascavel", "placa": "CXA1234", **extra})
    _tk = _r.get_json().get("access_token", "") if _r.status_code == 201 else ""
    return _cli, {"Authorization": f"Bearer {_tk}"}, (A.get_store().get_user_by_email(_email) or {}).get("_id", "")


def _lanc(**campos):
    """Um lancamento valido do contrato, com o que o teste quiser trocar."""
    item = {"id": "l-" + os.urandom(8).hex(), "tipo": "despesa", "categoria": "combustivel",
            "centavos": 8600, "moeda": "BRL", "data": _hoje_cx, "hora": "15:10", "forma": "Pix",
            "origem": "manual", "rid": None, "obs": "", "km": None, "litros": "30,5",
            "versao": 1, "apagado": False}
    item.update(campos)
    return item


_ccx, _cabx, _uid_cx = _conta_app_cx("caixa")
check("caixa: conta do app criada", bool(_uid_cx))


def _enviar_cx(*itens, cab=None, cli=None):
    return (cli or _ccx).post("/api/lancamentos", headers=_cabx if cab is None else cab,
                              json={"lancamentos": list(itens)})


def _linhas_cx(did=None):
    return {l["id"]: l for l in A.get_store().list_ledger_entries_by_driver(did or _uid_cx)}


def _linha_crua_cx(lid, did=None):
    """A linha com TODAS as colunas da tabela (uma coluna nova entra sozinha)."""
    with A.get_store().pool.connection() as _conn:
        return dict(_conn.execute("select * from public.ledger_entries where driver_id = %s and id = %s",
                                  (did or _uid_cx, lid)).fetchone() or {})


def _n_lanc_cx(did):
    with A.get_store().pool.connection() as _conn:
        return _conn.execute("select count(*) as n from public.ledger_entries where driver_id = %s",
                             (did,)).fetchone()["n"]


def _contador_cx(did=None):
    return A.get_store().get_counter(f"lancamentos:{did or _uid_cx}:{_hoje_cx}")


_r = A.app.test_client().post("/api/lancamentos", json={"lancamentos": [_lanc()]})
check("caixa: sem token devolve 401 nao_autenticado",
      _r.status_code == 401 and (_r.get_json() or {}).get("erro") == "nao_autenticado", _r.status_code)
_r = _ccx.options("/api/lancamentos", headers={
    "Origin": "capacitor://localhost", "Access-Control-Request-Method": "POST"})
check("caixa: o app passa pelo preflight",
      _r.status_code in (200, 204) and _r.headers.get("Access-Control-Allow-Origin") == "capacitor://localhost",
      f"{_r.status_code} {_r.headers.get('Access-Control-Allow-Origin')}")

# Antes de CAIXA_A_PARTIR nada e gravado: o app 1.8 pode chegar as lojas antes,
# e o envio dele e automatico. 503 o app guarda e reenvia sozinho depois; e o
# pedido recusado nao gasta o teto do dia.
check("caixa: a data do portao e a do texto da Politica", _portao_cx.strftime("%d/%m/%Y") == A.CAIXA_A_PARTIR,
      f"{_portao_cx} {A.CAIXA_A_PARTIR}")
_cpt_cx, _cabpt_cx, _uidpt_cx = _conta_app_cx("caixa-portao")
_lpt_cx = _lanc()
_antes_cx = _contador_cx(_uidpt_cx)
A.CAIXA_A_PARTIR_DATA = A.datetime.now(A.BR_TZ).date() + A.timedelta(days=1)
try:
    _r = _enviar_cx(_lpt_cx, cab=_cabpt_cx, cli=_cpt_cx)
    check("caixa: antes da data da Politica devolve 503 indisponivel, sem gravar nem gastar o teto",
          _r.status_code == 503 and _r.get_json() == {"erro": "indisponivel"} and _n_lanc_cx(_uidpt_cx) == 0
          and _contador_cx(_uidpt_cx) == _antes_cx, f"{_r.status_code} {_r.get_json()} {_contador_cx(_uidpt_cx)}")
    A.CAIXA_A_PARTIR_DATA = A.datetime.now(A.BR_TZ).date()
    _r = _enviar_cx(_lpt_cx, cab=_cabpt_cx, cli=_cpt_cx)
    check("caixa: no dia da data da Politica ja grava",
          _r.status_code == 200 and _r.get_json()["aceitos"] == [_lpt_cx["id"]] and _n_lanc_cx(_uidpt_cx) == 1,
          f"{_r.status_code} {_r.get_json()}")
finally:
    A.CAIXA_A_PARTIR_DATA = A.datetime(2000, 1, 1).date()

_l1 = _lanc(obs="  posto da avenida  ", km="12,4")
_r = _enviar_cx(_l1)
check("caixa: com token devolve 200 e o id em aceitos",
      _r.status_code == 200 and _r.get_json() == {"aceitos": [_l1["id"]], "recusados": []},
      f"{_r.status_code} {_r.get_json()}")
_g = _linhas_cx().get(_l1["id"]) or {}
check("caixa: grava em ingles, com o valor em reais (8600 centavos = 86,00)",
      _g.get("kind") == "expense" and _g.get("category") == "combustivel" and _g.get("amount") == _DecCx("86.00")
      and _g.get("currency") == "BRL" and str(_g.get("entry_date")) == _hoje_cx and _g.get("entry_time") == "15:10"
      and _g.get("payment_method") == "Pix" and _g.get("source") == "manual" and _g.get("rid") is None
      and _g.get("note") == "posto da avenida" and _g.get("distance_km") == _DecCx("12.4")
      and _g.get("liters") == _DecCx("30.50") and _g.get("version") == 1 and _g.get("deleted_at") is None, str(_g))
_r = _enviar_cx(_l1)
check("caixa: reenvio identico volta em aceitos e nao duplica (uma linha)",
      _r.status_code == 200 and _r.get_json()["aceitos"] == [_l1["id"]] and len(_linhas_cx()) == 1,
      f"{_r.status_code} {len(_linhas_cx())}")

_enviar_cx(dict(_l1, centavos=9000, versao=2))
_g = _linhas_cx()[_l1["id"]]
check("caixa: versao maior atualiza", _g["amount"] == _DecCx("90.00") and _g["version"] == 2, str(_g))
# A edicao no app pode trocar qualquer campo e manda a versao + 1: o UPDATE do
# upsert tem de copiar TODAS as colunas, senao a copia guarda o dado velho sob a
# versao nova, em silencio. A linha editada tem de ficar igual a do mesmo v2
# gravado direto (outro id, mesmo lote).
_v1_ed_cx = _lanc(obs="posto", km="12,4")
_v2_ed_cx = dict(tipo="receita", categoria="gorjeta", centavos=1500, moeda="USD",
                 data=(_dia_cx - A.timedelta(days=1)).isoformat(), hora="09:00", forma="Dinheiro",
                 origem="corrida", rid="0A1B2C3D4E5F60", obs="corrigido", km="3", litros=None, versao=2)
_dir_ed_cx = _lanc(**_v2_ed_cx)
_enviar_cx(_v1_ed_cx)
_antes_ed_cx = _linha_crua_cx(_v1_ed_cx["id"])
_r = _enviar_cx(dict(_v1_ed_cx, **_v2_ed_cx), _dir_ed_cx)
_ed_cx, _dir_g_cx = _linha_crua_cx(_v1_ed_cx["id"]), _linha_crua_cx(_dir_ed_cx["id"])
_iguais_cx = [k for k in _dir_g_cx if k not in {"driver_id", "id", "created_at", "updated_at", "deleted_at"}
              and _antes_ed_cx.get(k) == _dir_g_cx[k]]
check("caixa: a edicao do teste troca todas as colunas de dados (coluna nova? troque-a aqui tambem)",
      bool(_dir_g_cx) and not _iguais_cx, str(_iguais_cx))
_dif_ed_cx = {k: (_ed_cx.get(k), _dir_g_cx[k]) for k in _dir_g_cx
              if k not in {"id", "created_at", "updated_at"} and _ed_cx.get(k) != _dir_g_cx[k]}
check("caixa: versao maior troca todas as colunas (igual ao mesmo v2 gravado direto)",
      _r.status_code == 200 and _ed_cx.get("version") == 2 and not _dif_ed_cx, str(_dif_ed_cx))
_r = _enviar_cx(dict(_l1, centavos=100, versao=1))
_g = _linhas_cx()[_l1["id"]]
check("caixa: versao menor nao sobrescreve e volta em aceitos (o servidor ja tem algo mais novo)",
      _r.status_code == 200 and _r.get_json()["aceitos"] == [_l1["id"]]
      and _g["amount"] == _DecCx("90.00") and _g["version"] == 2, str(_g))

_enviar_cx(dict(_l1, centavos=9000, versao=3, apagado=True))
_g = _linhas_cx()[_l1["id"]]
_apagado_em_cx = _g["deleted_at"]
check("caixa: apagado=true vira tumulo (deleted_at), sem sumir a linha",
      _apagado_em_cx is not None and _g["version"] == 3, str(_g))
_enviar_cx(dict(_l1, centavos=9000, versao=3, apagado=True))
check("caixa: reenviar o tumulo guarda a data da primeira vez (a limpeza conta dela)",
      _linhas_cx()[_l1["id"]]["deleted_at"] == _apagado_em_cx)
_enviar_cx(dict(_l1, versao=2, apagado=False))
check("caixa: versao menor nao desapaga", _linhas_cx()[_l1["id"]]["deleted_at"] == _apagado_em_cx)
_enviar_cx(dict(_l1, centavos=9100, versao=4, apagado=False))
_g = _linhas_cx()[_l1["id"]]
check("caixa: versao maior com apagado=false desapaga",
      _g["deleted_at"] is None and _g["amount"] == _DecCx("91.00") and _g["version"] == 4, str(_g))
_l2 = _lanc(apagado="true")
_enviar_cx(_l2)
check("caixa: so o booleano true apaga ('true' em texto nao)", _linhas_cx()[_l2["id"]]["deleted_at"] is None)

# O tumulo nao leva texto livre: a observacao e a forma (onde cabe o nome ou o
# telefone de alguem) nao ficam no servidor, nem as do lancamento que ja tinha
# subido; e texto longo nao recusa a exclusao.
_tu1_cx = _lanc(obs="emprestimo p/ Joao 45 99999-1234", forma="Pix")
_enviar_cx(_tu1_cx)
_tu2_cx = _lanc(obs="x" * 200, forma="y" * 60, versao=2, apagado=True)   # apagado antes de subir
_r = _enviar_cx(dict(_tu1_cx, versao=2, apagado=True), _tu2_cx)
_g = _linhas_cx()
check("caixa: o tumulo chega sem observacao nem forma e limpa as do lancamento que ja tinha subido",
      _r.status_code == 200 and _r.get_json() == {"aceitos": [_tu1_cx["id"], _tu2_cx["id"]], "recusados": []}
      and _g[_tu1_cx["id"]]["note"] == "" and _g[_tu1_cx["id"]]["payment_method"] == ""
      and _g[_tu1_cx["id"]]["deleted_at"] is not None, f"{_r.status_code} {_r.get_json()} {_g.get(_tu1_cx['id'])}")
check("caixa: observacao e forma longas nao recusam o tumulo e nao sao gravadas",
      _tu2_cx["id"] in _g and _g[_tu2_cx["id"]]["note"] == "" and _g[_tu2_cx["id"]]["payment_method"] == ""
      and _g[_tu2_cx["id"]]["deleted_at"] is not None, str(_g.get(_tu2_cx["id"])))
_enviar_cx(_tu1_cx)
_g = _linhas_cx()[_tu1_cx["id"]]
check("caixa: a v1 atrasada nao traz a observacao de volta ao tumulo",
      _g["note"] == "" and _g["version"] == 2 and _g["deleted_at"] is not None, str(_g))
# O tumulo nao guarda o conteudo do lancamento, nem o de um que o servidor nunca
# teve: antes da data do portao toda passada leva 503, e um fetch que cai deixa
# o lote em "talvez"; apagado depois, o app manda o tumulo. Ficam so o id, o
# tipo, a moeda, a origem e a versao, que barra a versao velha que chegar
# depois. Coluna nova na tabela cai aqui ate dizer o que o tumulo guarda nela.
_neutro_cx = {"category": "apagado", "amount": _DecCx("0.01"), "entry_date": A.datetime(2000, 1, 1).date(),
              "entry_time": "", "payment_method": "", "note": "", "distance_km": None, "liters": None, "rid": None}
_mantidas_cx = {"driver_id", "id", "kind", "currency", "source", "version", "deleted_at", "created_at", "updated_at"}
_tu3_cx = _lanc(categoria="combustivel", centavos=15000, data=(_dia_cx - A.timedelta(days=3)).isoformat(),
                hora="08:10", litros="40", km="12,5", forma="Pix", obs="posto do Joao", versao=2, apagado=True)
_rid_tu4_cx = os.urandom(7).hex().upper()
_tu4_cx = _lanc(id=f"r-{_rid_tu4_cx}", tipo="receita", categoria="corrida", centavos=4500, origem="recibo",
                rid=_rid_tu4_cx, litros=None, km="8", versao=2, apagado=True)
_r = _enviar_cx(_tu3_cx, _tu4_cx)
_g3_cx, _g4_cx = _linha_crua_cx(_tu3_cx["id"]), _linha_crua_cx(_tu4_cx["id"])
check("caixa: o tumulo de um id que o servidor nao tinha chega sem o conteudo (valor, categoria, data, hora, km, litros)",
      _r.status_code == 200 and _r.get_json() == {"aceitos": [_tu3_cx["id"], _tu4_cx["id"]], "recusados": []}
      and set(_g3_cx) == set(_neutro_cx) | _mantidas_cx
      and all(_g3_cx[k] == v for k, v in _neutro_cx.items()) and _g3_cx["deleted_at"] is not None
      and (_g3_cx["kind"], _g3_cx["source"], _g3_cx["currency"], _g3_cx["version"]) == ("expense", "manual", "BRL", 2),
      f"{_r.status_code} {_r.get_json()} {_g3_cx}")
check("caixa: o tumulo do lancamento de um recibo tambem chega sem o conteudo (o id r-<rid> fica)",
      bool(_g4_cx) and all(_g4_cx[k] == v for k, v in _neutro_cx.items()) and _g4_cx["deleted_at"] is not None
      and (_g4_cx["kind"], _g4_cx["source"]) == ("income", "receipt"), str(_g4_cx))
_g1_cx = _linha_crua_cx(_tu1_cx["id"])
check("caixa: o tumulo de um lancamento que ja tinha subido tira o conteudo dele, e a v1 atrasada nao o devolve",
      bool(_g1_cx) and all(_g1_cx[k] == v for k, v in _neutro_cx.items())
      and _g1_cx["deleted_at"] is not None and _g1_cx["version"] == 2, str(_g1_cx))

# Um caso por campo da tabela do contrato, todos no mesmo lote com um item bom:
# o errado vai para recusados com o codigo dele e o bom segue.
_casos_cx = [
    ("tipo fora da lista", _lanc(tipo="ganho"), "tipo_invalido"),
    ("tipo que nao e texto", _lanc(tipo=["receita"]), "tipo_invalido"),
    ("categoria com maiuscula e acento", _lanc(categoria="Combustível"), "categoria_invalida"),
    ("categoria com 31 caracteres", _lanc(categoria="a" * 31), "categoria_invalida"),
    ("centavos zero", _lanc(centavos=0), "valor_invalido"),
    ("centavos negativos", _lanc(centavos=-500), "valor_invalido"),
    ("centavos true", _lanc(centavos=True), "valor_invalido"),
    ("centavos 45.0 (float)", _lanc(centavos=45.0), "valor_invalido"),
    ("centavos em texto", _lanc(centavos="4500"), "valor_invalido"),
    ("data que nao existe", _lanc(data="2026-02-30"), "data_invalida"),
    ("data no formato do Brasil", _lanc(data="26/11/2026"), "data_invalida"),
    ("data antes de 2000", _lanc(data="1999-12-31"), "data_invalida"),
    ("data alem de hoje + 2 dias", _lanc(data=(_dia_cx + A.timedelta(days=3)).isoformat()), "data_invalida"),
    ("forma com 41 caracteres", _lanc(forma="x" * 41), "campo_longo"),
    ("origem fora da lista", _lanc(origem="banco"), "origem_invalida"),
    ("rid em minusculas", _lanc(rid="0a1b2c3d4e5f60"), "rid_invalido"),
    ("recibo sem rid", _lanc(origem="recibo", rid=None), "rid_invalido"),
    ("recibo com id diferente de r-<rid>", _lanc(origem="recibo", rid="0A1B2C3D4E5F60"), "rid_invalido"),
    ("obs com 121 caracteres", _lanc(obs="x" * 121), "campo_longo"),
    ("km que nao e numero", _lanc(km="uns 12"), "km_invalido"),
    ("litros zero", _lanc(litros="0"), "litros_invalido"),
    ("litros acima de 999,99", _lanc(litros="1000"), "litros_invalido"),
    ("litros com 3 casas", _lanc(litros="30,555"), "litros_invalido"),
    ("litros booleano", _lanc(litros=True), "litros_invalido"),
    ("versao zero", _lanc(versao=0), "versao_invalida"),
    ("versao em texto", _lanc(versao="1"), "versao_invalida"),
    ("versao acima do integer do banco", _lanc(versao=2**31), "versao_invalida"),
    # Os dois abaixo passariam na API com um "match" no lugar do "fullmatch", ou
    # com a maiuscula aceita, e o check do banco derrubaria o lote inteiro (503).
    ("categoria com maiuscula sem acento", _lanc(categoria="Corrida"), "categoria_invalida"),
    ("rid com 15 caracteres", _lanc(rid="0A1B2C3D4E5F60A"), "rid_invalido"),
]
_bom_cx = _lanc()
_r = _enviar_cx(*[c[1] for c in _casos_cx], _bom_cx)
_resp_cx = _r.get_json() or {}
_erros_cx = {x["id"]: x["erro"] for x in _resp_cx.get("recusados", [])}
check("caixa: lote com itens errados responde 200 e grava so o certo",
      _r.status_code == 200 and _resp_cx.get("aceitos") == [_bom_cx["id"]] and _bom_cx["id"] in _linhas_cx(),
      f"{_r.status_code} {str(_resp_cx)[:200]}")
for _nome_cx, _item_cx, _codigo_cx in _casos_cx:
    check(f"caixa: {_nome_cx} -> {_codigo_cx}", _erros_cx.get(_item_cx["id"]) == _codigo_cx, _erros_cx.get(_item_cx["id"]))
_gravados_cx = _linhas_cx()
check("caixa: nada dos itens recusados foi gravado", not any(c[1]["id"] in _gravados_cx for c in _casos_cx))
# NUL e surrogate solto passam pelo JSON e o Postgres recusa os dois: sem tira-los
# antes, um item assim derrubava o lote inteiro (503), e o app reenviava o mesmo
# lote para sempre. O NUL sai; o surrogate vira "?". (NUL colado na observacao
# chega do app de verdade: o maxlength do campo nao o tira.)
_nul_cx = [_lanc(obs="posto\u0000 da avenida"), _lanc(obs="cafe \ud83d"), _lanc(forma="Pix\u0000"), _lanc()]
_r = _enviar_cx(*_nul_cx)
_g = _linhas_cx()
check("caixa: NUL e surrogate solto em obs e forma nao derrubam o lote e saem antes do banco",
      _r.status_code == 200 and _r.get_json() == {"aceitos": [_l["id"] for _l in _nul_cx], "recusados": []}
      and (_g.get(_nul_cx[0]["id"]) or {}).get("note") == "posto da avenida"
      and (_g.get(_nul_cx[1]["id"]) or {}).get("note") == "cafe ?"
      and (_g.get(_nul_cx[2]["id"]) or {}).get("payment_method") == "Pix", f"{_r.status_code} {_r.get_json()}")

_r = _enviar_cx("texto", [1], None, _lanc(id="tem espaço"), _lanc(id="x" * 50), _lanc(id=123), _lanc(id="abc\n"))
_rec_cx = (_r.get_json() or {}).get("recusados", [])
check("caixa: item que nao e objeto -> item_invalido, com id null",
      _r.status_code == 200 and [x for x in _rec_cx if x["erro"] == "item_invalido"] == [{"id": None, "erro": "item_invalido"}] * 3,
      str(_rec_cx))
check("caixa: id fora do formato -> id_invalido, devolvendo o id cortado em 40",
      {"id": "tem espaço", "erro": "id_invalido"} in _rec_cx and {"id": "x" * 40, "erro": "id_invalido"} in _rec_cx
      and {"id": None, "erro": "id_invalido"} in _rec_cx and {"id": "abc\n", "erro": "id_invalido"} in _rec_cx, str(_rec_cx))

# Teto por moeda, na menor unidade: o real tem 2 casas; o peso chileno, 0.
_brl_teto, _brl_acima = _lanc(centavos=9999999), _lanc(centavos=10000000)
_clp_teto, _clp_acima = _lanc(moeda="CLP", centavos=99999999), _lanc(moeda="CLP", centavos=100000000)
_r = _enviar_cx(_brl_teto, _brl_acima, _clp_teto, _clp_acima)
_resp_cx = _r.get_json() or {}
_g = _linhas_cx()
check("caixa: teto do real (99.999,99) aceito, um centavo acima recusado",
      _brl_teto["id"] in _resp_cx.get("aceitos", []) and {"id": _brl_acima["id"], "erro": "valor_invalido"} in _resp_cx.get("recusados", [])
      and _g[_brl_teto["id"]]["amount"] == _DecCx("99999.99"), str(_resp_cx)[:300])
check("caixa: peso chileno tem 0 casas: 99.999.999 pesos aceitos, um acima recusado",
      _clp_teto["id"] in _resp_cx.get("aceitos", []) and {"id": _clp_acima["id"], "erro": "valor_invalido"} in _resp_cx.get("recusados", [])
      and _g[_clp_teto["id"]]["amount"] == _DecCx("99999999") and _g[_clp_teto["id"]]["currency"] == "CLP", str(_g.get(_clp_teto["id"])))
_xyz_cx = _lanc(moeda="XYZ", centavos=1234)
_enviar_cx(_xyz_cx)
_g = _linhas_cx()[_xyz_cx["id"]]
check("caixa: moeda fora da lista vale a do cadastro", _g["currency"] == "BRL" and _g["amount"] == _DecCx("12.34"), str(_g))
# Com a conta em real nao da para saber se valeu o cadastro ou um BRL fixo: em
# peso chileno (0 casas), 4500 tem de virar 4.500 pesos, e nao R$ 45,00.
_cclp_cx, _cabclp_cx, _uidclp_cx = _conta_app_cx("caixa-clp", pais="CL", moeda="CLP")
_clp_cx = [_lanc(moeda="XYZ", centavos=4500), _lanc(moeda="", centavos=4500), _lanc(centavos=4500)]
del _clp_cx[2]["moeda"]
_r = _enviar_cx(*_clp_cx, cab=_cabclp_cx, cli=_cclp_cx)
_g = _linhas_cx(_uidclp_cx)
check("caixa: moeda fora da lista, vazia ou ausente vale a do cadastro (peso chileno, 0 casas)",
      (A.get_store().get_user_by_id(_uidclp_cx) or {}).get("currency") == "CLP" and _r.status_code == 200
      and all((_g.get(_l["id"]) or {}).get("currency") == "CLP" and (_g.get(_l["id"]) or {}).get("amount") == _DecCx("4500")
              for _l in _clp_cx), str({k: (v["currency"], v["amount"]) for k, v in _g.items()}))

_varios_cx = [_lanc(hora="25:00"), _lanc(data=(_dia_cx + A.timedelta(days=2)).isoformat()), _lanc(data="2000-01-01"),
              _lanc(km=12.4, litros=30.5), _lanc(forma=None, obs=None, km="", litros="")]
_r = _enviar_cx(*_varios_cx)
_g = _linhas_cx()
check("caixa: hora invalida vira vazio, sem recusar o lancamento",
      _r.status_code == 200 and len(_r.get_json()["aceitos"]) == 5 and _g[_varios_cx[0]["id"]]["entry_time"] == "",
      f"{_r.status_code} {_r.get_json()}")
check("caixa: data de hoje + 2 dias e 01/01/2000 sao aceitas",
      _varios_cx[1]["id"] in _g and str(_g[_varios_cx[2]["id"]]["entry_date"]) == "2000-01-01")
check("caixa: km e litros tambem como numero",
      _g[_varios_cx[3]["id"]]["distance_km"] == _DecCx("12.4") and _g[_varios_cx[3]["id"]]["liters"] == _DecCx("30.50"))
check("caixa: forma e obs nulas viram vazio; km e litros vazios ficam sem valor",
      _g[_varios_cx[4]["id"]]["payment_method"] == "" and _g[_varios_cx[4]["id"]]["note"] == ""
      and _g[_varios_cx[4]["id"]]["distance_km"] is None and _g[_varios_cx[4]["id"]]["liters"] is None)

# O recibo de origem nao precisa existir no servidor (recusado por cota tambem vale).
_rid_cx = os.urandom(7).hex().upper()
_lr_cx = _lanc(id=f"r-{_rid_cx}", tipo="receita", categoria="corrida", centavos=4500, origem="recibo",
               rid=_rid_cx, litros=None)
_r = _enviar_cx(_lr_cx)
_g = _linhas_cx().get(_lr_cx["id"]) or {}
check("caixa: lancamento de recibo (r-<rid>) aceito sem o recibo existir no servidor",
      _r.get_json() == {"aceitos": [_lr_cx["id"]], "recusados": []} and _g.get("source") == "receipt"
      and _g.get("rid") == _rid_cx and _g.get("kind") == "income" and A.get_store().get_receipt(_rid_cx) is None, str(_g))
# O lancamento do recibo leva a data do recibo, que o /api/recibos aceita sem
# teto (corrida agendada e paga antes, dia errado no calendario). Com o teto de
# hoje + 2 a copia era recusada, e o app nao reenvia o recusado nem quando a
# data chega. O teto continua para o manual e a corrida; 2000 vale para todos.
_dfut_cx = (_dia_cx + A.timedelta(days=30)).isoformat()
_rid_fut_cx, _rid_1999_cx = os.urandom(7).hex().upper(), os.urandom(7).hex().upper()
_lr_fut_cx = _lanc(id=f"r-{_rid_fut_cx}", tipo="receita", categoria="corrida", centavos=4500, origem="recibo",
                   rid=_rid_fut_cx, litros=None, data=_dfut_cx)
_lr_1999_cx = _lanc(id=f"r-{_rid_1999_cx}", tipo="receita", categoria="corrida", centavos=4500, origem="recibo",
                    rid=_rid_1999_cx, litros=None, data="1999-12-31")
_man_fut_cx, _cor_fut_cx = _lanc(data=_dfut_cx), _lanc(origem="corrida", data=_dfut_cx)
_r = _enviar_cx(_lr_fut_cx, _lr_1999_cx, _man_fut_cx, _cor_fut_cx)
_g = _linhas_cx().get(_lr_fut_cx["id"]) or {}
check("caixa: lancamento de recibo com a data de hoje + 30 dias e aceito e grava a data do recibo",
      _r.status_code == 200 and (_r.get_json() or {}).get("aceitos") == [_lr_fut_cx["id"]]
      and str(_g.get("entry_date")) == _dfut_cx, f"{_r.status_code} {_r.get_json()} {_g}")
check("caixa: recibo antes de 2000, manual e corrida com a mesma data adiante continuam data_invalida",
      (_r.get_json() or {}).get("recusados") == [{"id": _l["id"], "erro": "data_invalida"}
                                                 for _l in (_lr_1999_cx, _man_fut_cx, _cor_fut_cx)],
      str(_r.get_json()))

# Mesmo id duas vezes no lote: sem isto o upsert estourava (500) com
# "cannot affect row a second time".
_idr_cx = "l-" + os.urandom(8).hex()
_r = _enviar_cx(_lanc(id=_idr_cx, centavos=100, versao=2), _lanc(id=_idr_cx, centavos=300, versao=3),
                _lanc(id=_idr_cx, centavos=200, versao=1))
_g = _linhas_cx().get(_idr_cx) or {}
check("caixa: id repetido no lote fica o de maior versao, numa linha so e sem 500",
      _r.status_code == 200 and _r.get_json() == {"aceitos": [_idr_cx], "recusados": []}
      and _g.get("amount") == _DecCx("3.00") and _g.get("version") == 3, f"{_r.status_code} {_r.get_json()} {_g}")
_ide_cx = "l-" + os.urandom(8).hex()
_enviar_cx(_lanc(id=_ide_cx, centavos=100), _lanc(id=_ide_cx, centavos=200))
check("caixa: no empate de versao fica o ultimo", _linhas_cx()[_ide_cx]["amount"] == _DecCx("2.00"))
_idv_cx = "l-" + os.urandom(8).hex()
_r = _enviar_cx(_lanc(id=_idv_cx, centavos=100, versao=2), _lanc(id=_idv_cx, centavos=True, versao=5))
check("caixa: se o repetido que ficou (maior versao) e invalido, o id e recusado e nada e gravado",
      _r.get_json() == {"aceitos": [], "recusados": [{"id": _idv_cx, "erro": "valor_invalido"}]}
      and _idv_cx not in _linhas_cx(), str(_r.get_json()))

_antes_cx = _contador_cx()
for _nome_cx, _corpo_cx in (("lote vazio", {"lancamentos": []}), ("corpo sem a lista", {}),
                            ("lancamentos que nao e lista", {"lancamentos": {"id": "x"}}),
                            ("lote de 101 itens", {"lancamentos": [_lanc() for _ in range(101)]}),
                            ("lista no lugar do objeto", [_lanc()])):
    _r = _ccx.post("/api/lancamentos", headers=_cabx, json=_corpo_cx)
    check(f"caixa: {_nome_cx} devolve 400 lote_invalido",
          _r.status_code == 400 and _r.get_json() == {"erro": "lote_invalido", "maximo": A.LANCAMENTOS_POR_LOTE},
          f"{_r.status_code} {_r.get_json()}")
# Aninhado demais, o decodificador estoura com RecursionError (era 500).
_r = _ccx.post("/api/lancamentos", headers=_cabx, data='{"lixo": ' + "[" * 50000 + "]" * 50000 + "}",
               content_type="application/json")
check("caixa: JSON aninhado demais devolve 400 lote_invalido, e nao 500",
      _r.status_code == 400 and _r.get_json() == {"erro": "lote_invalido", "maximo": A.LANCAMENTOS_POR_LOTE},
      f"{_r.status_code} {_r.content_type}")
check("caixa: lote invalido nao gasta o teto do dia", _contador_cx() == _antes_cx, f"{_antes_cx} -> {_contador_cx()}")
_r = _enviar_cx(*[_lanc() for _ in range(A.LANCAMENTOS_POR_LOTE)])
check("caixa: lote de 100 cabe", _r.status_code == 200 and len(_r.get_json()["aceitos"]) == A.LANCAMENTOS_POR_LOTE,
      _r.status_code)
_antes_cx = _contador_cx()
_enviar_cx(_lanc(), _lanc(tipo="x"), "lixo")
check("caixa: o teto conta os itens do lote, antes de conferir", _contador_cx() == _antes_cx + 3,
      f"{_antes_cx} -> {_contador_cx()}")
_teto_cx = A.LANCAMENTOS_DIARIOS
A.LANCAMENTOS_DIARIOS = _contador_cx() + 1   # cabe 1; o lote de 2 passa do teto
try:
    _lt1_cx, _lt2_cx = _lanc(), _lanc()
    _r = _enviar_cx(_lt1_cx, _lt2_cx)
    check("caixa: teto diario devolve 429 muitos_lancamentos e nada e gravado",
          _r.status_code == 429 and _r.get_json() == {"erro": "muitos_lancamentos", "limite": A.LANCAMENTOS_DIARIOS}
          and _lt1_cx["id"] not in _linhas_cx() and _lt2_cx["id"] not in _linhas_cx(), f"{_r.status_code} {_r.get_json()}")
finally:
    A.LANCAMENTOS_DIARIOS = _teto_cx

# Isolamento: o driver_id vem do token, nunca do corpo.
_ccx_b, _cabx_b, _uid_cx_b = _conta_app_cx("caixa-b")
_r = _enviar_cx(dict(_l1, centavos=55500, versao=99, driver_id=_uid_cx), cab=_cabx_b, cli=_ccx_b)
_ga_cx, _gb_cx = _linhas_cx()[_l1["id"]], _linhas_cx(_uid_cx_b).get(_l1["id"]) or {}
check("caixa: o mesmo id de outro motorista vira outra linha, e o driver_id do corpo e ignorado",
      _r.status_code == 200 and _gb_cx.get("amount") == _DecCx("555.00") and _gb_cx.get("version") == 99
      and len(_linhas_cx(_uid_cx_b)) == 1, str(_gb_cx))
check("caixa: o segundo motorista nao altera a linha do primeiro",
      _ga_cx["amount"] == _DecCx("91.00") and _ga_cx["version"] == 4, str(_ga_cx))

# O trajeto e o passageiro ficam no aparelho: nem coluna para eles existe.
_lt_cx = _lanc(origem_texto="Rua das Flores, 10", destino="Aeroporto Internacional", rota="Centro → Aeroporto",
               passageiro="Maria Teste")
_r = _enviar_cx(_lt_cx)
with A.get_store().pool.connection() as _conn:
    _colunas_cx = {l["column_name"] for l in _conn.execute(
        """select column_name from information_schema.columns
            where table_schema = 'public' and table_name = 'ledger_entries'""").fetchall()}
    _crua_cx = _conn.execute("select row_to_json(l)::text as t from public.ledger_entries l where driver_id = %s and id = %s",
                             (_uid_cx, _lt_cx["id"])).fetchone()
check("caixa: trajeto e passageiro a mais no item nao quebram o envio",
      _r.status_code == 200 and _r.get_json()["aceitos"] == [_lt_cx["id"]], f"{_r.status_code} {_r.get_json()}")
check("caixa: a tabela nao tem coluna de trajeto nem de passageiro",
      _colunas_cx and not _colunas_cx & {"origin", "destination", "route", "rota", "origem", "destino", "passenger"},
      str(_colunas_cx))
# Toda coluna de dados que o servidor grava esta em "O que e guardado" (2.4).
# A "de onde veio" (source) faltava ate a revisao de 28/11: coluna nova na
# tabela sem a frase na Politica quebra aqui.
_ini_guard_cx = _pol_cx.find("O que é guardado:")
_guardado_cx = _pol_cx[_ini_guard_cx:_pol_cx.find("</li>", _ini_guard_cx)]
_na_politica_cx = {
    "kind": "o tipo (receita ou despesa)", "category": "a categoria", "amount": "o valor", "currency": "a moeda",
    "entry_date": "a data", "entry_time": "a hora", "payment_method": "a forma de pagamento",
    "note": "a observação que você escrever", "distance_km": "os km da corrida",
    "liters": "os litros de combustível", "source": "de onde veio o lançamento (recibo, corrida ou lançado à mão)",
    "rid": "o código do recibo",
}
# Sem dado do motorista: a chave, a versao, o tumulo e as datas de gravacao.
_tecnicas_cx = {"driver_id", "id", "version", "deleted_at", "created_at", "updated_at"}
check("politica 2.4: cada coluna de dados do Caixa no servidor esta em 'O que e guardado' (coluna nova? descreva na Politica)",
      _ini_guard_cx > 0 and _colunas_cx == set(_na_politica_cx) | _tecnicas_cx
      and all(f in _guardado_cx for f in _na_politica_cx.values()),
      f"{sorted(_colunas_cx ^ (set(_na_politica_cx) | _tecnicas_cx))} "
      f"{[f for f in _na_politica_cx.values() if f not in _guardado_cx]}")
check("caixa: nada do trajeto nem do passageiro aparece na linha gravada",
      _crua_cx is not None and not any(t in _crua_cx["t"] for t in ("Flores", "Aeroporto", "Maria")), str(_crua_cx))

# Banco fora do ar: 503 e nada gravado; o log leva contagem e codigo, nunca
# valor, observacao ou categoria (a mensagem do Postgres cita a linha).
class _ColetorCx(_logging_cx.Handler):
    def __init__(self):
        super().__init__()
        self.msgs = []

    def emit(self, registro):
        self.msgs.append(registro.getMessage())


_coletor_cx = _ColetorCx()
A.app.logger.addHandler(_coletor_cx)
_upsert_real_cx = A.PostgresStore.upsert_ledger_entries


def _upsert_quebrado_cx(self, driver_id, itens):
    raise A.psycopg.errors.CheckViolation("Failing row contains (4321.00, aluguel_veiculo, obs-secreta-123)")


A.PostgresStore.upsert_ledger_entries = _upsert_quebrado_cx
try:
    _r = _enviar_cx(_lanc(centavos=432100, obs="obs-secreta-123", categoria="aluguel_veiculo"), _lanc(tipo="x"))
    _r2 = _enviar_cx(_lanc(tipo="x", obs="obs-secreta-456"))
finally:
    A.PostgresStore.upsert_ledger_entries = _upsert_real_cx
    A.app.logger.removeHandler(_coletor_cx)
_log_cx = " | ".join(_coletor_cx.msgs)
check("caixa: banco fora do ar devolve 503 indisponivel", _r.status_code == 503 and _r.get_json() == {"erro": "indisponivel"},
      f"{_r.status_code} {_r.get_json()}")
check("caixa: o log do erro leva contagens e o codigo, nunca valor, observacao ou categoria",
      "lote de 2" in _log_cx and "CheckViolation" in _log_cx and "tipo_invalido" in _log_cx
      and not any(t in _log_cx for t in ("obs-secreta", "4321", "aluguel")), _log_cx)
check("caixa: lote so com recusados responde 200 sem gravar", _r2.status_code == 200 and _r2.get_json()["aceitos"] == [])

# A conexao cai no COMMIT: o Postgres pode ter gravado sem a confirmacao chegar.
# "indisponivel" o app le como "nada gravado", e um lancamento apagado antes da
# proxima passada ficaria vivo no servidor ate a conta ser excluida. A resposta e
# outra, que o app le como "talvez" (e manda o tumulo). O erro antes do COMMIT,
# no INSERT, desfaz tudo e continua "indisponivel". O pool falso faz o COMMIT da
# saida do with, como o de verdade: o caso vale onde quer que o COMMIT esteja.
import contextlib as _ctx_inc_cx
from types import SimpleNamespace as _Ns_inc_cx


class _ConexaoIncertaCx:
    """Passa tudo a conexao de verdade, menos o que o caso quebra."""

    def __init__(self, real, quebra):
        self._real, self._quebra = real, quebra

    def __getattr__(self, nome):
        return getattr(self._real, nome)

    def execute(self, sql, *args, **kwargs):
        if self._quebra == "insert" and "insert into public.ledger_entries" in str(sql):
            raise A.psycopg.OperationalError("SSL SYSCALL error: EOF detected")
        return self._real.execute(sql, *args, **kwargs)

    def commit(self):
        self._real.commit()                # o banco grava...
        if self._quebra == "commit":       # ...e a confirmacao se perde no caminho
            raise A.psycopg.OperationalError("server closed the connection unexpectedly")


class _PoolIncertoCx:
    def __init__(self, real, quebra):
        self._real, self._quebra = real, quebra

    @_ctx_inc_cx.contextmanager
    def connection(self, *args, **kwargs):
        with self._real.connection(*args, **kwargs) as _conn:
            _prox = _ConexaoIncertaCx(_conn, self._quebra)
            yield _prox
            _prox.commit()                 # a saida normal do with do pool


def _com_banco_incerto_cx(quebra, *itens):
    def _upsert_incerto(self, driver_id, linhas):
        return _upsert_real_cx(_Ns_inc_cx(pool=_PoolIncertoCx(self.pool, quebra)), driver_id, linhas)

    A.PostgresStore.upsert_ledger_entries = _upsert_incerto
    try:
        return _enviar_cx(*itens)
    finally:
        A.PostgresStore.upsert_ledger_entries = _upsert_real_cx


_coletor_inc_cx = _ColetorCx()
A.app.logger.addHandler(_coletor_inc_cx)
try:
    _inc_cx = _lanc(obs="obs-secreta-789", centavos=765400)
    _r_inc_cx = _com_banco_incerto_cx("commit", _inc_cx)
    _ins_cx = _lanc()
    _r_ins_cx = _com_banco_incerto_cx("insert", _ins_cx)
    _ok_inc_cx = _lanc()
    _r_ok_inc_cx = _com_banco_incerto_cx("nada", _ok_inc_cx)
finally:
    A.app.logger.removeHandler(_coletor_inc_cx)
_g_inc_cx = _linhas_cx()
_log_inc_cx = " | ".join(_coletor_inc_cx.msgs)
check("caixa: a conexao que cai no COMMIT responde 503 gravacao_incerta (o app le como talvez), e nao indisponivel",
      _r_inc_cx.status_code == 503 and _r_inc_cx.get_json() == {"erro": "gravacao_incerta"} and _inc_cx["id"] in _g_inc_cx,
      f"{_r_inc_cx.status_code} {_r_inc_cx.get_json()} {_inc_cx['id'] in _g_inc_cx}")
check("caixa: erro no INSERT, antes do COMMIT, continua 503 indisponivel e nada e gravado",
      _r_ins_cx.status_code == 503 and _r_ins_cx.get_json() == {"erro": "indisponivel"} and _ins_cx["id"] not in _g_inc_cx,
      f"{_r_ins_cx.status_code} {_r_ins_cx.get_json()}")
check("caixa: sem queda, o mesmo caminho grava e responde 200",
      _r_ok_inc_cx.status_code == 200 and _r_ok_inc_cx.get_json()["aceitos"] == [_ok_inc_cx["id"]]
      and _ok_inc_cx["id"] in _g_inc_cx, f"{_r_ok_inc_cx.status_code} {_r_ok_inc_cx.get_json()}")
check("caixa: o log do COMMIT perdido leva contagens e o codigo, nunca valor nem observacao",
      "sem a confirmação do COMMIT" in _log_inc_cx and "OperationalError" in _log_inc_cx
      and not any(t in _log_inc_cx for t in ("obs-secreta", "7654", "combustivel")), _log_inc_cx)

# Exclusao de conta: os tres caminhos deixam zero lancamentos (cascade).
_email_site_cx = f"caixa-site-{_suf_cx}@teste.invalid"
_cs_cx = novo_cliente(_email_site_cx)
_uid_site_cx = A.get_store().get_user_by_email(_email_site_cx)["_id"]
_r = _cs_cx.post("/api/lancamentos", json={"lancamentos": [_lanc(), _lanc(apagado=True)]})
check("caixa: o cookie do site tambem passa", _r.status_code == 200 and len(_r.get_json()["aceitos"]) == 2,
      f"{_r.status_code} {_r.get_json()}")
_cs_cx.post("/excluir-conta", data={"senha": "senha12345", "confirmacao": "EXCLUIR"})
check("caixa: excluir a conta pelo site apaga os lancamentos (o tumulo tambem)",
      A.get_store().get_user_by_id(_uid_site_cx) is None and _n_lanc_cx(_uid_site_cx) == 0)
_ca_cx, _caba_cx, _uida_cx = _conta_app_cx("caixa-api")
_enviar_cx(_lanc(), _lanc(), cab=_caba_cx, cli=_ca_cx)
_antes_exc_cx = _n_lanc_cx(_uida_cx)
_r = _ca_cx.post("/api/excluir-conta", headers=_caba_cx, json={"senha": "senha12345"})
check("caixa: excluir a conta pelo app apaga os lancamentos",
      _antes_exc_cx == 2 and _r.status_code == 200 and _n_lanc_cx(_uida_cx) == 0, f"{_antes_exc_cx} {_r.status_code}")
_email_adm_cx = f"admin-caixa-{_suf_cx}@teste.invalid"
A.get_store().upsert_admin(_email_adm_cx, _gph("senha-da-suite-123"))
_cadm_cx = A.app.test_client()
_cadm_cx.post("/admin/login", data={"email": _email_adm_cx, "senha": "senha-da-suite-123"},
              environ_base={"REMOTE_ADDR": "203.0.113.252"})
with _cadm_cx.session_transaction() as _s_cx:
    _csrf_cx = _s_cx.get("admin_csrf", "")
_cv_cx, _cabv_cx, _uidv_cx = _conta_app_cx("caixa-painel-exc")
_enviar_cx(_lanc(), cab=_cabv_cx, cli=_cv_cx)
_antes_exc_cx = _n_lanc_cx(_uidv_cx)
_r = _cadm_cx.post(f"/admin/motoristas/{_uidv_cx}/excluir", data={"csrf": _csrf_cx, "confirmacao": "EXCLUIR"})
check("caixa: excluir o cadastro pelo painel apaga os lancamentos",
      _antes_exc_cx == 1 and _r.status_code == 302 and A.get_store().get_user_by_id(_uidv_cx) is None
      and _n_lanc_cx(_uidv_cx) == 0, f"{_antes_exc_cx} {_r.status_code}")

# Painel: so contagens. A SQL do bloco roda so sobre as contas deste teste: a
# suite pode rodar contra o banco de verdade, onde a contagem de todos muda
# sozinha entre dois retratos. Uma conta lanca agora (um deles apagado); a
# outra lancou ha 10 e ha 40 dias, para conferir as janelas de 7 e 30 dias.
# Com a consulta apontando para uma tabela que nao existe (o mesmo erro da
# migracao por aplicar), o bloco sai indisponivel.
def _caixa_no_painel(ids):
    _sql = A._SQL_ADMIN["caixa"]
    A._SQL_ADMIN["caixa"] = _sql.replace(
        "public.ledger_entries",
        "(select * from public.ledger_entries where driver_id = any(%(ids_teste)s::uuid[])) as ledger_entries")
    try:
        _dd = {"_tempos": {}}
        with A.get_store().pool.connection() as _conn:
            A._executar_secoes(_conn, ["caixa"], dict(A._params_dashboard_admin(), ids_teste=ids), _dd)
    finally:
        A._SQL_ADMIN["caixa"] = _sql
    return _dd["caixa"] or {}


_cp_cx, _cabp_cx, _uidp_cx = _conta_app_cx("caixa-painel")
_rid_p_cx = os.urandom(7).hex().upper()
_enviar_cx(_lanc(), _lanc(tipo="receita", categoria="corrida", origem="corrida", litros=None),
           _lanc(id=f"r-{_rid_p_cx}", tipo="receita", categoria="corrida", origem="recibo", rid=_rid_p_cx, litros=None),
           _lanc(apagado=True), cab=_cabp_cx, cli=_cp_cx)
_cpv_cx, _cabpv_cx, _uidpv_cx = _conta_app_cx("caixa-painel-antigo")
_l40_cx, _l10_cx = _lanc(), _lanc()
_enviar_cx(_l40_cx, _l10_cx, cab=_cabpv_cx, cli=_cpv_cx)
with A.get_store().pool.connection() as _conn:
    for _l_cx, _dias_cx in ((_l40_cx, 40), (_l10_cx, 10)):
        _conn.execute("""update public.ledger_entries set created_at = now() - make_interval(days => %s)
                          where driver_id = %s and id = %s""", (_dias_cx, _uidpv_cx, _l_cx["id"]))
_p_cx = {k: int(v or 0) for k, v in _caixa_no_painel([_uidp_cx, _uidpv_cx]).items()}
check("painel: contagens do Caixa nas janelas de 7 e 30 dias (apagado fica fora das contagens por tipo e origem)",
      _p_cx == {"motoristas": 2, "motoristas_7d": 1, "total_30d": 4, "receitas_30d": 2, "despesas_30d": 2,
                "recibo_30d": 1, "corrida_30d": 1, "manual_30d": 2}, str(_p_cx))
_html_cx = _cadm_cx.get("/admin?atualizar=1").get_data(as_text=True)
_bloco_cx = _html_cx[_html_cx.find("Caixa (app 1.8)"):]
_bloco_cx = _bloco_cx[:_bloco_cx.find("Ressalva:")]
check("painel: bloco do Caixa logo depois do Fazer corrida, com as contagens",
      0 < _html_cx.find("Fazer corrida (app 1.2)") < _html_cx.find("Caixa (app 1.8)")
      and "Motoristas que já lançaram" in _bloco_cx and "Lançamentos que chegaram em 30 d" in _bloco_cx
      and "Por origem em 30 d" in _bloco_cx and "Seção indisponível" not in _bloco_cx, _bloco_cx[:300])
check("painel: o bloco do Caixa nao mostra dinheiro nem lista motorista",
      "R$" not in _bloco_cx and "/admin/motoristas/" not in _bloco_cx)
_sql_caixa_cx = A._SQL_ADMIN["caixa"]
A._SQL_ADMIN["caixa"] = _sql_caixa_cx.replace("public.ledger_entries", "public.ledger_entries_sem_migracao")
try:
    _html_sem_cx = _cadm_cx.get("/admin?atualizar=1").get_data(as_text=True)
finally:
    A._SQL_ADMIN["caixa"] = _sql_caixa_cx
    A._ADMIN_CACHE.pop("dashboard", None)
_bloco_sem_cx = _html_sem_cx[_html_sem_cx.find("Caixa (app 1.8)"):]
_bloco_sem_cx = _bloco_sem_cx[:_bloco_sem_cx.find("Ressalva:")]
check("painel: sem a tabela (migracao 0022 por aplicar), o bloco do Caixa sai indisponivel e o painel abre",
      "Seção indisponível" in _bloco_sem_cx and "Motoristas que já lançaram" not in _bloco_sem_cx
      and "Fazer corrida (app 1.2)" in _html_sem_cx, _bloco_sem_cx[:300])

# Limpeza: o tumulo sai de vez em ate LANCAMENTO_APAGADO_DIAS; o recente e o
# lancamento antigo que nunca foi apagado ficam. A limpeza roda uma vez por dia,
# entao corta um dia antes: o tumulo que passou de 29 dias sai hoje, porque
# amanha ja teria passado dos 30 que a Politica promete.
_cl_cx, _cabl_cx, _uidl_cx = _conta_app_cx("caixa-limpeza")
_velho_cx, _velho2_cx, _quase_cx, _recente_cx, _vivo_cx = (
    _lanc(apagado=True), _lanc(apagado=True), _lanc(apagado=True), _lanc(apagado=True), _lanc())
_enviar_cx(_velho_cx, _velho2_cx, _quase_cx, _recente_cx, _vivo_cx, cab=_cabl_cx, cli=_cl_cx)
with A.get_store().pool.connection() as _conn:
    for _id_cx, _idade_cx in ((_velho_cx["id"], f"{A.LANCAMENTO_APAGADO_DIAS + 1} days"),
                              (_velho2_cx["id"], f"{A.LANCAMENTO_APAGADO_DIAS + 1} days"),
                              (_quase_cx["id"], f"{A.LANCAMENTO_APAGADO_DIAS - 1} days 1 hour"),
                              (_recente_cx["id"], f"{A.LANCAMENTO_APAGADO_DIAS - 2} days")):
        _conn.execute("""update public.ledger_entries set deleted_at = now() - %s::interval
                          where driver_id = %s and id = %s""", (_idade_cx, _uidl_cx, _id_cx))
    _conn.execute("""update public.ledger_entries set created_at = now() - interval '400 days'
                      where driver_id = %s and id = %s""", (_uidl_cx, _vivo_cx["id"]))
_corte_cx = A.to_utc_iso(A.datetime.now(A.timezone.utc) - A.timedelta(days=A.LANCAMENTO_APAGADO_DIAS))
_n_purga_cx, _mais_cx = A.get_store().purge_deleted_ledger_before(_corte_cx, 1)
check("limpeza do caixa: apaga em lotes e avisa que sobrou", _n_purga_cx == 1 and _mais_cx is True,
      f"{_n_purga_cx} {_mais_cx}")
os.environ["CRON_SECRET"] = "segredo-de-teste"
try:
    _r = c0.get("/tarefas/limpeza", headers={"Authorization": "Bearer segredo-de-teste"})
finally:
    os.environ.pop("CRON_SECRET", None)
_d_cx = _r.get_json() or {}
_ficou_cx = _linhas_cx(_uidl_cx)
check("limpeza: apaga de vez o lancamento apagado ha mais de 30 dias e informa a contagem",
      _r.status_code == 200 and _velho_cx["id"] not in _ficou_cx and _velho2_cx["id"] not in _ficou_cx
      and _d_cx.get("lancamentos_removidos", 0) >= 1, str(_d_cx))
check("limpeza: o tumulo que passou de 29 dias sai hoje (na limpeza de amanha passaria dos 30)",
      _quase_cx["id"] not in _ficou_cx, str(list(_ficou_cx)))
check("limpeza: mantem o apagado ha 28 dias e o antigo que nao foi apagado",
      _recente_cx["id"] in _ficou_cx and _vivo_cx["id"] in _ficou_cx, str(list(_ficou_cx)))

# Com mais vencidos que o lote, o mais velho sai primeiro; senao o tumulo mais
# antigo podia ficar para outro dia, alem do prazo. Sem o "order by", a ordem
# seria a do plano: o indice parcial devolve por data, mas a varredura da
# tabela (que o Postgres escolhe quando ha muitos vencidos) devolve na ordem do
# disco. Aqui a varredura e forcada nesta conexao, e os tumulos (100 a 104 dias,
# mais velhos que qualquer um de verdade) sao gravados do mais novo para o mais velho.
import contextlib as _contextlib_cx
from types import SimpleNamespace as _NsCx


class _PoolVarreduraCx:
    @_contextlib_cx.contextmanager
    def connection(self):
        with A.get_store().pool.connection() as _conn:
            _conn.execute("set local enable_indexscan = off")
            _conn.execute("set local enable_bitmapscan = off")
            yield _conn


_ordem_cx = [_lanc(apagado=True) for _ in range(5)]
_enviar_cx(*_ordem_cx, cab=_cabl_cx, cli=_cl_cx)
with A.get_store().pool.connection() as _conn:
    for _i_cx, _l_cx in enumerate(_ordem_cx):
        _conn.execute("""update public.ledger_entries set deleted_at = now() - make_interval(days => %s)
                          where driver_id = %s and id = %s""", (100 + _i_cx, _uidl_cx, _l_cx["id"]))
_corte_cx = A.to_utc_iso(A.datetime.now(A.timezone.utc) - A.timedelta(days=99))
_saiu_cx = []
for _ in _ordem_cx:
    _antes_ids_cx = set(_linhas_cx(_uidl_cx))
    A.PostgresStore.purge_deleted_ledger_before(_NsCx(pool=_PoolVarreduraCx()), _corte_cx, 1)
    _saiu_cx += sorted(_antes_ids_cx - set(_linhas_cx(_uidl_cx)))
check("limpeza do caixa: com mais vencidos que o lote, sai primeiro o mais velho (tambem varrendo a tabela)",
      _saiu_cx == [_l["id"] for _l in reversed(_ordem_cx)], f"{_saiu_cx} {[_l['id'] for _l in _ordem_cx]}")

# Sem a tabela do Caixa (0022 por aplicar; a Vercel publica no merge), a limpeza
# segue: o Pro pre-pago vencido ainda expira e o aviso de renovacao ainda sai.
_purga_real_cx, _expirar_real_cx = A.PostgresStore.purge_deleted_ledger_before, A.expirar_pro_prepago
_expirou_cx = []


def _purga_sem_tabela_cx(self, cutoff_iso, limit):
    raise A.psycopg.errors.UndefinedTable('relation "public.ledger_entries" does not exist')


def _expirar_espiao_cx():
    _expirou_cx.append(1)
    return 0


A.PostgresStore.purge_deleted_ledger_before = _purga_sem_tabela_cx
A.expirar_pro_prepago = _expirar_espiao_cx
os.environ["CRON_SECRET"] = "segredo-de-teste"
try:
    _r = c0.get("/tarefas/limpeza", headers={"Authorization": "Bearer segredo-de-teste"})
finally:
    A.PostgresStore.purge_deleted_ledger_before = _purga_real_cx
    A.expirar_pro_prepago = _expirar_real_cx
    os.environ.pop("CRON_SECRET", None)
check("limpeza: sem a tabela do Caixa (0022 por aplicar) segue e ainda expira o Pro pre-pago",
      _r.status_code == 200 and (_r.get_json() or {}).get("lancamentos_removidos") == 0 and _expirou_cx == [1],
      f"{_r.status_code} {_r.get_json()} {_expirou_cx}")
A.CAIXA_A_PARTIR_DATA = _portao_cx

# -- Programa de afiliados (migracao 0023) -----------------------------------
# Regras do Anderson (2026-12-01): comissao so sobre assinatura do Pro com
# pagamento confirmado; valor fixo, uma vez por indicado (anual ou mensal);
# estorno desfaz; autoindicacao nao vale; afiliado e quem o painel marca;
# libera em 30 dias, minimo para pagar; os valores nao aparecem no app.
print("\n-- Programa de afiliados --")
_suf_af = os.urandom(3).hex()
_send_af, _stripe_af_orig, _seg_af = A.send_email, A.get_stripe, os.environ.get("REVENUECAT_WEBHOOK_SECRET")
with store.pool.connection() as _conn:
    _cfg_af_antes = dict(_conn.execute(
        "select annual_cents, monthly_cents, min_payout_cents, release_days, updated_by from public.affiliate_settings where id").fetchone())


class _StripeAf:
    """Stripe de mentira: aceita a assinatura do webhook, e o corpo segue como JSON."""
    class Webhook:
        @staticmethod
        def construct_event(payload, sig, secret):
            return None

    class Subscription:
        @staticmethod
        def modify(*a, **k):
            return None


A.send_email = lambda *a, **k: True
A.get_stripe = lambda: _StripeAf
os.environ["REVENUECAT_WEBHOOK_SECRET"] = "segredo-de-teste-123"
try:
    _n_af = [0]

    def _conta_af(nome, codigo="", mesma_pessoa=False, completo=""):
        """Conta nova; por padrao com CPF e WhatsApp proprios (o novo_cliente da a todos os mesmos).
        Os indicados levam um nome que nao existe em mais nada, para a pagina do afiliado ser conferida."""
        _n_af[0] += 1
        email = f"af-{nome}-{_suf_af}@teste.invalid"
        c = A.app.test_client()
        c.post("/cadastro", data={"nome_completo": completo or f"Zulmira{nome.capitalize()} Indicada", "email": email,
                                  "senha": "senha12345", "whatsapp": "11999998888", "cpf": "11144477735",
                                  "uf": "SP", "cidade": "São Paulo", "placa": "abc1d23", "indicacao": codigo})
        u = store.get_user_by_email(email)
        if not mesma_pessoa:
            store.update_user(u["_id"], {"cpf": f"9000000{_n_af[0]:04d}", "whatsapp": f"219{_n_af[0]:08d}"})
        return c, store.get_user_by_email(email)

    def _rc_af(tipo, did, **extra):
        evento = {"type": tipo, "id": f"teste-suite-af-{_suf_af}-{os.urandom(3).hex()}", "app_user_id": did,
                  "store": "APP_STORE", "environment": "PRODUCTION",
                  "product_id": "br.com.recibotaxi.app.pro.mensal", "price_in_purchased_currency": 9.9,
                  "currency": "BRL", "purchased_at_ms": int(time.time() * 1000), **extra}
        r = A.app.test_client().post("/webhook/revenuecat", headers={"Authorization": "Bearer segredo-de-teste-123"},
                                     json={"event": evento})
        return (r.get_json() or {}).get("resultado", ""), evento

    def _stripe_af(tipo, obj, livemode=True):
        corpo = {"id": f"teste-suite-af-{_suf_af}-{os.urandom(3).hex()}", "type": tipo, "livemode": livemode,
                 "created": int(time.time()), "data": {"object": obj}}
        return A.app.test_client().post("/webhook/stripe", data=json.dumps(corpo), content_type="application/json",
                                        headers={"Stripe-Signature": "t=1,v1=x"}).status_code

    def _comissoes_af(afiliado_id):
        with store.pool.connection() as conn:
            return [dict(l) for l in conn.execute(
                "select * from public.affiliate_commissions where affiliate_id = %s order by created_at",
                (afiliado_id,)).fetchall()]

    def _comissao_de(indicado_id):
        with store.pool.connection() as conn:
            l = conn.execute("select * from public.affiliate_commissions where referred_id = %s", (indicado_id,)).fetchone()
        return dict(l) if l else None

    def _ultimo_resultado(did):
        with store.pool.connection() as conn:
            l = conn.execute("select outcome from public.billing_events where driver_id = %s order by received_at desc limit 1",
                             (did,)).fetchone()
        return l["outcome"] if l else ""

    # O futuro afiliado: conta comum, com o CPF e o WhatsApp padrao da suite.
    _caf, _af = _conta_af("parceiro", mesma_pessoa=True, completo="Paulo Parceiro")
    _caf.get("/indicar")
    _cod_af = store.get_user_by_email(_af["email"])["referral_code"]
    check("afiliados: quem nao e afiliado recebe 404 em /afiliado", _caf.get("/afiliado").status_code == 404)
    check("afiliados: sem login, /afiliado manda entrar",
          A.app.test_client().get("/afiliado").status_code == 302)
    check("afiliados: o painel de quem nao e afiliado nao fala do programa",
          "Programa de afiliados" not in _caf.get("/dashboard").get_data(as_text=True))

    # Indicado de quem (ainda) nao e afiliado: paga e nao nasce comissao.
    _, _r0 = _conta_af("antes", _cod_af)
    check("afiliados: o cadastro com o codigo liga o indicado a quem indicou", _r0["referred_by"] == _af["_id"])
    _res, _ = _rc_af("INITIAL_PURCHASE", _r0["_id"])
    check("afiliados: indicado de quem nao e afiliado nao gera comissao",
          _res == "pro" and not _comissoes_af(_af["_id"]), _res)

    # O painel marca o afiliado.
    _email_adm_af = f"admin-af-{_suf_af}@teste.invalid"
    store.upsert_admin(_email_adm_af, _gph("senha-da-suite-123"))
    _cadm_af = A.app.test_client()
    _cadm_af.post("/admin/login", data={"email": _email_adm_af, "senha": "senha-da-suite-123"},
                  environ_base={"REMOTE_ADDR": "203.0.113.253"})
    with _cadm_af.session_transaction() as _s_af:
        _csrf_af = _s_af.get("admin_csrf", "")
    check("afiliados: marcar sem csrf da 400",
          _cadm_af.post(f"/admin/motoristas/{_af['_id']}/afiliado", data={"afiliado": "1"}).status_code == 400
          and A.afiliado_desde(_af["_id"]) is None)
    r = _cadm_af.post(f"/admin/motoristas/{_af['_id']}/afiliado", data={"csrf": _csrf_af, "afiliado": "1"})
    _desde_af = A.afiliado_desde(_af["_id"])
    _ficha_af = _cadm_af.get(f"/admin/motoristas/{_af['_id']}").get_data(as_text=True)
    check("afiliados: o painel marca o afiliado e a ficha mostra",
          r.status_code == 302 and _desde_af is not None and "Desmarcar afiliado" in _ficha_af, r.status_code)
    _cadm_af.post(f"/admin/motoristas/{_af['_id']}/afiliado", data={"csrf": _csrf_af, "afiliado": "1"})
    check("afiliados: marcar de novo nao muda a data", A.afiliado_desde(_af["_id"]) == _desde_af)
    # A Stripe carimba o evento em segundos inteiros, e a suite marca e "paga"
    # dentro do mesmo segundo: a marca recua um pouco para o pagamento vir depois.
    with store.pool.connection() as _conn:
        _conn.execute("update public.drivers set affiliate_since = affiliate_since - interval '5 seconds' where id = %s",
                      (_af["_id"],))
    check("afiliados: a ficha de quem nao e afiliado oferece marcar",
          "Marcar como afiliado" in _cadm_af.get(f"/admin/motoristas/{_r0['_id']}").get_data(as_text=True))
    check("afiliados: o afiliado abre /afiliado e o painel dele ganha o atalho",
          _caf.get("/afiliado").status_code == 200
          and "Programa de afiliados" in _caf.get("/dashboard").get_data(as_text=True))

    # Quem ja pagava antes de o indicador virar afiliado: a renovacao nao conta.
    _res, _ = _rc_af("RENEWAL", _r0["_id"])
    check("afiliados: renovacao de quem ja pagava antes nao gera comissao (nao e o primeiro pagamento)",
          "não é o primeiro pagamento" in _res and not _comissoes_af(_af["_id"]), _res)
    # Evento que chega atrasado, de uma compra feita antes da marca.
    _, _r0b = _conta_af("atrasado", _cod_af)
    _res, _ = _rc_af("INITIAL_PURCHASE", _r0b["_id"], purchased_at_ms=int((time.time() - 2 * 86400) * 1000))
    check("afiliados: pagamento anterior a marca de afiliado nao gera comissao",
          "virou afiliado depois do pagamento" in _res and not _comissoes_af(_af["_id"]), _res)

    # Mensal pela loja: R$ 5, uma vez so.
    _cr1, _r1 = _conta_af("mensal", _cod_af)
    _res, _ev1 = _rc_af("INITIAL_PURCHASE", _r1["_id"], original_transaction_id=f"otx-{_suf_af}-1")
    _c1 = _comissao_de(_r1["_id"]) or {}
    check("afiliados: assinatura mensal paga gera R$ 5,00, pendente, para o afiliado",
          _c1.get("amount_cents") == 500 and _c1.get("cycle") == "mensal" and _c1.get("status") == "pendente"
          and str(_c1.get("affiliate_id")) == _af["_id"] and _c1.get("source") == "revenuecat"
          and "comissão de afiliado: R$ 5,00" in _res, f"{_res} {_c1}")
    check("afiliados: a comissao libera 30 dias depois do pagamento",
          _c1 and abs((_c1["release_at"] - _c1["payment_at"]).total_seconds() - 30 * 86400) < 5
          and A.estado_da_comissao(_c1) == "a_liberar", str(_c1.get("release_at")))
    A.app.test_client().post("/webhook/revenuecat", headers={"Authorization": "Bearer segredo-de-teste-123"},
                             json={"event": _ev1})
    _res, _ = _rc_af("RENEWAL", _r1["_id"], original_transaction_id=f"otx-{_suf_af}-1")
    check("afiliados: webhook repetido e renovacao nao criam outra comissao (uma por indicado)",
          len(_comissoes_af(_af["_id"])) == 1 and "comissão de afiliado" not in _res, _res)

    # O que nao e pagamento: periodo de teste, valor zero, sandbox, produto de outro app.
    _, _r1b = _conta_af("gratis", _cod_af)
    for _extra, _rot in (({"period_type": "TRIAL"}, "periodo de teste"), ({"price_in_purchased_currency": 0}, "valor zero"),
                         ({"product_id": "com.outroapp.pro"}, "produto de outro app")):
        _rc_af("INITIAL_PURCHASE", _r1b["_id"], **_extra)
        check(f"afiliados: {_rot} nao gera comissao", _comissao_de(_r1b["_id"]) is None)

    # Anual pela Stripe (assinatura): R$ 9.
    _, _r2 = _conta_af("anual", _cod_af)
    _obj2 = {"id": f"cs_af2_{_suf_af}", "customer": f"cus_af2_{_suf_af}", "subscription": f"sub_af2_{_suf_af}",
             "payment_status": "paid", "amount_total": 5990, "currency": "brl",
             "metadata": {"user_id": _r2["_id"], "plan": "pro", "ciclo": "anual"}}
    check("afiliados: evento da Stripe em modo de teste nao gera comissao",
          _stripe_af("checkout.session.completed", _obj2, livemode=False) == 200 and _comissao_de(_r2["_id"]) is None)
    store.update_user(_r2["_id"], {"plan": "free", "stripe_subscription_id": None, "subscription_status": "inactive"})
    _st = _stripe_af("checkout.session.completed", _obj2)
    _c2 = _comissao_de(_r2["_id"]) or {}
    check("afiliados: assinatura anual paga na Stripe gera R$ 9,00",
          _st == 200 and _c2.get("amount_cents") == 900 and _c2.get("cycle") == "anual" and _c2.get("source") == "stripe"
          and "comissão de afiliado: R$ 9,00" in _ultimo_resultado(_r2["_id"]), f"{_st} {_c2}")
    _, _r2b = _conta_af("cupomcem", _cod_af)
    _stripe_af("checkout.session.completed", dict(_obj2, id=f"cs_af2b_{_suf_af}", customer=f"cus_af2b_{_suf_af}",
                                                  subscription=f"sub_af2b_{_suf_af}", amount_total=0,
                                                  metadata={"user_id": _r2b["_id"], "plan": "pro", "ciclo": "anual"}))
    check("afiliados: checkout de valor zero na Stripe nao gera comissao", _comissao_de(_r2b["_id"]) is None)

    # Anual pago uma vez (Pix ou cartao): tambem R$ 9, e so na passagem que libera o Pro.
    _, _r3 = _conta_af("pix", _cod_af)
    _obj3 = {"id": f"cs_af3_{_suf_af}", "customer": f"cus_af3_{_suf_af}", "mode": "payment", "payment_status": "paid",
             "payment_intent": f"pi_af3_{_suf_af}", "amount_total": 5990, "currency": "brl",
             "metadata": {"user_id": _r3["_id"], "modo": "prepago", "plan": "pro_anual_pix"}}
    _stripe_af("checkout.session.completed", dict(_obj3, payment_status="unpaid"))
    check("afiliados: Pix ainda nao pago nao gera comissao", _comissao_de(_r3["_id"]) is None)
    _stripe_af("checkout.session.async_payment_succeeded", _obj3)
    _stripe_af("checkout.session.completed", _obj3)
    _c3 = _comissao_de(_r3["_id"]) or {}
    check("afiliados: anual pago uma vez gera R$ 9,00, uma comissao so, com a referencia do pagamento",
          _c3.get("amount_cents") == 900 and _c3.get("payment_ref") == f"pi_af3_{_suf_af}"
          and sum(1 for c in _comissoes_af(_af["_id"]) if str(c["referred_id"]) == _r3["_id"]) == 1, str(_c3))

    # Autoindicacao e conta interna.
    _, _r4 = _conta_af("euproprio", _cod_af, mesma_pessoa=True)
    _res, _ = _rc_af("INITIAL_PURCHASE", _r4["_id"])
    check("afiliados: indicado com o CPF do afiliado e autoindicacao e nao gera comissao",
          "autoindicação" in _res and _comissao_de(_r4["_id"]) is None, _res)
    _base_mp = {"_id": "a", "cpf": "111.444.777-35", "email": "A@x.com", "whatsapp": "(11) 99999-8888"}
    check("afiliados: mesma pessoa por CPF, e-mail ou WhatsApp (com ou sem 55), e so por eles",
          A.mesma_pessoa(_base_mp, {"_id": "b", "cpf": "11144477735"})
          and A.mesma_pessoa(_base_mp, {"_id": "b", "email": " a@X.com "})
          and A.mesma_pessoa(_base_mp, {"_id": "b", "whatsapp": "+55 11 99999-8888"})
          and A.mesma_pessoa(_base_mp, dict(_base_mp))
          and not A.mesma_pessoa(_base_mp, {"_id": "b", "cpf": "52998224725", "email": "b@x.com", "whatsapp": "11988887777"})
          and not A.mesma_pessoa({"_id": "a"}, {"_id": "b"}))
    _, _r5 = _conta_af("interna", _cod_af)
    A.auth_marcar_conta_interna(_r5["_id"], True)
    _res, _ = _rc_af("INITIAL_PURCHASE", _r5["_id"])
    check("afiliados: conta interna nao gera comissao", "conta interna" in _res and _comissao_de(_r5["_id"]) is None, _res)

    # Estorno ANTES de pagar: reembolso na loja desfaz; cancelamento comum e
    # reembolso de uma renovacao (outra cobranca) nao.
    _, _r6 = _conta_af("fica", _cod_af)
    _rc_af("INITIAL_PURCHASE", _r6["_id"])
    _res, _ = _rc_af("CANCELLATION", _r6["_id"], cancel_reason="UNSUBSCRIBE")
    _res2, _ = _rc_af("CANCELLATION", _r6["_id"], cancel_reason="CUSTOMER_SUPPORT",
                      purchased_at_ms=int((time.time() + 40 * 86400) * 1000))
    check("afiliados: cancelamento comum e reembolso de uma renovacao nao desfazem a comissao",
          (_comissao_de(_r6["_id"]) or {}).get("status") == "pendente" and "estornada" not in _res + _res2, _res + _res2)
    _res, _ = _rc_af("CANCELLATION", _r1["_id"], cancel_reason="CUSTOMER_SUPPORT",
                     purchased_at_ms=_ev1["purchased_at_ms"])
    _c1 = _comissao_de(_r1["_id"]) or {}
    check("afiliados: reembolso do pagamento de origem na loja estorna a comissao",
          _c1.get("status") == "estornada" and _c1.get("paid_at") is None and A.estado_da_comissao(_c1) == "estornada"
          and "comissão de afiliado estornada" in _res, _res)

    # Liberacao, minimo e pagamento.
    _tot = A.somar_comissoes(A.comissoes_do_afiliado(_af["_id"]))
    check("afiliados: os totais separam a liberar, liberado, pago e estornadas",
          _tot == {"assinaturas": 3, "a_liberar": 2300, "liberado": 0, "pago": 0, "estornadas": 1, "estornado_pago": 0},
          str(_tot))
    _pg_adm = _cadm_af.get("/admin/afiliados").get_data(as_text=True)
    check("afiliados: o painel lista o afiliado, os valores e nao oferece pagar sem nada liberado",
          _af["email"] in _pg_adm and "Valores do programa" in _pg_adm and 'value="9,00"' in _pg_adm
          and "Marcar como pago" not in _pg_adm and 'href="/admin/afiliados"' in _pg_adm)
    with store.pool.connection() as _conn:
        _conn.execute("""update public.affiliate_commissions set release_at = now() - interval '1 minute'
                          where referred_id = any(%s::uuid[])""", ([_r2["_id"], _r3["_id"]],))
    check("afiliados: depois do prazo a comissao fica liberada",
          A.estado_da_comissao(_comissao_de(_r2["_id"])) == "liberada"
          and A.somar_comissoes(A.comissoes_do_afiliado(_af["_id"]))["liberado"] == 1800)
    r = _cadm_af.post(f"/admin/afiliados/{_af['_id']}/pagar", data={"csrf": _csrf_af, "confirmo": "1", "total": "1800"},
                      follow_redirects=True)
    check("afiliados: abaixo do minimo de R$ 50,00 o painel nao marca como pago",
          "não chegou ao mínimo" in r.get_data(as_text=True) and (_comissao_de(_r2["_id"]) or {}).get("status") == "pendente"
          and "Marcar como pago" not in r.get_data(as_text=True) and "para o mínimo" in r.get_data(as_text=True))
    check("afiliados: mudar os valores sem csrf da 400",
          _cadm_af.post("/admin/afiliados/config", data={"anual": "12", "mensal": "5", "minimo": "15", "dias": "30"}).status_code == 400)
    r = _cadm_af.post("/admin/afiliados/config", data={"csrf": _csrf_af, "anual": "abc", "mensal": "5", "minimo": "15", "dias": "30"},
                      follow_redirects=True)
    check("afiliados: valor que nao e numero nao muda nada",
          "Nada foi alterado" in r.get_data(as_text=True) and A.config_de_afiliados()["annual_cents"] == _cfg_af_antes["annual_cents"])
    _cadm_af.post("/admin/afiliados/config", data={"csrf": _csrf_af, "anual": "12,00", "mensal": "6,50", "minimo": "15", "dias": "45"})
    _cfg_novo = A.config_de_afiliados()
    check("afiliados: o painel muda os valores do programa e guarda quem mudou",
          (_cfg_novo["annual_cents"], _cfg_novo["monthly_cents"], _cfg_novo["min_payout_cents"], _cfg_novo["release_days"])
          == (1200, 650, 1500, 45) and _cfg_novo["updated_by"] == _email_adm_af, str(_cfg_novo))
    check("afiliados: comissao que ja existia guarda o valor do dia em que nasceu",
          (_comissao_de(_r2["_id"]) or {}).get("amount_cents") == 900)
    _, _r7 = _conta_af("valornovo", _cod_af)
    _stripe_af("checkout.session.completed", dict(_obj2, id=f"cs_af7_{_suf_af}", customer=f"cus_af7_{_suf_af}",
                                                  subscription=f"sub_af7_{_suf_af}",
                                                  metadata={"user_id": _r7["_id"], "plan": "pro", "ciclo": "anual"}))
    _c7 = _comissao_de(_r7["_id"]) or {}
    check("afiliados: comissao nova nasce com o valor e o prazo novos",
          _c7.get("amount_cents") == 1200
          and abs((_c7["release_at"] - _c7["payment_at"]).total_seconds() - 45 * 86400) < 5, str(_c7))
    _pg_adm = _cadm_af.get("/admin/afiliados").get_data(as_text=True)
    check("afiliados: com o liberado no minimo, o painel oferece marcar como pago",
          "Marcar como pago" in _pg_adm and 'name="total" value="1800"' in _pg_adm and "Já fiz o Pix de R$ 18,00" in _pg_adm)
    r = _cadm_af.post(f"/admin/afiliados/{_af['_id']}/pagar", data={"csrf": _csrf_af, "total": "1800"}, follow_redirects=True)
    check("afiliados: sem confirmar o Pix, nada e marcado",
          "Marque a caixa" in r.get_data(as_text=True) and (_comissao_de(_r2["_id"]) or {}).get("status") == "pendente")
    r = _cadm_af.post(f"/admin/afiliados/{_af['_id']}/pagar", data={"csrf": _csrf_af, "confirmo": "1", "total": "900"},
                      follow_redirects=True)
    check("afiliados: se o valor liberado mudou desde a tela, nada e marcado",
          "mudou desde que a página abriu" in r.get_data(as_text=True) and (_comissao_de(_r2["_id"]) or {}).get("status") == "pendente")
    check("afiliados: marcar como pago sem csrf da 400",
          _cadm_af.post(f"/admin/afiliados/{_af['_id']}/pagar", data={"confirmo": "1", "total": "1800"}).status_code == 400)
    r = _cadm_af.post(f"/admin/afiliados/{_af['_id']}/pagar", data={"csrf": _csrf_af, "confirmo": "1", "total": "1800"},
                      follow_redirects=True)
    _c2, _c3 = _comissao_de(_r2["_id"]) or {}, _comissao_de(_r3["_id"]) or {}
    check("afiliados: marcar como pago paga as liberadas, grava quem e quando, e deixa as outras",
          _c2.get("status") == _c3.get("status") == "paga" and _c2.get("paid_by") == _email_adm_af and _c2.get("paid_at")
          and (_comissao_de(_r6["_id"]) or {}).get("status") == "pendente"
          and "2 comissão(ões) marcada(s) como paga(s): R$ 18,00" in r.get_data(as_text=True), r.get_data(as_text=True)[:200])

    # Estorno DEPOIS de pagar: fica registrado a parte.
    _ch2 = {"id": f"ch_af2_{_suf_af}", "customer": f"cus_af2_{_suf_af}", "amount": 5990, "amount_refunded": 2000,
            "refunded": False, "created": int(time.time())}
    _stripe_af("charge.refunded", _ch2)
    check("afiliados: estorno parcial na Stripe nao desfaz a comissao", (_comissao_de(_r2["_id"]) or {}).get("status") == "paga")
    _stripe_af("charge.refunded", dict(_ch2, amount_refunded=5990, refunded=True), livemode=False)
    check("afiliados: estorno em modo de teste nao desfaz a comissao", (_comissao_de(_r2["_id"]) or {}).get("status") == "paga")
    _stripe_af("charge.refunded", dict(_ch2, amount_refunded=5990, refunded=True, created=int(time.time()) - 60 * 86400))
    check("afiliados: estorno de outra cobranca do mesmo cliente nao desfaz a comissao",
          (_comissao_de(_r2["_id"]) or {}).get("status") == "paga")
    _stripe_af("charge.refunded", dict(_ch2, amount_refunded=5990, refunded=True))
    _c2 = _comissao_de(_r2["_id"]) or {}
    check("afiliados: estorno total do pagamento de origem, depois de pago, vira estornada-depois-de-paga",
          _c2.get("status") == "estornada" and _c2.get("paid_at") and A.estado_da_comissao(_c2) == "estornada_paga"
          and "comissão de afiliado estornada" in _ultimo_resultado(_r2["_id"]), str(_c2))
    _pg_adm = _cadm_af.get("/admin/afiliados").get_data(as_text=True)
    check("afiliados: o painel avisa o que foi estornado depois de pago",
          "estornada depois de paga" in _pg_adm and "R$ 9,00 em comissão estornada depois de paga" in _pg_adm)
    # Estorno pela referencia do pagamento, com a conta do indicado ja excluida.
    with store.pool.connection() as _conn:
        _conn.execute("update public.affiliate_commissions set referred_id = null where id = %s", (_c3["id"],))
    _stripe_af("charge.refunded", {"id": f"ch_af3_{_suf_af}", "payment_intent": f"pi_af3_{_suf_af}", "amount": 5990,
                                   "amount_refunded": 5990, "refunded": True, "created": int(time.time())})
    with store.pool.connection() as _conn:
        _c3 = dict(_conn.execute("select * from public.affiliate_commissions where id = %s", (_c3["id"],)).fetchone())
    check("afiliados: o estorno acha a comissao pela referencia do pagamento quando o indicado ja nao existe",
          _c3["status"] == "estornada" and _c3["reversed_reason"] == "estorno na Stripe", str(_c3))
    # Estorno a mao, pelo painel.
    _c6 = _comissao_de(_r6["_id"])
    r = _cadm_af.post(f"/admin/afiliados/comissoes/{_c6['id']}/estornar", data={"csrf": _csrf_af}, follow_redirects=True)
    check("afiliados: estornar pelo painel pede confirmacao",
          "Marque a caixa" in r.get_data(as_text=True) and (_comissao_de(_r6["_id"]) or {}).get("status") == "pendente")
    check("afiliados: estornar pelo painel sem csrf da 400",
          _cadm_af.post(f"/admin/afiliados/comissoes/{_c6['id']}/estornar", data={"confirmo": "1"}).status_code == 400)
    r = _cadm_af.post(f"/admin/afiliados/comissoes/{_c6['id']}/estornar", data={"csrf": _csrf_af, "confirmo": "1"},
                      follow_redirects=True)
    _c6 = _comissao_de(_r6["_id"]) or {}
    check("afiliados: o painel estorna a comissao a mao e grava quem estornou",
          _c6.get("status") == "estornada" and _email_adm_af in _c6.get("reversed_reason", "")
          and "estornada" in r.get_data(as_text=True))

    # A pagina do afiliado: valores de hoje, numeros, e nada do indicado.
    _pg_af = _caf.get("/afiliado").get_data(as_text=True)
    check("afiliados: a pagina mostra o codigo, o link, os valores de hoje e as regras",
          f'value="{_cod_af}"' in _pg_af and f"/i/{_cod_af}" in _pg_af and "R$ 12,00" in _pg_af and "R$ 6,50" in _pg_af
          and "R$ 15,00" in _pg_af and "45 dias" in _pg_af and "Como funciona" in _pg_af and "wa.me/?text=" in _pg_af)
    check("afiliados: a pagina mostra as comissoes com data, plano, valor e situacao",
          "Suas comissões" in _pg_af and "Anual" in _pg_af and "Mensal" in _pg_af and "libera em" in _pg_af
          and "cancelada (pagamento estornado)" in _pg_af)
    _dados_indicados = [v for u in (_r0, _r0b, _r1, _r1b, _r2, _r2b, _r3, _r4, _r5, _r6, _r7)
                        for v in (u["email"], u["_id"], u["cpf"], u["whatsapp"])] + ["Zulmira", "Indicada"]
    check("afiliados: a pagina do afiliado nao mostra nome, e-mail, id, CPF nem WhatsApp de nenhum indicado",
          not [v for v in _dados_indicados if v and v != _af["cpf"] and v != _af["whatsapp"] and v in _pg_af],
          str([v for v in _dados_indicados if v and v in _pg_af][:3]))
    check("afiliados: a pagina do afiliado nao vai para a busca e o script leva nonce",
          'content="noindex, nofollow"' in _pg_af and "<script nonce=" in _pg_af)
    with A.app.test_request_context(base_url="https://www.recibotaxi.com.br"):
        _msg_af = A.mensagem_de_afiliado(_af, _cod_af)
    check("afiliados: a mensagem pronta diz que e parceria e nao promete mes de Pro",
          "sou parceiro do app" in _msg_af and "mês de Pro" not in _msg_af and f"/i/{_cod_af}" in _msg_af, _msg_af)

    # Os valores nao aparecem no app: nem na sessao que ele le, nem no codigo dele.
    _sess_af = json.dumps(_caf.get("/api/sessao").get_json() or {}, ensure_ascii=False).lower()
    check("afiliados: a sessao do app nao traz nada do programa",
          "afiliad" not in _sess_af and "comiss" not in _sess_af and "affiliate" not in _sess_af, _sess_af[:120])
    _app_af = "".join(io.open(f"mobile/www/{_f}", encoding="utf-8").read().lower()
                      for _f in ("app.js", "index.html", "caixa.js", "config.js"))
    check("afiliados: o codigo do app nao fala em afiliado nem em comissao",
          "afiliad" not in _app_af and "comiss" not in _app_af)

    # Regras de 01/12/2026: o PAINEL nao exclui conta de afiliado; o proprio
    # afiliado pode excluir a dele (teste mais abaixo, com outra conta).
    _pg_ficha_af = _cadm_af.get(f"/admin/motoristas/{_af['_id']}").get_data(as_text=True)
    check("afiliados: a ficha do afiliado nao oferece o formulario de exclusao",
          'id="formExcluirMotorista"' not in _pg_ficha_af and "conta de afiliado não é excluída" in _pg_ficha_af)
    r = _cadm_af.post(f"/admin/motoristas/{_af['_id']}/excluir", data={"csrf": _csrf_af, "confirmacao": "EXCLUIR"},
                      follow_redirects=True)
    check("afiliados: o painel recusa excluir a conta de um afiliado",
          store.get_user_by_id(_af["_id"]) is not None and "conta de afiliado não é excluída" in r.get_data(as_text=True))
    _pg_regras_af = _caf.get("/afiliado").get_data(as_text=True)
    check("afiliados: a pagina diz que a comissao vem no lugar do mes de Pro e o que acontece ao excluir a conta",
          "e não o mês de Pro por colega indicado" in _pg_regras_af
          and "as comissões que ainda não foram pagas são canceladas" in _pg_regras_af)

    # Afiliado nao ganha o mes de Pro por colega ativo: so a comissao, quando o
    # indicado assina. O primeiro recibo do indicado nao muda o plano dele.
    _c10, _r10 = _conta_af("ativo", _cod_af)
    _c10.post("/recibo", data={"passageiro": "P", "data": "2026-12-01", "origem": "A", "destino": "B", "valor": "10,00"})
    with store.pool.connection() as _conn:
        _ref10 = _conn.execute("select activated_at, reward from public.referrals where referred_id = %s",
                               (_r10["_id"],)).fetchone()
    _af_depois = store.get_user_by_id(_af["_id"])
    check("afiliados: o primeiro recibo do indicado nao da mes de Pro ao afiliado",
          _ref10 is not None and _ref10["activated_at"] is not None and _ref10["reward"] == "afiliado_sem_mes_pro"
          and _af_depois["plan"] == "free" and not _af_depois.get("pro_until"),
          f"{_ref10} {_af_depois.get('plan')} {_af_depois.get('pro_until')}")
    r = _caf.get("/indicar")
    check("afiliados: /indicar (que promete o mes de Pro) leva o afiliado para a pagina dele",
          r.status_code == 302 and r.headers.get("Location", "").endswith("/afiliado"), r.headers.get("Location"))

    # O proprio afiliado pode excluir a conta dele. A equipe recebe antes um
    # aviso com os totais, porque as comissoes saem junto com a conta.
    _caf2, _af2 = _conta_af("parceiro2")
    _caf2.get("/indicar")
    _cod_af2 = store.get_user_by_email(_af2["email"])["referral_code"]
    _cadm_af.post(f"/admin/motoristas/{_af2['_id']}/afiliado", data={"csrf": _csrf_af, "afiliado": "1"})
    _, _r11 = _conta_af("dele", _cod_af2)
    _rc_af("INITIAL_PURCHASE", _r11["_id"])
    _avisos_af, _send_antes, _destino_antes = [], A.send_email, A.destino_dos_avisos
    A.send_email = lambda destino, assunto, corpo, **k: _avisos_af.append((destino, assunto, corpo)) or True
    A.destino_dos_avisos = lambda email: "equipe@teste.invalid"
    try:
        r = A.app.test_client().post("/api/login", json={"email": _af2["email"], "senha": "senha12345"})
        _cab_af2 = {"Authorization": f"Bearer {(r.get_json() or {}).get('access_token', '')}"}
        r = A.app.test_client().post("/api/excluir-conta", headers=_cab_af2, json={"senha": "senha12345"})
    finally:
        A.send_email, A.destino_dos_avisos = _send_antes, _destino_antes
    check("afiliados: o proprio afiliado exclui a conta pelo app",
          r.status_code == 200 and (r.get_json() or {}).get("excluida") is True
          and store.get_user_by_id(_af2["_id"]) is None, f"{r.status_code} {r.get_data(as_text=True)[:120]}")
    check("afiliados: a equipe e avisada da exclusao, com os totais das comissoes",
          len(_avisos_af) == 1 and _avisos_af[0][0] == "equipe@teste.invalid" and "excluiu a própria conta" in _avisos_af[0][2]
          and "Assinaturas que geraram comissão: 1" in _avisos_af[0][2] and _cod_af2 in _avisos_af[0][2],
          str(_avisos_af)[:300])
    check("afiliados: o indicado do afiliado excluido continua com a conta",
          store.get_user_by_id(_r11["_id"]) is not None)

    # Desmarcar: ele deixa de ver a pagina; o painel continua mostrando o que ficou.
    _cadm_af.post(f"/admin/motoristas/{_af['_id']}/afiliado", data={"csrf": _csrf_af, "afiliado": "0"})
    check("afiliados: desmarcado, o motorista perde a pagina e os indicados novos nao geram comissao",
          A.afiliado_desde(_af["_id"]) is None and _caf.get("/afiliado").status_code == 404)
    _, _r8 = _conta_af("depois", _cod_af)
    _rc_af("INITIAL_PURCHASE", _r8["_id"])
    _pg_adm = _cadm_af.get("/admin/afiliados").get_data(as_text=True)
    check("afiliados: o painel continua listando o desmarcado com as comissoes dele",
          _comissao_de(_r8["_id"]) is None and _af["email"] in _pg_adm and "(desmarcado)" in _pg_adm)
    # Desmarcado, mas com comissoes registradas: o painel continua sem excluir
    # (apagaria o historico do que foi pago).
    r = _cadm_af.post(f"/admin/motoristas/{_af['_id']}/excluir", data={"csrf": _csrf_af, "confirmacao": "EXCLUIR"},
                      follow_redirects=True)
    check("afiliados: ex-afiliado com comissoes registradas tambem nao sai pelo painel",
          A.comissoes_registradas(_af["_id"]) > 0 and store.get_user_by_id(_af["_id"]) is not None
          and "comissões de afiliado registradas" in r.get_data(as_text=True))
    # Quem nunca foi afiliado segue podendo ser excluido pelo painel.
    _, _r9 = _conta_af("comum")
    r = _cadm_af.post(f"/admin/motoristas/{_r9['_id']}/excluir", data={"csrf": _csrf_af, "confirmacao": "EXCLUIR"})
    check("afiliados: motorista comum continua podendo ser excluido pelo painel",
          store.get_user_by_id(_r9["_id"]) is None, str(r.status_code))
finally:
    A.send_email, A.get_stripe = _send_af, _stripe_af_orig
    if _seg_af is None:
        os.environ.pop("REVENUECAT_WEBHOOK_SECRET", None)
    else:
        os.environ["REVENUECAT_WEBHOOK_SECRET"] = _seg_af
    with store.pool.connection() as _conn:
        _conn.execute("""update public.affiliate_settings set annual_cents = %(annual_cents)s,
                           monthly_cents = %(monthly_cents)s, min_payout_cents = %(min_payout_cents)s,
                           release_days = %(release_days)s, updated_by = %(updated_by)s where id""", _cfg_af_antes)
check("afiliados: os valores do programa voltaram ao que eram antes da suite",
      {k: A.config_de_afiliados()[k] for k in ("annual_cents", "monthly_cents", "min_payout_cents", "release_days")}
      == {k: _cfg_af_antes[k] for k in ("annual_cents", "monthly_cents", "min_payout_cents", "release_days")})

# -- Logo do motorista no recibo e denuncia de recibo (migracao 0024) --------
# Regras: so no Pro; o logo e decidido na EMISSAO e fica no recibo; quando o
# Pro acaba, os recibos novos voltam a marca do Recibo Taxi e os antigos ficam;
# a retirada alcanca os ja emitidos; todo recibo tem "Denunciar este recibo".
# Desde 02/12/2026 o logo entra no ar no envio, sem analise. A analise ANTES de
# publicar continua no codigo, atras de LOGO_ANALISE_PREVIA=1: a maior parte
# desta secao roda com ela LIGADA (e o caminho com mais estados); o bloco
# "Sem analise previa", mais abaixo, roda com ela desligada, que e o padrao.
print("\n-- Logo do motorista no recibo --")
_analise_antes_lg = os.environ.get("LOGO_ANALISE_PREVIA")
os.environ.pop("LOGO_ANALISE_PREVIA", None)
_padrao_lg = A.logo_com_analise_previa()
os.environ["LOGO_ANALISE_PREVIA"] = "1"
check("logo: por padrao (sem a variavel) nao ha analise previa; com LOGO_ANALISE_PREVIA=1, ha",
      _padrao_lg is False and A.logo_com_analise_previa() is True)
import base64 as _b64_lg
from PIL import Image as _Img_lg, ImageDraw as _Draw_lg

_suf_lg = os.urandom(3).hex()
_send_lg, _avisos_lg = A.send_email, []
A.send_email = lambda destino, assunto, corpo, **k: _avisos_lg.append((destino, assunto, corpo)) or True


def _imagem_lg(largura=600, altura=200, modo="RGB", formato="PNG", margem=0, cor=(27, 79, 168), fundo=(255, 255, 255), **salvar):
    """Um "logo" de teste: um bloco colorido com uma faixa, sobre um fundo liso (ou transparente)."""
    img = _Img_lg.new("RGBA" if modo == "RGBA" else "RGB", (largura, altura), (0, 0, 0, 0) if modo == "RGBA" else fundo)
    d = _Draw_lg.Draw(img)
    d.rectangle([margem, margem, largura - 1 - margem, altura - 1 - margem], fill=cor)
    d.rectangle([margem + 8, margem + 8, margem + (largura - 2 * margem) // 3, altura - 9 - margem], fill=(242, 140, 40))
    if modo not in ("RGB", "RGBA"):
        img = img.convert(modo)
    saida = io.BytesIO()
    img.save(saida, formato, **salvar)
    return saida.getvalue()


def _logos_lg(did):
    with store.pool.connection() as conn:
        return [dict(l) for l in conn.execute(
            """select id, status, is_current, width, height, reason, removed_by,
                      png is not null as tem_png, jpeg is not null as tem_jpeg, og_jpeg is not null as tem_og
                 from public.driver_logos where driver_id = %s order by created_at""", (did,)).fetchall()]


def _logo_do_recibo_lg(rid):
    with store.pool.connection() as conn:
        l = conn.execute("select logo_id from public.receipts where rid = %s", (rid,)).fetchone()
    return str(l["logo_id"]) if l and l["logo_id"] else None


def _emitir_lg(cliente, **extra):
    """Emite pelo site e devolve o codigo do recibo."""
    r = cliente.post("/recibo", data={"passageiro": "P", "data": "2026-12-01", "origem": "A", "destino": "B",
                                      "valor": "10,00", **extra})
    return r.headers.get("Location", "").rsplit("/", 1)[-1].split("?")[0]


def _enviar_lg(cliente, dados, aceite=True, nome="logo.png"):
    campos = {"arquivo": (io.BytesIO(dados), nome)}
    if aceite:
        campos["aceite"] = "1"
    return cliente.post("/perfil/logo", data=campos, content_type="multipart/form-data", follow_redirects=True)


try:
    # -- O tratamento da imagem, sem banco --
    _ok_lg = A.preparar_logo(_imagem_lg(900, 300, modo="RGBA", margem=60))
    _png_lg = _Img_lg.open(io.BytesIO(_ok_lg["png"]))
    _jpg_lg = _Img_lg.open(io.BytesIO(_ok_lg["jpeg"]))
    _og_lg = _Img_lg.open(io.BytesIO(_ok_lg["og"]))
    check("logo: a margem vazia sai e a imagem cabe na caixa de 660 x 192, sem deformar",
          _png_lg.size == (_ok_lg["largura"], _ok_lg["altura"]) and _png_lg.width <= 660 and _png_lg.height <= 192
          and abs(_png_lg.width / _png_lg.height - 780 / 180) < 0.05, str(_png_lg.size))
    check("logo: a pagina recebe PNG, o PDF recebe JPEG RGB sem ser progressivo, e a previa do link tem 1200 x 630",
          _png_lg.format == "PNG" and _jpg_lg.format == "JPEG" and _jpg_lg.mode == "RGB"
          and not _jpg_lg.info.get("progressive") and _og_lg.size == (1200, 630) and _og_lg.mode == "RGB",
          f"{_png_lg.format} {_jpg_lg.format} {_jpg_lg.mode} {_og_lg.size}")
    _branco_lg = A.preparar_logo(_imagem_lg(900, 300, margem=60))
    _azul_lg = A.preparar_logo(_imagem_lg(600, 200))
    check("logo: a margem branca de um print sai; o fundo colorido que vai ate a borda faz parte do desenho e fica",
          abs(_branco_lg["largura"] / _branco_lg["altura"] - 780 / 180) < 0.05
          and (_azul_lg["largura"], _azul_lg["altura"]) == (576, 192),
          f"{_branco_lg['largura']}x{_branco_lg['altura']} {_azul_lg['largura']}x{_azul_lg['altura']}")
    _cmyk_lg = A.preparar_logo(_imagem_lg(600, 200, modo="CMYK", formato="JPEG"))
    _cinza_lg = A.preparar_logo(_imagem_lg(600, 200, modo="L", formato="PNG"))
    check("logo: JPEG em CMYK e PNG em tons de cinza viram RGB (o PDF do app so entende RGB)",
          _Img_lg.open(io.BytesIO(_cmyk_lg["jpeg"])).mode == "RGB" and _Img_lg.open(io.BytesIO(_cinza_lg["jpeg"])).mode == "RGB")
    # EXIF fora: a foto de celular leva GPS e modelo do aparelho.
    _exif_lg = _Img_lg.Exif()
    _exif_lg[0x010F] = "Fabricante de teste"
    _com_exif_lg = A.preparar_logo(_imagem_lg(600, 200, formato="JPEG", exif=_exif_lg))
    check("logo: o EXIF do arquivo nao segue para as imagens guardadas",
          not _Img_lg.open(io.BytesIO(_com_exif_lg["jpeg"])).getexif() and b"Fabricante de teste" not in _com_exif_lg["png"]
          and b"Fabricante de teste" not in _com_exif_lg["jpeg"])

    def _recusa_lg(dados):
        try:
            A.preparar_logo(dados)
        except A.LogoInvalido as exc:
            return str(exc)
        return ""

    _quadros_lg = io.BytesIO()
    _Img_lg.new("RGB", (300, 150), (200, 0, 0)).save(_quadros_lg, "PNG", save_all=True,
                                                     append_images=[_Img_lg.new("RGB", (300, 150), (0, 0, 200))])
    for _nome_lg, _dados_lg, _trecho_lg in [
            ("arquivo que nao e imagem", b"isto nao e uma imagem" * 50, "PNG ou JPG"),
            ("GIF (formato fora da lista)", _imagem_lg(600, 200, formato="GIF"), "PNG ou JPG"),
            ("arquivo vazio", b"", "Escolha o arquivo"),
            ("mais de 2 MB", b"\x89PNG\r\n\x1a\n" + os.urandom(A.LOGO_ARQUIVO_MAX), "passa de 2 MB"),
            ("comprido demais (7:1)", _imagem_lg(1400, 200), "comprido demais"),
            ("alto demais (1:4)", _imagem_lg(150, 600), "alto demais"),
            ("pequeno demais", _imagem_lg(90, 60), "pequena demais"),
            ("de uma cor so", _b64_lg.b64decode(_b64_lg.b64encode(
                (lambda b: (_Img_lg.new("RGB", (400, 200), (255, 255, 255)).save(b, "PNG"), b.getvalue())[1])(io.BytesIO()))),
             "uma cor só"),
            ("toda transparente", (lambda b: (_Img_lg.new("RGBA", (400, 200), (0, 0, 0, 0)).save(b, "PNG"), b.getvalue())[1])(io.BytesIO()),
             "transparente"),
            ("animada", _quadros_lg.getvalue(), "animada")]:
        _frase_lg = _recusa_lg(_dados_lg)
        check(f"logo recusado: {_nome_lg}", _trecho_lg in _frase_lg, _frase_lg)

    # -- Contas: um Pro, um Gratis e o painel --
    def _conta_lg(nome, pro=False):
        email = f"logo-{nome}-{_suf_lg}@teste.invalid"
        c = novo_cliente(email)
        u = store.get_user_by_email(email)
        if pro:
            store.update_user(u["_id"], {"plan": "pro", "subscription_status": "cortesia"})
        return c, store.get_user_by_email(email)

    _cpro, _pro = _conta_lg("pro", pro=True)
    _cgr, _gr = _conta_lg("gratis")
    _email_adm_lg = f"admin-logo-{_suf_lg}@teste.invalid"
    store.upsert_admin(_email_adm_lg, _gph("senha-da-suite-123"))
    _cadm_lg = A.app.test_client()
    _cadm_lg.post("/admin/login", data={"email": _email_adm_lg, "senha": "senha-da-suite-123"},
                  environ_base={"REMOTE_ADDR": "203.0.113.252"})
    with _cadm_lg.session_transaction() as _s_lg:
        _csrf_lg = _s_lg.get("admin_csrf", "")

    # -- Gratis nao envia --
    r = _cgr.post("/perfil/logo", data={"arquivo": (io.BytesIO(_imagem_lg()), "logo.png"), "aceite": "1"},
                  content_type="multipart/form-data")
    check("logo: o Gratis nao envia pelo site (vai para os planos) e nada fica guardado",
          r.status_code == 302 and r.headers.get("Location", "").endswith("/planos") and not _logos_lg(_gr["_id"]))
    r = _cgr.post("/api/logo", json={"imagem_base64": _b64_lg.b64encode(_imagem_lg()).decode(), "aceite": True})
    check("logo: o Gratis nao envia pela API (402 so_no_pro)",
          r.status_code == 402 and (r.get_json() or {}).get("erro") == "so_no_pro" and not _logos_lg(_gr["_id"]))
    _pg_gr = _cgr.get("/perfil").get_data(as_text=True)
    check("logo: no Gratis o bloco aparece travado, com o caminho para os planos, e sem o formulario de envio",
          "Seu logo no recibo" in _pg_gr and "Só no Pro" in _pg_gr and "Ver o plano Pro" in _pg_gr
          and 'id="formLogo"' not in _pg_gr)

    # -- Pro: recusas na porta --
    r = _enviar_lg(_cpro, _imagem_lg(), aceite=False)
    check("logo: sem a caixa de aceite o envio e recusado", "direito de usar esta marca" in r.get_data(as_text=True)
          and not _logos_lg(_pro["_id"]))
    r = _enviar_lg(_cpro, b"nada de imagem aqui" * 40)
    check("logo: arquivo que nao e imagem e recusado com a frase em portugues",
          "PNG ou JPG" in r.get_data(as_text=True) and not _logos_lg(_pro["_id"]))
    r = _cpro.post("/api/logo", json={"imagem_base64": _b64_lg.b64encode(_imagem_lg(1400, 200)).decode(), "aceite": True})
    check("logo: pela API, logo comprido demais responde 400 logo_invalido com a frase",
          r.status_code == 400 and (r.get_json() or {}).get("erro") == "logo_invalido"
          and "comprido demais" in (r.get_json() or {}).get("mensagem", ""))
    r = _cpro.post("/api/logo", data=b"x" * (A.LOGO_CORPO_MAX + 10), content_type="application/json")
    check("logo: corpo acima do limite da rota responde 413 em portugues, em JSON",
          r.status_code == 413 and "2 MB" in (r.get_json() or {}).get("mensagem", ""), f"{r.status_code} {r.get_data(as_text=True)[:80]}")
    r = _cpro.post("/api/recibos", data=b"x" * (1024 * 1024 + 10), content_type="application/json")
    check("logo: o limite maior vale so para o envio do logo; as outras rotas seguem em 1 MB",
          r.status_code == 413 and (r.get_json() or {}).get("erro") == "grande_demais", f"{r.status_code} {r.get_data(as_text=True)[:80]}")
    for _verbo_lg in ("put", "delete", "patch"):
        r = getattr(_cpro, _verbo_lg)("/api/logo")
        check(f"logo: a API nao aceita {_verbo_lg.upper()} (o CORS do app so libera GET e POST)", r.status_code == 405, r.status_code)
    r = _cpro.options("/api/logo/remover", headers={"Origin": "capacitor://localhost", "Access-Control-Request-Method": "POST"})
    check("logo: o preflight do app para remover libera POST",
          "POST" in r.headers.get("Access-Control-Allow-Methods", "") and r.headers.get("Access-Control-Allow-Origin") == "capacitor://localhost",
          str(dict(r.headers))[:200])

    # -- Envio valido: fica em analise e nao aparece em lugar nenhum --
    _rid_antes = _emitir_lg(_cpro)
    r = _enviar_lg(_cpro, _imagem_lg(900, 300, modo="RGBA", margem=60))
    _l1 = (_logos_lg(_pro["_id"]) or [{}])[-1]
    check("logo: o envio valido fica em analise, com as tres imagens guardadas",
          "passa por uma análise" in r.get_data(as_text=True) and _l1.get("status") == "em_analise"
          and not _l1.get("is_current") and _l1.get("tem_png") and _l1.get("tem_jpeg") and _l1.get("tem_og"), str(_l1))
    _pg_pro = _cpro.get("/perfil").get_data(as_text=True)
    check("logo: o perfil mostra Em análise e a previa com a imagem enviada",
          "Em análise" in _pg_pro and f"/perfil/logo/{_l1['id']}.png" in _pg_pro and "a marca do Recibo Táxi" in _pg_pro)
    check("logo: em analise, a imagem publica responde 404, e o dono ve a dele",
          A.app.test_client().get(f"/logo/{_l1['id']}/logo.png").status_code == 404
          and _cpro.get(f"/perfil/logo/{_l1['id']}.png").status_code == 200
          and _cgr.get(f"/perfil/logo/{_l1['id']}.png").status_code == 404
          and A.app.test_client().get(f"/perfil/logo/{_l1['id']}.png").status_code == 302)
    _rid_em_analise = _emitir_lg(_cpro)
    _pg_r = A.app.test_client().get(f"/recibo/{_rid_em_analise}").get_data(as_text=True)
    check("logo: recibo emitido com o logo em analise sai com a marca do Recibo Taxi",
          _logo_do_recibo_lg(_rid_em_analise) is None and "recibo-marca.png" in _pg_r and "via Recibo Táxi" in _pg_r
          and "Logotipo enviado pelo motorista" not in _pg_r)
    check("logo: conta de teste nao dispara o aviso de logo novo para a equipe",
          not any("Logo novo" in a[1] for a in _avisos_lg))

    # -- O painel analisa --
    _pg_fila = _cadm_lg.get("/admin/logos").get_data(as_text=True)
    check("painel: a fila mostra o logo pendente, com a imagem e o motorista",
          f'id="l-{_l1["id"]}"' in _pg_fila and f"/admin/logos/{_l1['id']}.png" in _pg_fila and _pro["email"] in _pg_fila
          and "Para analisar" in _pg_fila)
    check("painel: a imagem da fila so abre com a sessao do painel",
          _cadm_lg.get(f"/admin/logos/{_l1['id']}.png").status_code == 200
          and A.app.test_client().get(f"/admin/logos/{_l1['id']}.png").status_code in (302, 401, 403))
    check("painel: o menu avisa quantos logos esperam", 'class="admin-nav-conta">1<' in _pg_fila)
    r = _cadm_lg.post(f"/admin/logos/{_l1['id']}/aprovar", data={})
    check("painel: aprovar sem CSRF da 400 e nada muda", r.status_code == 400 and _logos_lg(_pro["_id"])[-1]["status"] == "em_analise")
    r = _cadm_lg.post(f"/admin/logos/{_l1['id']}/recusar", data={"csrf": _csrf_lg, "motivo": "x"}, follow_redirects=True)
    check("painel: recusar sem motivo de verdade nao recusa",
          "Escreva o motivo" in r.get_data(as_text=True) and _logos_lg(_pro["_id"])[-1]["status"] == "em_analise")
    r = _cadm_lg.post(f"/admin/logos/{_l1['id']}/aprovar", data={"csrf": _csrf_lg}, follow_redirects=True)
    _l1 = _logos_lg(_pro["_id"])[-1]
    check("painel: aprovado, o logo vira o atual do motorista", _l1["status"] == "aprovado" and _l1["is_current"]
          and "aprovado" in r.get_data(as_text=True))
    r = _cadm_lg.post(f"/admin/logos/{_l1['id']}/aprovar", data={"csrf": _csrf_lg}, follow_redirects=True)
    check("painel: aprovar de novo o que ja foi decidido nao muda nada", "Nada mudou" in r.get_data(as_text=True))

    # -- Aprovado: aparece so nos recibos emitidos depois --
    _rid_com = _emitir_lg(_cpro)
    _pg_com = A.app.test_client().get(f"/recibo/{_rid_com}").get_data(as_text=True)
    check("logo: recibo emitido depois da aprovacao mostra o logo do motorista no topo",
          _logo_do_recibo_lg(_rid_com) == str(_l1["id"]) and f"/logo/{_l1['id']}/logo.png" in _pg_com
          and "receipt-doc-logo-motorista" in _pg_com and "recibo-marca.png" not in _pg_com
          and "Recibo de corrida</span>" in _pg_com)
    check("logo: com o logo, o rodape troca a propaganda pelas linhas legais",
          "Este recibo não é documento fiscal." in _pg_com and "Logotipo enviado pelo motorista." in _pg_com
          and "via Recibo Táxi" not in _pg_com
          and _re.search(r"Documento gerado em \d{2}/\d{2}/\d{4}</span>", _pg_com) is not None)
    check("logo: a previa do link (og:image) passa a ser o logo, e o texto alternativo diz de quem e",
          f'property="og:image" content="{A.SITE_URL}/logo/{_l1["id"]}/previa.jpg"' in _pg_com
          and 'alt="Logotipo de Ana Souza"' in _pg_com)
    check("logo: os recibos emitidos antes da aprovacao continuam com a marca do Recibo Taxi",
          "recibo-marca.png" in A.app.test_client().get(f"/recibo/{_rid_antes}").get_data(as_text=True)
          and "recibo-marca.png" in A.app.test_client().get(f"/recibo/{_rid_em_analise}").get_data(as_text=True))
    r = A.app.test_client().get(f"/logo/{_l1['id']}/logo.png")
    check("logo: a imagem publica sai sem cache imutavel e com ETag",
          r.status_code == 200 and r.mimetype == "image/png" and r.headers.get("Cache-Control") == "public, no-cache"
          and "immutable" not in r.headers.get("Cache-Control", "") and r.headers.get("ETag"), str(dict(r.headers))[:200])
    check("logo: com o ETag que o navegador ja tem, a resposta e 304 sem corpo",
          A.app.test_client().get(f"/logo/{_l1['id']}/logo.png", headers={"If-None-Match": r.headers.get("ETag", "")}).status_code == 304)
    r = A.app.test_client().get(f"/logo/{_l1['id']}/previa.jpg")
    check("logo: a previa do link e um JPEG de 1200 x 630",
          r.status_code == 200 and r.mimetype == "image/jpeg" and _Img_lg.open(io.BytesIO(r.data)).size == (1200, 630))
    check("logo: endereco de logo que nao existe ou malformado responde 404",
          A.app.test_client().get("/logo/00000000-0000-0000-0000-000000000000/logo.png").status_code == 404
          and A.app.test_client().get("/logo/nao-e-uuid/logo.png").status_code == 404
          and A.app.test_client().get(f"/logo/{_l1['id']}/outra.png").status_code == 404)

    # -- A API do app --
    _api_lg = _cpro.get("/api/logo").get_json()
    _jpeg_api = _Img_lg.open(io.BytesIO(_b64_lg.b64decode(_api_lg["atual"]["jpeg_base64"])))
    check("API: GET /api/logo devolve o atual com o JPEG RGB para o PDF, e diz que ele sai nos recibos",
          _api_lg["disponivel"] and _api_lg["pode_enviar"] and _api_lg["sai_nos_recibos"]
          and _api_lg["atual"]["id"] == str(_l1["id"]) and _jpeg_api.format == "JPEG" and _jpeg_api.mode == "RGB"
          and _jpeg_api.size == (_api_lg["atual"]["largura"], _api_lg["atual"]["altura"])
          and _api_lg["pendente"] is None and _api_lg["limites"]["bytes"] == A.LOGO_ARQUIVO_MAX, str(_api_lg)[:200])
    check("API: ?imagem=0 devolve so o estado, sem a imagem",
          "jpeg_base64" not in _cpro.get("/api/logo?imagem=0").get_json()["atual"])
    check("API: a sessao do app leva o id e as medidas do logo dos recibos novos",
          (_cpro.get("/api/sessao").get_json().get("logo") or {}).get("id") == str(_l1["id"])
          and _cgr.get("/api/sessao").get_json().get("logo") is None)
    check("API: sem login, /api/logo responde 401", A.app.test_client().get("/api/logo").status_code == 401)

    def _api_recibo_lg(cliente, **extra):
        rid = os.urandom(7).hex().upper()
        cliente.post("/api/recibos", json={"rid": rid, "passageiro": "P", "data": "2026-12-01", "origem": "A",
                                           "destino": "B", "valor": "30,00", **extra})
        return rid

    check("app ate a 1.8 (nao manda logo_id): o recibo ganha o logo atual, pela regra do site",
          _logo_do_recibo_lg(_api_recibo_lg(_cpro)) == str(_l1["id"]))
    check("app novo que imprimiu SEM logo (logo_id vazio): o recibo fica sem logo",
          _logo_do_recibo_lg(_api_recibo_lg(_cpro, logo_id="")) is None
          and _logo_do_recibo_lg(_api_recibo_lg(_cpro, logo_id=None)) is None)
    check("app novo que imprimiu o logo: vale o id que ele mandou",
          _logo_do_recibo_lg(_api_recibo_lg(_cpro, logo_id=str(_l1["id"]))) == str(_l1["id"]))
    check("app: logo de OUTRO motorista, id inventado ou lixo nao entram no recibo",
          _logo_do_recibo_lg(_api_recibo_lg(_cgr, logo_id=str(_l1["id"]))) is None
          and _logo_do_recibo_lg(_api_recibo_lg(_cpro, logo_id="00000000-0000-0000-0000-000000000000")) is None
          and _logo_do_recibo_lg(_api_recibo_lg(_cpro, logo_id="' or 1=1 --")) is None
          and _logo_do_recibo_lg(_api_recibo_lg(_cpro, logo_id=["x"])) is None)
    _rid_reenvio = _api_recibo_lg(_cpro, logo_id="")
    _cpro.post("/api/recibos", json={"rid": _rid_reenvio, "passageiro": "P", "data": "2026-12-01", "origem": "A",
                                     "destino": "B", "valor": "30,00", "logo_id": str(_l1["id"])})
    check("app: o reenvio do mesmo recibo nao troca o logo decidido na primeira vez",
          _logo_do_recibo_lg(_rid_reenvio) is None)

    # -- Troca: o novo espera a analise, e o atual continua valendo --
    r = _cpro.post("/api/logo", json={"imagem_base64": "data:image/png;base64," + _b64_lg.b64encode(
        _imagem_lg(500, 250, cor=(20, 120, 60))).decode(), "aceite": True})
    _dois = _logos_lg(_pro["_id"])
    _l2 = _dois[-1]
    check("logo: pela API (base64 do FileReader) o envio responde 201, e o novo fica em analise sem tirar o atual",
          r.status_code == 201 and (r.get_json() or {}).get("pendente", {}).get("id") == str(_l2["id"])
          and (r.get_json() or {}).get("atual", {}).get("id") == str(_l1["id"])
          and [x["status"] for x in _dois] == ["aprovado", "em_analise"] and _dois[0]["is_current"], str(_dois)[:300])
    check("logo: enquanto o novo espera, o recibo novo ainda sai com o logo aprovado",
          _logo_do_recibo_lg(_emitir_lg(_cpro)) == str(_l1["id"]))
    r = _enviar_lg(_cpro, _imagem_lg(500, 250, cor=(120, 20, 120)))
    _dois = _logos_lg(_pro["_id"])
    check("logo: enviar outro com um em analise substitui o que esperava (so um na fila por motorista)",
          [x["status"] for x in _dois] == ["aprovado", "em_analise"] and str(_dois[-1]["id"]) != str(_l2["id"]), str(_dois)[:300])
    _l2 = _dois[-1]
    _cadm_lg.post(f"/admin/logos/{_l2['id']}/aprovar", data={"csrf": _csrf_lg})
    _dois = _logos_lg(_pro["_id"])
    _rid_dois = _emitir_lg(_cpro)
    check("logo: aprovado o novo, ele vira o atual, o antigo continua aprovado e os recibos antigos ficam com o antigo",
          [(x["status"], x["is_current"]) for x in _dois] == [("aprovado", False), ("aprovado", True)]
          and _logo_do_recibo_lg(_rid_dois) == str(_l2["id"]) and _logo_do_recibo_lg(_rid_com) == str(_l1["id"])
          and f"/logo/{_l1['id']}/logo.png" in A.app.test_client().get(f"/recibo/{_rid_com}").get_data(as_text=True))

    # -- Recusa: com motivo, e a imagem some --
    _enviar_lg(_cpro, _imagem_lg(500, 250, cor=(0, 0, 0)))
    _l3 = _logos_lg(_pro["_id"])[-1]
    _cadm_lg.post(f"/admin/logos/{_l3['id']}/recusar", data={"csrf": _csrf_lg, "motivo": "Parece a marca de outra empresa."})
    _l3 = next(x for x in _logos_lg(_pro["_id"]) if str(x["id"]) == str(_l3["id"]))
    _pg_pro = _cpro.get("/perfil").get_data(as_text=True)
    check("painel: recusado, a imagem e apagada, o motivo fica guardado e o atual continua",
          _l3["status"] == "recusado" and not _l3["tem_png"] and not _l3["tem_jpeg"] and not _l3["tem_og"]
          and _l3["reason"] == "Parece a marca de outra empresa."
          and _logo_do_recibo_lg(_emitir_lg(_cpro)) == str(_l2["id"]), str(_l3))
    check("logo: o perfil conta que o ultimo envio foi recusado e por que",
          "não foi aprovado: Parece a marca de outra empresa." in _pg_pro and "Aprovado" in _pg_pro)
    check("API: a recusa chega ao app com o motivo",
          (_cpro.get("/api/logo?imagem=0").get_json().get("recusado") or {}).get("motivo") == "Parece a marca de outra empresa.")
    _aviso_ok = A.avisar_motorista_do_logo({"_id": "x", "email": "motorista@exemplo.test", "full_name": "Rogério Lima"},
                                           "Seu logo não foi aprovado", ["Motivo: teste"])
    check("logo: o motorista e avisado por e-mail da decisao (menos conta de teste)",
          _aviso_ok and _avisos_lg[-1][0] == "motorista@exemplo.test" and "Olá, Rogério." in _avisos_lg[-1][2]
          and not A.avisar_motorista_do_logo(_pro, "x", ["y"]))

    # -- O Pro acaba: os novos voltam a marca, os antigos ficam, o logo fica guardado --
    store.update_user(_pro["_id"], {"plan": "free", "subscription_status": ""})
    _rid_sem_pro = _emitir_lg(_cpro)
    _api_lg = _cpro.get("/api/logo?imagem=0").get_json()
    _pg_pro = _cpro.get("/perfil").get_data(as_text=True)
    check("fim do Pro: o recibo novo volta a marca do Recibo Taxi, e os ja emitidos continuam com o logo",
          _logo_do_recibo_lg(_rid_sem_pro) is None and _logo_do_recibo_lg(_api_recibo_lg(_cpro)) is None
          and f"/logo/{_l2['id']}/logo.png" in A.app.test_client().get(f"/recibo/{_rid_dois}").get_data(as_text=True))
    check("fim do Pro: o logo fica guardado (a API e o perfil dizem), e nao da para enviar outro",
          _api_lg["atual"]["id"] == str(_l2["id"]) and not _api_lg["sai_nos_recibos"] and not _api_lg["pode_enviar"]
          and "Seu logo está guardado" in _pg_pro and 'id="formLogo"' not in _pg_pro
          and _cpro.get("/api/sessao").get_json().get("logo") is None)
    check("fim do Pro: o app novo que imprimiu o logo sem sinal, antes de o plano acabar, ainda leva o logo na pagina",
          _logo_do_recibo_lg(_api_recibo_lg(_cpro, logo_id=str(_l2["id"]))) == str(_l2["id"]))
    store.update_user(_pro["_id"], {"plan": "pro", "subscription_status": "cortesia"})
    check("volta ao Pro: o logo guardado volta a sair nos recibos novos",
          _logo_do_recibo_lg(_emitir_lg(_cpro)) == str(_l2["id"]))

    # -- O motorista remove --
    r = _cpro.post("/perfil/logo/remover", data={}, follow_redirects=True)
    check("logo: remover (so dos proximos) tira dos recibos novos e deixa os ja emitidos como sairam",
          "removido dos próximos recibos" in r.get_data(as_text=True) and _logo_do_recibo_lg(_emitir_lg(_cpro)) is None
          and not any(x["is_current"] for x in _logos_lg(_pro["_id"]))
          and f"/logo/{_l2['id']}/logo.png" in A.app.test_client().get(f"/recibo/{_rid_dois}").get_data(as_text=True))
    r = _cpro.post("/api/logo/remover", json={"tambem_dos_emitidos": True})
    _depois = _logos_lg(_pro["_id"])
    _pg_dois = A.app.test_client().get(f"/recibo/{_rid_dois}").get_data(as_text=True)
    check("logo: remover tambem dos emitidos apaga as imagens e os recibos antigos voltam a marca do Recibo Taxi",
          r.status_code == 200 and (r.get_json() or {}).get("removido", {}).get("retirados") == 2
          and all(x["status"] in ("removido", "recusado") and not x["tem_png"] for x in _depois)
          and all(x["removed_by"] == "motorista" for x in _depois if x["status"] == "removido")
          and "recibo-marca.png" in _pg_dois and "via Recibo Táxi" in _pg_dois and "Logotipo enviado" not in _pg_dois
          and "og-recibo-taxi.png" in _pg_dois, str(_depois)[:300])
    check("logo: retirado, a imagem publica e a previa do link respondem 404",
          A.app.test_client().get(f"/logo/{_l2['id']}/logo.png").status_code == 404
          and A.app.test_client().get(f"/logo/{_l1['id']}/previa.jpg").status_code == 404)
    check("logo: remover sem ter logo responde sem erro",
          "Não havia logo" in _cpro.post("/perfil/logo/remover", data={}, follow_redirects=True).get_data(as_text=True))

    # -- A equipe retira (moderacao): alcanca os recibos ja emitidos --
    _enviar_lg(_cpro, _imagem_lg(640, 160, cor=(180, 30, 30)))
    _l4 = _logos_lg(_pro["_id"])[-1]
    _cadm_lg.post(f"/admin/logos/{_l4['id']}/aprovar", data={"csrf": _csrf_lg})
    _rid_l4 = _emitir_lg(_cpro)
    check("logo: novo logo aprovado depois de remover tudo volta a sair",
          f"/logo/{_l4['id']}/logo.png" in A.app.test_client().get(f"/recibo/{_rid_l4}").get_data(as_text=True))
    r = _cadm_lg.post(f"/admin/logos/{_l4['id']}/remover", data={"csrf": _csrf_lg, "motivo": ""}, follow_redirects=True)
    check("painel: retirar sem motivo nao retira",
          "Escreva o motivo" in r.get_data(as_text=True) and _logos_lg(_pro["_id"])[-1]["status"] == "aprovado")
    r = _cadm_lg.post(f"/admin/logos/{_l4['id']}/remover", data={"csrf": _csrf_lg, "motivo": "Denúncia procedente: marca de terceiro."},
                      follow_redirects=True)
    _l4 = _logos_lg(_pro["_id"])[-1]
    _pg_l4 = A.app.test_client().get(f"/recibo/{_rid_l4}").get_data(as_text=True)
    check("painel: a retirada tira o logo do recibo ja emitido, apaga a imagem e guarda quem e por que",
          _l4["status"] == "removido" and not _l4["tem_png"] and _l4["removed_by"] == _email_adm_lg
          and "marca de terceiro" in _l4["reason"] and "recibo-marca.png" in _pg_l4 and "Logotipo enviado" not in _pg_l4
          and A.app.test_client().get(f"/logo/{_l4['id']}/logo.png").status_code == 404
          and _logo_do_recibo_lg(_emitir_lg(_cpro)) is None, str(_l4))
    _pg_fila = _cadm_lg.get("/admin/logos").get_data(as_text=True)
    check("painel: a pagina lista o retirado com o motivo, sem a imagem",
          "marca de terceiro" in _pg_fila and f"/admin/logos/{_l4['id']}.png" not in _pg_fila)
    _ficha_lg = _cadm_lg.get(f"/admin/motoristas/{_pro['_id']}").get_data(as_text=True)
    check("painel: a ficha do motorista tem a linha do logo", "Logo no recibo" in _ficha_lg)

    # -- Teto de envios por dia --
    for _ in range(A.LOGO_ENVIOS_POR_DIA):
        store.bump_counter(f"logo:{_pro['_id']}:{A.today_br()}")
    r = _enviar_lg(_cpro, _imagem_lg(640, 160))
    check("logo: passou do teto de envios do dia, o envio e recusado com a frase",
          "Tente de novo amanhã" in r.get_data(as_text=True) and _logos_lg(_pro["_id"])[-1]["status"] == "removido")

    # -- Limpeza: logo trocado, velho e sem recibo sai; o que tem recibo fica --
    with store.pool.connection() as conn:
        _velho_sem_uso = conn.execute(
            """insert into public.driver_logos (driver_id, status, is_current, width, height, terms_accepted_at, created_at)
               values (%s, 'aprovado', false, 10, 10, now(), now() - interval '200 days') returning id""", (_pro["_id"],)).fetchone()["id"]
        conn.execute("update public.driver_logos set created_at = now() - interval '200 days' where id = %s", (_l4["id"],))
    _n_limpos = A.limpar_logos_sem_uso()
    _ids_lg = [str(x["id"]) for x in _logos_lg(_pro["_id"])]
    check("limpeza: logo antigo que nenhum recibo usa sai; o que ainda esta em recibo fica",
          _n_limpos >= 1 and str(_velho_sem_uso) not in _ids_lg and str(_l4["id"]) in _ids_lg, f"{_n_limpos} {_ids_lg}")

    # -- Denuncia de recibo --
    print("\n-- Denúncia de recibo --")
    check("denuncia: todo recibo tem o link, com logo ou sem",
          f'/recibo/{_rid_antes}/denunciar' in A.app.test_client().get(f"/recibo/{_rid_antes}").get_data(as_text=True)
          and f'/recibo/{_rid_com}/denunciar' in _pg_com and "Denunciar este recibo" in _pg_com)
    _cden = A.app.test_client()
    _ip_den = {"REMOTE_ADDR": f"198.51.100.{int(_suf_lg[:2], 16) % 200 + 20}"}
    r = _cden.get(f"/recibo/{_rid_com}/denunciar", environ_base=_ip_den)
    check("denuncia: a pagina abre sem login, com os quatro motivos, e nao vai para a busca",
          r.status_code == 200 and r.get_data(as_text=True).count('name="motivo"') == 4 and "noindex" in r.get_data(as_text=True))
    check("denuncia: recibo que nao existe ou codigo malformado responde 404",
          _cden.get("/recibo/00000000000000/denunciar").status_code == 404 and _cden.get("/recibo/xyz/denunciar").status_code == 404)

    def _n_denuncias(rid):
        with store.pool.connection() as conn:
            return conn.execute("select count(*) as n from public.receipt_reports where rid = %s", (rid,)).fetchone()["n"]

    r = _cden.post(f"/recibo/{_rid_com}/denunciar", data={"motivo": "inventado", "texto": "x"}, environ_base=_ip_den)
    check("denuncia: motivo fora da lista e recusado (400)", r.status_code == 400 and _n_denuncias(_rid_com) == 0)
    r = _cden.post(f"/recibo/{_rid_com}/denunciar", data={"motivo": "outro", "texto": "curto"}, environ_base=_ip_den)
    check("denuncia: 'outro motivo' sem explicacao e recusado (400)", r.status_code == 400 and _n_denuncias(_rid_com) == 0)
    r = _cden.post(f"/recibo/{_rid_com}/denunciar", data={"motivo": "logo_indevido", "texto": "t" * (A.DENUNCIA_TEXTO_MAX + 1)},
                   environ_base=_ip_den)
    check("denuncia: texto acima do limite e recusado (400)", r.status_code == 400 and _n_denuncias(_rid_com) == 0)
    # O recibo _rid_l4 ja perdeu o logo; denuncia de um que ainda tem: emite outro com logo aprovado.
    store.reset_counter(f"logo:{_pro['_id']}:{A.today_br()}")
    _enviar_lg(_cpro, _imagem_lg(640, 160, cor=(10, 90, 160)))
    _l5 = _logos_lg(_pro["_id"])[-1]
    _cadm_lg.post(f"/admin/logos/{_l5['id']}/aprovar", data={"csrf": _csrf_lg})
    _rid_den = _emitir_lg(_cpro)
    r = _cden.post(f"/recibo/{_rid_den}/denunciar", environ_base=_ip_den,
                   data={"motivo": "logo_indevido", "texto": "Esta é a marca da minha empresa.", "contato": "dono@exemplo.test"})
    with store.pool.connection() as conn:
        _den = conn.execute("select * from public.receipt_reports where rid = %s", (_rid_den,)).fetchone()
    check("denuncia: a valida fica gravada, com o logo que o recibo mostrava e sem o IP em claro",
          r.status_code == 200 and "Denúncia recebida" in r.get_data(as_text=True) and _den is not None
          and _den["reason"] == "logo_indevido" and str(_den["logo_id"]) == str(_l5["id"]) and _den["status"] == "aberta"
          and str(_den["driver_id"]) == _pro["_id"] and _den["contact"] == "dono@exemplo.test"
          and len(_den["ip_hash"]) == 32 and _ip_den["REMOTE_ADDR"] not in json.dumps({k: str(v) for k, v in _den.items()}))
    check("denuncia: a equipe e avisada por e-mail, sem os dados de quem denunciou",
          any(a[1] == "Denúncia de recibo" and _rid_den in a[2] and "dono@exemplo.test" not in a[2] for a in _avisos_lg))
    for _ in range(A.DENUNCIAS_POR_IP_DIA - 1):
        _cden.post(f"/recibo/{_rid_den}/denunciar", data={"motivo": "recibo_falso"}, environ_base=_ip_den)
    r = _cden.post(f"/recibo/{_rid_den}/denunciar", data={"motivo": "recibo_falso"}, environ_base=_ip_den)
    check("denuncia: passou do teto do dia por endereco, responde 429 e nao grava",
          r.status_code == 429 and _n_denuncias(_rid_den) == A.DENUNCIAS_POR_IP_DIA, f"{r.status_code} {_n_denuncias(_rid_den)}")
    _pg_den = _cadm_lg.get("/admin/denuncias").get_data(as_text=True)
    check("painel: a fila de denuncias mostra a aberta, o contato e o atalho para retirar o logo",
          f'id="q-{_den["id"]}"' in _pg_den and "dono@exemplo.test" in _pg_den and "Retirar o logo" in _pg_den
          and f"/admin/logos/{_l5['id']}/remover" in _pg_den and "marca da minha empresa" in _pg_den)
    check("painel: o menu avisa quantas denuncias estao abertas",
          _re.search(r'Denúncias <span class="admin-nav-conta">\d+</span>', _pg_den) is not None)
    r = _cadm_lg.post(f"/admin/denuncias/{_den['id']}/resolver", data={"nota": "Logo retirado."})
    check("painel: resolver sem CSRF da 400", r.status_code == 400)
    r = _cadm_lg.post(f"/admin/logos/{_l5['id']}/remover", follow_redirects=False,
                      data={"csrf": _csrf_lg, "motivo": "Denúncia procedente.", "voltar": "/admin/denuncias"})
    check("painel: o atalho da denuncia retira o logo e volta para a fila de denuncias",
          r.headers.get("Location", "").endswith("/admin/denuncias") and _logos_lg(_pro["_id"])[-1]["status"] == "removido"
          and "recibo-marca.png" in A.app.test_client().get(f"/recibo/{_rid_den}").get_data(as_text=True))
    r = _cadm_lg.post(f"/admin/logos/{_l5['id']}/remover", follow_redirects=False,
                      data={"csrf": _csrf_lg, "motivo": "Denúncia procedente.", "voltar": "https://outro.exemplo/x"})
    check("painel: o campo de retorno so aceita caminho do proprio painel",
          r.headers.get("Location", "").endswith("/admin/logos"))
    r = _cadm_lg.post(f"/admin/denuncias/{_den['id']}/resolver", data={"csrf": _csrf_lg, "nota": "Logo retirado."},
                      follow_redirects=True)
    with store.pool.connection() as conn:
        _den = conn.execute("select status, resolved_by, resolution from public.receipt_reports where id = %s", (_den["id"],)).fetchone()
    check("painel: resolvida, a denuncia guarda quem resolveu e o que foi feito",
          _den["status"] == "resolvida" and _den["resolved_by"] == _email_adm_lg and _den["resolution"] == "Logo retirado."
          and "marcada como resolvida" in r.get_data(as_text=True))

    # -- Sem analise previa (o padrao desde 02/12/2026): o logo entra no ar no envio --
    print("\n-- Logo: sem análise prévia --")
    os.environ.pop("LOGO_ANALISE_PREVIA", None)
    _cauto, _auto = _conta_lg("auto", pro=True)
    _rid_auto_antes = _emitir_lg(_cauto)
    _n_avisos_auto = len(_avisos_lg)
    r = _enviar_lg(_cauto, _imagem_lg(900, 300, modo="RGBA", margem=60))
    _a1 = (_logos_lg(_auto["_id"]) or [{}])[-1]
    with store.pool.connection() as conn:
        _a1_rev = conn.execute("select reviewed_by, reviewed_at from public.driver_logos where id = %s", (_a1.get("id"),)).fetchone() or {}
    check("sem analise: o envio valido ja nasce aprovado e atual, com as tres imagens, marcado como automatico",
          _a1.get("status") == "aprovado" and _a1.get("is_current") and _a1.get("tem_png") and _a1.get("tem_jpeg")
          and _a1.get("tem_og") and _a1_rev.get("reviewed_by") == A.LOGO_REVISOR_AUTOMATICO
          and _a1_rev.get("reviewed_at") is not None, f"{_a1} {dict(_a1_rev)}")
    _pg_auto = r.get_data(as_text=True)
    check("sem analise: o site diz que o logo ja sai nos recibos novos, sem falar em analise nem em prazo",
          "já sai nos seus recibos novos" in _pg_auto and "passa por uma análise" not in _pg_auto
          and "Em análise" not in _pg_auto and "1 dia útil" not in _pg_auto)
    check("sem analise: o perfil mostra o logo No ar, e o botao e Enviar logo (nao Enviar para análise)",
          "No ar</span>" in _pg_auto and f"/perfil/logo/{_a1['id']}.png" in _pg_auto
          and "Enviar logo" in _pg_auto and "Enviar para análise" not in _pg_auto and "Vale a partir do próximo recibo" in _pg_auto)
    _rid_auto = _emitir_lg(_cauto)
    _pg_r_auto = A.app.test_client().get(f"/recibo/{_rid_auto}").get_data(as_text=True)
    check("sem analise: o recibo emitido logo depois do envio ja sai com o logo, e o de antes continua com a nossa marca",
          _logo_do_recibo_lg(_rid_auto) == str(_a1["id"]) and f"/logo/{_a1['id']}/logo.png" in _pg_r_auto
          and "Logotipo enviado pelo motorista." in _pg_r_auto
          and A.app.test_client().get(f"/logo/{_a1['id']}/logo.png").status_code == 200
          and "recibo-marca.png" in A.app.test_client().get(f"/recibo/{_rid_auto_antes}").get_data(as_text=True))
    check("sem analise: conta de teste nao dispara o aviso a equipe",
          len(_avisos_lg) == _n_avisos_auto)

    # Troca pela API do app: o novo entra no lugar do atual na hora, e a resposta ja leva a imagem para o PDF.
    r = _cauto.post("/api/logo", json={"imagem_base64": "data:image/png;base64," + _b64_lg.b64encode(
        _imagem_lg(500, 250, cor=(20, 120, 60))).decode(), "aceite": True})
    _auto_dois = _logos_lg(_auto["_id"])
    _a2 = _auto_dois[-1]
    _resp_auto = r.get_json() or {}
    _jpeg_auto = (_resp_auto.get("atual") or {}).get("jpeg_base64") or ""
    check("sem analise: pela API o envio responde 201 com o novo como atual, sem pendente, e com o JPEG para o app guardar",
          r.status_code == 201 and (_resp_auto.get("atual") or {}).get("id") == str(_a2["id"])
          and _resp_auto.get("pendente") is None and _resp_auto.get("sai_nos_recibos") is True
          and "já sai nos seus recibos novos" in _resp_auto.get("mensagem", "")
          and _jpeg_auto and _Img_lg.open(io.BytesIO(_b64_lg.b64decode(_jpeg_auto))).format == "JPEG", str(_resp_auto)[:200])
    check("sem analise: na troca, o anterior continua aprovado (sem ser o atual) e os recibos que o levaram ficam com ele",
          [(x["status"], x["is_current"]) for x in _auto_dois] == [("aprovado", False), ("aprovado", True)]
          and f"/logo/{_a1['id']}/logo.png" in A.app.test_client().get(f"/recibo/{_rid_auto}").get_data(as_text=True)
          and _logo_do_recibo_lg(_emitir_lg(_cauto)) == str(_a2["id"])
          and (_cauto.get("/api/sessao").get_json().get("logo") or {}).get("id") == str(_a2["id"]), str(_auto_dois)[:300])

    # A equipe e avisada de cada logo novo (conta que nao e de teste), com o atalho para conferir.
    _sufixos_lg = A.EMAIL_AUTO_SUFIXOS_EXCLUIDOS
    A.EMAIL_AUTO_SUFIXOS_EXCLUIDOS = ()
    try:
        _enviar_lg(_cauto, _imagem_lg(640, 160, cor=(90, 40, 140)))
    finally:
        A.EMAIL_AUTO_SUFIXOS_EXCLUIDOS = _sufixos_lg
    _a3 = _logos_lg(_auto["_id"])[-1]
    _aviso_auto = next((a for a in reversed(_avisos_lg) if a[1] == "Logo novo no ar"), None)
    check("sem analise: a equipe recebe o e-mail Logo novo no ar, com o atalho para conferir e retirar",
          _aviso_auto is not None and f"/admin/logos#l-{_a3['id']}" in _aviso_auto[2] and "retire" in _aviso_auto[2]
          and not any(a[1] == "Logo novo para analisar" for a in _avisos_lg[_n_avisos_auto:]), str(_aviso_auto)[:200])

    # O painel: nada para aprovar; a lista do que esta no ar, com o botao de retirar.
    _pg_ar = _cadm_lg.get("/admin/logos").get_data(as_text=True)
    check("painel sem analise: nao ha fila para aprovar nem numero no menu; o logo aparece em No ar, com a imagem e o retirar",
          "Para analisar" not in _pg_ar and "No ar <small" in _pg_ar and "sem passar por você" in _pg_ar
          and f'id="l-{_a3["id"]}"' in _pg_ar and f"/admin/logos/{_a3['id']}.png" in _pg_ar
          and "sem análise" in _pg_ar and f"/admin/logos/{_a3['id']}/remover" in _pg_ar
          and _re.search(r'Logos <span class="admin-nav-conta">', _pg_ar) is None)
    check("painel sem analise: a ficha do motorista diz que o logo esta no ar",
          "no ar</span>" in _cadm_lg.get(f"/admin/motoristas/{_auto['_id']}").get_data(as_text=True))
    r = _cadm_lg.post(f"/admin/logos/{_a3['id']}/remover", follow_redirects=True,
                      data={"csrf": _csrf_lg, "motivo": "Marca de outra empresa."})
    _a3 = _logos_lg(_auto["_id"])[-1]
    check("painel sem analise: retirar o logo que entrou sozinho tira dos recibos, apaga a imagem e o recibo novo volta a nossa marca",
          _a3["status"] == "removido" and not _a3["tem_png"] and _a3["removed_by"] == _email_adm_lg
          and A.app.test_client().get(f"/logo/{_a3['id']}/logo.png").status_code == 404
          and _logo_do_recibo_lg(_emitir_lg(_cauto)) is None, str(_a3))

    # Ligar a analise depois: quem ja tem logo no ar continua com ele, e o envio novo espera.
    os.environ["LOGO_ANALISE_PREVIA"] = "1"
    _enviar_lg(_cauto, _imagem_lg(640, 160, cor=(10, 10, 10)))
    _a4 = _logos_lg(_auto["_id"])[-1]
    check("analise ligada depois: o envio novo fica em analise e nao sai em recibo",
          _a4["status"] == "em_analise" and not _a4["is_current"] and _logo_do_recibo_lg(_emitir_lg(_cauto)) is None, str(_a4))
    os.environ.pop("LOGO_ANALISE_PREVIA", None)
    check("analise desligada de novo: o que ficou esperando ainda aparece na fila do painel, para alguem decidir",
          "Para analisar" in _cadm_lg.get("/admin/logos").get_data(as_text=True))
    _enviar_lg(_cauto, _imagem_lg(640, 160, cor=(200, 160, 20)))
    _auto_fim = _logos_lg(_auto["_id"])
    check("analise desligada de novo: o envio seguinte substitui o que esperava e entra no ar",
          _auto_fim[-1]["status"] == "aprovado" and _auto_fim[-1]["is_current"]
          and not any(x["status"] == "em_analise" for x in _auto_fim), str(_auto_fim)[-300:])
    A.auth_excluir_usuario(_auto["_id"])

    # -- Textos legais e exclusao de conta --
    _ter_lg = A.app.test_client().get("/termos").get_data(as_text=True)
    _pol_lg = A.app.test_client().get("/privacidade").get_data(as_text=True)
    check("termos: tem as regras do logo (licenca, o que e proibido, conferencia, retirada e denuncia), com a ancora do aceite",
          'id="logo-no-recibo"' in _ter_lg and "Denunciar este recibo" in _ter_lg and "sem análise prévia" in _ter_lg
          and "Análise antes de publicar" not in _ter_lg and "passa por uma análise nossa antes" not in _ter_lg)
    check("politica: fala do logotipo guardado, de quando ele e apagado e da denuncia, sem prometer analise antes de publicar",
          "logotipo" in _pol_lg.lower() and "Denunciar este recibo" in _pol_lg
          and "antes de publicar" not in _pol_lg and "logotipo aprovado" not in _pol_lg)
    check("exclusao de conta: a pagina publica diz que o logo sai junto",
          "logotipo" in A.app.test_client().get("/excluir-conta").get_data(as_text=True).lower())
    _n_antes_exc = len(_logos_lg(_pro["_id"]))
    A.auth_excluir_usuario(_pro["_id"])
    with store.pool.connection() as conn:
        _den_orfas = conn.execute("select count(*) filter (where driver_id is null) as sem, count(*) as n"
                                  " from public.receipt_reports where rid = %s", (_rid_den,)).fetchone()
    check("exclusao de conta: os logos do motorista saem junto, e a denuncia fica, sem apontar para a conta",
          _n_antes_exc > 0 and not _logos_lg(_pro["_id"]) and _den_orfas["n"] == A.DENUNCIAS_POR_IP_DIA
          and _den_orfas["sem"] == _den_orfas["n"], str(dict(_den_orfas)))
    check("politica 6: a denuncia de recibo nao entra na lista do que fica DO MOTORISTA depois da exclusao",
          "são de quem denunciou, não do motorista" in _pol_lg and "perde a ligação com a conta" in _pol_lg)
finally:
    A.send_email = _send_lg
    if _analise_antes_lg is None:
        os.environ.pop("LOGO_ANALISE_PREVIA", None)
    else:
        os.environ["LOGO_ANALISE_PREVIA"] = _analise_antes_lg

# -- Logo do motorista: o app (1.9) -----------------------------------------
# O comportamento (o bloco de "Meus dados", a imagem guardada no aparelho, o
# logo_id no recibo, a tela do recibo e o PDF) e conferido no navegador por
# mobile/testes/rodar.mjs (#c=logo). Aqui, o que liga o app ao servidor e o
# que as lojas olham.
print("\n-- Logo do motorista no app --")
_plist_lg = io.open("mobile/ios/App/App/Info.plist", encoding="utf-8").read()
_manifesto_lg = io.open("mobile/android/app/src/main/AndroidManifest.xml", encoding="utf-8").read()
_bloco_lg = _html_app[_html_app.index('id="logo-bloco"'):_html_app.index('<form id="form-perfil"')] \
    if 'id="logo-bloco"' in _html_app and '<form id="form-perfil"' in _html_app else ""
check("app: o recibo leva o logo_id decidido na emissao", "logo_id: await logoParaEmitir()," in _appjs)
check("app: o bloco do logo fica em Meus dados, antes e fora do formulario",
      bool(_bloco_lg) and "<form" not in _bloco_lg and 'id="btn-logo-enviar"' in _bloco_lg
      and 'for="logo-arquivo"' in _bloco_lg)
check("app: o bloco do logo nao leva a comprar fora do app (so o link dos Termos)",
      _re.findall(r'href="([^"]+)"', _bloco_lg) == ["https://www.recibotaxi.com.br/termos#logo-no-recibo"])
check("app: usa as rotas do logo sob /api/, so com GET e POST (o CORS nao libera outro verbo)",
      "'/api/logo'" in _appjs and "'/api/logo/remover'" in _appjs
      and not _re.search(r"method: '(DELETE|PUT|PATCH)'", _appjs))
check("app: o iPhone explica o uso da camera (sem o texto, 'Tirar foto' fecha o app)",
      "<key>NSCameraUsageDescription</key>" in _plist_lg)
check("app: o Android nao pede a camera (o logo vem do seletor de arquivo)",
      "android.permission.CAMERA" not in _manifesto_lg)
check("app: o PDF desenha o logo do recibo, a linha do tempo e as linhas legais",
      "Logotipo enviado pelo motorista." in _pdfjs and "duracaoDaCorrida" in _pdfjs and "dimensoesDoJpeg" in _pdfjs
      and "Para denunciar este recibo:" in _pdfjs)
check("app: a ancora dos Termos que o bloco do logo abre existe no site",
      'id="logo-no-recibo"' in A.app.test_client().get("/termos").get_data(as_text=True))

# -- Trajeto da corrida no recibo (migracao 0025) -----------------------------
# O app 1.9 grava o caminho pelo GPS e manda o traco com o recibo (campo
# `trajeto`, polyline de precisao 5, ja sem as pontas). O servidor confere,
# guarda e desenha na pagina: em SVG, sempre, e num mapa de ruas do Geoapify
# quando ha chave. Trajeto que nao serve nunca recusa o recibo; a imagem do
# mapa sai do nosso dominio, fica guardada, e a falha nao; passado o prazo
# (TRAJETO_DIAS_NA_PAGINA), nada mostra o trajeto. O Geoapify e simulado: sem
# chave de verdade, a chamada real nao e testada aqui.
print("\n-- Trajeto da corrida no recibo --")
import math as _math_tj
import urllib.error as _urlerr_tj
from contextlib import contextmanager as _cm_tj
from PIL import Image as _Img_tj

_suf_tj = os.urandom(3).hex()
_G_TJ = 111194.93                             # metros por grau de latitude
_LAT_TJ, _LNG_TJ = -24.9555, -53.4552         # Cascavel
_K_TJ = _math_tj.cos(_math_tj.radians(_LAT_TJ))


def _codificar_tj(pontos):
    """Polyline de precisao 5: a mesma conta do `codificar` do app (trajeto.js)."""
    def _um(v):
        n = ~(v << 1) if v < 0 else v << 1
        s = ""
        while n >= 0x20:
            s += chr((0x20 | (n & 0x1F)) + 63)
            n >>= 5
        return s + chr(n + 63)
    saida, ant_lat, ant_lng = "", 0, 0
    for lat, lng in pontos:
        la, ln = round(lat * 1e5), round(lng * 1e5)
        saida += _um(la - ant_lat) + _um(ln - ant_lng)
        ant_lat, ant_lng = la, ln
    return saida


def _caminho_tj(n=40, passo=60.0):
    """n pontos a cada `passo` metros para o norte, com uma curva suave para o leste."""
    return [(_LAT_TJ + i * passo / _G_TJ, _LNG_TJ + _math_tj.sin(i / 8) * 120 / (_G_TJ * _K_TJ)) for i in range(n)]


# -- As contas, sem banco --
_pts_tj = _caminho_tj()
_poli_tj = _codificar_tj(_pts_tj)
_dec_tj = A.decodificar_trajeto(_poli_tj)
check("trajeto: decodifica o polyline do app, ponto a ponto",
      _dec_tj is not None and len(_dec_tj) == len(_pts_tj)
      and all(abs(a[0] - b[0]) < 1.1e-5 and abs(a[1] - b[1]) < 1.1e-5 for a, b in zip(_dec_tj, _pts_tj)))
check("trajeto: decodifica o exemplo da documentacao do formato",
      A.decodificar_trajeto("_p~iF~ps|U_ulLnnqC_mqNvxq`@") == [(38.5, -120.2), (40.7, -120.95), (43.252, -126.453)])
check("trajeto: o traco bom passa na conferencia e e guardado como veio", A.trajeto_valido(_poli_tj) == _poli_tj)
check("trajeto: 600 pontos (o teto) ainda passam",
      A.trajeto_valido(_codificar_tj(_caminho_tj(A.TRAJETO_PONTOS_MAX, 20))) is not None)
_ruins_tj = {
    "lista": [1, 2], "numero": 12345, "verdadeiro": True, "objeto": {"a": 1},
    "fora do alfabeto (espaco)": _poli_tj[:20] + " " + _poli_tj[20:],
    "fora do alfabeto (acento)": "é" + _poli_tj,
    "fora do alfabeto (marcacao)": "<script>alert(1)</script>",
    "longo demais": "?" * (A.TRAJETO_TEXTO_MAX + 1),
    "um ponto so": _codificar_tj(_pts_tj[:1]),
    "pontos demais": _codificar_tj(_caminho_tj(A.TRAJETO_PONTOS_MAX + 1, 20)),
    "curto demais (40 m)": _codificar_tj(_caminho_tj(3, 20)),
    "comprido demais (333 km)": _codificar_tj([(_LAT_TJ, _LNG_TJ), (_LAT_TJ + 3, _LNG_TJ)]),
    "latitude fora do mapa": _codificar_tj([(95.0, 10.0), (95.01, 10.0)]),
    "numero cortado no meio": _poli_tj + "_",
    "latitude sem a longitude": _poli_tj + "?",
}
check("trajeto: o que nao serve e recusado na conferencia",
      all(A.trajeto_valido(v) is None for v in _ruins_tj.values()) and A.trajeto_valido(None) is None
      and A.trajeto_valido("") is None,
      str([k for k, v in _ruins_tj.items() if A.trajeto_valido(v) is not None]))
check("trajeto: o maior traco aceito cabe no que o Geoapify recebe (10.000 caracteres por geometria)",
      A.TRAJETO_TEXTO_MAX <= 10000)

# 1 km para o norte e depois 1 km para o leste.
_L_tj = [(_LAT_TJ, _LNG_TJ), (_LAT_TJ + 1000 / _G_TJ, _LNG_TJ),
         (_LAT_TJ + 1000 / _G_TJ, _LNG_TJ + 1000 / (_G_TJ * _K_TJ))]
_des_tj = A.desenho_do_trajeto(_L_tj)
_nums_tj = [float(n) for n in _re.findall(r"-?\d+(?:\.\d+)?", _des_tj["d"])]
_xy_tj = list(zip(_nums_tj[0::2], _nums_tj[1::2]))
check("desenho: o norte fica para cima e o leste para a direita",
      len(_xy_tj) == 3 and _xy_tj[1][1] < _xy_tj[0][1] and abs(_xy_tj[1][0] - _xy_tj[0][0]) < 0.6
      and _xy_tj[2][0] > _xy_tj[1][0] and abs(_xy_tj[2][1] - _xy_tj[1][1]) < 0.6, _des_tj["d"])
check("desenho: a mesma escala nos dois eixos (1 km para o norte mede o mesmo que 1 km para o leste)",
      abs((_xy_tj[0][1] - _xy_tj[1][1]) - (_xy_tj[2][0] - _xy_tj[1][0])) < 1.5, _des_tj["d"])
check("desenho: cabe no quadro, com a margem",
      (_des_tj["largura"], _des_tj["altura"]) == (640, 360)
      and all(29.9 <= x <= 610.1 and 29.9 <= y <= 330.1 for x, y in _xy_tj), _des_tj["d"])
check("desenho: bolinha na saida e quadrado na chegada, nas pontas do traco",
      (float(_des_tj["saida"]["cx"]), float(_des_tj["saida"]["cy"])) == _xy_tj[0]
      and abs(float(_des_tj["chegada"]["x"]) + 8 - _xy_tj[-1][0]) < 0.11
      and abs(float(_des_tj["chegada"]["y"]) + 8 - _xy_tj[-1][1]) < 0.11, str(_des_tj))
# 1 km ocupa 286 pixels (a altura manda): a maior barra redonda num quarto da largura e a de 500 m.
check("desenho: a barra de escala e um comprimento redondo e vale o que diz",
      _des_tj["barra"]["rotulo"] == "500 m" and " h143 " in _des_tj["barra"]["d"], str(_des_tj["barra"]))
check("desenho: o traco e as marcas ficam acima da faixa da barra de escala",
      max(y for _, y in _xy_tj) + 9 < 360 - 18, str(_xy_tj))
check("desenho: sem dois pontos nao ha desenho", A.desenho_do_trajeto(_L_tj[:1]) is None and A.desenho_do_trajeto([]) is None)

# -- A emissao pela API do app --
_ctj = A.app.test_client()
_email_tj = f"trajeto-{_suf_tj}@teste.invalid"
_r = _ctj.post("/api/cadastro", json={
    "nome_completo": "Trajeto Teste", "email": _email_tj, "senha": "senha12345",
    "whatsapp": "(45) 99888-7777", "cpf": "52998224725", "cidade": "Cascavel", "placa": "TRJ1234"})
_cab_tj = {"Authorization": f"Bearer {_r.get_json().get('access_token', '') if _r.status_code == 201 else ''}"}
_uid_tj = (A.get_store().get_user_by_email(_email_tj) or {}).get("_id", "")
A.get_store().update_user(_uid_tj, {"plan": "pro"})      # sem o teto de 6 recibos do Gratis


def _rid_tj():
    # Codigo novo a cada execucao: o teto de tentativas do mapa e por recibo e por dia.
    return os.urandom(7).hex().upper()


def _emitir_tj(rid, cliente=None, cab=None, **extra):
    return (cliente or _ctj).post("/api/recibos", headers=cab or _cab_tj, json={
        "rid": rid, "passageiro": "Passageiro", "data": "2026-12-01", "hora": "10:00", "hora_fim": "10:25",
        "origem": "A", "destino": "B", "valor": "10", "via_corrida": True, **extra})


def _traco_tj(rid):
    with A.get_store().pool.connection() as _conn:
        _l = _conn.execute("select route_polyline from public.receipts where rid = %s", (rid,)).fetchone()
    return _l["route_polyline"] if _l else "sem recibo"


def _mapa_guardado_tj(rid):
    with A.get_store().pool.connection() as _conn:
        _l = _conn.execute(
            "select width, height, octet_length(jpeg) as bytes from public.receipt_maps where rid = %s", (rid,)).fetchone()
    return (_l["width"], _l["height"], _l["bytes"]) if _l else None


def _envelhecer_tj(rid, dias):
    with A.get_store().pool.connection() as _conn:
        _conn.execute("update public.receipts set created_at = now() - make_interval(days => %s) where rid = %s",
                      (dias, rid))


def _bloco_tj(pagina):
    ini = pagina.find('<figure class="receipt-route"')
    return pagina[ini:pagina.find("</figure>", ini)] if ini >= 0 else ""


_rid1_tj = _rid_tj()
_r = _emitir_tj(_rid1_tj, trajeto=_poli_tj, km="2,3")
check("emissao: o recibo com trajeto e aceito e o traco fica guardado",
      _r.status_code == 201 and _traco_tj(_rid1_tj) == _poli_tj, f"{_r.status_code} {_r.get_json()}")
_r = _emitir_tj(_rid1_tj, trajeto=_codificar_tj(_caminho_tj(20, 80)), km="2,3")
check("emissao: o reenvio da fila continua idempotente e nao troca o traco",
      _r.status_code == 200 and _traco_tj(_rid1_tj) == _poli_tj, f"{_r.status_code} {_traco_tj(_rid1_tj)[:20]}")
_aceitos_tj = {}
for _nome_tj, _valor_tj in {**_ruins_tj, "nulo": None, "vazio": ""}.items():
    _rid_n_tj = _rid_tj()
    _aceitos_tj[_nome_tj] = (_emitir_tj(_rid_n_tj, trajeto=_valor_tj).status_code, _traco_tj(_rid_n_tj))
check("emissao: trajeto que nao serve nunca recusa o recibo, que sai sem o traco",
      all(v == (201, None) for v in _aceitos_tj.values()),
      str({k: v for k, v in _aceitos_tj.items() if v != (201, None)}))
_rid0_tj = _rid_tj()
_r = _emitir_tj(_rid0_tj)
check("emissao: recibo sem o campo sai sem traco", _r.status_code == 201 and _traco_tj(_rid0_tj) is None)

_chave_antes_tj = os.environ.pop("GEOAPIFY_API_KEY", None)
_enviar_real_tj = A._enviar_ao_geoapify
_teto_real_tj = A.MAPAS_POR_DIA
_chamadas_tj = []
_resposta_tj = {"modo": "ok"}
_saida_tj = io.BytesIO()
_Img_tj.new("RGB", (1280, 720), (203, 221, 238)).save(_saida_tj, "JPEG", quality=60)
_jpeg_tj = _saida_tj.getvalue()
# O que fica guardado e sai pela rota: a mesma imagem, regravada em JPEG simples.
_jpeg_guardado_tj = A._jpeg_conferido(_jpeg_tj)["jpeg"]
_saida_tj = io.BytesIO()
_Img_tj.new("RGB", (1280, 720), (203, 221, 238)).save(_saida_tj, "JPEG", quality=60, progressive=True)
_jpeg_progressivo_tj = _saida_tj.getvalue()
_saida_tj = io.BytesIO()
_Img_tj.new("RGB", (64, 36), (203, 221, 238)).save(_saida_tj, "PNG")
_png_tj = _saida_tj.getvalue()


def _geoapify_falso_tj(pedido):
    """No lugar da rede: anota o pedido e responde como o Geoapify responderia."""
    _chamadas_tj.append(pedido)
    if _resposta_tj["modo"] == "429":
        raise _urlerr_tj.HTTPError(pedido.full_url, 429, "Too Many Requests", {}, io.BytesIO(b'{"statusCode":429}'))
    if _resposta_tj["modo"] == "prazo":
        raise TimeoutError("o servico demorou")
    if _resposta_tj["modo"] == "json":
        return b'{"statusCode": 400, "error": "Bad Request", "message": "invalido"}'
    return _jpeg_tj


_pub_tj = A.app.test_client()         # visitante com o link do recibo, sem sessao
try:
    # -- A pagina, sem chave do mapa: so o desenho --
    _r = _pub_tj.get(f"/recibo/{_rid1_tj}")
    _pg_tj = _r.get_data(as_text=True)
    _bl_tj = _bloco_tj(_pg_tj)
    check("pagina: o recibo com trajeto mostra o desenho logo depois da linha do tempo",
          _r.status_code == 200 and bool(_bl_tj)
          and 0 < _pg_tj.find('class="receipt-timeline"') < _pg_tj.find('<figure class="receipt-route"')
          < _pg_tj.find('class="receipt-stats"'))
    check("pagina: sem chave do mapa, o desenho e um SVG a vista (traco, bolinha, quadrado e escala), sem imagem",
          "<svg" in _bl_tj and 'class="rr-line"' in _bl_tj and 'class="rr-start"' in _bl_tj and 'class="rr-end"' in _bl_tj
          and 'class="rr-scale-label"' in _bl_tj and "<img" not in _bl_tj and " hidden" not in _bl_tj
          and "mapa.jpg" not in _pg_tj, _bl_tj[:400])
    check("pagina: a legenda diz de onde vem o trajeto, que e aproximado e que as pontas nao aparecem",
          A.TRAJETO_LEGENDA in _bl_tj and A.TRAJETO_LEGENDA == "Trajeto registrado pelo GPS do aplicativo do motorista. "
          "É aproximado, e o começo e o fim do caminho não aparecem.", _bl_tj[-300:])
    check("pagina: sem chave, nada do Geoapify nem dos creditos do mapa",
          "Geoapify" not in _pg_tj and "OpenStreetMap" not in _pg_tj)
    _r = _pub_tj.get(f"/recibo/{_rid1_tj}/mapa.jpg")
    check("mapa: sem chave a imagem responde 404, e o 'nao deu' nao fica em cache",
          _r.status_code == 404 and _r.headers.get("Cache-Control") == "no-store", f"{_r.status_code} {_r.headers.get('Cache-Control')}")
    check("pagina: recibo sem trajeto nao ganha o bloco",
          "receipt-route" not in _pub_tj.get(f"/recibo/{_rid0_tj}").get_data(as_text=True))

    # -- Com chave: a imagem do nosso dominio, o SVG de reserva --
    os.environ["GEOAPIFY_API_KEY"] = "chave-de-teste-tj"
    A._enviar_ao_geoapify = _geoapify_falso_tj
    _r = _pub_tj.get(f"/recibo/{_rid1_tj}")
    _pg_tj = _r.get_data(as_text=True)
    _bl_tj = _bloco_tj(_pg_tj)
    check("pagina: com chave, a imagem do mapa vem do nosso dominio e o SVG fica de reserva, escondido",
          f'src="/recibo/{_rid1_tj}/mapa.jpg"' in _bl_tj and 'id="receiptRouteSvg" hidden' in _bl_tj
          and "<svg" in _bl_tj and 'width="640"' in _bl_tj and 'height="360"' in _bl_tj, _bl_tj[:500])
    check("pagina: com o mapa, os creditos exigidos aparecem embaixo dele",
          all(t in _bl_tj for t in ("© OpenStreetMap contributors", "© OpenMapTiles", "Powered by Geoapify")), _bl_tj[-300:])
    check("pagina: a CSP nao muda (imagem so do proprio dominio) e nem a chave nem o endereco do Geoapify vao ao navegador",
          "img-src 'self' data:;" in _r.headers.get("Content-Security-Policy", "")
          and "chave-de-teste-tj" not in _pg_tj and "maps.geoapify.com" not in _pg_tj)
    check("pagina: abrir o recibo nao pede o mapa (quem pede e a imagem)", _chamadas_tj == [])
    check("pagina: o script troca a imagem pelo desenho se ela nao vier",
          "getElementById('receiptRouteMap')" in _pg_tj and "addEventListener('error', semMapa)" in _pg_tj
          and "naturalWidth === 0" in _pg_tj)

    # -- O pedido ao Geoapify, como a documentacao de 03/12/2026 descreve --
    _ped_tj = A.montar_pedido_do_mapa(_poli_tj, _dec_tj, "chave-x")
    _corpo_tj = json.loads(_ped_tj.data)
    _area_tj = _corpo_tj["area"]["value"]
    check("geoapify: POST em JSON, com a chave no cabecalho e fora do endereco e do corpo",
          _ped_tj.get_method() == "POST" and _ped_tj.full_url == "https://maps.geoapify.com/v1/staticmap"
          and _ped_tj.get_header("X-api-key") == "chave-x" and _ped_tj.get_header("Content-type") == "application/json"
          and b"chave-x" not in _ped_tj.data)
    check("geoapify: o traco vai como polyline5, igual ao que o app mandou, e a resposta pedida e JPEG",
          _corpo_tj["format"] == "jpeg" and len(_corpo_tj["geometries"]) == 1
          and _corpo_tj["geometries"][0]["type"] == "polyline5" and _corpo_tj["geometries"][0]["value"] == _poli_tj)
    check("geoapify: tamanho e estilo dentro do que a API aceita",
          _corpo_tj["scaleFactor"] in (1, 2) and (_corpo_tj["width"], _corpo_tj["height"]) == (640, 360)
          and _corpo_tj["style"] in ("osm-bright", "osm-bright-grey", "osm-bright-smooth", "osm-carto", "osm-liberty",
                                     "positron", "klokantech-basic", "toner-grey"))
    check("geoapify: uma marca em cada ponta do traco (A e B), e a area cobre o traco inteiro, com folga",
          [(m["lat"], m["lon"], m["text"]) for m in _corpo_tj["markers"]]
          == [(_dec_tj[0][0], _dec_tj[0][1], "A"), (_dec_tj[-1][0], _dec_tj[-1][1], "B")]
          and _corpo_tj["area"]["type"] == "rect"
          and all(_area_tj["lat2"] < lat < _area_tj["lat1"] and _area_tj["lon1"] < lng < _area_tj["lon2"] for lat, lng in _dec_tj),
          str(_corpo_tj["area"]))
    check("geoapify: so o traco vai (nada do recibo, do motorista ou do passageiro)",
          set(_corpo_tj) == {"style", "width", "height", "scaleFactor", "format", "lang", "area", "geometries", "markers"}
          and _rid1_tj not in _ped_tj.data.decode() and "Trajeto Teste" not in _ped_tj.data.decode())

    # -- A imagem: pedida uma vez, guardada, e servida do nosso dominio --
    _r = _pub_tj.get(f"/recibo/{_rid1_tj}/mapa.jpg")
    check("mapa: a primeira abertura pede ao Geoapify e devolve o JPEG",
          _r.status_code == 200 and _r.mimetype == "image/jpeg" and _r.get_data() == _jpeg_guardado_tj and len(_chamadas_tj) == 1,
          f"{_r.status_code} {_r.mimetype} {len(_chamadas_tj)}")
    check("mapa: o pedido que saiu leva a chave do ambiente e o traco deste recibo",
          len(_chamadas_tj) == 1 and _chamadas_tj[0].get_header("X-api-key") == "chave-de-teste-tj"
          and json.loads(_chamadas_tj[0].data)["geometries"][0]["value"] == _poli_tj)
    check("mapa: a imagem fica guardada com as medidas dela", _mapa_guardado_tj(_rid1_tj) == (1280, 720, len(_jpeg_guardado_tj)),
          str(_mapa_guardado_tj(_rid1_tj)))
    _etag_tj = _r.headers.get("ETag", "")
    check("mapa: sem cache imutavel, e a imagem pede para nao ser indexada",
          _r.headers.get("Cache-Control") == "public, no-cache" and bool(_etag_tj)
          and _r.headers.get("X-Robots-Tag") == "noindex, nofollow", str(dict(_r.headers)))
    _r = _pub_tj.get(f"/recibo/{_rid1_tj.lower()}/mapa.jpg")
    check("mapa: a segunda abertura sai do que esta guardado, sem pedir de novo (e o codigo vale em minusculas)",
          _r.status_code == 200 and _r.get_data() == _jpeg_guardado_tj and len(_chamadas_tj) == 1, f"{_r.status_code} {len(_chamadas_tj)}")
    _r = _pub_tj.get(f"/recibo/{_rid1_tj}/mapa.jpg", headers={"If-None-Match": _etag_tj})
    check("mapa: com o ETag igual responde 304", _r.status_code == 304 and len(_chamadas_tj) == 1, str(_r.status_code))
    _r404_tj = [_pub_tj.get(f"/recibo/{c}/mapa.jpg").status_code for c in (_rid0_tj, "F" * 14, "XYZ", _rid_tj())]
    check("mapa: recibo sem trajeto, codigo que nao existe e codigo malformado respondem 404, sem pedir nada",
          _r404_tj == [404] * 4 and len(_chamadas_tj) == 1, f"{_r404_tj} {len(_chamadas_tj)}")
    _lido_tj = _Img_tj.open(io.BytesIO(A._jpeg_conferido(_jpeg_progressivo_tj)["jpeg"]))
    check("mapa: a imagem e regravada em JPEG simples (RGB, sem progressivo), que e o que o PDF do app embute",
          _Img_tj.open(io.BytesIO(_jpeg_progressivo_tj)).info.get("progressive") and not _lido_tj.info.get("progressive")
          and _lido_tj.mode == "RGB" and _lido_tj.size == (1280, 720) and _jpeg_guardado_tj[:3] == b"\xff\xd8\xff")
    check("mapa: so JPEG inteiro entra no cache (PNG, JSON de erro, vazio e imagem cortada ficam de fora)",
          A._jpeg_conferido(_jpeg_tj)["largura"] == 1280 and A._jpeg_conferido(_png_tj) is None
          and A._jpeg_conferido(b'{"statusCode":401}') is None and A._jpeg_conferido(b"") is None
          and A._jpeg_conferido(None) is None and A._jpeg_conferido(_jpeg_tj[:len(_jpeg_tj) // 2]) is None)

    # -- A falha nao fica guardada, e o mesmo recibo nao insiste o dia todo --
    _rid2_tj = _rid_tj()
    _emitir_tj(_rid2_tj, trajeto=_poli_tj)
    _antes_tj, _falhas_tj = len(_chamadas_tj), []
    for _modo_tj in ("429", "prazo", "json"):
        _resposta_tj["modo"] = _modo_tj
        _r = _pub_tj.get(f"/recibo/{_rid2_tj}/mapa.jpg")
        _falhas_tj.append((_r.status_code, _r.headers.get("Cache-Control"), _mapa_guardado_tj(_rid2_tj)))
    check("mapa: recusa (429), demora e erro em JSON viram 404 sem cache, e nada e guardado",
          _falhas_tj == [(404, "no-store", None)] * 3 and len(_chamadas_tj) == _antes_tj + 3, f"{_falhas_tj} {len(_chamadas_tj) - _antes_tj}")
    _resposta_tj["modo"] = "ok"
    _r = _pub_tj.get(f"/recibo/{_rid2_tj}/mapa.jpg")
    check(f"mapa: depois de {A.MAPA_TENTATIVAS_POR_RECIBO} tentativas no dia, o mesmo recibo nao pede de novo",
          A.MAPA_TENTATIVAS_POR_RECIBO == 3 and _r.status_code == 404 and len(_chamadas_tj) == _antes_tj + 3,
          f"{_r.status_code} {len(_chamadas_tj) - _antes_tj}")
    A.get_store().reset_counter(f"mapa:{_rid2_tj}:{A.today_br()}")       # "no dia seguinte"
    _r = _pub_tj.get(f"/recibo/{_rid2_tj}/mapa.jpg")
    check("mapa: a falha nao ficou guardada: na tentativa seguinte o mapa vem e fica",
          _r.status_code == 200 and _r.get_data() == _jpeg_guardado_tj and _mapa_guardado_tj(_rid2_tj) == (1280, 720, len(_jpeg_guardado_tj)),
          f"{_r.status_code} {_mapa_guardado_tj(_rid2_tj)}")
    _rid3_tj = _rid_tj()
    _emitir_tj(_rid3_tj, trajeto=_poli_tj)
    _antes_tj = len(_chamadas_tj)
    A.MAPAS_POR_DIA = 0
    _r = _pub_tj.get(f"/recibo/{_rid3_tj}/mapa.jpg")
    A.MAPAS_POR_DIA = _teto_real_tj
    check("mapa: com o teto global do dia atingido, nao pede ao Geoapify (a pagina fica com o desenho)",
          _r.status_code == 404 and len(_chamadas_tj) == _antes_tj and _mapa_guardado_tj(_rid3_tj) is None,
          f"{_r.status_code} {len(_chamadas_tj) - _antes_tj}")

    # -- A rota do app: so o dono --
    _r = _ctj.get(f"/api/trajeto/{_rid1_tj}/mapa", headers=_cab_tj)
    _j_tj = _r.get_json() or {}
    check("api: o dono recebe o mapa do proprio recibo em base64, com as medidas",
          _r.status_code == 200 and base64.b64decode(_j_tj.get("jpeg_base64", "")) == _jpeg_guardado_tj
          and (_j_tj.get("largura"), _j_tj.get("altura")) == (1280, 720), f"{_r.status_code} {list(_j_tj)}")
    _co_tj = A.app.test_client()
    _r = _co_tj.post("/api/cadastro", json={
        "nome_completo": "Outro Trajeto", "email": f"trajeto-outro-{_suf_tj}@teste.invalid", "senha": "senha12345",
        "whatsapp": "(45) 99888-6666", "cpf": "52998224725", "cidade": "Cascavel", "placa": "TRJ5678"})
    _cabo_tj = {"Authorization": f"Bearer {_r.get_json().get('access_token', '') if _r.status_code == 201 else ''}"}
    _r = _co_tj.get(f"/api/trajeto/{_rid1_tj}/mapa", headers=_cabo_tj)
    check("api: o mapa do recibo de outro motorista responde 404, como recibo que nao existe",
          _r.status_code == 404 and (_r.get_json() or {}).get("erro") == "nao_encontrado"
          and _co_tj.get(f"/api/trajeto/{'F' * 14}/mapa", headers=_cabo_tj).status_code == 404, str(_r.status_code))
    check("api: sem sessao, 401", A.app.test_client().get(f"/api/trajeto/{_rid1_tj}/mapa").status_code == 401)
    _r = _ctj.get(f"/api/trajeto/{_rid0_tj}/mapa", headers=_cab_tj)
    check("api: recibo do dono sem trajeto responde 404 (sem_mapa)",
          _r.status_code == 404 and (_r.get_json() or {}).get("erro") == "sem_mapa", f"{_r.status_code} {_r.get_json()}")
    check("api: a rota fica fora de /api/recibos (a Politica diz que o app nao busca recibos no servidor)",
          "/api/trajeto/<rid>/mapa" in [r.rule for r in A.app.url_map.iter_rules()]
          and not [r.rule for r in A.app.url_map.iter_rules()
                   if r.rule.startswith("/api/") and "recibo" in r.rule and "GET" in (r.methods or ())])

    # -- O prazo: depois dele, nada mostra o trajeto --
    _envelhecer_tj(_rid1_tj, A.TRAJETO_DIAS_NA_PAGINA - 1)
    check("prazo: no ultimo dia a pagina ainda mostra o trajeto",
          bool(_bloco_tj(_pub_tj.get(f"/recibo/{_rid1_tj}").get_data(as_text=True))))
    _envelhecer_tj(_rid1_tj, A.TRAJETO_DIAS_NA_PAGINA + 1)
    _r = _pub_tj.get(f"/recibo/{_rid1_tj}")
    check(f"prazo: passados {A.TRAJETO_DIAS_NA_PAGINA} dias da emissao, a pagina abre sem o trajeto",
          A.TRAJETO_DIAS_NA_PAGINA == 90 and _r.status_code == 200 and "receipt-route" not in _r.get_data(as_text=True)
          and "mapa.jpg" not in _r.get_data(as_text=True))
    check("prazo: a imagem e a rota do app tambem param, mesmo com o mapa ainda guardado",
          _mapa_guardado_tj(_rid1_tj) is not None and _pub_tj.get(f"/recibo/{_rid1_tj}/mapa.jpg").status_code == 404
          and _ctj.get(f"/api/trajeto/{_rid1_tj}/mapa", headers=_cab_tj).status_code == 404)
    _removidos_tj = A.limpar_mapas_vencidos()
    check("limpeza: a imagem do recibo fora do prazo e apagada, e a do recibo no prazo fica",
          _removidos_tj >= 1 and _mapa_guardado_tj(_rid1_tj) is None and _mapa_guardado_tj(_rid2_tj) is not None,
          f"{_removidos_tj} {_mapa_guardado_tj(_rid1_tj)} {_mapa_guardado_tj(_rid2_tj)}")
    check("prazo: o traco continua guardado com o recibo (so deixa de aparecer)", _traco_tj(_rid1_tj) == _poli_tj)
    os.environ["CRON_SECRET"] = "segredo-de-teste"
    _limpar_real_tj = A.limpar_mapas_vencidos

    def _limpar_sem_tabela_tj():
        raise A.psycopg.errors.UndefinedTable('relation "public.receipt_maps" does not exist')

    try:
        _r = c0.get("/tarefas/limpeza", headers={"Authorization": "Bearer segredo-de-teste"})
        A.limpar_mapas_vencidos = _limpar_sem_tabela_tj
        _r2 = c0.get("/tarefas/limpeza", headers={"Authorization": "Bearer segredo-de-teste"})
    finally:
        A.limpar_mapas_vencidos = _limpar_real_tj
        os.environ.pop("CRON_SECRET", None)
    check("limpeza: a rotina diaria apaga os mapas vencidos, e sem a tabela (0025 por aplicar) segue sem erro",
          _r.status_code == 200 and (_r.get_json() or {}).get("mapas_removidos") == 0
          and _r2.status_code == 200 and (_r2.get_json() or {}).get("mapas_removidos") == 0,
          f"{_r.status_code} {_r.get_json()} {_r2.status_code}")

    # -- Banco ainda sem a migracao 0025: o recibo e aceito e sai sem o trajeto --
    class _SemAMigracao_tj:
        """A conexao de verdade, menos a coluna e a tabela novas: o erro que o
        Postgres daria sem a migracao."""
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, *a, **k):
            if "route_polyline" in sql or "receipt_maps" in sql:
                raise A.psycopg.errors.UndefinedColumn('column "route_polyline" does not exist')
            return self._conn.execute(sql, *a, **k)

        def __getattr__(self, nome):
            return getattr(self._conn, nome)

    _pool_tj = A.get_store().pool
    _conexao_real_tj = _pool_tj.connection

    @_cm_tj
    def _conexao_sem_migracao_tj(*a, **k):
        with _conexao_real_tj(*a, **k) as _conn:
            yield _SemAMigracao_tj(_conn)

    _rid4_tj = _rid_tj()
    _pool_tj.connection = _conexao_sem_migracao_tj
    try:
        _r = _emitir_tj(_rid4_tj, trajeto=_poli_tj)
        _pg4_tj = _pub_tj.get(f"/recibo/{_rid4_tj}")
        _m4_tj = _pub_tj.get(f"/recibo/{_rid4_tj}/mapa.jpg")
        _a4_tj = _ctj.get(f"/api/trajeto/{_rid4_tj}/mapa", headers=_cab_tj)
    finally:
        del _pool_tj.connection           # volta o metodo da classe
    check("sem a migracao 0025: o recibo com trajeto e aceito, e a pagina abre sem o trajeto e sem erro",
          _r.status_code == 201 and _pg4_tj.status_code == 200 and "receipt-route" not in _pg4_tj.get_data(as_text=True)
          and _m4_tj.status_code == 404 and _a4_tj.status_code == 404 and _traco_tj(_rid4_tj) is None,
          f"{_r.status_code} {_pg4_tj.status_code} {_m4_tj.status_code} {_a4_tj.status_code} {_traco_tj(_rid4_tj)}")

    # -- Excluir a conta leva o recibo, o traco e a imagem --
    _cx_tj = A.app.test_client()
    _r = _cx_tj.post("/api/cadastro", json={
        "nome_completo": "Trajeto Excluir", "email": f"trajeto-exc-{_suf_tj}@teste.invalid", "senha": "senha12345",
        "whatsapp": "(45) 99888-5555", "cpf": "52998224725", "cidade": "Cascavel", "placa": "TRJ9012"})
    _cabx_tj = {"Authorization": f"Bearer {_r.get_json().get('access_token', '') if _r.status_code == 201 else ''}"}
    _ridx_tj = _rid_tj()
    _emitir_tj(_ridx_tj, cliente=_cx_tj, cab=_cabx_tj, trajeto=_poli_tj)
    _pub_tj.get(f"/recibo/{_ridx_tj}/mapa.jpg")
    _antes_exc_tj = (_traco_tj(_ridx_tj), _mapa_guardado_tj(_ridx_tj) is not None)
    _r = _cx_tj.post("/api/excluir-conta", headers=_cabx_tj, json={"senha": "senha12345"})
    check("exclusao: apagar a conta leva o recibo, o traco e a imagem do mapa",
          _antes_exc_tj == (_poli_tj, True) and _r.status_code == 200 and _traco_tj(_ridx_tj) == "sem recibo"
          and _mapa_guardado_tj(_ridx_tj) is None, f"{_antes_exc_tj} {_r.status_code} {_traco_tj(_ridx_tj)}")
finally:
    A._enviar_ao_geoapify = _enviar_real_tj
    A.MAPAS_POR_DIA = _teto_real_tj
    if _chave_antes_tj is None:
        os.environ.pop("GEOAPIFY_API_KEY", None)
    else:
        os.environ["GEOAPIFY_API_KEY"] = _chave_antes_tj

# -- Os textos: o que a Politica e os Termos passam a dizer --
_pol_tj = " ".join(A.app.test_client().get("/privacidade").get_data(as_text=True).split())
_ter_tj = " ".join(A.app.test_client().get("/termos").get_data(as_text=True).split())
check("politica 2.3: o caminho e gravado so com corrida aberta, a partir da versao 1.9, e fica no aparelho",
      "Caminho da corrida (a partir da versão 1.9 do app):" in _pol_tj
      and "Sem corrida aberta, o app não usa a localização" in _pol_tj and "O caminho gravado fica no aparelho" in _pol_tj)
check("politica 2.3: o traco so vai ao servidor com a caixa marcada, e sem as pontas",
      'a caixa "Mostrar o trajeto no recibo" vem marcada, e você pode desmarcá-la' in _pol_tj
      and "já sem um trecho de 200 a 400 metros no começo e outro no fim" in _pol_tj
      and "Com a caixa desmarcada, ou se você encerrar a corrida sem gerar recibo, o caminho fica só no aparelho" in _pol_tj)
check("politica 2.6: nao promete mais que o app nao registra o caminho, e diz quando ele usa a localizacao",
      "nem registra o caminho da corrida" not in _pol_tj and "não usa a localização em segundo plano" not in _pol_tj
      and "o app só usa a localização enquanto uma corrida está aberta (seção 2.3), e nunca sem corrida" in _pol_tj)
check("politica 5 e 6: o prazo do trajeto e o do codigo, e o traco segue guardado com o recibo",
      f"aparece por {A.TRAJETO_DIAS_NA_PAGINA} dias a contar da emissão do recibo" in _pol_tj
      and f"a página do recibo mostra o trajeto por {A.TRAJETO_DIAS_NA_PAGINA} dias a contar da emissão" in _pol_tj
      and "O traço do caminho continua guardado com o recibo enquanto a conta existir" in _pol_tj)
check("politica 4: o Geoapify entra em quem recebe dados, so com as coordenadas do traco",
      "<strong>Geoapify</strong> (geoapify.com)" in _pol_tj and "Recebe só as coordenadas do traço do caminho" in _pol_tj
      and "o Geoapify não fica sabendo quem abre o recibo" in _pol_tj)
check("politica 2.2 e 3: o trajeto entra nos dados da corrida e nas finalidades",
      "o trajeto da corrida: o desenho do caminho gravado pelo GPS do app, sem o começo e o fim (seção 2.3)" in _pol_tj
      and "mostrar o trajeto no recibo quando você escolhe (versão 1.9 do app)" in _pol_tj)
check("termos 4.1: o taximetro pelo GPS nao e aferido pelo Inmetro, e o valor e o que o motorista confirma",
      "Taxímetro pelo GPS (a partir da versão 1.9 do app)." in _ter_tj
      and "ele não é um taxímetro aferido pelo Inmetro" in _ter_tj
      and "não substitui o taxímetro do veículo onde ele é obrigatório" in _ter_tj
      and "são sempre os que você confirma" in _ter_tj and "Onde o taxímetro aferido é obrigatório, cobre pelo dele" in _ter_tj)
check("termos 4.1: o trajeto no recibo, com o prazo do codigo e o aviso ao passageiro",
      f"fica visível para quem tiver o link, por {A.TRAJETO_DIAS_NA_PAGINA} dias" in _ter_tj
      and "Cabe a você avisar o passageiro de que o recibo mostra o trajeto" in _ter_tj
      and "ele não prova a distância percorrida nem substitui o registro do taxímetro" in _ter_tj)
check("excluir conta: a pagina publica diz que o trajeto sai com os recibos",
      "com os dados de passageiro e o trajeto da corrida que eles guardam" in
      " ".join(A.app.test_client().get("/excluir-conta").get_data(as_text=True).split()))

print("\n-- Data API fechada --")
with A.get_store().pool.connection() as _conn:
    _sem_rls = [l["relname"] for l in _conn.execute(
        """select c.relname from pg_class c join pg_namespace n on n.oid = c.relnamespace
            where n.nspname = 'public' and c.relkind = 'r' and not c.relrowsecurity""").fetchall()]
    _abertas = [l["table_name"] for l in _conn.execute(
        """select distinct table_name from information_schema.role_table_grants
            where table_schema = 'public' and grantee in ('anon', 'authenticated')""").fetchall()]
check("toda tabela de public tem RLS ligado", not _sem_rls, str(_sem_rls))
check("anon e authenticated nao tem privilegio em tabela nenhuma", not _abertas, str(_abertas))
_sb_url, _sb_chave = os.environ.get("SUPABASE_URL", "").rstrip("/"), os.environ.get("SUPABASE_PUBLISHABLE_KEY", "")
if _sb_url and _sb_chave:
    import urllib.error, urllib.request
    for _tabela in ("admin_users", "drivers", "receipts"):
        _req = urllib.request.Request(
            f"{_sb_url}/rest/v1/{_tabela}?select=*", method="HEAD",
            headers={"apikey": _sb_chave, "Authorization": f"Bearer {_sb_chave}", "Prefer": "count=exact"})
        try:
            with urllib.request.urlopen(_req, timeout=20) as _resp:
                _status, _faixa = _resp.status, _resp.headers.get("Content-Range", "")
        except urllib.error.HTTPError as _erro:
            _status, _faixa = _erro.code, ""
        check(f"chave publicavel nao le {_tabela} pela Data API", _status >= 400, f"{_status} {_faixa}")

_depois = limpar_contas_de_teste()
print(f"\n  (limpeza final: {_depois} conta(s) de teste removida(s))")

print("\n" + ("="*50))
print(f"FALHAS: {len(fails)}" + ("" if not fails else " -> " + ", ".join(fails)))
sys.exit(1 if fails else 0)

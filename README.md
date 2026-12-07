# Recibo Táxi

Aplicação Flask para taxistas emitirem e compartilharem recibos digitais.

- Cadastro e login pelo **Supabase Auth**, com edição dos próprios dados em `/perfil`
- Emissão de recibos, com histórico por conta
- Emitir recibo exige conta (o gerador público sem cadastro foi desligado em 2026-09-22; `/gerar` só redireciona)
- App para iPhone na App Store (link em `APP_STORE_URL`)
- Compartilhamento por WhatsApp ou e-mail, com link público e QR Code
- Assinatura Pro via Stripe
- Persistência em Postgres (Supabase)
- Deploy na Vercel

## Rodar localmente

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env      # depois edite o .env
flask --app app run --debug
```

O `.env` é lido automaticamente (`python-dotenv`). Ele **não** vai para o git nem
para a Vercel — está no `.gitignore` e no `.vercelignore`.

> **Use chaves de teste no `.env`.** As chaves de produção ficam só nas
> Environment Variables do projeto na Vercel. Chave Stripe live move dinheiro real.

### Banco local para desenvolvimento

Os testes rodam contra Postgres de verdade, sem Docker:

```bash
brew install postgresql@17
export PATH="/opt/homebrew/opt/postgresql@17/bin:$PATH"
initdb -D /tmp/rt-pgdata -U postgres --auth=trust
pg_ctl -D /tmp/rt-pgdata -o "-p 55432 -k /tmp/rtpg" -l /tmp/rt-pgdata/server.log start
createdb -h 127.0.0.1 -p 55432 -U postgres recibo_taxi
psql -h 127.0.0.1 -p 55432 -U postgres -d recibo_taxi -f supabase/migrations/0001_schema_inicial.sql
```

Depois é só `DATABASE_URL=postgresql://postgres@127.0.0.1:55432/recibo_taxi` no `.env`.

O app escolhe o store nesta ordem: `SUPABASE_DB_URL` > `DATABASE_URL` > Astra DB >
memória. Sem banco nenhum ele sobe em **modo local** (tudo em memória, some ao
reiniciar); em produção (variável `VERCEL` presente) isso levanta erro em vez de
passar batido, porque os dados não persistiriam.

## Testes

```bash
PERMITIR_TESTE_REMOTO=1 python test_app.py
```

A suíte roda **contra o Supabase**, não contra um banco local. Não é escolha:
desde que a autenticação passou para o Supabase Auth, `drivers.id` é chave
estrangeira de `auth.users`. Um usuário criado no Auth da nuvem não pode ter
perfil num Postgres local — a FK não fecha.

Por isso ela exige opt-in explícito. Toda conta que cria usa o domínio
`@teste.invalid` (TLD reservada pela RFC 2606) e é apagada no início e no fim,
junto com os recibos de convidado e os contadores de rate limit das faixas
reservadas para documentação.

> **Sem dublês onde o real importa.** A versão anterior stubava o
> `construct_event` da Stripe com um fake que devolvia `dict`. Isso escondeu um
> bug em que todo webhook dava 500 em produção, porque o SDK devolve um
> `StripeObject`, que não tem `.get()`. A suíte agora assina os webhooks de
> verdade.


## Variáveis de ambiente

| Variável | Obrigatória | Para quê |
|---|---|---|
| `SECRET_KEY` | sim em produção | Assina sessão e tokens de redefinição de senha |
| `APP_BASE_URL` | recomendada | Monta os links públicos de recibo e de reset |
| `ASTRA_DB_API_ENDPOINT` | sim em produção | Endpoint da Data API |
| `ASTRA_DB_APPLICATION_TOKEN` | sim em produção | Token do Astra |
| `ASTRA_DB_KEYSPACE` | não | Padrão `default_keyspace` |
| `ASTRA_DB_COLLECTION_USERS` | não | Padrão `taxistas` |
| `ASTRA_DB_COLLECTION_RECEIPTS` | não | Padrão `recibos` |
| `ASTRA_DB_COLLECTION_COUNTERS` | não | Padrão `contadores` |
| `STRIPE_SECRET_KEY` | para cobrar | Vazio desativa o checkout |
| `STRIPE_PUBLISHABLE_KEY` | para cobrar | — |
| `STRIPE_WEBHOOK_SECRET` | para cobrar | Valida a assinatura do webhook |
| `STRIPE_PRO_ANUAL_PIX_PRICE_ID` | oferta anual por Pix | Price de pagamento único (`mode=payment`); sem ele a página /oferta/anual diz "indisponível" |
| `STRIPE_PRO_PRICE_ID` | para cobrar | Preço do plano Pro |
| `RESEND_API_KEY` | para o reset de senha | Vazio: cai para SMTP |
| `EMAIL_FROM` | recomendada | Remetente. Exige domínio verificado no Resend |
| `SMTP_HOST` e `SMTP_*` | alternativa ao Resend | Ignorado se houver `RESEND_API_KEY` |
| `CRON_SECRET` | para os crons | Vazio: `/tarefas/limpeza` e `/tarefas/emails` respondem 503 |
| `EMAIL_REPLY_TO` | para a automação | Caixa que recebe as respostas dos e-mails automáticos. Sem ela, as respostas se perdem |
| `EMAIL_FROM_AUTOMACAO` | não | Remetente dos e-mails automáticos. Padrão: o `EMAIL_FROM` |
| `EMAIL_AVISOS` | não | Quem recebe os avisos de cadastro novo e de assinatura nova. Padrão: `suporte@recibotaxi.com.br`; vazio desliga |
| `GEOAPIFY_API_KEY` | para o mapa do trajeto | Chave do Geoapify (Static Maps). Vazio: o recibo mostra o trajeto só como desenho, sem as ruas |

## Banco

Schema em `supabase/migrations/`. Tabelas principais:

- `drivers` — contas dos motoristas, com país e moeda (migração 0010)
- `receipts` — recibos emitidos (`rid` de 14 hex; com 10 a chance de colisão
  passava de 36% em 1 milhão de recibos), cada um com a moeda em que saiu.
  A lista de países e moedas é `PAISES`/`MOEDAS` em `app.py`; o texto do
  recibo continua em português em qualquer país. As somas do painel contam
  só os recibos em real
- `rate_limits` — contadores antiabuso (cadastro, nova senha, login do painel)
- `receipt_quotas` — cota mensal do plano Grátis
- `email_templates`, `email_sends` e `email_settings` — automação de e-mails
  (migração 0007; ver a seção própria)
- `billing_events` — webhooks do RevenueCat e da Stripe como chegaram, e o
  que o servidor fez com cada um (migração 0011; ver "Planos")
- `referrals` — quem indicou quem e quando o indicado emitiu o 1º recibo
  (migração 0012; ver "Planos")
- `ledger_entries` — cópia dos lançamentos do Caixa do app (migração 0022; ver
  "Caixa (app 1.8)")
- `affiliate_commissions` e `affiliate_settings` — comissões e valores do
  programa de afiliados (migração 0023; ver "Afiliados")
- `receipt_maps` — cópia da imagem do mapa do trajeto de cada recibo (migração
  0025; ver "Trajeto da corrida no recibo"). O traço fica em
  `receipts.route_polyline`

**Toda tabela de `public` tem RLS ligado e nenhuma policy** (migração 0006). O
app conecta como `postgres`, dono das tabelas, e não é afetado; o que o RLS
fecha é a Data API do Supabase, que expõe `public` para quem tiver a chave
publicável. Migração que criar tabela nova precisa ligar o RLS nela — a suíte
falha se alguma ficar sem.

Duas funções carregam a lógica que precisa ser atômica:

- `bump_counter(key)` — incremento do rate limit numa ida só ao banco. Só soma
  1; o teto do Caixa, que conta itens do lote, soma N direto na tabela
  (`PostgresStore.bump_counter_by`)
- `consume_receipt_quota(driver, limite)` — consome a cota com `where used < limite`.
  É o que fecha a corrida: sem ela, duas emissões simultâneas furavam o teto.

### Conexão na Vercel

Use o **Transaction pooler** (porta 6543). A conexão direta
(`db.<ref>.supabase.co:5432`) é **IPv6-only** e a Vercel só sai por IPv4 — ela
falha com erro de rede, que parece problema de DNS e não de credencial.

O `psycopg` 3 cria prepared statements sozinho depois de 5 execuções da mesma
query, e o Supavisor em transaction mode não os suporta. Por isso o pool é criado
com `prepare_threshold=None` — sem isso o erro só apareceria em produção, depois
de algum tempo no ar.

## Autenticação

A senha vive no **Supabase Auth**; `drivers` é só o perfil, com a mesma chave
primária de `auth.users`. O trigger `on_auth_user_created` cria o perfil a
partir do `raw_user_meta_data`.

A **sessão continua sendo a do Flask**, já assinada pela `SECRET_KEY`. Assim uma
página comum não paga ida à rede — só cadastro, login e troca de senha falam com
o Auth.

O cadastro usa `admin.create_user` em vez de `sign_up`: não dispara e-mail de
confirmação (o fluxo loga direto) e não passa pelo limite de 30 cadastros a cada
5 minutos.

### Redefinição de senha

Continua sendo o fluxo do app — token `itsdangerous` de uso único — e só a
gravação vai para `admin.update_user_by_id`.

O motivo é concreto: verifiquei no fonte do `supabase-py` 2.31.0 que
`reset_password_for_email` **não honra PKCE**. O link do e-mail entrega os
tokens no *fragmento* da URL, que o navegador não envia ao servidor. Um app
server-rendered não consegue lê-los.

A digital de uso único, que antes vinha do hash da senha, agora vem do
`password_changed_at`.

## Painel administrativo (`/admin`)

Painel interno com os números da plataforma: motoristas, receita (MRR como
faixa, porque o banco não distingue mensal de anual), crescimento e ativação,
funil do Grátis (quem bateu o teto e segue sem pagar), uso, engajamento,
e-mail, abuso e saúde do sistema. Mais lista de motoristas com busca, filtros e
paginação por cursor, e ficha por motorista com CPF e dados do passageiro
mascarados.

Os cards de Engajamento têm botões que abrem a lista de motoristas já filtrada
(`?filtro=login_24h`, `sessao_viva`, `inativos_30d`, `nunca_logou`…). A condição
de cada filtro (`_FILTROS_ENGAJAMENTO`) repete a da consulta que gera o número
do card; a suíte confere que card e lista mostram o mesmo número.

**Administrador não é motorista.** Tabela própria (`admin_users`, migração
0005), senha com hash do werkzeug, sessão própria (`admin_id`). Não há cadastro
pelo site: o admin nasce pelo comando

```bash
flask --app app criar-admin   # pede e-mail e senha; repetir o e-mail redefine a senha
```

Proteções: teto de tentativas de login por dia (20 por IP; 10 por e-mail vindo
do mesmo IP, zerado no login certo; 100 por e-mail somando todos os IPs — o
teto apertado é do par, para que errar a senha tranque quem errou e não o dono
da conta), sessão que expira em 12 h ou 60 min sem uso, CSRF em todo POST,
troca de senha derruba as outras sessões, `noindex` + `no-store` +
`no-referrer` em tudo debaixo de `/admin`, e nada de `/admin` em página pública
ou `robots.txt`. As consultas do dashboard rodam numa conexão só, com savepoint
por seção (uma consulta falhando marca só aquela seção como indisponível) e
`statement_timeout` de 4 s; o resultado fica em cache no processo por 60 s
(`?atualizar=1` força).

**Excluir cadastro.** A ficha do motorista tem um bloco para apagar a conta de
vez: login, perfil, recibos e cotas, pelo mesmo cascade do Supabase Auth que a
exclusão feita pelo próprio motorista usa. Pede "EXCLUIR" digitado e uma
confirmação no navegador. Assinatura da Stripe é cancelada antes; se a Stripe
falhar, nada é apagado. Assinante pela App Store ou Google Play não pode ser
apagado pelo painel, porque o servidor não consegue parar a cobrança da loja.
Cada exclusão fica no log com o e-mail do admin.

**Vender o Pro pelo painel** (venda por telefone, 2026-11-19). Três caminhos,
todos só do admin:

- *Link de pagamento* (ficha do motorista → "Vender o Pro"): `/pagar/<token>`,
  assinado com a `SECRET_KEY` (sal próprio), para um motorista e um plano:
  mensal ou anual no cartão (assinatura) ou anual por Pix ou cartão (pagamento
  único, `mode=payment`). Vale até as 23:59 (Brasília) do 7º dia, como a
  mensagem promete. O motorista abre sem login: o GET só mostra plano, preço e
  regras (a prévia do WhatsApp também abre o link) e o POST cria a sessão da
  Stripe na conta dele, com `origem=link_painel` e o id do link no metadata
  (também no da assinatura). O webhook de sempre libera o Pro; o link passa a
  dizer "já foi pago" (contador `link_pago:<id>` e, depois que ele é limpo, o
  registro em `billing_events`), então não cobra duas vezes. A volta da Stripe é
  a página pública `/pagar/<token>/pronto`. Quem já assina pelo site ou pela loja
  vê "você já é Pro"; o link não dá acesso à conta. Gerar não grava nada: é um
  GET na ficha (`?link=<plano>`), e o log registra quem gerou.
- *Cadastro pelo painel* (Motoristas → "Novo motorista"): a pedido do motorista.
  Só o e-mail é obrigatório (desde 2026-11-22); o que vier preenchido segue as
  regras do cadastro do site (CPF com dígito verificador, WhatsApp com DDD). O
  que faltar (nome, WhatsApp, CPF, cidade, placa, e os opcionais vazios), o link
  de criar senha pede no site, junto com a senha, e só depois manda o motorista
  para o app; um dado já salvo não aparece na página. Sem CPF (fora do Brasil,
  sem WhatsApp), o link não pede confirmação: vale a posse do link, como no
  "Esqueci minha senha", e a ficha avisa isso ao admin. A conta
  nasce com senha aleatória que ninguém vê e com `criado_pelo_painel` no
  `app_metadata` do Auth (o motorista não edita). A ficha mostra o link
  `/criar-senha/<token>` para mandar pelo WhatsApp: vale 7 dias, morre no
  primeiro uso, pede os 4 primeiros números do CPF do cadastro (fora do Brasil, os
  4 últimos do WhatsApp; o CPF tem dígito verificador e não vai em nenhuma
  mensagem), com 5 erros por link, contados antes de conferir, cria a senha, entra no site e, se o admin
  escolheu um plano e ele ainda está no Grátis, segue para o pagamento. O e-mail
  não sai sozinho: foi ditado por telefone, e um endereço errado entregaria a
  conta a outra pessoa. Por isso, enquanto a conta não tem senha, o "Esqueci
  minha senha" manda esse mesmo link (e não o de 1 hora), e a régua de e-mails
  automáticos não a inclui. Não existe senha padrão: o site exige 8 caracteres,
  e quem soubesse o e-mail entraria na conta. E-mail errado: excluir a conta e
  cadastrar de novo.
- *Formulário* (mesma tela): o link `/cadastro?plano=<plano>` para o motorista
  preencher sozinho, com a senha dele; no final ele vai direto ao pagamento.

Se o mesmo motorista acabar com duas assinaturas na Stripe (pagou duas sessões
abertas), o webhook avisa a equipe por e-mail para cancelar uma, e eventos da
assinatura que não está gravada não derrubam a que vale. As páginas com token
(`/pagar/`, `/criar-senha/`, `/redefinir-senha/`) saem com `noindex`,
`no-store` e `no-referrer`, e o canonical sem o token. Planos sem Price na
Vercel aparecem desligados no painel. O Pix precisa de duas coisas na Stripe: a
forma de pagamento Pix ativada (Configurações → Formas de pagamento) e um Price
**avulso** de R$ 59,90 em BRL, cujo id vai em `STRIPE_PRO_ANUAL_PIX_PRICE_ID`.
Não ativar Boleto: o webhook de assinatura libera o Pro sem olhar
`payment_status`.

O que o painel ainda **não** mede, por falta de instrumentação: upgrades e
cancelamentos por dia, mensal × anual, e-mails entregues × falhos, canal do
recibo (site × app) e se o cron rodou. O caminho é uma tabela de eventos
alimentada pelos webhooks e pelo cron.

## Automação de e-mails (`/admin/emails`)

Régua de e-mails para quem tem conta e ainda está no Grátis. Cada **modelo** é
um e-mail com a sua programação, editável no painel (assunto, texto, botão,
gatilho, hora, ordem, ativo). A migração 0007 traz 13 modelos prontos; o do
plano anual e a campanha de exemplo nascem desligados.

| Gatilho | Sai quando |
|---|---|
| `signup` | N dias depois do cadastro |
| `no_receipt` | N dias depois do cadastro, se ainda não emitiu nenhum recibo |
| `monthly_usage` | chegou a N recibos no mês (uma vez por mês; só o modelo de maior N alcançado) |
| `inactive` | N dias sem emitir, para quem já emitiu (volta a valer se ele emitir e parar de novo) |
| `scheduled` | campanha em data marcada, para quem tem N+ dias de cadastro |

O cron `GET /tarefas/emails` roda de hora em hora (minuto 5) e só manda das 8h
às 21h de Brasília. O que garante o comportamento:

- **Nunca duas vezes:** a linha de `email_sends` nasce antes do envio, com
  unique (modelo, motorista, `dedupe_key`), e o Resend recebe um
  `Idempotency-Key`.
- **Assinou ou descadastrou, para:** a consulta só pega `plan = 'free'` e
  `marketing_optout_at` vazio na hora do envio.
- **Não é retroativo:** quem passou mais de 3 dias do ponto de um e-mail (7
  para campanha) não recebe mais aquele. Ligar o motor não despeja a régua
  inteira em quem se cadastrou há meses; para a base antiga, use campanha.
- **Um por vez:** no máximo um e-mail por motorista a cada N horas (padrão 20)
  e um teto diário somando todos (padrão 80), editáveis no painel. O teto
  existe porque a cota do Resend é a mesma do e-mail de senha e de recibo.
- **Falhas:** 429, 5xx, rede e 401/403 (chave ou domínio mal configurados)
  soltam a reserva e encerram a passada — a próxima hora tenta de novo. Os
  outros 4xx marcam `failed` e não repetem.
- **Fora da régua:** contas `.invalid` (suíte) e `@recibotaxi.com.br` (como a
  de demonstração da Apple — o domínio não recebe e-mail).

**Descadastro.** Todo e-mail tem link no rodapé e os cabeçalhos
`List-Unsubscribe` + `List-Unsubscribe-Post` (RFC 8058), que dão o botão
"Cancelar inscrição" do Gmail. `GET /emails/sair/<token>` só mostra o botão:
antivírus de e-mail abrem todo link da mensagem, e um GET que descadastrasse
tiraria todo mundo da lista. O token é assinado e não expira.

**Links.** Os botões de venda usam `{{link_app}}` → `/baixar`, que manda para a
App Store ou o Google Play conforme o celular (no computador, para a seção do
app na home). A assinatura acontece no app; o checkout do site depende da
Stripe em produção.

**Medição.** O painel mostra, por modelo, quantos receberam e quantos dos que
receberam são Pro hoje — correlação, não prova de que o e-mail vendeu. Aberturas
e cliques não são medidos.

Os modelos "Quase no limite do mês" (gatilho 4) e "Limite do mês atingido"
(gatilho 6) têm o número fixo no gatilho; o texto usa `{{limite}}`. Mudou o
`FREE_MONTHLY_LIMIT`, ajuste os dois gatilhos no painel.

O motor nasce **desligado** (`email_settings.enabled = false`). Para ligar:
aplicar a migração 0007, definir `EMAIL_REPLY_TO`, revisar os modelos (o botão
"Enviar teste para mim" manda a versão salva para o e-mail do admin) e clicar
em "Ligar o motor".

## Planos

| Plano | Preço | Limite |
|---|---|---|
| Grátis | R$ 0,00 | 6 recibos por mês-calendário (fuso de Brasília) |
| Pro | R$ 9,90/mês ou R$ 59,90/ano (preços de 2026-11-10; antes R$ 19,90 e R$ 119,90) | Ilimitado |

O limite é aplicado em `recibo_criar`. O webhook da Stripe rebaixa a conta para
Grátis quando a assinatura é cancelada ou a cobrança falha em definitivo —
`past_due` mantém o plano enquanto a Stripe retenta.

**Webhook do RevenueCat** (`/webhook/revenuecat`, assinatura pelo app): o
motorista é procurado em `app_user_id`, `original_app_user_id` e `aliases` —
o SDK nasce anônimo e, depois de reinstalar, a compra pode ficar num
`$RCAnonymousID` que não foi juntado à conta. Um anônimo que chegou com o
motorista em `aliases` fica ligado a ele em `billing_events`, e o evento
seguinte que vier só com o anônimo ainda o acha. `TRANSFER` (restaurar compras
em outra conta) dá o Pro a `transferred_to` e tira de `transferred_from`; se o
destino é desconhecido (anônimo), ninguém é rebaixado — quem perdeu continua
sendo cobrado pela loja. Evento da loja nunca rebaixa quem tem assinatura
ATIVA na Stripe (`stripe_subscription_id`); o `stripe_customer_id` sozinho
fica depois do cancelamento e não conta.

**Pro pré-pago e indicação** (migração 0012): duas formas de Pro que não são
assinatura vivem em `drivers.pro_until`, e o cron diário (`/tarefas/limpeza`)
rebaixa quem passou da data (`subscription_status` `prepago`/`indicacao` →
`expirado`). (1) **Anual por Pix**: `/oferta/anual` (noindex, fora do menu e do
app — regra 3.1.3(b) da Apple) abre um checkout `mode=payment`; o webhook soma
`PRO_PREPAGO_DIAS` ao `pro_until` (renovar antes do fim soma ao que falta), com
o id da sessão como contador para o par completed/async_payment_succeeded não
somar duas vezes; lembrete por e-mail 15 dias antes, uma vez. (2)
**Indicação**: código por motorista (`referral_code`, gerado na primeira vez
que `/indicar` ou `/api/sessao` o pede), campo no cadastro (site; app na
próxima versão), tabela `referrals`; o primeiro recibo do indicado ativa a
recompensa (`UPDATE ... where activated_at is null`): 1 mês de Pro por colega
ativo (até 3; assinante não recebe). Só quem indica ganha; o indicado não. O
link do convite é `/i/CÓDIGO` (página com o código e o botão da loja do
aparelho, via `/baixar?c=indicacao&i=CÓDIGO`). O cupom `INDICACAO70` (70% por
12 meses no Pro mensal do site) e o desconto equivalente das lojas (`INDICA70`
na Apple, `indicacao70` no Google) foram ENCERRADOS em 2026-11-10: ninguém
ganha mais; quem já tinha o cupom continua podendo usá-lo no checkout do
site (o webhook marca `referral_coupon_used_at`), e uma compra na loja que
ainda cite o código antigo gasta o mesmo cupom. `/api/sessao` não devolve
mais `cupom_indicacao` (o app 1.3 esconde o bloco; o app remove o código no
próximo build). O app nunca aponta para o site nem para a Stripe (Apple 3.1.1). Pré-pago
vigente segura o Pro quando a loja ou a Stripe encerram a assinatura. Regras
em `/indicar` e nos Termos (6.7 e 6.8).

**Eventos de cobrança** (`billing_events`, migração 0011): os dois webhooks
gravam cada evento como chegou e o que o servidor fez (`outcome`: `pro`,
`free`, `mantido_stripe`, `cancelamento_agendado`, `sem_efeito`,
`ignorado: ...`). Reenvio do mesmo evento não duplica. O registro nunca
derruba o webhook. O painel mostra assinaturas novas por mês (loja × site,
mensal × anual, sem sandbox) e os últimos eventos; a ficha do motorista, os
dele.

## Afiliados

Comissão em dinheiro para quem o dono marca como afiliado (migração 0023;
regras de 2026-12-01). O afiliado usa o código de indicação que todo motorista
já tem; a recompensa antiga (mês de Pro por colega ativo) continua igual.

- **Quem é afiliado:** `drivers.affiliate_since`, marcado na ficha do motorista
  no painel (`POST /admin/motoristas/<id>/afiliado`). Só pagamento posterior à
  marca gera comissão.
- **Quando nasce a comissão:** no primeiro pagamento confirmado do Pro de quem
  tem `referred_by` apontando para um afiliado. Os dois webhooks chamam
  `registrar_comissao_de_afiliado`: checkout da Stripe pago e de valor maior
  que zero em `livemode` (assinatura ou anual pago uma vez) e
  `INITIAL_PURCHASE`/`RENEWAL` cobrados pela loja, em produção, de produto
  `br.com.recibotaxi.*`. Uma por indicado (índice único), com o valor do dia
  congelado na linha. Não geram: cadastro, cortesia, mês de indicação,
  sandbox, conta interna e autoindicação (mesmo CPF, e-mail ou WhatsApp do
  afiliado).
- **Valores:** `affiliate_settings`, editada em `/admin/afiliados` (comissão do
  anual e do mensal, mínimo para pagar, dias até liberar). O padrão está em
  `AFILIADO_PADRAO` (R$ 9, R$ 5, R$ 50 e 30 dias). **Os valores não aparecem
  no app**, só em `/afiliado` e no painel, para mudar sem versão nova.
- **Estorno:** `charge.refunded` total da Stripe (o evento precisa estar
  marcado no endpoint do webhook) e `CANCELLATION` com
  `cancel_reason = CUSTOMER_SUPPORT` da loja desfazem a comissão, se a cobrança
  estornada for a de origem (até `AFILIADO_JANELA_DO_ESTORNO` de distância).
  Contestação no cartão não chega: "Estornar" no painel. Estornada depois de
  paga fica marcada à parte, para descontar.
- **Pagamento:** Pix por fora. `/admin/afiliados` soma o que está liberado e,
  no mínimo, oferece "Marcar como pago" (grava quem e quando).
- **Página do afiliado:** `/afiliado` (com login; 404 para quem não é
  afiliado). Mostra código, link, regras com os valores de hoje e as comissões
  só com data, plano, valor e situação: nada do motorista indicado.
- Sem a migração 0023 o programa fica desligado e o resto do site não muda.

## Logo do motorista no recibo e denúncia de recibo

O motorista do **Pro** envia o logotipo dele, e o recibo sai com ele no lugar
da marca do Recibo Táxi (migração 0024; regras de 30/11 e 01/12/2026). Esta é a
fase do servidor; o app (bloco em "Meus dados" e logo no PDF) vem depois.

- **Entra no ar no envio (desde 02/12/2026):** o logo novo já nasce `aprovado`
  e vira o atual, com `reviewed_by = 'automático'`. A equipe recebe o e-mail
  "Logo novo no ar" (`EMAIL_AVISOS`) e confere depois em `/admin/logos`, onde
  retira o que não puder ficar. A retirada pede motivo, que vai por e-mail ao
  motorista.
- **Análise antes de publicar, desligada:** com `LOGO_ANALISE_PREVIA=1` no
  ambiente, todo envio volta a nascer `em_analise` e só aparece em recibo
  depois de aprovado em `/admin/logos`. Enquanto espera, vale o logo aprovado
  anterior, se houver, ou a marca do Recibo Táxi. É a saída se aparecer abuso.
- **Decidido na emissão:** o recibo guarda o logo que valia (`receipts.logo_id`).
  Fim do Pro: os recibos novos voltam à nossa marca, os antigos ficam e o logo
  fica guardado. Troca de logo: os antigos ficam com o antigo.
- **Retirada alcança os já emitidos:** a página confere o estado do logo a cada
  abertura; logo `removido` ou `recusado` tem a imagem apagada da linha, e a
  imagem pública (`/logo/<id>/logo.png`, `logo.jpg`, `previa.jpg`) responde 404.
  Nenhuma resposta sai com cache imutável (`no-cache` + ETag).
- **Imagem:** PNG ou JPEG de até 2 MB, reaberta e recodificada com o Pillow (sem
  EXIF): PNG para a página (caixa de 660×192 px; na tela, 220×64), JPEG RGB
  baseline para o PDF do app e uma prévia 1200×630 para o link no WhatsApp
  (`og:image`). Recusa proporção acima de 6:1 ou abaixo de 1:3, lado maior
  abaixo de 120 px, imagem animada, vazia ou de uma cor só. A margem
  transparente ou branca é aparada. Teto de 5 envios por dia por motorista.
- **Site:** bloco "Seu logo no recibo" em `/perfil` (`POST /perfil/logo`,
  `POST /perfil/logo/remover`). Só estas rotas e `POST /api/logo` aceitam corpo
  de 3 MB; o resto do site segue em 1 MB.
- **API do app** (só GET e POST, por causa do CORS): `GET /api/logo` (estado e o
  JPEG do atual em base64; `?imagem=0` sem a imagem), `POST /api/logo`
  (`{"imagem_base64", "aceite": true}` ou formulário com `arquivo`),
  `POST /api/logo/remover` (`{"tambem_dos_emitidos": bool}`). A `/api/sessao`
  leva `logo: {id, largura, altura}` ou `null`. No `POST /api/recibos`, o campo
  `logo_id` diz qual logo o app imprimiu no PDF (vazio = nenhum); sem o campo
  (app até a 1.8), vale o logo atual de quem está no Pro.
- **Denúncia:** todo recibo tem "Denunciar este recibo"
  (`/recibo/<código>/denunciar`): motivo, texto e contato opcional, 5 por dia por
  endereço. A fila fica em `/admin/denuncias`, com atalho para retirar o logo.
- **Limpeza diária:** logo trocado, com mais de 90 dias e sem recibo que o use,
  é apagado.
- Sem a migração 0024 tudo isto fica desligado, sem erro: ninguém envia, o
  recibo sai com a nossa marca e a denúncia responde "indisponível".

## Trajeto da corrida no recibo (app 1.9)

O app grava o caminho da corrida pelo GPS e, com a caixa "Mostrar o trajeto no
recibo" marcada, manda o traço junto com o recibo (migração 0025).

- **Contrato:** campo opcional `trajeto` no `POST /api/recibos`: texto no
  formato polyline, precisão 5 (o `codificar` do `mobile/www/trajeto.js`). O
  app já tira de 200 a 400 m de cada ponta e simplifica (até 500 pontos).
- **Conferência:** só o alfabeto do polyline, até 6.000 caracteres, de 2 a 600
  pontos, coordenadas válidas e de 100 m a 300 km de comprimento. **Trajeto
  que não serve nunca recusa o recibo:** é ignorado, e o recibo sai sem o
  desenho. Fica em `receipts.route_polyline`. O reenvio do mesmo recibo
  continua idempotente e não troca o trajeto.
- **Página do recibo:** bloco logo depois da linha do tempo. Sem chave, um SVG
  desenhado no servidor (norte para cima, bolinha na saída, quadrado na
  chegada e barra de escala). Com `GEOAPIFY_API_KEY`, a imagem
  `/recibo/<código>/mapa.jpg`: o mapa de ruas com o traço e as marcas A e B.
  Se a imagem não vier, a página volta ao SVG.
- **Mapa (Geoapify Static Maps):** pedido por `POST` em JSON, com a chave no
  cabeçalho `x-api-key`, na primeira vez que alguém abre o recibo; a imagem
  (1280×720, JPEG) fica em `receipt_maps` e não é pedida de novo. Falha não é
  guardada. Tetos: 3 tentativas por recibo por dia e `MAPAS_POR_DIA` (400)
  pedidos por dia no total, para caber no plano grátis (3.000 créditos por
  dia; cada mapa gasta de 4 a 7). A imagem sai do nosso domínio: a CSP
  (`img-src 'self'`) não muda, e o Geoapify não vê quem abre o recibo. Os
  créditos (OpenStreetMap, OpenMapTiles, Geoapify) saem na imagem e embaixo
  dela.
- **Prazo:** `TRAJETO_DIAS_NA_PAGINA` (90). Depois disso a página, a imagem e a
  rota do app deixam de mostrar o trajeto, e a limpeza diária apaga a imagem.
  O traço continua em `receipts.route_polyline` até o recibo ser apagado. A
  Política e os Termos citam o número, que chega aos textos por `trajeto_dias`.
- **API do app:** `GET /api/trajeto/<código>/mapa` devolve
  `{jpeg_base64, largura, altura}` do mapa de um recibo do próprio motorista
  (404 nos outros casos). Fica fora de `/api/recibos` de propósito: a Política
  diz que o app não busca recibos no servidor, e a suíte confere isso.
- Sem a migração 0025 tudo isto fica desligado, sem erro: o recibo é aceito e
  sai sem o trajeto.

## Caixa (app 1.8)

O Caixa é o controle de receitas e despesas do motorista, **dentro do app** e
offline como os recibos. O aparelho é a fonte da verdade; o servidor guarda uma
cópia de cada lançamento (`ledger_entries`, migração 0022, rodar ANTES do
deploy) para ele não perder o que lançou. Restaurar num aparelho novo (GET) é a
fase 2. Recibo emitido e corrida encerrada com "Só lançar no caixa" entram
sozinhos como receita; o resto é lançado à mão.

`POST /api/lancamentos` (Bearer do app ou cookie do site, como `/api/recibos`):

```json
{"lancamentos": [
  {"id": "r-0A1B2C3D4E5F60", "tipo": "receita", "categoria": "corrida",
   "centavos": 4500, "moeda": "BRL", "data": "2026-11-26", "hora": "18:42",
   "forma": "Pix", "origem": "recibo", "rid": "0A1B2C3D4E5F60", "obs": "",
   "km": "12.4", "litros": null, "versao": 1, "apagado": false}
]}
```

- Responde 200 mesmo com item recusado:
  `{"aceitos": ["r-..."], "recusados": [{"id": "l-...", "erro": "valor_invalido"}]}`.
  O item errado vai para `recusados` e os outros seguem. Códigos: `item_invalido`
  (com `id` nulo), `id_invalido` (com o id cortado em 40), `tipo_invalido`,
  `categoria_invalida`, `valor_invalido`, `data_invalida`, `campo_longo`,
  `origem_invalida`, `rid_invalido`, `km_invalido`, `litros_invalido` e
  `versao_invalida`.
- O pedido inteiro é recusado, sem gravar nada, só em: 400 `lote_invalido` (sem
  a lista, vazia ou com mais de `LANCAMENTOS_POR_LOTE` = 100), 401
  `nao_autenticado`, 429 `muitos_lancamentos` (teto de `LANCAMENTOS_DIARIOS` =
  500 itens por motorista por dia, no fuso de Brasília, contado antes de conferir)
  e 503 `indisponivel` (banco fora do ar, ou antes de `CAIXA_A_PARTIR`, a data
  que a Política anuncia; o app guarda e tenta de novo).
- 503 `gravacao_incerta`: a conexão caiu no COMMIT, e o lote pode ter sido
  gravado. O app guarda e tenta de novo, como no `indisponivel`, mas trata o
  lote como "talvez gravado": apagado antes da próxima passada, o lançamento
  manda o túmulo.
- O portão da data (`CAIXA_A_PARTIR_DATA`, tirada do mesmo texto da Política)
  deixa o app 1.8 ir às lojas antes da data: o Caixa funciona no aparelho, e a
  cópia só sobe a partir dela, sozinha. Ao acertar a data no dia do merge, o
  portão anda junto. Digitada fora do formato DD/MM/AAAA, o portão fica fechado
  (o site não cai) e a suíte acusa.
- Dinheiro em inteiro na menor unidade (`centavos`; peso chileno e guarani têm 0
  casas), de 1 até o teto da moeda em `MOEDAS`; `float` e `bool` são recusados. O
  banco guarda o valor em `amount`. Moeda fora da lista vale a do cadastro.
- `data` de 2000-01-01 até hoje + 2 dias no fuso de Brasília (folga para o
  relógio do aparelho). O lançamento de um recibo (`origem: "recibo"`) não tem
  teto: leva a data do recibo, que o `/api/recibos` aceita sem teto, e o app não
  reenvia o recusado.
- Idempotente: a chave é `(driver_id, id)`, com o `driver_id` sempre do token, e
  dois motoristas com o mesmo id são linhas diferentes. Só uma `versao` igual ou
  maior troca a guardada; a mais velha não sobrescreve, mas volta em `aceitos` (o
  servidor já tem algo igual ou mais novo). O mesmo id duas vezes no lote: fica o
  de maior versão (empate: o último). `apagado: true` vira túmulo
  (`deleted_at`), que a limpeza tira de vez em até `LANCAMENTO_APAGADO_DIAS` =
  30 dias depois de chegar; versão maior com `apagado: false` desapaga. O
  túmulo não guarda o conteúdo do lançamento (`LANCAMENTO_TUMULO`): categoria
  `apagado`, valor 0,01 e data 2000-01-01 no lugar dos que o banco exige, e
  hora, `forma`, `obs`, km, litros e `rid` vazios. Ficam o id, o tipo, a moeda,
  a origem e a versão, que barra a versão velha que chegar depois. O resto do
  item é conferido como num lançamento vivo, menos `obs` e `forma`, que não são
  conferidas (texto longo não recusa a exclusão).
- Nunca chegam ao servidor: origem e destino (o trajeto fica no aparelho), o
  passageiro, nada além dos campos acima. O log leva só contagens e códigos de
  erro, nunca valor, categoria ou observação.

**`rid` sem chave estrangeira, de propósito.** O lançamento de um recibo
(`origem: "recibo"`, id `r-<rid>`) vale mesmo que o recibo nunca tenha chegado ao
servidor (recusado por cota), e a fila de lançamentos do app pode chegar antes da
de recibos. Como o `rid` vem do aparelho, quem um dia juntar
`ledger_entries.rid` com `receipts` **tem de conferir o `driver_id` dos dois**:
senão um motorista lê o recibo de outro.

O painel tem o bloco "Caixa (app 1.8)", ao lado do "Fazer corrida", só com
contagens (quem já lançou, quem lançou em 7 dias, lançamentos de 30 dias por
tipo e por origem): nunca valores nem lista por motorista, como a Política
promete. Sem a migração, o bloco aparece como indisponível.

## Rotina de limpeza

`GET /tarefas/limpeza` apaga recibos sem conta (do antigo gerador público) com mais de 12 meses
(o que a Política de Privacidade promete), contadores de rate limit antigos e os
túmulos do Caixa (lançamentos apagados no app) há mais de 29 dias: como a limpeza
roda uma vez por dia, o corte um dia antes faz nenhum túmulo passar dos 30 dias
que a Política promete. Com backlog, o túmulo mais velho sai primeiro. Apaga
também a imagem do mapa dos recibos que já passaram do prazo de mostrar o
trajeto (ver "Trajeto da corrida no recibo").

Protegida por `Authorization: Bearer $CRON_SECRET`. O `vercel.json` agenda a
chamada diária às 04:00 UTC. Sem `CRON_SECRET` a rota fica fechada.

Apaga no máximo 500 registros por execução, para não estourar o tempo da
função com backlog grande. A resposta traz `backlog_restante: true` quando
sobrou trabalho — a execução seguinte continua de onde parou.

## Segurança

- CSP com nonce por requisição — sem `'unsafe-inline'` em `script-src`
- `X-Frame-Options`, `X-Content-Type-Options`, `Referrer-Policy`, `Permissions-Policy`
- Sessão com cookie `HttpOnly`, `SameSite=Lax` e `Secure` em produção
- Senhas com hash `werkzeug` (PBKDF2 com sal)
- Token de reset ligado ao hash da senha atual, o que o torna de uso único
- Rate limit por IP em cadastro e nova senha (best-effort; para abuso sério, WAF da Vercel)

## E-mail

Envio pelo **Resend**, via API HTTP. Numa função serverless o handshake do SMTP
são cinco ou seis idas e voltas (EHLO, STARTTLS, AUTH, MAIL FROM, RCPT TO,
DATA); pela API é um POST só. O caminho SMTP continua no código como alternativa.

> A requisição manda um `User-Agent` próprio de propósito: o Cloudflare do
> Resend devolve `403 error code: 1010` para o padrão do `urllib`.

O remetente precisa de domínio verificado no Resend. Sem isso, só
`onboarding@resend.dev` funciona — e ele entrega apenas para o e-mail dono
da conta.

### Avisos para a equipe

Dois e-mails internos vão para `EMAIL_AVISOS` (padrão `suporte@recibotaxi.com.br`):

- **Cadastro novo**, no site e no app: nome, e-mail, WhatsApp, cidade, placa,
  origem, a contagem do dia e o link da ficha no painel. Sem CPF, como no painel.
  Teto de 50 por dia, para um robô cadastrando em massa não gastar a cota do Resend.
- **Assinatura nova do Pro**: plano (mensal ou anual), onde assinou (site, App
  Store ou Google Play), valor e link da ficha. Sai no `checkout.session.completed`
  da Stripe e no `INITIAL_PURCHASE` do RevenueCat — renovação não avisa. Compra
  de sandbox ou da Stripe em modo teste chega marcada **[TESTE]**. O id do evento
  vira um contador, então webhook reenviado não repete o aviso.

Os dois rodam dentro do cadastro ou do webhook e nunca os derrubam: falha vira
log. Contas `.invalid` (suíte) e `@recibotaxi.com.br` não geram aviso.
- Teto de tamanho por campo em todo formulário que escreve no banco, mais
  `MAX_CONTENT_LENGTH` de 1 MB no corpo da requisição
- Alterar dados da conta em `/perfil` exige a senha atual

## Deploy na Vercel

1. Suba o repositório para o GitHub, GitLab ou Bitbucket.
2. Importe o projeto na Vercel.
3. Configure as variáveis da tabela acima nas Environment Variables.
4. Publique.

Arquivos que importam no deploy:

- `app.py` — entrypoint Flask
- `vercel.json` — build, rotas e cron
- `.vercelignore` — mantém `.env` e testes fora do bundle
- `public/static/*` — estáticos servidos pelo CDN

## Fluxo do produto

1. O taxista cria a conta (no site ou no app para iPhone).
2. Preenche os dados da corrida.
3. Gera o recibo.
4. Compartilha o link por WhatsApp ou e-mail.
5. O passageiro abre o recibo pelo link público, sem precisar de conta.

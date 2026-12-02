-- Programa de afiliados (2026-12-01): comissão em dinheiro para quem o dono
-- marca como afiliado no /admin (influenciadores taxistas, por exemplo).
--
-- Regras (decisão do Anderson):
--   * só gera comissão a assinatura do Pro com pagamento CONFIRMADO, nunca o
--     cadastro;
--   * valor fixo, UMA vez por motorista indicado: um valor se o primeiro
--     pagamento for do anual, outro se for do mensal;
--   * estorno desfaz a comissão; autoindicação não vale;
--   * a comissão fica liberada N dias depois do pagamento, e o Pix só sai
--     quando o liberado chega a um mínimo. Quem paga é o dono, por fora, e
--     marca "pago" no painel.
--
-- O afiliado usa o MESMO código de indicação que todo motorista já tem
-- (drivers.referral_code, migração 0012): quem se cadastra com ele fica com
-- drivers.referred_by apontando para o afiliado. A recompensa antiga (um mês
-- de Pro por colega ativo) continua como está.
--
-- Os valores moram em affiliate_settings, editável pelo painel: mudar o valor
-- não exige versão nova do app nem deploy. O valor de cada comissão é
-- CONGELADO na linha quando ela nasce; mudar a tabela não mexe no passado.
--
-- Pode rodar antes ou depois do código: sem as colunas e as tabelas, o código
-- trata o programa como desligado (ninguém é afiliado, nenhuma comissão nasce,
-- /afiliado dá 404 e o painel mostra "indisponível"). Pode rodar duas vezes.

alter table public.drivers
  add column if not exists affiliate_since     timestamptz,
  add column if not exists affiliate_marked_by text;

-- O painel lista os afiliados; são poucos.
create index if not exists drivers_affiliate_idx
  on public.drivers (affiliate_since)
  where affiliate_since is not null;

create table if not exists public.affiliate_commissions (
  id               uuid        primary key default gen_random_uuid(),
  -- Conta do afiliado excluída: as comissões dela saem junto.
  affiliate_id     uuid        not null references public.drivers (id) on delete cascade,
  -- Conta do indicado excluída: a comissão fica (o afiliado não perde o que
  -- ganhou), só deixa de apontar para alguém.
  referred_id      uuid        references public.drivers (id) on delete set null,
  cycle            text        not null check (cycle in ('anual', 'mensal')),
  -- Valor do dia em que a comissão nasceu, em centavos de real.
  amount_cents     integer     not null check (amount_cents between 0 and 10000000),
  -- De onde veio o pagamento que gerou a comissão.
  source           text        not null check (source in ('stripe', 'revenuecat')),
  source_event_id  text        not null default '',
  -- Referência do pagamento na origem (payment_intent ou cliente da Stripe,
  -- transação original da loja): acha a comissão quando o estorno chega
  -- depois de a conta do indicado ter sido excluída.
  payment_ref      text        not null default '',
  payment_at       timestamptz not null,
  -- payment_at + os dias de affiliate_settings no dia em que nasceu.
  release_at       timestamptz not null,
  status           text        not null default 'pendente'
                               check (status in ('pendente', 'paga', 'estornada')),
  paid_at          timestamptz,
  paid_by          text        not null default '',
  -- Estornada com paid_at preenchido = estornada DEPOIS de paga: o painel
  -- mostra à parte, para descontar do próximo Pix.
  reversed_at      timestamptz,
  reversed_reason  text        not null default '',
  created_at       timestamptz not null default now(),

  constraint affiliate_commissions_nao_se_indica_ck
    check (referred_id is null or affiliate_id <> referred_id)
);

-- Uma comissão por indicado, para sempre: é o que segura o webhook repetido e
-- a renovação (que não gera comissão nova).
create unique index if not exists affiliate_commissions_referred_key
  on public.affiliate_commissions (referred_id)
  where referred_id is not null;
create index if not exists affiliate_commissions_affiliate_idx
  on public.affiliate_commissions (affiliate_id, payment_at desc);
create index if not exists affiliate_commissions_payment_ref_idx
  on public.affiliate_commissions (source, payment_ref)
  where payment_ref <> '';

-- ── Valores do programa (uma linha só, como email_settings) ─────────────────
create table if not exists public.affiliate_settings (
  id               boolean     primary key default true check (id),
  annual_cents     integer     not null default 900  check (annual_cents between 0 and 100000),
  monthly_cents    integer     not null default 500  check (monthly_cents between 0 and 100000),
  min_payout_cents integer     not null default 5000 check (min_payout_cents between 0 and 10000000),
  release_days     integer     not null default 30   check (release_days between 0 and 365),
  updated_at       timestamptz not null default now(),
  updated_by       text        not null default ''
);

insert into public.affiliate_settings (id) values (true) on conflict (id) do nothing;

-- Toda tabela de public fecha a Data API (migração 0006). O revoke é a segunda
-- tranca: o default da 0006 só cobre tabela criada pelo papel postgres.
alter table public.affiliate_commissions enable row level security;
alter table public.affiliate_settings    enable row level security;
revoke all on table public.affiliate_commissions from anon, authenticated;
revoke all on table public.affiliate_settings    from anon, authenticated;

comment on column public.drivers.affiliate_since is
  'Afiliado desde quando (marcado no /admin). Nulo = não é afiliado. Só pagamento posterior a esta data gera comissão.';
comment on column public.drivers.affiliate_marked_by is
  'E-mail do admin que marcou ou desmarcou por último.';
comment on table public.affiliate_commissions is
  'Comissões do programa de afiliados: uma por motorista indicado que assinou o Pro com pagamento confirmado.';
comment on column public.affiliate_commissions.amount_cents is
  'Valor congelado no dia em que a comissão nasceu; mudar affiliate_settings não altera.';
comment on column public.affiliate_commissions.status is
  'pendente (a liberar ou já liberada, conforme release_at), paga ou estornada';
comment on table public.affiliate_settings is
  'Valores do programa de afiliados, editados pelo /admin: comissão do anual e do mensal, mínimo para sacar e dias até liberar.';

-- Logo do motorista no recibo (só no Pro) e denúncia de recibo (2026-12).
--
-- Regras (decisões do Anderson, 30/11 e 01/12/2026):
--   * o logo é só do Pro; quando o Pro acaba, os recibos NOVOS voltam à marca
--     do Recibo Táxi e os já emitidos ficam como saíram. O logo é decidido na
--     EMISSÃO e viaja com o recibo (receipts.logo_id);
--   * cada logo novo fica "em análise" até a equipe aprovar. Enquanto isso o
--     recibo sai com o logo aprovado anterior, se houver, ou com a marca do
--     Recibo Táxi;
--   * a retirada (por moderação, por denúncia ou a pedido do motorista) tem de
--     alcançar os recibos já emitidos: a página confere o estado do logo na
--     hora, e a imagem é apagada da linha;
--   * todo recibo ganha o link "Denunciar este recibo".
--
-- Pode rodar antes ou depois do código: sem as tabelas e a coluna, o código
-- trata o recurso como desligado (ninguém envia logo, o recibo sai com a marca
-- do Recibo Táxi, a denúncia responde "indisponível"). Pode rodar duas vezes.

create table if not exists public.driver_logos (
  id                 uuid        primary key default gen_random_uuid(),
  -- Conta excluída: os logos saem junto.
  driver_id          uuid        not null references public.drivers (id) on delete cascade,
  status             text        not null default 'em_analise'
                                 check (status in ('em_analise', 'aprovado', 'recusado', 'removido')),
  -- "Atual" = o logo que sai nos recibos NOVOS do motorista (só vale aprovado).
  -- Logo antigo, já trocado, continua aprovado e sem ser o atual: é o que os
  -- recibos emitidos com ele ainda mostram.
  is_current         boolean     not null default false,
  -- As três versões saem do mesmo arquivo, recodificadas (sem EXIF):
  --   png      página do recibo (com transparência, até 660x192 px)
  --   jpeg     PDF do app (RGB, fundo branco, baseline)
  --   og_jpeg  prévia do link no WhatsApp (1200x630)
  -- Ficam nulas quando o logo é recusado ou retirado: a imagem é apagada.
  png                bytea,
  jpeg               bytea,
  og_jpeg            bytea,
  width              integer     not null check (width between 1 and 2000),
  height             integer     not null check (height between 1 and 2000),
  -- Do arquivo enviado, para reconhecer o mesmo arquivo reenviado.
  sha256             text        not null default '',
  source_bytes       integer     not null default 0,
  -- Aceite da caixa "tenho o direito de usar esta marca", no envio.
  terms_accepted_at  timestamptz not null,
  created_at         timestamptz not null default now(),
  reviewed_at        timestamptz,
  reviewed_by        text        not null default '',
  -- Motivo da recusa ou da retirada, mostrado ao motorista.
  reason             text        not null default '',
  removed_at         timestamptz,
  -- 'motorista' ou o e-mail de quem retirou pelo painel.
  removed_by         text        not null default ''
);

-- Um logo atual e um em análise por motorista.
create unique index if not exists driver_logos_um_atual_key
  on public.driver_logos (driver_id) where is_current;
create unique index if not exists driver_logos_um_em_analise_key
  on public.driver_logos (driver_id) where status = 'em_analise';
create index if not exists driver_logos_driver_idx
  on public.driver_logos (driver_id, created_at desc);
-- A fila do painel: pendentes, do mais antigo para o mais novo.
create index if not exists driver_logos_fila_idx
  on public.driver_logos (created_at) where status = 'em_analise';

-- O recibo guarda o logo que valia na emissão. Logo apagado de vez (conta
-- excluída, limpeza de logo sem uso): o recibo volta à marca do Recibo Táxi.
alter table public.receipts
  add column if not exists logo_id uuid references public.driver_logos (id) on delete set null;
create index if not exists receipts_logo_idx
  on public.receipts (logo_id) where logo_id is not null;

-- ── Denúncia de recibo ──────────────────────────────────────────────────────
create table if not exists public.receipt_reports (
  id           uuid        primary key default gen_random_uuid(),
  -- Sem chave estrangeira no recibo: a denúncia tem de sobreviver a ele.
  rid          text        not null,
  -- Conta do motorista excluída: a denúncia fica, sem apontar para a conta (a
  -- Política promete que os dados dele saem; a denúncia é de quem denunciou).
  driver_id    uuid        references public.drivers (id) on delete set null,
  -- O logo que o recibo mostrava quando foi denunciado, se mostrava.
  logo_id      uuid,
  reason       text        not null
               check (reason in ('logo_indevido', 'conteudo_ofensivo', 'recibo_falso', 'outro')),
  details      text        not null default '',
  contact      text        not null default '',
  -- Resumo do IP (com o segredo do servidor), só para reconhecer abuso.
  ip_hash      text        not null default '',
  created_at   timestamptz not null default now(),
  status       text        not null default 'aberta' check (status in ('aberta', 'resolvida')),
  resolved_at  timestamptz,
  resolved_by  text        not null default '',
  resolution   text        not null default ''
);

create index if not exists receipt_reports_fila_idx
  on public.receipt_reports (status, created_at desc);
create index if not exists receipt_reports_rid_idx
  on public.receipt_reports (rid);

-- Toda tabela de public fecha a Data API (migração 0006). O revoke é a segunda
-- tranca: o default da 0006 só cobre tabela criada pelo papel postgres.
alter table public.driver_logos    enable row level security;
alter table public.receipt_reports enable row level security;
revoke all on table public.driver_logos    from anon, authenticated;
revoke all on table public.receipt_reports from anon, authenticated;

comment on table public.driver_logos is
  'Logos enviados pelos motoristas (só no Pro) para sair no recibo. Cada um passa por análise antes de aparecer.';
comment on column public.driver_logos.is_current is
  'É o logo dos recibos NOVOS do motorista. Logo trocado continua aprovado, sem ser o atual, para os recibos antigos.';
comment on column public.driver_logos.status is
  'em_analise (ainda não aparece), aprovado, recusado (com motivo) ou removido (retirado de todos os recibos)';
comment on column public.receipts.logo_id is
  'Logo que valia na emissão. A página só o mostra enquanto ele estiver aprovado.';
comment on table public.receipt_reports is
  'Denúncias feitas pelo link "Denunciar este recibo" da página pública do recibo.';

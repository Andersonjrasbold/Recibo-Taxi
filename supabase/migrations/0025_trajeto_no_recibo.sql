-- Trajeto da corrida no recibo (app 1.9, 2026-12).
--
-- O app grava o caminho da corrida pelo GPS do aparelho e, quando o motorista
-- deixa a caixa "Mostrar o trajeto no recibo" marcada, manda o traço junto com
-- o recibo (POST /api/recibos, campo `trajeto`). O que chega aqui já vem sem as
-- pontas (o app tira de 200 a 400 m de cada lado, onde costuma ficar a casa do
-- passageiro) e simplificado (até 500 pontos).
--
--   * receipts.route_polyline: o traço, no formato "polyline" (precisão 5).
--     Nulo em todo recibo emitido à mão, pelo site ou sem a caixa marcada;
--   * receipt_maps: a imagem do mapa de ruas com o traço, pedida ao Geoapify
--     na primeira vez que alguém abre o recibo e guardada para não pedir de
--     novo. É cópia: pode ser apagada a qualquer hora, e o servidor a refaz.
--
-- Pode rodar antes ou depois do código: sem a coluna e a tabela, o recibo é
-- aceito do mesmo jeito e só sai sem o trajeto. Pode rodar duas vezes.

alter table public.receipts
  add column if not exists route_polyline text
    check (route_polyline is null or char_length(route_polyline) between 2 and 6000);

create table if not exists public.receipt_maps (
  -- Recibo apagado (conta excluída, limpeza): o mapa sai junto.
  rid         text        primary key references public.receipts (rid) on delete cascade,
  jpeg        bytea       not null,
  width       integer     not null check (width between 1 and 4096),
  height      integer     not null check (height between 1 and 4096),
  created_at  timestamptz not null default now()
);

-- A limpeza diária apaga os mapas que a página já não mostra.
create index if not exists receipt_maps_created_idx
  on public.receipt_maps (created_at);

-- Toda tabela de public fecha a Data API (migração 0006). O revoke é a segunda
-- tranca: o default da 0006 só cobre tabela criada pelo papel postgres.
alter table public.receipt_maps enable row level security;
revoke all on table public.receipt_maps from anon, authenticated;

comment on column public.receipts.route_polyline is
  'Trajeto da corrida gravado pelo GPS do app, sem as pontas, em polyline de precisão 5. Nulo quando o recibo não tem trajeto.';
comment on table public.receipt_maps is
  'Cópia da imagem do mapa (ruas + traço) que a página do recibo mostra. Pode ser apagada: o servidor refaz.';

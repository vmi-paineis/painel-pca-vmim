-- AVISO DE PROVENIÊNCIA — Gerado no ambiente da Prime Holding.
-- Modelo: Claude Opus 5.5 (claude-opus-5-5)
-- Solicitante: não informado
--
-- Etapa 1 — coleta automática. Rodar UMA vez no SQL Editor do Supabase,
-- depois do setup.sql (a tabela pca_itens já deve existir com os dados importados).

-- 1) Novas colunas de acompanhamento em pca_itens
alter table public.pca_itens
  add column if not exists primeira_vez date default ((now() at time zone 'America/Sao_Paulo')::date),
  add column if not exists visto_em     date,
  add column if not exists alterado_em  date,
  add column if not exists ativo        boolean not null default true,
  add column if not exists saiu_em      date;

-- Itens já importados: considera a data da importação como primeira vez/visto.
update public.pca_itens
   set primeira_vez = coalesce(primeira_vez, coletado_em),
       visto_em     = coalesce(visto_em, coletado_em)
 where visto_em is null;

create index if not exists pca_itens_visto_idx on public.pca_itens (ano, ativo, visto_em);

-- 2) Gatilho: marca alterado_em quando quantidade, valor, data ou descrição mudam,
--    e impede que primeira_vez seja sobrescrita.
create or replace function public.pca_itens_marca_alteracao()
returns trigger
language plpgsql
set search_path = public
as $$
begin
  new.primeira_vez := old.primeira_vez;
  if (new.quantidade, new.valor_total, new.valor_unitario, new.data_desejada,
      new.descricao, new.produto, new.natureza)
     is distinct from
     (old.quantidade, old.valor_total, old.valor_unitario, old.data_desejada,
      old.descricao, old.produto, old.natureza) then
    new.alterado_em := (now() at time zone 'America/Sao_Paulo')::date;
  else
    new.alterado_em := old.alterado_em;
  end if;
  return new;
end;
$$;

drop trigger if exists trg_pca_itens_alteracao on public.pca_itens;
create trigger trg_pca_itens_alteracao
  before update on public.pca_itens
  for each row execute function public.pca_itens_marca_alteracao();

-- 3) Registro das execuções da coleta
create table if not exists public.coletas (
  id               bigint generated always as identity primary key,
  iniciada_em      timestamptz not null default now(),
  terminada_em     timestamptz,
  status           text not null default 'executando',  -- executando | sucesso | parcial | erro
  anos             integer[],
  pcas             integer,
  itens_lidos      bigint,
  itens_portfolio  integer,
  novos            integer,
  saiu_do_plano    integer,
  falhas           integer,
  mensagem         text
);

alter table public.coletas enable row level security;

drop policy if exists "leitura_autenticados" on public.coletas;
create policy "leitura_autenticados"
  on public.coletas for select to authenticated using (true);

revoke all on public.coletas from anon;
grant select on public.coletas to authenticated;

-- A escrita (pca_itens e coletas) é feita só pela coleta automática, com a chave
-- secreta (service_role), que ignora o RLS. Usuários do painel continuam só lendo.

-- Permissões das tabelas (projetos novos do Supabase não liberam acesso automático)
grant usage on schema public to service_role, authenticated;
grant select, insert, update on public.pca_itens to service_role;
grant select, insert, update on public.coletas   to service_role;
grant usage, select on all sequences in schema public to service_role;
grant select on public.pca_itens, public.coletas to authenticated;

-- Conferência:
-- select count(*) filter (where ativo) as ativos, min(primeira_vez), max(visto_em) from pca_itens;
-- select * from coletas order by iniciada_em desc limit 5;

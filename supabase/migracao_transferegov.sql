-- AVISO DE PROVENIÊNCIA — Gerado no ambiente da Prime Holding.
-- Modelo: Claude Opus 5.5 (claude-opus-5-5)
-- Solicitante: não informado
--
-- Etapa Transferegov — propostas de convênio (entidades filantrópicas, estados e
-- municípios) com equipamentos do portfólio VMI Médica.
-- Rodar UMA vez no SQL Editor do Supabase, ANTES de subir os arquivos novos no GitHub.
-- Pode rodar de novo sem problema (tudo usa "if not exists" / "or replace").

-- 1) Itens das propostas (uma linha por item do plano de aplicação)
create table if not exists public.tg_itens (
  id                 text primary key,          -- id_proposta-id_item
  id_proposta        bigint not null,
  nr_proposta        text,                      -- ex.: 34636/2026 (busca no Transferegov)
  ano                integer,
  data_proposta      date,
  produto            text,
  segmento           text,                      -- Médico | Veterinário
  descricao          text,
  quantidade         numeric,
  valor_unitario     numeric,
  valor_total        numeric,
  situacao_item      text,
  proponente         text,                      -- entidade que pede o recurso
  cnpj               text,
  natureza_juridica  text,
  tipo_entidade      text,                      -- Filantrópica / sem fins lucrativos | Estado ou DF | Município | Consórcio público | Outro
  uf                 text,
  municipio          text,
  orgao_superior     text,                      -- ministério que repassa o recurso
  orgao              text,
  modalidade         text,
  situacao           text,                      -- situação da proposta no Transferegov
  situacao_grupo     text,                      -- Aprovada | Em análise | Rejeitada ou cancelada
  situacao_anterior  text,                      -- preenchida pelo gatilho quando a situação muda
  objeto             text,
  valor_global       numeric,
  valor_repasse      numeric,
  inicio_vigencia    date,
  fim_vigencia       date,
  primeira_vez       date default ((now() at time zone 'America/Sao_Paulo')::date),
  visto_em           date,
  alterado_em        date,
  ativo              boolean not null default true,
  saiu_em            date,
  coletado_em        date
);

create index if not exists tg_itens_ano_idx on public.tg_itens (ano, ativo);
create index if not exists tg_itens_visto_idx on public.tg_itens (visto_em);

-- 2) Gatilho: preserva primeira_vez, marca alterado_em quando algo relevante muda
--    e guarda a situação anterior quando a proposta muda de situação.
create or replace function public.tg_itens_marca_alteracao()
returns trigger
language plpgsql
set search_path = public
as $$
begin
  new.primeira_vez := old.primeira_vez;
  if new.situacao is distinct from old.situacao then
    new.situacao_anterior := old.situacao;
  else
    new.situacao_anterior := old.situacao_anterior;
  end if;
  if (new.situacao, new.situacao_item, new.quantidade, new.valor_total, new.descricao, new.produto)
     is distinct from
     (old.situacao, old.situacao_item, old.quantidade, old.valor_total, old.descricao, old.produto) then
    new.alterado_em := (now() at time zone 'America/Sao_Paulo')::date;
  else
    new.alterado_em := old.alterado_em;
  end if;
  return new;
end;
$$;

drop trigger if exists trg_tg_itens_alteracao on public.tg_itens;
create trigger trg_tg_itens_alteracao
  before update on public.tg_itens
  for each row execute function public.tg_itens_marca_alteracao();

-- 3) Segurança: igual à pca_itens (só usuários logados leem; só a coleta grava)
alter table public.tg_itens enable row level security;

drop policy if exists "leitura_autenticados" on public.tg_itens;
create policy "leitura_autenticados"
  on public.tg_itens for select to authenticated using (true);

revoke all on public.tg_itens from anon;
grant select on public.tg_itens to authenticated;
grant select, insert, update on public.tg_itens to service_role;

-- 4) Tabela de execuções: passa a registrar de qual fonte é cada coleta
alter table public.coletas
  add column if not exists fonte      text not null default 'pca',   -- pca | transferegov
  add column if not exists propostas  integer;

create index if not exists coletas_fonte_idx on public.coletas (fonte, iniciada_em desc);

-- Conferência:
-- select count(*), count(*) filter (where ativo), max(visto_em) from tg_itens;
-- select fonte, status, iniciada_em, itens_portfolio, novos, mensagem from coletas order by iniciada_em desc limit 5;

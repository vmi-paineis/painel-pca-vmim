-- AVISO DE PROVENIÊNCIA — Gerado no ambiente da Prime Holding.
-- Modelo: Claude Opus 5.5 (claude-opus-5-5)
-- Solicitante: não informado
--
-- Transferegov — etapa real de cada proposta (convênio, compra, prazo).
-- Rodar UMA vez no SQL Editor do Supabase, depois do migracao_transferegov.sql
-- e ANTES de subir os arquivos novos no GitHub. Pode rodar de novo sem problema.

alter table public.tg_itens
  add column if not exists etapa                  text,     -- ver lista abaixo
  add column if not exists etapa_ordem            integer,  -- 1 a 8
  add column if not exists etapa_anterior         text,     -- preenchida pelo gatilho
  add column if not exists nr_convenio            text,
  add column if not exists situacao_convenio      text,
  add column if not exists data_assinatura        date,
  add column if not exists fim_vigencia_convenio  date,     -- prazo para a entidade comprar e pagar
  add column if not exists qtd_prorrogacoes       integer,
  add column if not exists valor_convenio         numeric,
  add column if not exists valor_desembolsado     numeric,  -- recurso já liberado à entidade
  add column if not exists compras_qtd            integer,  -- cotações/licitações registradas
  add column if not exists compras_resumo         text,
  add column if not exists valor_compras          numeric,
  add column if not exists ultima_compra          date,
  add column if not exists fornecedores           text,     -- fornecedores contratados (se houver)
  add column if not exists valor_contratado       numeric;

-- Etapas:
-- 1 Proposta em análise
-- 2 Aprovada, aguardando convênio
-- 3 Convênio assinado, compra não iniciada
-- 4 Compra em andamento
-- 5 Compra parcial (pode haver itens pendentes)
-- 6 Compra concluída
-- 7 Encerrado
-- 8 Rejeitada, cancelada ou parada

create index if not exists tg_itens_etapa_idx on public.tg_itens (etapa_ordem, fim_vigencia_convenio);

-- Gatilho: agora também guarda a etapa anterior e marca alterado_em quando a etapa muda.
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
  -- etapa nula = coleta sem os arquivos de convênio: mantém a etapa anterior
  if new.etapa is null and old.etapa is not null then
    new.etapa := old.etapa;
    new.etapa_ordem := old.etapa_ordem;
  end if;
  if new.etapa is distinct from old.etapa and old.etapa is not null then
    new.etapa_anterior := old.etapa;
  else
    new.etapa_anterior := old.etapa_anterior;
  end if;
  if (new.situacao, new.situacao_item, new.quantidade, new.valor_total, new.descricao, new.produto, new.etapa)
     is distinct from
     (old.situacao, old.situacao_item, old.quantidade, old.valor_total, old.descricao, old.produto, old.etapa)
     and not (old.etapa is null and new.etapa is not null
              and (new.situacao, new.situacao_item, new.quantidade, new.valor_total, new.descricao, new.produto)
                  is not distinct from
                  (old.situacao, old.situacao_item, old.quantidade, old.valor_total, old.descricao, old.produto)) then
    new.alterado_em := (now() at time zone 'America/Sao_Paulo')::date;
  else
    new.alterado_em := old.alterado_em;
  end if;
  return new;
end;
$$;

-- Conferência (depois da próxima coleta):
-- select etapa_ordem, etapa, count(*), sum(valor_total) from tg_itens where ativo group by 1,2 order by 1;

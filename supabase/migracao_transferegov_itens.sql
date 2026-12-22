-- AVISO DE PROVENIÊNCIA — Gerado no ambiente da Prime Holding.
-- Modelo: Claude Opus 5.5 (claude-opus-5-5)
-- Solicitante: não informado
--
-- Transferegov — etapa por ITEM (se o nosso equipamento foi cotado/comprado, por quem e
-- por quanto), reenvios e "aprovada, recurso não liberado".
-- Rodar UMA vez no SQL Editor do Supabase, depois do migracao_transferegov_etapas.sql
-- e ANTES de subir os arquivos novos no GitHub.

alter table public.tg_itens
  add column if not exists item_status       text,     -- situação do nosso item nas compras
  add column if not exists item_fornecedor   text,     -- vencedor do nosso item (se comprado)
  add column if not exists item_preco        numeric,  -- preço do nosso item na compra
  add column if not exists item_data_compra  date,
  add column if not exists item_compra_desc  text,     -- descrição do item na cotação
  add column if not exists reenviada_como    text,     -- nº da proposta que substituiu esta
  add column if not exists reenvio_etapa     text;     -- etapa da proposta de reenvio

-- Etapas (novas):
-- 1 Proposta em análise
-- 2 Aprovada, aguardando convênio
-- 3 Convênio assinado, item ainda não cotado
-- 4 Cotação em andamento
-- 5 Cotação sem vencedor (item segue aberto)
-- 6 Comprado
-- 7 Encerrado
-- 8 Aprovada, recurso não liberado
-- 9 Rejeitada ou cancelada

-- Os nomes das etapas mudaram: zera a etapa antiga para a próxima coleta não
-- registrar centenas de "mudou de etapa" falsos no alerta.
update public.tg_itens set etapa = null, etapa_ordem = null, etapa_anterior = null;

-- Projeto florestal classificado por engano (tomógrafo de árvores): tira do painel.
update public.tg_itens set ativo = false where descricao ilike '%impulso%';

-- Conferência (depois da próxima coleta):
-- select etapa_ordem, etapa, count(*), sum(valor_total) from tg_itens where ativo group by 1,2 order by 1;
-- select nr_proposta, produto, item_fornecedor, item_preco from tg_itens where item_fornecedor is not null order by item_preco desc limit 20;

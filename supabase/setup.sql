-- AVISO DE PROVENIÊNCIA — Gerado no ambiente da Prime Holding.
-- Modelo: Claude Opus 5.5 (claude-opus-5-5)
-- Solicitante: não informado
--
-- Configuração do Supabase para o Painel PCA — VMI Médica.
-- Rodar uma vez no SQL Editor do projeto (Supabase > SQL Editor > New query).

-- 1) Tabela com os itens de PCA (mesmas colunas do CSV dados/pca_itens.csv)
create table if not exists public.pca_itens (
  id              text primary key,          -- nº de controle do PCA + "#" + nº do item
  ano             integer not null,          -- ano do PCA
  produto         text not null,             -- Raio X, Tomógrafo, Ressonância magnética, Mamógrafo, Arco cirúrgico, Acelerador linear
  natureza        text not null,             -- Equipamento novo | Manutenção, peças, locação ou upgrade
  segmento        text not null,             -- Médico | Veterinário
  orgao           text,
  uf              text,
  municipio       text,
  esfera          text,                      -- Federal | Estadual | Municipal
  descricao       text,
  quantidade      numeric,
  valor_total     numeric,
  valor_unitario  numeric,
  data_desejada   date,
  unidade         text,
  cnpj            text,
  link            text,
  coletado_em     date                       -- data da coleta no PNCP
);

create index if not exists pca_itens_ano_idx on public.pca_itens (ano);

-- 2) Segurança: RLS ligado. Sem política, ninguém lê nada.
alter table public.pca_itens enable row level security;

-- 3) Somente usuários autenticados podem LER. Ninguém escreve pela página.
drop policy if exists "leitura_autenticados" on public.pca_itens;
create policy "leitura_autenticados"
  on public.pca_itens
  for select
  to authenticated
  using (true);

-- 3b) OPCIONAL (mais restrito): liberar só para e-mails de domínios corporativos.
--     Para usar, apague a política acima e descomente esta, ajustando os domínios.
-- drop policy if exists "leitura_autenticados" on public.pca_itens;
-- create policy "leitura_dominio_corporativo"
--   on public.pca_itens
--   for select
--   to authenticated
--   using (
--     lower(auth.jwt() ->> 'email') like '%@primeholding.com.br'
--     -- or lower(auth.jwt() ->> 'email') like '%@SEU-DOMINIO-VMI'
--   );

-- 4) Garante que o papel anônimo (sem login) não tenha acesso algum.
revoke all on public.pca_itens from anon;
grant select on public.pca_itens to authenticated;
grant usage on schema public to service_role, authenticated;
grant select, insert, update on public.pca_itens to service_role;  -- usado só pela coleta automática (chave secret)

-- Conferência: deve retornar o total de linhas importadas.
-- select ano, count(*), sum(valor_total) from public.pca_itens group by ano order by ano;

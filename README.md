# Painel PCA — Oportunidades VMI Médica

AVISO DE PROVENIÊNCIA — Gerado no ambiente da Prime Holding.
Modelo: Claude Opus 5.5 (claude-opus-5-5)
Solicitante: não informado

Página estática (um único `index.html`) com login e dados no **Supabase**.
O repositório guarda **só a página**: os dados ficam numa tabela do Supabase que só usuários logados conseguem ler (RLS). Assim, mesmo com o link da página público, quem não tem login não vê nenhum número.

```
index.html            página do painel (login + painel), layout VMI Médica
supabase/setup.sql    cria a tabela pca_itens com RLS (leitura só para logados)
dados/pca_itens.csv   dados para importar no Supabase (NÃO publicar; está no .gitignore)
.gitignore            impede que CSV/planilhas subam para o repositório
```

## 1. Supabase (uma vez)

1. Crie um projeto em <https://supabase.com> (ou use um existente da empresa).
2. **SQL Editor → New query**: cole o conteúdo de `supabase/setup.sql` e clique em **Run**.
3. **Table Editor → pca_itens → Insert → Import data from CSV**: selecione `dados/pca_itens.csv`.
   Confira no SQL Editor: `select ano, count(*), sum(valor_total) from pca_itens group by ano;`
   (esperado em 02/12/2026: 846 linhas no total).
4. **Authentication → Sign In / Providers → Email**: deixe ativo e **desligue "Allow new users to sign up"**. Assim ninguém cria conta sozinho.
5. **Authentication → Users → Add user / Invite user**: cadastre cada pessoa da equipe.
6. **Authentication → URL Configuration**:
   - *Site URL*: o endereço final do painel (ex.: `https://SEU-USUARIO.github.io/painel-pca-vmim/`).
   - *Redirect URLs*: o mesmo endereço (necessário para o link de "Esqueci minha senha").
7. (Opcional, mais restrito) no `setup.sql` há uma política que libera a leitura só para e-mails de domínios corporativos.

## 2. Configurar a página

Abra `index.html` e preencha o bloco `CONFIG` no início:

```js
SUPABASE_URL: 'https://xxxxxxxx.supabase.co',   // Project Settings → API → Project URL
SUPABASE_ANON_KEY: '...'                       // Project Settings → API → chave anon / publishable
```

- A chave **anon/publishable** foi feita para ficar no navegador; quem protege os dados é o RLS do passo 1.
- **Nunca** coloque a chave `service_role` (ou "secret") na página nem no repositório: ela ignora o RLS e dá acesso total ao banco.

## 3. Publicar no GitHub

1. Crie o repositório e envie `index.html`, `README.md`, `supabase/setup.sql` e `.gitignore` (o `.gitignore` deixa `dados/` de fora).
2. **Settings → Pages → Build and deployment → Deploy from a branch → main / (root)**.
3. Em 1 a 2 minutos o link fica disponível. Compartilhe o link; cada pessoa entra com o usuário criado no passo 1.5.

Observações:
- GitHub Pages a partir de repositório **privado** exige plano pago (Pro/Team/Enterprise). Com repositório público tudo bem, pois os dados não estão no repositório.
- Também funciona em Netlify, Vercel ou Cloudflare Pages (basta publicar a pasta).

## 4. Atualizar os dados

1. Rode a coleta (`pncp_pca_monitor.py`) e gere o CSV no mesmo formato de `dados/pca_itens.csv`.
2. No Supabase, substitua os dados: SQL Editor → `truncate table pca_itens;` e importe o novo CSV (passo 1.3).
3. A página mostra a data da coleta (coluna `coletado_em`) automaticamente.

Próximo passo sugerido: o script enviar os dados direto para o Supabase (upsert), rodando num servidor ou agendador da empresa com a chave de serviço guardada em variável de ambiente/cofre — nunca no repositório.

## O que a página faz

- Tela de login (e-mail e senha), "Esqueci minha senha" e botão Sair.
- Filtros: ano, produto, tipo de item, UF, esfera e busca; os filtros ficam no link (`#uf=SP&produto=Tomógrafo`), então dá para compartilhar uma visão filtrada.
- Indicadores, barras por produto (equipamento novo × manutenção), mapa em quadrados por UF, linha do tempo por mês desejado, top 10 órgãos e lista com link para o PCA no PNCP.
- Botão para baixar a lista filtrada em CSV (separador `;`, abre direto no Excel).

## Segurança — resumo

| Risco | Como está tratado |
|---|---|
| Alguém abrir o link sem login | Página mostra só a tela de login; a tabela não responde para usuário anônimo (RLS + `revoke` do papel `anon`). |
| Criar conta sozinho | Cadastro público desligado (passo 1.4); só o administrador cria usuários. |
| Dados vazarem pelo repositório | Dados não ficam no repositório (`.gitignore` em `dados/` e `*.csv`). |
| Chave exposta | Só a chave pública vai na página; a `service_role` nunca. |
| Página alterar dados | Só existe política de leitura (`select`); não há escrita pela página. |

# Painel PCA — Oportunidades VMI Médica

AVISO DE PROVENIÊNCIA — Gerado no ambiente da Prime Holding.
Modelo: Claude Opus 5.5 (claude-opus-5-5)
Solicitante: não informado

Página estática (um único `index.html`) com login e dados no **Supabase**.
O repositório guarda **só a página**: os dados ficam numa tabela do Supabase que só usuários logados conseguem ler (RLS). Assim, mesmo com o link da página público, quem não tem login não vê nenhum número.

```
index.html                        página do painel (login + painel), layout VMI Médica
config.js                         URL e chave PÚBLICA do Supabase (criar a partir de config.exemplo.js)
config.exemplo.js                 modelo do config.js
coleta/pca_coleta.py              coleta semanal PNCP -> Supabase
coleta/requirements.txt           dependências da coleta
.github/workflows/coleta-pca.yml  agendamento no GitHub Actions (segunda-feira, 06:17)
supabase/setup.sql                cria a tabela pca_itens com RLS (leitura só para logados)
supabase/migracao_etapa1.sql      colunas de novidades + tabela de execuções (coletas)
.gitignore                        impede que CSV/planilhas subam para o repositório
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

Crie o arquivo `config.js` (copiando `config.exemplo.js`) e preencha:

```js
SUPABASE_URL: 'https://xxxxxxxx.supabase.co',   // Project Settings → Data API
SUPABASE_ANON_KEY: '...'                       // Project Settings → API Keys → publishable / anon
```

O `index.html` não guarda configuração: atualizações futuras da página não apagam seus valores.

- A chave **anon/publishable** foi feita para ficar no navegador; quem protege os dados é o RLS do passo 1.
- **Nunca** coloque a chave `service_role` (ou "secret") na página nem no repositório: ela ignora o RLS e dá acesso total ao banco.

## 3. Publicar no GitHub

1. Crie o repositório e envie `index.html`, `README.md`, `supabase/setup.sql` e `.gitignore` (o `.gitignore` deixa `dados/` de fora).
2. **Settings → Pages → Build and deployment → Deploy from a branch → main / (root)**.
3. Em 1 a 2 minutos o link fica disponível. Compartilhe o link; cada pessoa entra com o usuário criado no passo 1.5.

Observações:
- GitHub Pages a partir de repositório **privado** exige plano pago (Pro/Team/Enterprise). Com repositório público tudo bem, pois os dados não estão no repositório.
- Também funciona em Netlify, Vercel ou Cloudflare Pages (basta publicar a pasta).

## 4. Atualização automática (Etapa 1)

A coleta roda sozinha **toda segunda-feira às 06:17** (GitHub Actions) e grava direto no Supabase.

### 4.1 Preparar o banco (uma vez)
SQL Editor → cole `supabase/migracao_etapa1.sql` → **Run**.
Isso cria as colunas `primeira_vez`, `visto_em`, `alterado_em`, `ativo`, `saiu_em` e a tabela `coletas`.

### 4.2 Cadastrar os segredos no GitHub (uma vez)
Repositório → **Settings → Secrets and variables → Actions → New repository secret**:

| Nome | Valor |
|---|---|
| `SUPABASE_URL` | URL do projeto (`https://xxxxxxxx.supabase.co`) |
| `SUPABASE_SERVICE_KEY` | chave **secret** (Project Settings → API Keys → Secret keys) ou a `service_role` (aba Legacy) |

A chave secreta fica só nos Secrets (criptografada; ninguém consegue lê-la depois de salva). Ela nunca vai para arquivos do repositório nem para o `config.js`.

### 4.3 Primeiro teste
**Actions → Coleta PCA (PNCP -> Supabase) → Run workflow**:
1. Marque **Só testar (não grava no Supabase)** e rode. Confirma que o GitHub consegue acessar o PNCP (resumo ao final mostra planos e itens lidos).
2. Rode de novo sem marcar. Leva de 20 a 60 minutos. Ao final, o resumo mostra novos, alterados e itens que saíram do plano.

### 4.4 No dia a dia
- O painel mostra a data da última coleta e o filtro **Novidades** (novos, alterados, saíram do plano).
- Histórico das execuções: Supabase → Table Editor → `coletas`.
- Se o PNCP falhar em mais de 3% dos planos, a coleta grava o que leu mas **não marca nada como "saiu do plano"** (status `parcial`) e o GitHub avisa por e-mail.
- Repositório público: o GitHub pausa agendamentos após 60 dias sem nenhum commit. Se isso acontecer, aparece um aviso em Actions com o botão para reativar.

### Atualização manual (se precisar)
Actions → Run workflow (a qualquer momento). Para outros anos, preencha o campo "Anos" (ex.: `2027 2028`).


## 5. Alerta semanal no Teams (Etapa 2)

Logo depois da coleta de segunda-feira, um cartão é publicado num canal do Teams com:
novos, alterados e que saíram do plano (quantidade e valor), **URGENTES** (novos acima de R$ 1 milhão),
novos por estado, os principais itens de cada grupo e botões que abrem o painel já filtrado.
Se a coleta falhar, o canal recebe um aviso com o link da execução.

### 5.1 Criar o webhook no Teams (uma vez)
1. Crie (ou escolha) o canal que vai receber os alertas e adicione as pessoas que devem recebê-los.
2. No canal: **⋯ (Mais opções) → Workflows** → modelo **"Send webhook alerts to a channel"**
   (ou "Post to a channel when a webhook request is received").
3. Confirme a equipe e o canal e clique em **Add workflow**. Copie o endereço (URL) gerado.
4. Esse endereço permite publicar no canal: trate como senha. Não coloque em arquivo nem envie por chat.

### 5.2 Guardar no GitHub
**Settings → Secrets and variables → Actions → New repository secret**
- Name: `TEAMS_WEBHOOK_URL` · Secret: o endereço copiado no passo 5.1.
  (Para mais de um canal, separe os endereços por vírgula.)

### 5.3 Testar
**Actions → Coleta PCA → Run workflow** → marque **"Só enviar o alerta do Teams"**.
O cartão chega em segundos com os dados da última coleta, sem rodar a coleta.


### 5.4 Receber também por e-mail (mesmo conteúdo)
O pedido enviado ao fluxo já leva a versão e-mail do cartão (campos `assunto` e `html`).
No fluxo do Power Automate, depois do passo "Postar cartão em um chat ou canal":
1. **+ Nova etapa → Office 365 Outlook → Enviar um email (V2)**.
2. **Para:** os e-mails, separados por `;`.
3. **Assunto:** expressão (fx) `triggerBody()?['assunto']`.
4. **Corpo:** clique em **</>** (modo código) e insira a expressão (fx) `triggerBody()?['html']`.
5. Salve. O e-mail sai da conta dona da conexão do Outlook. Para só e-mail, exclua o passo do Teams.

Ajustes: valor do urgente em `ALERTA_VALOR_URGENTE` e endereço do painel em `PAINEL_URL`, no `coleta-pca.yml`.

## 6. Transferegov — filantrópicas e convênios (Etapa 3)

Página `transferegov.html`, aberta pela aba "Filantrópicas e convênios (Transferegov)" no topo do painel. Usa o mesmo login.
Mostra os itens do portfólio (raio X, tomógrafo, ressonância, mamógrafo, arco cirúrgico, acelerador linear) que entidades filantrópicas, estados e municípios pediram em propostas de convênio com a União. Fonte: dados abertos do Transferegov, atualizados todo dia.

### 6.1 Preparar o banco (uma vez, ANTES de subir os arquivos)
No Supabase, **SQL Editor**, cole e rode `supabase/migracao_transferegov.sql`. Ele cria a tabela `tg_itens` (só leitura para usuários logados) e acrescenta a coluna `fonte` na tabela `coletas`.

### 6.2 Subir os arquivos no GitHub
Novos: `transferegov.html`, `coleta/transferegov_coleta.py`, `supabase/migracao_transferegov.sql`.
Alterados: `index.html` (aba no topo), `coleta/pca_coleta.py`, `coleta/alerta_teams.py`, `.github/workflows/coleta-pca.yml`, `README.md`.
Nenhum segredo novo: usa os mesmos `SUPABASE_URL` e `SUPABASE_SERVICE_KEY`.

### 6.3 Primeira carga
**Actions** → "Coleta semanal" → **Run workflow** → em "Quais coletas rodar" escolha **transferegov** → Run. Leva cerca de 5 a 10 minutos e não envia alerta para a equipe.
Na primeira carga os itens antigos entram com a data da proposta, então não aparecem como "novos".

### 6.4 No dia a dia
Toda segunda-feira o Transferegov é coletado primeiro, depois o PCA. O alerta de segunda ganha a seção "Transferegov" (novos itens, mudanças de situação como "em análise → aprovada" e outros alterados) e o botão "Ver Transferegov".
Se a coleta do Transferegov falhar, a do PCA roda normalmente e a seção do Transferegov fica fora do alerta, sem aviso para a equipe.

### 6.5 Etapa real das propostas
A coleta também lê os arquivos de convênios, compras (cotações e licitações) e contratos do Transferegov e calcula a etapa de cada proposta: 1 em análise · 2 aprovada, aguardando convênio · 3 convênio assinado, compra não iniciada · 4 compra em andamento · 5 compra parcial · 6 compra concluída · 7 encerrado · 8 rejeitada, cancelada ou parada. Oportunidades abertas = etapas 1 a 5.
Também grava o prazo do convênio (fim da vigência), as prorrogações, o recurso já liberado e os fornecedores contratados.
Instalação: rode `supabase/migracao_transferegov_etapas.sql` no SQL Editor ANTES de subir `transferegov.html`, `coleta/transferegov_coleta.py` e `coleta/alerta_teams.py`. Depois, Run workflow com "transferegov" (não envia alerta).
O alerta de segunda passa a listar as mudanças de etapa e os convênios com compra aberta que vencem em até 120 dias (`ALERTA_PRAZO_DIAS`).

### 6.6 Etapa por item, reenvios e outros setores
A coleta também lê os itens de cada cotação/licitação (`siconv_itens_licitacao`, ~238 MB) e calcula a etapa do NOSSO equipamento: 1 em análise · 2 aprovada, aguardando convênio · 3 convênio assinado, item ainda não cotado · 4 cotação em andamento · 5 cotação sem vencedor (item segue aberto) · 6 comprado (com fornecedor e preço) · 7 encerrado · 8 aprovada, recurso não liberado · 9 rejeitada ou cancelada. Abertas = 1 a 5.
Também liga propostas rejeitadas/sem recurso ao reenvio da mesma entidade para o mesmo produto ("reenviada como") e descarta projetos de outros setores (ex.: tomógrafo de árvores).
Instalação: rode `supabase/migracao_transferegov_itens.sql` ANTES de subir os arquivos; depois Run workflow com "transferegov".
O card "Quem está vendendo nossos equipamentos" soma o preço dos itens comprados por empresa vencedora (variações do mesmo grupo somadas, ex.: Siemens). Segue os filtros de produto, estado, tipo, ano e busca; clicar numa empresa filtra a lista.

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
| Webhook do Teams | Só nos Secrets do GitHub (`TEAMS_WEBHOOK_URL`); quem tiver o endereço consegue publicar no canal. |
| Chave secreta da coleta | Só nos Secrets do GitHub; o workflow tem permissão apenas de leitura do repositório. |

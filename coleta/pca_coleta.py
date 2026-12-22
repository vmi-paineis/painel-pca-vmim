# -*- coding: utf-8 -*-
"""
AVISO DE PROVENIÊNCIA — Gerado no ambiente da Prime Holding.
Modelo: Claude Opus 5.5 (claude-opus-5-5)
Solicitante: não informado

Coleta automática de PCA (PNCP) -> Supabase — Painel VMI Médica
----------------------------------------------------------------
1. Lista os Planos de Contratações Anuais (PCA) publicados no PNCP para o ano atual
   e o seguinte.
2. Lê os itens de cada plano e classifica os do portfólio VMI Médica
   (raio X, tomógrafo, ressonância, mamógrafo, arco cirúrgico, acelerador linear;
   uso médico e veterinário).
3. Grava na tabela `pca_itens` do Supabase (upsert por `id`):
   - item novo  -> entra com primeira_vez = hoje
   - item igual -> só atualiza visto_em
   - item mudou -> o gatilho do banco preenche alterado_em
4. Itens que não apareceram nesta coleta ficam ativo = false e saiu_em = hoje
   (só se a coleta foi completa, para não "apagar" itens por falha de rede).
5. Registra a execução na tabela `coletas`.

Variáveis de ambiente (no GitHub: Settings > Secrets and variables > Actions):
  SUPABASE_URL          https://xxxxxxxx.supabase.co
  SUPABASE_SERVICE_KEY  chave secreta (secret / service_role) — NUNCA no código
Opcionais:
  PCA_ANOS              ex.: "2026 2027" (padrão: ano atual e o seguinte)
  PCA_WORKERS           conexões simultâneas ao PNCP (padrão 4)
  PCA_INTERVALO         intervalo mínimo entre pedidos, em segundos (padrão 0.25)
  PCA_DRY_RUN=1         coleta e classifica, mas não grava no Supabase

Uso local: python coleta/pca_coleta.py   (com as variáveis definidas no ambiente)
"""
from __future__ import annotations

import datetime as dt
import logging
import os
import random
import re
import sys
import threading
import time
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from zoneinfo import ZoneInfo

import requests

PNCP = "https://pncp.gov.br"
TIMEOUT = 60
TAM_PAGINA_ITENS = 500
LOTE_UPSERT = 500
FALHA_MAX = 0.03          # até 3% de planos com falha ainda conta como coleta completa
QUEDA_MAX = 0.30          # se vierem 30% menos planos que na última coleta, não desativa nada
TZ = ZoneInfo("America/Sao_Paulo")

log = logging.getLogger("pca")

# ---------------------------------------------------------------------------
# Classificação (regras calibradas em 01-02/12/2026 com itens reais)
# ---------------------------------------------------------------------------
_RX = r"(raios? ?-?x|radiolog|radiograf)"
PRODUTOS: list[tuple[str, re.Pattern]] = [
    ("Mamógrafo", re.compile(r"mamografo|(equipamento|aparelho|sistema) (de )?mamografia")),
    ("Arco cirúrgico", re.compile(r"arco cirurg|arco em c\b|arco c\b|intensificador de imagem")),
    ("Acelerador linear", re.compile(r"acelerador linear")),
    ("Ressonância magnética", re.compile(r"resson\w* magnet")),
    ("Tomógrafo", re.compile(r"tomografo|(equipamento|aparelho|sistema) (de )?tomografia")),
    ("Raio X", re.compile(
        rf"(aparelho|equipamento|sistema|unidade|maquina)s? (de |para |uso )?(.{{0,15}})?{_RX}"
        rf"|{_RX} (portatil|movel|fixo|digital|telecomandado|convencional|uso medico)"
        r"|digitalizacao (de )?imagem radiolog|^(aquisicao de )?raios? ?-?x\b")),
]
MANUTENCAO = re.compile(r"manutenc|\bmnt\b|\bpeca|locac|comodato|assistencia tecnica|"
                        r"conserto|reparo|calibra|moderniz|upgrade")
EXCLUIR = re.compile(
    r"filme|pelicula|revelador|revelacao|fixador|solucao|avental|protetor|oculos plumb|"
    r"luva plumb|chassi|negatoscopio|etiqueta|envelope|compativel|coerencia optica|contraste|"
    r"\bgel\b|papel|placa de fosforo|posicion|colgadura|requisicao|exame|laudo|procedimento|"
    r"atendiment|credenciamento|servico de diagnostico|servicos de saude|detector de arma|"
    r"explosivo|industrial|espectrometro|fluorescencia|camara escura|bobina|nobreak|\bcapa |"
    r"\bsaco |grampo|difra|cristalograf|base de dados|icdd|fonoaudiolog|trato vocal|acessorio|"
    r"arvore|madeira|geofis|\bsolo\b|concreto|carro maca|"
    # falsos positivos vistos na revisão de 02/12/2026
    r"ventilador|baixo campo|seplab|idqbrn")
RM_EQUIP = re.compile(r"equipamento|aparelho|sistema|upgrade|moderniz|aquisicao|tesla|"
                      r"\b\d([,.]\d)? ?t\b|manutenc|\bmnt\b|locac")
PECA = re.compile(r"^(tubo|maca para|mesa bucky|contratacao de empresa especializada para desmontagem)")
VALOR_MIN_EQUIP = 5000
# Itens fora do escopo VMI Médica (descartados aqui; podem virar painéis próprios)
FORA_ESCOPO = re.compile(
    r"odontolog|dentar|dental|panoramic|periapical|cefalometr|intra ?-?oral|"          # odontológico
    r"portico|bastoes detectores|bagagem|inspecao de volume|inspecao de carga|"          # segurança
    r"scanner corporal|body ?scan|detector de metal|raio x de inspec|pericial|"
    r"revista de ambiente|celas")
ORGAO_SEGURANCA = re.compile(r"seguranca publica|penitenciar|prisional|policia")
VETERINARIO = re.compile(r"veterinar")

NATUREZA_NOVO = "Equipamento novo"
NATUREZA_MANUT = "Manutenção, peças, locação ou upgrade"


def norm(txt) -> str:
    txt = unicodedata.normalize("NFD", str(txt or ""))
    return re.sub(r"\s+", " ", "".join(c for c in txt if unicodedata.category(c) != "Mn").lower())


def classificar(x: dict, orgao: str = "") -> tuple[str, str, str] | None:
    """Devolve (produto, natureza, segmento) para itens do escopo VMI Médica, ou None."""
    item = norm(" | ".join(str(x.get(k)) for k in ("pdmDescricao", "descricao") if x.get(k)))
    base = item if item.strip() else norm(x.get("grupoContratacaoNome"))
    tudo = norm(" | ".join(str(x.get(k) or "") for k in ("pdmDescricao", "descricao", "grupoContratacaoNome")))
    if EXCLUIR.search(base) or FORA_ESCOPO.search(tudo):
        return None
    for nome, rx in PRODUTOS:
        if not rx.search(base):
            continue
        if nome == "Ressonância magnética" and not (RM_EQUIP.search(base) or base.strip() == "ressonancia magnetica"):
            return None
        if nome == "Raio X" and ORGAO_SEGURANCA.search(norm(orgao)) and "corpo inteiro" in tudo:
            return None  # body scanner de presídio/segurança: escopo VMI Security
        natureza = NATUREZA_MANUT if MANUTENCAO.search(base) else NATUREZA_NOVO
        if natureza == NATUREZA_NOVO and PECA.search(norm(x.get("descricao")).strip()):
            natureza = NATUREZA_MANUT
        vu = x.get("valorUnitario") or 0
        if natureza == NATUREZA_NOVO and 0 < vu < VALOR_MIN_EQUIP:
            return None
        segmento = "Veterinário" if VETERINARIO.search(tudo) else "Médico"
        return nome, natureza, segmento
    return None


# ---------------------------------------------------------------------------
# PNCP
# ---------------------------------------------------------------------------
class PNCPCliente:
    """Cliente do PNCP com paciência: o portal derruba conexões quando recebe muitos
    pedidos seguidos. Aqui há um intervalo mínimo entre pedidos, várias tentativas com
    espera crescente e uma conexão nova a cada falha de rede."""

    def __init__(self) -> None:
        self._trava = threading.Lock()
        self._proximo = 0.0
        self.intervalo = float(os.environ.get("PCA_INTERVALO", "0.25"))  # segundos entre pedidos
        self._local = threading.local()

    def _sessao(self, nova: bool = False) -> requests.Session:
        s = getattr(self._local, "s", None)
        if s is None or nova:
            if s is not None:
                s.close()
            s = requests.Session()
            s.headers.update({
                "User-Agent": os.environ.get("PCA_USER_AGENT") or
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "pt-BR,pt;q=0.9",
                "Referer": "https://pncp.gov.br/app/pca",
            })
            self._local.s = s
        return s

    def _aguardar_vez(self) -> None:
        with self._trava:
            agora = time.monotonic()
            espera = self._proximo - agora
            self._proximo = max(agora, self._proximo) + self.intervalo
        if espera > 0:
            time.sleep(espera)

    def get(self, caminho: str, params: dict | None = None, tentativas: int = 8):
        ultimo = None
        for i in range(tentativas):
            self._aguardar_vez()
            try:
                r = self._sessao().get(PNCP + caminho, params=params, timeout=TIMEOUT)
                if r.status_code == 204:
                    return None
                if r.ok:
                    return r.json()
                if r.status_code == 404:
                    return None  # órgão listado sem plano consolidado: trata como plano vazio
                ultimo = f"HTTP {r.status_code}"
                if r.status_code == 400:
                    break  # pedido inválido: não adianta repetir
            except requests.RequestException as e:
                ultimo = str(e)
                self._sessao(nova=True)  # conexão derrubada: abre outra
            # espera crescente: 3, 6, 12, 24, 48, 60, 60... segundos (+ variação)
            time.sleep(min(60, 3 * 2 ** i) + random.uniform(0, 2))
        raise RuntimeError(f"PNCP sem resposta ({ultimo}): {caminho} {params or ''}")


def listar_pcas(cli: PNCPCliente, ano: int) -> list[dict]:
    out, pagina = [], 1
    while True:
        j = cli.get("/api/search/", {"q": "", "tipos_documento": "pcaorgao", "anos": ano,
                                     "pagina": pagina, "tam_pagina": 100, "ordenacao": "-data"})
        itens = (j or {}).get("items") or []
        for it in itens:
            out.append({"cnpj": it["orgao_cnpj"], "orgao": it.get("orgao_nome") or "",
                        "esfera": it.get("esfera_nome") or "", "ano": int(it["ano"])})
        if not itens or pagina * 100 >= (j or {}).get("total", 0):
            break
        pagina += 1
    log.info("Ano %s: %d planos publicados", ano, len(out))
    return out


def itens_do_plano(cli: PNCPCliente, pca: dict) -> tuple[int, list[dict]]:
    """Devolve (itens lidos, itens do portfólio) de um órgão/ano."""
    cnpj, ano = pca["cnpj"], pca["ano"]
    unidades = cli.get(f"/api/pncp/v1/orgaos/{cnpj}/pca/{ano}/consolidado/unidades",
                       {"pagina": 1, "tamanhoPagina": 100}) or []
    lidos, achados = 0, []
    for seq in sorted({u["sequencialPca"] for u in unidades}):
        pagina = 1
        while True:
            lote = cli.get(f"/api/pncp/v1/orgaos/{cnpj}/pca/{ano}/{seq}/itens",
                           {"pagina": pagina, "tamanhoPagina": TAM_PAGINA_ITENS}) or []
            if isinstance(lote, dict):
                lote = lote.get("data") or []
            lidos += len(lote)
            for x in lote:
                c = classificar(x, pca["orgao"])
                if not c:
                    continue
                produto, natureza, segmento = c
                partes = [p for p in (x.get("pdmDescricao"), x.get("descricao")) if p]
                desc = " - ".join(partes) if partes else (x.get("grupoContratacaoNome") or "")
                achados.append({
                    "id": f"{cnpj}-0-{int(seq):06d}/{ano}#{x.get('numeroItem')}",
                    "ano": ano, "produto": produto, "natureza": natureza, "segmento": segmento,
                    "orgao": pca["orgao"], "esfera": pca["esfera"], "cnpj": cnpj,
                    "unidade": x.get("nomeUnidade") or "",
                    "descricao": re.sub(r"\s+", " ", desc)[:300],
                    "quantidade": x.get("quantidade"),
                    "valor_total": x.get("valorTotal"),
                    "valor_unitario": x.get("valorUnitario"),
                    "data_desejada": (x.get("dataDesejada") or None),
                    "link": f"{PNCP}/app/pca/{cnpj}/{ano}",
                })
            if len(lote) < TAM_PAGINA_ITENS:
                break
            pagina += 1
    return lidos, achados


def localizar(cli: PNCPCliente, itens: list[dict]) -> None:
    """Preenche uf e município pelo cadastro de unidades do órgão no PNCP."""
    cache: dict[str, tuple[dict, tuple]] = {}
    for cnpj in sorted({i["cnpj"] for i in itens}):
        try:
            us = cli.get(f"/api/pncp/v1/orgaos/{cnpj}/unidades") or []
        except RuntimeError as e:
            log.warning("UF não encontrada para %s: %s", cnpj, e)
            us = []
        mapa, cont = {}, Counter()
        for u in us:
            mun = u.get("municipio") or {}
            par = ((mun.get("uf") or {}).get("siglaUF"), mun.get("nome"))
            mapa[(u.get("nomeUnidade") or "")[:60]] = par
            cont[par] += 1
        cache[cnpj] = (mapa, cont.most_common(1)[0][0] if cont else (None, None))
    for i in itens:
        mapa, padrao = cache.get(i["cnpj"], ({}, (None, None)))
        uf, mun = mapa.get(i["unidade"][:60]) or padrao
        i["uf"], i["municipio"] = uf, mun


# ---------------------------------------------------------------------------
# Supabase (REST / PostgREST)
# ---------------------------------------------------------------------------
class Supabase:
    def __init__(self, url: str, chave: str) -> None:
        self.url = url.rstrip("/") + "/rest/v1"
        self.s = requests.Session()
        self.s.headers.update({"apikey": chave, "Content-Type": "application/json"})
        if chave.startswith("eyJ"):  # chave service_role antiga (JWT)
            self.s.headers["Authorization"] = f"Bearer {chave}"

    def _ok(self, r: requests.Response) -> requests.Response:
        if not r.ok:
            raise RuntimeError(f"Supabase HTTP {r.status_code}: {r.text[:300]}")
        return r

    def inserir(self, tabela: str, dados: dict) -> dict:
        r = self._ok(self.s.post(f"{self.url}/{tabela}", json=dados,
                                 headers={"Prefer": "return=representation"}, timeout=60))
        return r.json()[0]

    def atualizar(self, tabela: str, filtro: dict, dados: dict) -> int:
        r = self._ok(self.s.patch(f"{self.url}/{tabela}", params=filtro, json=dados,
                                  headers={"Prefer": "return=representation"}, timeout=120))
        return len(r.json())

    def upsert(self, tabela: str, linhas: list[dict]) -> None:
        for i in range(0, len(linhas), LOTE_UPSERT):
            self._ok(self.s.post(f"{self.url}/{tabela}", params={"on_conflict": "id"},
                                 json=linhas[i:i + LOTE_UPSERT], timeout=120,
                                 headers={"Prefer": "resolution=merge-duplicates,return=minimal"}))

    def ultima_coleta_ok(self) -> dict | None:
        r = self._ok(self.s.get(f"{self.url}/coletas", timeout=60, params={
            "select": "*", "fonte": "eq.pca", "status": "eq.sucesso", "order": "iniciada_em.desc", "limit": 1}))
        j = r.json()
        return j[0] if j else None

    def contar_ids_existentes(self, ids: list[str]) -> int:
        n = 0
        for i in range(0, len(ids), 150):
            parte = ",".join('"' + x.replace('"', '') + '"' for x in ids[i:i + 150])
            r = self._ok(self.s.get(f"{self.url}/pca_itens", timeout=60,
                                    params={"select": "id", "id": f"in.({parte})"}))
            n += len(r.json())
        return n


# ---------------------------------------------------------------------------
def resumo_github(texto: str) -> None:
    caminho = os.environ.get("GITHUB_STEP_SUMMARY")
    if caminho:
        with open(caminho, "a", encoding="utf-8") as f:
            f.write(texto + "\n")


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    hoje = dt.datetime.now(TZ).date()
    anos = [int(a) for a in (os.environ.get("PCA_ANOS") or f"{hoje.year} {hoje.year + 1}").split()]
    workers = int(os.environ.get("PCA_WORKERS", "4"))
    dry = os.environ.get("PCA_DRY_RUN") == "1"

    sb = None
    if not dry:
        url, chave = os.environ.get("SUPABASE_URL", ""), os.environ.get("SUPABASE_SERVICE_KEY", "")
        if not url.startswith("https://") or not chave:
            log.error("Defina SUPABASE_URL e SUPABASE_SERVICE_KEY (ou PCA_DRY_RUN=1).")
            return 2
        sb = Supabase(url, chave)
    execucao = sb.inserir("coletas", {"status": "executando", "anos": anos}) if sb else {"id": None}
    inicio = time.time()

    try:
        cli = PNCPCliente()
        pcas = [p for ano in anos for p in listar_pcas(cli, ano)]
        lidos, itens, falhas = 0, [], []
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(itens_do_plano, cli, p): p for p in pcas}
            for n, f in enumerate(as_completed(futs), 1):
                try:
                    l, a = f.result()
                    lidos += l
                    itens.extend(a)
                except Exception as e:  # registra e segue
                    falhas.append(futs[f])
                    log.warning("Falha no plano %s/%s: %s", futs[f]["cnpj"], futs[f]["ano"], e)
                if n % 500 == 0:
                    log.info("%d/%d planos lidos, %d itens do portfólio", n, len(pcas), len(itens))
        # segunda tentativa para os planos que falharam
        if falhas:
            log.info("Repetindo %d planos com falha", len(falhas))
            restantes = []
            for p in falhas:
                try:
                    l, a = itens_do_plano(cli, p)
                    lidos += l
                    itens.extend(a)
                except Exception:
                    restantes.append(p)
            falhas = restantes

        itens = list({i["id"]: i for i in itens}.values())
        localizar(cli, itens)
        for i in itens:
            i["visto_em"] = i["coletado_em"] = hoje.isoformat()
            i["ativo"] = True
            i["saiu_em"] = None

        taxa_falha = len(falhas) / max(1, len(pcas))
        anterior = sb.ultima_coleta_ok() if sb else None
        queda = anterior and anterior.get("pcas") and len(pcas) < (1 - QUEDA_MAX) * anterior["pcas"]
        completa = taxa_falha <= FALHA_MAX and not queda
        log.info("Planos: %d | falhas: %d (%.1f%%) | itens lidos: %d | portfólio: %d | completa: %s",
                 len(pcas), len(falhas), 100 * taxa_falha, lidos, len(itens), completa)

        novos = desativados = 0
        if sb:
            existentes = sb.contar_ids_existentes([i["id"] for i in itens])
            novos = len(itens) - existentes
            sb.upsert("pca_itens", itens)
            if completa:
                lista_anos = ",".join(str(a) for a in anos)
                desativados = sb.atualizar("pca_itens",
                                           {"ano": f"in.({lista_anos})", "ativo": "eq.true",
                                            "visto_em": f"lt.{hoje.isoformat()}", "select": "id"},
                                           {"ativo": False, "saiu_em": hoje.isoformat()})
            status = "sucesso" if completa else "parcial"
            msg = "" if completa else (f"{len(falhas)} planos com falha" if not queda else
                                       f"queda de planos: {len(pcas)} contra {anterior['pcas']} na última coleta")
            sb.atualizar("coletas", {"id": f"eq.{execucao['id']}"}, {
                "status": status, "terminada_em": dt.datetime.now(dt.timezone.utc).isoformat(),
                "pcas": len(pcas), "itens_lidos": lidos, "itens_portfolio": len(itens),
                "novos": novos, "saiu_do_plano": desativados, "falhas": len(falhas), "mensagem": msg})

        resumo_github(
            f"## Coleta PCA — {hoje:%d/%m/%Y}\n\n"
            f"| Indicador | Valor |\n|---|---|\n"
            f"| Anos | {', '.join(map(str, anos))} |\n| Planos lidos | {len(pcas)} |\n"
            f"| Planos com falha | {len(falhas)} |\n| Itens lidos | {lidos:,} |\n"
            f"| Itens do portfólio | {len(itens)} |\n| Novos | {novos} |\n"
            f"| Saíram do plano | {desativados} |\n| Coleta completa | {'sim' if completa else 'não (nada foi desativado)'} |\n"
            f"| Duração | {(time.time() - inicio) / 60:.0f} min |\n".replace(",", "."))
        return 0 if completa else 1

    except Exception as e:
        log.exception("Coleta interrompida")
        if sb and execucao.get("id"):
            try:
                sb.atualizar("coletas", {"id": f"eq.{execucao['id']}"}, {
                    "status": "erro", "terminada_em": dt.datetime.now(dt.timezone.utc).isoformat(),
                    "mensagem": str(e)[:500]})
            except Exception:
                pass
        resumo_github(f"## Coleta PCA — erro\n\n{str(e)[:500]}")
        return 1


if __name__ == "__main__":
    sys.exit(main())

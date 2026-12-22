# -*- coding: utf-8 -*-
"""
AVISO DE PROVENIÊNCIA — Gerado no ambiente da Prime Holding.
Modelo: Claude Opus 5.5 (claude-opus-5-5)
Solicitante: não informado

Coleta automática do Transferegov (propostas de convênio) -> Supabase — Painel VMI Médica
-----------------------------------------------------------------------------------------
Entidades filantrópicas (Santas Casas, fundações, hospitais beneficentes), estados e
municípios pedem recursos à União por propostas no Transferegov. Cada proposta tem um
plano de aplicação com os itens que serão comprados. Essas compras de filantrópicas
são feitas por cotação própria e quase nunca aparecem no PNCP.

1. Baixa os dados abertos do Transferegov (atualizados todo dia):
     siconv_plano_aplicacao_detalhado.zip  (itens das propostas, ~300 MB)
     siconv_proposta.zip                   (dados das propostas, ~200 MB)
2. Seleciona os itens do portfólio VMI Médica (bens: raio X, tomógrafo, ressonância,
   mamógrafo, arco cirúrgico, acelerador linear; uso médico e veterinário).
3. Junta com a proposta (entidade, CNPJ, UF, município, situação, ministério, valores).
4. Grava na tabela `tg_itens` do Supabase (upsert por `id`), com a mesma lógica do PCA:
   novo -> primeira_vez = hoje; mudou -> o gatilho marca alterado_em (e guarda a
   situação anterior); sumiu do arquivo -> ativo = false e saiu_em = hoje (só se a
   coleta foi completa).
5. Registra a execução na tabela `coletas` com fonte = 'transferegov'.

Na primeira execução (tabela vazia) os itens entram com primeira_vez = data da proposta,
para o alerta não tratar o histórico inteiro como "novo".

Dados bancários do arquivo de propostas (agência e conta) NÃO são lidos nem gravados.

Variáveis de ambiente (GitHub: Settings > Secrets and variables > Actions):
  SUPABASE_URL, SUPABASE_SERVICE_KEY   (as mesmas da coleta do PCA)
Opcionais:
  TG_ANO_MIN      primeiro ano de proposta guardado (padrão 2018)
  TG_DRY_RUN=1    baixa e classifica, mas não grava no Supabase
  TG_PASTA        pasta para os arquivos baixados (padrão: pasta temporária)
  TG_BASE_URL     endereço dos arquivos (padrão: portal de dados abertos do Transferegov)
"""
from __future__ import annotations

import csv
import datetime as dt
import hashlib
import io
import logging
import os
import random
import re
import sys
import tempfile
import time
import zipfile
from collections import Counter

import requests

from pca_coleta import TZ, Supabase, norm, resumo_github

BASE_URL = os.environ.get("TG_BASE_URL") or "https://api-publica.transferegov.gestao.gov.br/downloads/dadosgov"
ARQ_ITENS = "siconv_plano_aplicacao_detalhado.zip"
ARQ_PROPOSTAS = "siconv_proposta.zip"
MIN_LINHAS_ITENS = 1_000_000      # o arquivo tem ~4,9 milhões; menos que isso = arquivo incompleto
MIN_LINHAS_PROPOSTAS = 500_000    # ~1,2 milhão
QUEDA_MAX = 0.30                  # 30% menos itens do portfólio que na última coleta = não desativa nada
VALOR_MIN_EQUIP = 5000

log = logging.getLogger("transferegov")
csv.field_size_limit(50_000_000)

# ---------------------------------------------------------------------------
# Classificação (regras calibradas em 22/12/2026 com os dados reais)
# ---------------------------------------------------------------------------
PRODUTOS: list[tuple[str, re.Pattern]] = [
    ("Mamógrafo", re.compile(r"mamograf")),
    ("Ressonância magnética", re.compile(r"resson")),
    ("Acelerador linear", re.compile(r"acelerador linear")),
    ("Tomógrafo", re.compile(r"tomograf")),
    ("Arco cirúrgico", re.compile(r"arco cirurg|arco em c\b|arco c\b|intensificador de imagem")),
    ("Raio X", re.compile(r"raios?[\s-]*x\b|radiolog|radiograf|fluorosc")),
]
EXCLUIR = re.compile(
    # odontológico, segurança e outros escopos
    r"odont|dentar|dental|periapical|panoram|intra ?-?oral|cefalometr|bagagem|esteira|inspecao|"
    r"seguranca|detector de metal|scanner corporal|body ?scan|explosiv|industrial|geofis|\bsolo\b|"
    r"concreto|madeira|arvore|levantamento|coerencia optica|\boct\b|"
    # acessórios, consumíveis e equipamentos que só citam o produto
    r"avental|aventais|protetor|colete|negatosc|filme|biombo|oculos|luva|ecran|chassi|cassete|"
    r"processadora|dosimetr|visor|vidro|placa de chumbo|saiote|bobina|mesa de exame|cadeira|"
    r"\bcarro\b|\bmaca\b|impressora|monitor|software|ventilador|oximetro|anestesia|no-?break|"
    r"densitometr|sensor|bomba|injetora|estabilizador|para resson|para mamograf|para tomograf|"
    # serviços
    r"manutenc|locacao|servico|curso|capacita")
VETERINARIO = re.compile(r"veterinar")


def classificar(descricao: str, extra: str = "") -> tuple[str, str] | None:
    """Devolve (produto, segmento) para itens do portfólio, ou None."""
    d = norm(descricao)
    if EXCLUIR.search(d):
        return None
    for nome, rx in PRODUTOS:
        if rx.search(d):
            segmento = "Veterinário" if VETERINARIO.search(d + " " + norm(extra)) else "Médico"
            return nome, segmento
    return None


def numero(txt: str) -> float | None:
    """'1849947,15' -> 1849947.15 (o arquivo usa vírgula decimal e não tem separador de milhar)."""
    t = (txt or "").strip()
    if not t:
        return None
    try:
        return float(t.replace(".", "").replace(",", ".")) if "," in t else float(t)
    except ValueError:
        return None


def data_iso(txt: str) -> str | None:
    m = re.match(r"(\d{2})/(\d{2})/(\d{4})", (txt or "").strip())
    return f"{m[3]}-{m[2]}-{m[1]}" if m else None


def tipo_entidade(natureza_juridica: str) -> str:
    n = norm(natureza_juridica)
    if "sociedade civil" in n or "sem fins" in n:
        return "Filantrópica / sem fins lucrativos"
    if "estadual" in n or "distrito federal" in n:
        return "Estado ou DF"
    if "municipal" in n:
        return "Município"
    if "consorcio" in n:
        return "Consórcio público"
    return "Outro"


def situacao_grupo(sit: str) -> str:
    s = norm(sit)
    if re.search(r"rejeitad|cancelad|anulad|desist|exclu|impediment|arquivad", s):
        return "Rejeitada ou cancelada"
    if s.startswith("proposta/plano de trabalho aprovado"):
        return "Aprovada"
    return "Em análise"


# ---------------------------------------------------------------------------
# Download e leitura dos arquivos
# ---------------------------------------------------------------------------
def baixar(nome: str, pasta: str, tentativas: int = 6) -> str:
    destino = os.path.join(pasta, nome)
    url = f"{BASE_URL}/{nome}"
    cab = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
           "Accept": "*/*", "Accept-Language": "pt-BR,pt;q=0.9"}
    for t in range(1, tentativas + 1):
        try:
            with requests.get(url, headers=cab, stream=True, timeout=(30, 300)) as r:
                r.raise_for_status()
                total = int(r.headers.get("Content-Length") or 0)
                n = 0
                with open(destino, "wb") as f:
                    for bloco in r.iter_content(chunk_size=4 * 1024 * 1024):
                        f.write(bloco)
                        n += len(bloco)
            if total and n != total:
                raise IOError(f"download incompleto ({n} de {total} bytes)")
            with zipfile.ZipFile(destino) as z:   # confere se o zip abre
                z.namelist()
            log.info("Baixado %s (%.0f MB)", nome, n / 1e6)
            return destino
        except Exception as e:
            espera = min(120, 10 * 2 ** (t - 1)) + random.uniform(0, 5)
            log.warning("Falha ao baixar %s (tentativa %d/%d): %s", nome, t, tentativas, e)
            if t == tentativas:
                raise RuntimeError(f"não foi possível baixar {nome}: {e}") from e
            time.sleep(espera)
    raise AssertionError


def linhas_csv(caminho_zip: str):
    """Lê o (único) CSV do zip, linha a linha. Devolve (cabeçalho, iterador de linhas)."""
    z = zipfile.ZipFile(caminho_zip)
    nome = next(n for n in z.namelist() if n.lower().endswith(".csv"))
    texto = io.TextIOWrapper(z.open(nome), encoding="utf-8-sig", errors="replace", newline="")
    leitor = csv.reader(texto, delimiter=";")
    cab = [c.strip().upper() for c in next(leitor)]
    return cab, leitor


def ler_itens(caminho: str) -> tuple[int, dict[str, list[dict]]]:
    """Devolve (linhas lidas, {id_proposta: [itens do portfólio]})."""
    cab, leitor = linhas_csv(caminho)
    ix = {c: i for i, c in enumerate(cab)}
    need = ["ID_PROPOSTA", "DESCRICAO_ITEM", "TIPO_DESPESA_ITEM", "SIT_ITEM", "QTD_ITEM",
            "VALOR_UNITARIO_ITEM", "VALOR_TOTAL_ITEM", "ID_ITEM_PAD"]
    falta = [c for c in need if c not in ix]
    if falta:
        raise RuntimeError(f"colunas ausentes no plano de aplicação: {falta}")
    lidos, achados = 0, {}
    for row in leitor:
        lidos += 1
        if len(row) < len(cab):
            continue
        if row[ix["TIPO_DESPESA_ITEM"]].strip().upper() != "BEM":
            continue
        desc = row[ix["DESCRICAO_ITEM"]].strip()
        c = classificar(desc)
        if not c:
            continue
        vu = numero(row[ix["VALOR_UNITARIO_ITEM"]])
        if vu is not None and vu < VALOR_MIN_EQUIP:
            continue
        idp = row[ix["ID_PROPOSTA"]].strip()
        id_item = row[ix["ID_ITEM_PAD"]].strip() or hashlib.md5(
            (desc + "|" + row[ix["VALOR_TOTAL_ITEM"]]).encode()).hexdigest()[:12]
        achados.setdefault(idp, []).append({
            "id": f"{idp}-{id_item}",
            "id_proposta": int(idp),
            "produto": c[0], "segmento": c[1],
            "descricao": desc[:1000],
            "quantidade": numero(row[ix["QTD_ITEM"]]),
            "valor_unitario": vu,
            "valor_total": numero(row[ix["VALOR_TOTAL_ITEM"]]),
            "situacao_item": row[ix["SIT_ITEM"]].strip() or None,
        })
        if lidos % 1_000_000 == 0:
            log.info("%d linhas do plano de aplicação lidas", lidos)
    return lidos, achados


def ler_propostas(caminho: str, ids: set[str]) -> tuple[int, dict[str, dict]]:
    cab, leitor = linhas_csv(caminho)
    ix = {c: i for i, c in enumerate(cab)}
    pega = lambda row, c: (row[ix[c]].strip() if c in ix and ix[c] < len(row) else "")
    if "ID_PROPOSTA" not in ix:
        raise RuntimeError("coluna ID_PROPOSTA ausente no arquivo de propostas")
    lidos, props = 0, {}
    for row in leitor:
        lidos += 1
        idp = row[ix["ID_PROPOSTA"]].strip() if row else ""
        if idp not in ids:
            continue
        nj = pega(row, "NATUREZA_JURIDICA")
        sit = pega(row, "SIT_PROPOSTA")
        ano = pega(row, "ANO_PROP")
        props[idp] = {   # campos bancários (agência/conta) não são lidos de propósito
            "nr_proposta": pega(row, "NR_PROPOSTA") or None,
            "ano": int(ano) if ano.isdigit() else None,
            "data_proposta": data_iso(pega(row, "DIA_PROPOSTA")),
            "proponente": pega(row, "NM_PROPONENTE") or None,
            "cnpj": re.sub(r"\D", "", pega(row, "IDENTIF_PROPONENTE")) or None,
            "natureza_juridica": nj or None,
            "tipo_entidade": tipo_entidade(nj),
            "uf": pega(row, "UF_PROPONENTE") or None,
            "municipio": pega(row, "MUNIC_PROPONENTE") or None,
            "orgao_superior": pega(row, "DESC_ORGAO_SUP") or None,
            "orgao": pega(row, "DESC_ORGAO") or None,
            "modalidade": pega(row, "MODALIDADE") or None,
            "situacao": sit or None,
            "situacao_grupo": situacao_grupo(sit),
            "objeto": pega(row, "OBJETO_PROPOSTA")[:500] or None,
            "valor_global": numero(pega(row, "VL_GLOBAL_PROP")),
            "valor_repasse": numero(pega(row, "VL_REPASSE_PROP")),
            "inicio_vigencia": data_iso(pega(row, "DIA_INIC_VIGENCIA_PROPOSTA")),
            "fim_vigencia": data_iso(pega(row, "DIA_FIM_VIGENCIA_PROPOSTA")),
        }
    return lidos, props


# ---------------------------------------------------------------------------
# Supabase
# ---------------------------------------------------------------------------
class SupabaseTG(Supabase):
    def ultima_coleta_tg_ok(self) -> dict | None:
        r = self._ok(self.s.get(f"{self.url}/coletas", timeout=60, params={
            "select": "*", "fonte": "eq.transferegov", "status": "eq.sucesso",
            "order": "iniciada_em.desc", "limit": 1}))
        j = r.json()
        return j[0] if j else None

    def ids_existentes(self, ids: list[str]) -> set[str]:
        achados: set[str] = set()
        for i in range(0, len(ids), 150):
            parte = ",".join('"' + x.replace('"', '') + '"' for x in ids[i:i + 150])
            r = self._ok(self.s.get(f"{self.url}/tg_itens", timeout=60,
                                    params={"select": "id", "id": f"in.({parte})"}))
            achados.update(x["id"] for x in r.json())
        return achados


# ---------------------------------------------------------------------------
def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    hoje = dt.datetime.now(TZ).date()
    ano_min = int(os.environ.get("TG_ANO_MIN") or 2018)
    dry = os.environ.get("TG_DRY_RUN") == "1"

    sb = None
    if not dry:
        url, chave = os.environ.get("SUPABASE_URL", ""), os.environ.get("SUPABASE_SERVICE_KEY", "")
        if not url.startswith("https://") or not chave:
            log.error("Defina SUPABASE_URL e SUPABASE_SERVICE_KEY (ou TG_DRY_RUN=1).")
            return 2
        sb = SupabaseTG(url, chave)
    execucao = sb.inserir("coletas", {"status": "executando", "fonte": "transferegov"}) if sb else {"id": None}
    inicio = time.time()

    try:
        pasta = os.environ.get("TG_PASTA") or tempfile.mkdtemp(prefix="tg_")
        os.makedirs(pasta, exist_ok=True)
        cam_itens = baixar(ARQ_ITENS, pasta)
        lidos_itens, por_proposta = ler_itens(cam_itens)
        os.remove(cam_itens)
        log.info("Plano de aplicação: %d linhas, %d propostas com itens do portfólio",
                 lidos_itens, len(por_proposta))
        cam_prop = baixar(ARQ_PROPOSTAS, pasta)
        lidos_prop, props = ler_propostas(cam_prop, set(por_proposta))
        os.remove(cam_prop)

        itens, sem_proposta = [], 0
        for idp, lista in por_proposta.items():
            p = props.get(idp)
            if not p:
                sem_proposta += len(lista)
                continue
            if p["ano"] is not None and p["ano"] < ano_min:
                continue
            for it in lista:
                itens.append({**it, **p})
        itens = list({i["id"]: i for i in itens}.values())

        anterior = sb.ultima_coleta_tg_ok() if sb else None
        carga_inicial = sb is not None and anterior is None
        arquivos_ok = lidos_itens >= MIN_LINHAS_ITENS and lidos_prop >= MIN_LINHAS_PROPOSTAS
        queda = bool(anterior and anterior.get("itens_portfolio")
                     and len(itens) < (1 - QUEDA_MAX) * anterior["itens_portfolio"])
        completa = arquivos_ok and not queda
        log.info("Itens do portfólio: %d em %d propostas | sem proposta: %d | completa: %s | carga inicial: %s",
                 len(itens), len({i['id_proposta'] for i in itens}), sem_proposta, completa, carga_inicial)
        cont = Counter(i["produto"] for i in itens)
        log.info("Por produto: %s", dict(cont))

        for i in itens:
            i["visto_em"] = i["coletado_em"] = hoje.isoformat()
            i["ativo"] = True
            i["saiu_em"] = None
            # carga inicial: o histórico entra com a data da proposta, para não virar "novo"
            i["primeira_vez"] = (i.get("data_proposta") or hoje.isoformat()) if carga_inicial else hoje.isoformat()

        novos = desativados = 0
        if sb:
            existentes = sb.ids_existentes([i["id"] for i in itens])
            novos = 0 if carga_inicial else sum(1 for i in itens if i["id"] not in existentes)
            sb.upsert("tg_itens", itens)
            if completa and not carga_inicial:
                desativados = sb.atualizar("tg_itens",
                                           {"ativo": "eq.true", "visto_em": f"lt.{hoje.isoformat()}", "select": "id"},
                                           {"ativo": False, "saiu_em": hoje.isoformat()})
            if not arquivos_ok:
                msg = f"arquivos menores que o esperado ({lidos_itens} itens, {lidos_prop} propostas)"
            elif queda:
                msg = f"queda de itens: {len(itens)} contra {anterior['itens_portfolio']} na última coleta"
            else:
                msg = "carga inicial" if carga_inicial else ""
            sb.atualizar("coletas", {"id": f"eq.{execucao['id']}"}, {
                "status": "sucesso" if completa else "parcial",
                "terminada_em": dt.datetime.now(dt.timezone.utc).isoformat(),
                "propostas": len({i["id_proposta"] for i in itens}),
                "itens_lidos": lidos_itens, "itens_portfolio": len(itens),
                "novos": novos, "saiu_do_plano": desativados, "falhas": 0, "mensagem": msg})

        resumo_github(
            f"## Coleta Transferegov — {hoje:%d/%m/%Y}\n\n"
            f"| Indicador | Valor |\n|---|---|\n"
            f"| Linhas do plano de aplicação | {lidos_itens:,} |\n| Propostas no arquivo | {lidos_prop:,} |\n"
            f"| Itens do portfólio (desde {ano_min}) | {len(itens)} |\n"
            f"| Propostas com itens do portfólio | {len({i['id_proposta'] for i in itens})} |\n"
            f"| Novos | {novos}{' (carga inicial)' if carga_inicial else ''} |\n"
            f"| Saíram | {desativados} |\n| Coleta completa | {'sim' if completa else 'não (nada foi desativado)'} |\n"
            f"| Duração | {(time.time() - inicio) / 60:.0f} min |\n".replace(",", "."))
        return 0 if completa else 1

    except Exception as e:
        log.exception("Coleta Transferegov interrompida")
        if sb and execucao.get("id"):
            try:
                sb.atualizar("coletas", {"id": f"eq.{execucao['id']}"}, {
                    "status": "erro", "terminada_em": dt.datetime.now(dt.timezone.utc).isoformat(),
                    "mensagem": str(e)[:500]})
            except Exception:
                pass
        resumo_github(f"## Coleta Transferegov — erro\n\n{str(e)[:500]}")
        return 1


if __name__ == "__main__":
    sys.exit(main())

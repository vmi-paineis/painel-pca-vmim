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
3b. Descobre a etapa real de CADA ITEM cruzando com os arquivos de convênios, compras
   (cotações/licitações), itens das compras e contratos: em análise, aguardando
   convênio, convênio assinado e item ainda não cotado, cotação em andamento, cotação
   sem vencedor, comprado (com fornecedor e preço), encerrado, aprovada com recurso
   não liberado, rejeitada ou cancelada. Guarda o prazo do convênio e o valor liberado.
3c. Liga propostas rejeitadas ou sem recurso ao reenvio da mesma entidade para o
   mesmo produto, e descarta itens de projetos de outros setores (ex.: tomógrafo de
   árvores em projeto florestal).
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
ARQ_CONVENIOS = "siconv_convenio.zip"        # ~19 MB
ARQ_COMPRAS = "siconv_licitacao.zip"          # ~28 MB (cotações e licitações)
ARQ_CONTRATOS = "siconv_contrato.zip"         # ~77 MB
ARQ_ITENS_COMPRA = "siconv_itens_licitacao.zip"  # ~238 MB (itens de cada compra, com vencedor e preço)
PARADA_ANOS = 2      # sem prazo informado: proposta sem convênio há mais de 2 anos = parada
REENVIO_MESES = 18   # reenvio = mesma entidade, mesmo produto, proposta posterior em até 18 meses

ETAPAS = {
    1: "Proposta em análise",
    2: "Aprovada, aguardando convênio",
    3: "Convênio assinado, item ainda não cotado",
    4: "Cotação em andamento",
    5: "Cotação sem vencedor (item segue aberto)",
    6: "Comprado",
    7: "Encerrado",
    8: "Aprovada, recurso não liberado",
    9: "Rejeitada ou cancelada",
}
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
    r"concreto|madeira|arvore|levantamento|coerencia optica|\boct\b|impulso|"
    # acessórios, consumíveis e equipamentos que só citam o produto
    r"avental|aventais|protetor|colete|negatosc|filme|biombo|oculos|luva|ecran|chassi|cassete|"
    r"processadora|dosimetr|visor|vidro|placa de chumbo|saiote|bobina|mesa de exame|cadeira|"
    r"\bcarro\b|\bmaca\b|impressora|monitor|software|ventilador|oximetro|anestesia|no-?break|"
    r"densitometr|sensor|bomba|injetora|estabilizador|para resson|para mamograf|para tomograf|"
    # serviços
    r"manutenc|locacao|servico|curso|capacita")
VETERINARIO = re.compile(r"veterinar")
# Projetos de outros setores: se algum item ou o objeto da proposta tiver estes termos,
# os "tomógrafos"/"raios X" dela não são equipamento médico (salvo uso veterinário).
CONTEXTO_FORA = re.compile(r"[aá]rvore|florest|viveiro|mudas|destoca|tocos|arboriza|plantio|lavoura|"
                           r"silvicult|geof[ií]sic|minera[cç][aã]o|sondagem", re.I)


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


def ler_itens(caminho: str) -> tuple[int, dict[str, list[dict]], set[str]]:
    """Devolve (linhas lidas, {id_proposta: [itens do portfólio]}, propostas de outros setores)."""
    cab, leitor = linhas_csv(caminho)
    ix = {c: i for i, c in enumerate(cab)}
    need = ["ID_PROPOSTA", "DESCRICAO_ITEM", "TIPO_DESPESA_ITEM", "SIT_ITEM", "QTD_ITEM",
            "VALOR_UNITARIO_ITEM", "VALOR_TOTAL_ITEM", "ID_ITEM_PAD"]
    falta = [c for c in need if c not in ix]
    if falta:
        raise RuntimeError(f"colunas ausentes no plano de aplicação: {falta}")
    lidos, achados, fora = 0, {}, set()
    for row in leitor:
        lidos += 1
        if len(row) < len(cab):
            continue
        desc = row[ix["DESCRICAO_ITEM"]].strip()
        if CONTEXTO_FORA.search(desc):
            fora.add(row[ix["ID_PROPOSTA"]].strip())
        if row[ix["TIPO_DESPESA_ITEM"]].strip().upper() != "BEM":
            continue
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
    return lidos, achados, fora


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


def filtrar(caminho: str, coluna: str, chaves: set[str], campos: list[str]) -> list[dict]:
    """Linhas do CSV cujo `coluna` está em `chaves`, só com os `campos` pedidos."""
    cab, leitor = linhas_csv(caminho)
    ix = {c: i for i, c in enumerate(cab)}
    if coluna not in ix:
        raise RuntimeError(f"coluna {coluna} ausente em {os.path.basename(caminho)}")
    k = ix[coluna]
    out = []
    for row in leitor:
        if len(row) > k and row[k].strip() in chaves:
            out.append({c: (row[ix[c]].strip() if c in ix and ix[c] < len(row) else "") for c in campos + [coluna]})
    return out


def _parada(p: dict, fim: str | None, hoje: dt.date) -> bool:
    """Sem convênio assinado: parada se o prazo venceu; sem prazo, se passou de 2 anos."""
    if fim:
        return fim < hoje.isoformat()
    lim = (hoje - dt.timedelta(days=365 * PARADA_ANOS)).isoformat()
    return bool(p.get("data_proposta")) and p["data_proposta"] < lim


def dados_convenio(conv: dict | None) -> dict:
    info = {"nr_convenio": None, "situacao_convenio": None, "data_assinatura": None,
            "fim_vigencia_convenio": None, "qtd_prorrogacoes": None, "valor_convenio": None,
            "valor_desembolsado": None}
    if conv:
        info.update({
            "nr_convenio": conv["NR_CONVENIO"] or None,
            "situacao_convenio": conv["SIT_CONVENIO"] or None,
            "data_assinatura": data_iso(conv["DIA_ASSIN_CONV"]),
            "fim_vigencia_convenio": data_iso(conv["DIA_FIM_VIGENC_CONV"]),
            "qtd_prorrogacoes": int(conv["QTD_PRORROGA"]) if conv["QTD_PRORROGA"].isdigit() else None,
            "valor_convenio": numero(conv["VL_GLOBAL_CONV"]),
            "valor_desembolsado": numero(conv["VL_DESEMBOLSADO_CONV"]),
        })
    return info


def resumo_compras(compras: list[dict]) -> dict:
    out = {"compras_qtd": len(compras), "compras_resumo": None, "valor_compras": None, "ultima_compra": None}
    if not compras:
        return out
    partes = []
    for c in sorted(compras, key=lambda c: data_iso(c["DATA_HOMOLOGACAO_LICITACAO"]) or "9999"):
        tipo = c["TP_PROCESSO_COMPRA"] or c["MODALIDADE_LICITACAO"] or "Compra"
        st = "concluída" if c["STATUS_LICITACAO"].upper() == "CONCLUIDO" else "em elaboração"
        h = data_iso(c["DATA_HOMOLOGACAO_LICITACAO"])
        partes.append(f"{tipo} {st}" + (f" em {h[8:10]}/{h[5:7]}/{h[:4]}" if h else ""))
    out["compras_resumo"] = "; ".join(partes)[:500]
    out["valor_compras"] = sum(numero(c["VALOR_LICITACAO"]) or 0 for c in compras
                               if c["STATUS_LICITACAO"].upper() == "CONCLUIDO") or None
    datas = [d for d in (data_iso(c["DATA_HOMOLOGACAO_LICITACAO"]) or data_iso(c["DATA_PUBLICACAO_LICITACAO"])
                         for c in compras) if d]
    out["ultima_compra"] = max(datas) if datas else None
    return out


def subtipo(descricao: str) -> str:
    d = norm(descricao)
    if re.search(r"movel|portatil|transportavel", d):
        return "movel"
    if re.search(r"\bfixo|telecomand|estativa|\bdr\b", d):
        return "fixo"
    return ""


def etapa_do_item(produto: str, p: dict, conv: dict | None, compras: list[dict],
                  itens_compra: list[dict], hoje: dt.date, tem_detalhe: bool = True, sub: str = "") -> dict:
    """Etapa do NOSSO item. `itens_compra` = itens das compras do convênio, já com
    'produto', 'concluida', 'fornecedor', 'preco', 'data'."""
    r = {"item_status": None, "item_fornecedor": None, "item_preco": None,
         "item_data_compra": None, "item_compra_desc": None}
    if p.get("situacao_grupo") == "Rejeitada ou cancelada":
        n = 9
    elif not conv:
        if _parada(p, p.get("fim_vigencia"), hoje):
            n = 8 if p.get("situacao_grupo") == "Aprovada" else 9
        else:
            n = 2 if p.get("situacao_grupo") == "Aprovada" else 1
    else:
        sc = norm(conv["SIT_CONVENIO"])
        fim = data_iso(conv["DIA_FIM_VIGENC_CONV"])
        meus = [i for i in itens_compra if i["produto"] == produto
                and (not sub or not i.get("sub") or i["sub"] == sub)]
        vencido = next((i for i in meus if i["concluida"] and i["fornecedor"] and (i["preco"] or 0) > 0), None)
        if vencido:
            r.update(item_fornecedor=vencido["fornecedor"], item_preco=vencido["preco"],
                     item_data_compra=vencido["data"], item_compra_desc=vencido["descricao"][:200])
        if re.search(r"anulad|cancelad|rescind|extint", sc):
            n = 9
        elif "plano de trabalho aprovado" in sc:      # convênio registrado, mas não assinado
            n = 8 if _parada(p, fim, hoje) else 2
        elif vencido:
            n = 6
        elif "prestacao de contas" in sc or (fim and fim < hoje.isoformat()):
            n = 7
        elif any(not i["concluida"] for i in meus):
            n = 4
        elif meus:
            n = 5
        elif not compras:
            n = 3
        elif not tem_detalhe:
            # compras sem detalhe de itens no arquivo: usa a situação das compras
            if any(c["STATUS_LICITACAO"].upper() != "CONCLUIDO" for c in compras):
                n = 4
            else:
                n = 5
                r["item_status"] = "Compra concluída sem detalhe dos itens — conferir no portal"
        else:
            n = 3                                      # há compras, mas nenhuma com o nosso produto
    r["item_status"] = r["item_status"] or {
        3: "Nosso item não aparece em nenhuma cotação", 4: "Item em cotação ainda não concluída",
        5: "Item cotado, sem fornecedor vencedor registrado", 6: "Comprado"}.get(n)
    r["etapa_ordem"], r["etapa"] = n, ETAPAS[n]
    return r


def enriquecer(props: dict[str, dict], pasta: str) -> dict[str, dict]:
    """{id_proposta: {'conv', 'compras', 'itens_compra', 'info'}}. Lança exceção se algum arquivo falhar."""
    ids = set(props)
    cam = baixar(ARQ_CONVENIOS, pasta)
    convs = filtrar(cam, "ID_PROPOSTA", ids, ["NR_CONVENIO", "DIA_ASSIN_CONV", "SIT_CONVENIO",
                    "DIA_FIM_VIGENC_CONV", "QTD_PRORROGA", "VL_GLOBAL_CONV", "VL_DESEMBOLSADO_CONV"])
    os.remove(cam)
    conv_por_prop = {c["ID_PROPOSTA"]: c for c in convs}
    nrs = {c["NR_CONVENIO"] for c in convs if c["NR_CONVENIO"]}
    cam = baixar(ARQ_COMPRAS, pasta)
    compras = filtrar(cam, "NR_CONVENIO", nrs, ["ID_LICITACAO", "TP_PROCESSO_COMPRA", "MODALIDADE_LICITACAO",
                      "STATUS_LICITACAO", "DATA_HOMOLOGACAO_LICITACAO", "DATA_PUBLICACAO_LICITACAO", "VALOR_LICITACAO"])
    os.remove(cam)
    compra_por_id = {c["ID_LICITACAO"]: c for c in compras}
    compras_por_conv: dict[str, list] = {}
    for c in compras:
        compras_por_conv.setdefault(c["NR_CONVENIO"], []).append(c)
    cam = baixar(ARQ_ITENS_COMPRA, pasta)
    itens = filtrar(cam, "ID_LICITACAO", set(compra_por_id), ["DESCRICAO_ITEM_LICITACAO", "QUANTIDADE_ITEM_LICITACAO",
                    "PRECO_UNITARIO_ITEM_LICITACAO", "NOME_FORNECEDOR_ITEM_LICITACAO", "VALOR_TOTAL_ITEM_LICITACAO"])
    os.remove(cam)
    itens_por_compra: dict[str, list] = {}
    for i in itens:
        c = classificar(i["DESCRICAO_ITEM_LICITACAO"])
        if not c:
            continue
        cp = compra_por_id[i["ID_LICITACAO"]]
        itens_por_compra.setdefault(i["ID_LICITACAO"], []).append({
            "produto": c[0], "descricao": i["DESCRICAO_ITEM_LICITACAO"], "sub": subtipo(i["DESCRICAO_ITEM_LICITACAO"]),
            "fornecedor": i["NOME_FORNECEDOR_ITEM_LICITACAO"] or None,
            "preco": numero(i["VALOR_TOTAL_ITEM_LICITACAO"]) or numero(i["PRECO_UNITARIO_ITEM_LICITACAO"]),
            "concluida": cp["STATUS_LICITACAO"].upper() == "CONCLUIDO",
            "data": data_iso(cp["DATA_HOMOLOGACAO_LICITACAO"])})
    com_itens = {i["ID_LICITACAO"] for i in itens}
    log.info("Convênios: %d | compras: %d | itens de compra: %d (%d do portfólio)",
             len(convs), len(compras), len(itens), sum(len(v) for v in itens_por_compra.values()))
    out = {}
    for idp in props:
        conv = conv_por_prop.get(idp)
        cps = compras_por_conv.get(conv["NR_CONVENIO"], []) if conv else []
        ic = [x for c in cps for x in itens_por_compra.get(c["ID_LICITACAO"], [])]
        # compras que têm itens no arquivo, mesmo que nenhum do portfólio
        tem_detalhe = any(c["ID_LICITACAO"] in com_itens for c in cps)
        out[idp] = {"conv": conv, "compras": cps, "itens_compra": ic if (ic or tem_detalhe) else [],
                    "tem_detalhe": tem_detalhe,
                    "info": {**dados_convenio(conv), **resumo_compras(cps)}}
    return out


def ligar_reenvios(itens: list[dict]) -> None:
    """Item rejeitado/sem recurso -> proposta posterior da mesma entidade com o mesmo produto."""
    por_chave: dict[tuple, list[dict]] = {}
    for i in itens:
        por_chave.setdefault((i.get("cnpj"), i["produto"]), []).append(i)
    for lista in por_chave.values():
        for i in lista:
            i.setdefault("reenviada_como", None)
            i.setdefault("reenvio_etapa", None)
            if i.get("etapa_ordem") not in (8, 9) or not i.get("data_proposta"):
                continue
            ini = dt.date.fromisoformat(i["data_proposta"])
            lim = (ini + dt.timedelta(days=30 * REENVIO_MESES)).isoformat()
            depois = sorted((j for j in lista if j["id_proposta"] != i["id_proposta"] and j.get("data_proposta")
                             and i["data_proposta"] < j["data_proposta"] <= lim), key=lambda j: j["data_proposta"])
            if depois:
                i["reenviada_como"] = depois[0]["nr_proposta"]
                i["reenvio_etapa"] = depois[0].get("etapa")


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
        lidos_itens, por_proposta, fora = ler_itens(cam_itens)
        os.remove(cam_itens)
        log.info("Plano de aplicação: %d linhas, %d propostas com itens do portfólio",
                 lidos_itens, len(por_proposta))
        cam_prop = baixar(ARQ_PROPOSTAS, pasta)
        lidos_prop, props = ler_propostas(cam_prop, set(por_proposta))
        os.remove(cam_prop)
        props = {k: v for k, v in props.items() if v["ano"] is None or v["ano"] >= ano_min}
        excluidas = [k for k, v in props.items() if (k in fora or CONTEXTO_FORA.search(v.get("objeto") or ""))
                     and not any(i["segmento"] == "Veterinário" for i in por_proposta.get(k, []))]
        for k in excluidas:
            props.pop(k)
        log.info("Propostas de outros setores descartadas: %d", len(excluidas))
        try:
            etapas = enriquecer(props, pasta)
            erro_etapas = ""
        except Exception as e:   # sem etapa nesta semana: grava o resto e mantém a etapa anterior
            log.warning("Não foi possível calcular as etapas: %s", e)
            etapas, erro_etapas = {}, f"etapas não atualizadas: {str(e)[:200]}"

        itens, sem_proposta = [], 0
        for idp, lista in por_proposta.items():
            p = props.get(idp)
            if not p:
                sem_proposta += len(lista)
                continue
            if p["ano"] is not None and p["ano"] < ano_min:
                continue
            e = etapas.get(idp)
            usados: set[int] = set()
            for it in lista:
                extra = {}
                if e is not None:
                    ic = [x for k, x in enumerate(e["itens_compra"]) if k not in usados]
                    extra = {**e["info"], **etapa_do_item(it["produto"], p, e["conv"], e["compras"], ic, hoje,
                                                               e["tem_detalhe"], subtipo(it["descricao"]))}
                    if extra.get("item_fornecedor"):      # o mesmo item da compra não serve para dois itens nossos
                        for k, x in enumerate(e["itens_compra"]):
                            if (k not in usados and x["produto"] == it["produto"] and x["fornecedor"] == extra["item_fornecedor"]
                                    and x["descricao"][:200] == extra.get("item_compra_desc")):
                                usados.add(k)
                                break
                itens.append({**it, **p, **extra})
        itens = list({i["id"]: i for i in itens}.values())
        if etapas:
            ligar_reenvios(itens)

        anterior = sb.ultima_coleta_tg_ok() if sb else None
        carga_inicial = sb is not None and anterior is None
        arquivos_ok = lidos_itens >= MIN_LINHAS_ITENS and lidos_prop >= MIN_LINHAS_PROPOSTAS
        queda = bool(anterior and anterior.get("itens_portfolio")
                     and len(itens) < (1 - QUEDA_MAX) * anterior["itens_portfolio"])
        completa = arquivos_ok and not queda and not erro_etapas
        log.info("Itens do portfólio: %d em %d propostas | sem proposta: %d | completa: %s | carga inicial: %s",
                 len(itens), len({i['id_proposta'] for i in itens}), sem_proposta, completa, carga_inicial)
        cont = Counter(i["produto"] for i in itens)
        log.info("Por produto: %s", dict(cont))
        por_etapa = Counter(i.get("etapa_ordem") for i in itens)
        log.info("Itens por etapa: %s", dict(sorted((k or 0, v) for k, v in por_etapa.items())))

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
            if arquivos_ok and not queda and not carga_inicial:
                desativados = sb.atualizar("tg_itens",
                                           {"ativo": "eq.true", "visto_em": f"lt.{hoje.isoformat()}", "select": "id"},
                                           {"ativo": False, "saiu_em": hoje.isoformat()})
            if not arquivos_ok:
                msg = f"arquivos menores que o esperado ({lidos_itens} itens, {lidos_prop} propostas)"
            elif queda:
                msg = f"queda de itens: {len(itens)} contra {anterior['itens_portfolio']} na última coleta"
            elif erro_etapas:
                msg = erro_etapas
            else:
                msg = "carga inicial" if carga_inicial else ""
            sb.atualizar("coletas", {"id": f"eq.{execucao['id']}"}, {
                "status": "sucesso" if completa else "parcial",
                "terminada_em": dt.datetime.now(dt.timezone.utc).isoformat(),
                "propostas": len({i["id_proposta"] for i in itens}),
                "itens_lidos": lidos_itens, "itens_portfolio": len(itens),
                "novos": novos, "saiu_do_plano": desativados, "falhas": 0, "mensagem": msg})

        txt = (
            f"## Coleta Transferegov — {hoje:%d/%m/%Y}\n\n"
            f"| Indicador | Valor |\n|---|---|\n"
            f"| Linhas do plano de aplicação | {lidos_itens:_} |\n| Propostas no arquivo | {lidos_prop:_} |\n"
            f"| Itens do portfólio (desde {ano_min}) | {len(itens)} |\n"
            f"| Propostas com itens do portfólio | {len({i['id_proposta'] for i in itens})} |\n"
            f"| Novos | {novos}{' (carga inicial)' if carga_inicial else ''} |\n"
            + "".join(f"| Etapa {n}: {ETAPAS[n]} | {por_etapa.get(n, 0)} itens |\n" for n in ETAPAS)
            + f"| Reenvios identificados | {sum(1 for i in itens if i.get('reenviada_como'))} itens |\n"
            + f"| Propostas de outros setores descartadas | {len(excluidas)} |\n"
            + f"| Saíram | {desativados} |\n| Coleta completa | {'sim' if completa else 'não (nada foi desativado)'} |\n"
            f"| Duração | {(time.time() - inicio) / 60:.0f} min |\n")
        resumo_github(txt.replace("_", "."))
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

# -*- coding: utf-8 -*-
"""
AVISO DE PROVENIÊNCIA — Gerado no ambiente da Prime Holding.
Modelo: Claude Opus 5.5 (claude-opus-5-5)
Solicitante: não informado

Alerta semanal no Microsoft Teams e por e-mail — Painel PCA VMI Médica
----------------------------------------------------------
Roda logo depois da coleta (mesmo workflow). Lê no Supabase o que mudou na última
coleta e publica um cartão no canal do Teams:
  - resumo: novos, alterados e que saíram do plano (quantidade e valor);
  - URGENTES: itens novos com valor total >= ALERTA_VALOR_URGENTE (padrão R$ 1 milhão);
  - novos por estado e lista dos principais alterados / que saíram;
  - botões que abrem o painel já filtrado.
Se a coleta falhou, NÃO envia nada à equipe: a etapa termina com erro e o GitHub
avisa só o responsável pelo repositório.
Inclui também a seção do Transferegov (propostas de convênio de entidades
filantrópicas, estados e municípios), se a coleta do Transferegov da mesma execução
terminou; se ela falhou, a seção é omitida sem aviso à equipe.
O mesmo pedido leva "assunto" e "html" (versão e-mail do cartão), usados pelo passo
"Enviar um email (V2)" do fluxo do Power Automate.

Variáveis de ambiente (GitHub > Settings > Secrets and variables > Actions):
  SUPABASE_URL, SUPABASE_SERVICE_KEY   (as mesmas da coleta)
  TEAMS_WEBHOOK_URL                    endereço do fluxo "Post to a channel when a webhook
                                       request is received" (pode ter mais de um, separados
                                       por vírgula, para enviar a vários canais)
Opcionais:
  PAINEL_URL               padrão https://vmi-paineis.github.io/painel-pca-vmim/
  ALERTA_VALOR_URGENTE     padrão 1000000
  COLETA_RESULTADO         preenchido pelo workflow (success / failure / skipped)
"""
from __future__ import annotations

import datetime as dt
import html as html_lib
import os
import re
import sys
from collections import defaultdict

import requests

PAINEL = os.environ.get("PAINEL_URL") or "https://vmi-paineis.github.io/painel-pca-vmim/"
URGENTE = float(os.environ.get("ALERTA_VALOR_URGENTE") or 1_000_000)
CAMPOS = "id,ano,produto,natureza,segmento,orgao,uf,municipio,descricao,quantidade,valor_total,data_desejada,link"
CAMPOS_TG = ("id,ano,nr_proposta,produto,segmento,proponente,tipo_entidade,uf,municipio,descricao,"
             "quantidade,valor_total,situacao,situacao_grupo,situacao_anterior,orgao_superior,"
             "etapa,etapa_ordem,etapa_anterior,fim_vigencia_convenio,fornecedores")
PRAZO_DIAS = int(os.environ.get("ALERTA_PRAZO_DIAS") or 120)   # convênios que vencem em até N dias
MAX_LINHAS = 12  # por seção, para o cartão não ficar enorme


def brl(v: float) -> str:
    v = float(v or 0)
    if abs(v) >= 1e9:
        t = f"{v / 1e9:,.1f} bi"
    elif abs(v) >= 1e6:
        t = f"{v / 1e6:,.1f} mi"
    elif abs(v) >= 1e3:
        t = f"{v / 1e3:,.0f} mil"
    else:
        t = f"{v:,.0f}"
    return "R$ " + t.replace(",", "X").replace(".", ",").replace("X", ".")


def data_br(iso: str | None) -> str:
    if not iso:
        return "—"
    a, m, d = iso[:10].split("-")
    return f"{d}/{m}/{a}"


class Supa:
    def __init__(self, url: str, chave: str) -> None:
        self.url = url.rstrip("/") + "/rest/v1"
        self.h = {"apikey": chave}
        if chave.startswith("eyJ"):
            self.h["Authorization"] = f"Bearer {chave}"

    def get(self, tabela: str, params: dict) -> list[dict]:
        out, inicio = [], 0
        while True:
            r = requests.get(f"{self.url}/{tabela}", params=params, timeout=60,
                             headers={**self.h, "Range": f"{inicio}-{inicio + 999}"})
            if not r.ok:
                raise RuntimeError(f"Supabase HTTP {r.status_code}: {r.text[:200]}")
            lote = r.json()
            out.extend(lote)
            if len(lote) < 1000:
                return out
            inicio += 1000


# ---------------------------------------------------------------------------
# Montagem do cartão (Adaptive Card 1.4)
# ---------------------------------------------------------------------------
def texto(t: str, **kw) -> dict:
    return {"type": "TextBlock", "text": t, "wrap": True, **kw}


def linha_item(r: dict) -> str:
    local = r.get("uf") or "—"
    if r.get("municipio"):
        local = f"{r['municipio']}/{local}"
    desc = (r.get("descricao") or "").strip()
    if len(desc) > 90:
        desc = desc[:89] + "…"
    vet = " (veterinário)" if r.get("segmento") == "Veterinário" else ""
    return (f"**{brl(r.get('valor_total'))}** · {r.get('produto')}{vet} · {r.get('orgao')} ({local})"
            f"  \n{desc} · PCA {r.get('ano')} · compra prevista {data_br(r.get('data_desejada'))}")


def secao(titulo: str, rows: list[dict], cor: str = "Default") -> list[dict]:
    if not rows:
        return []
    rows = sorted(rows, key=lambda r: float(r.get("valor_total") or 0), reverse=True)
    blocos = [texto(f"{titulo} ({len(rows)})", weight="Bolder", size="Medium", color=cor, spacing="Large",
                    separator=True)]
    for r in rows[:MAX_LINHAS]:
        blocos.append(texto("• " + linha_item(r), spacing="Small"))
    if len(rows) > MAX_LINHAS:
        blocos.append(texto(f"… e mais {len(rows) - MAX_LINHAS} no painel.", isSubtle=True, spacing="Small"))
    return blocos


def por_uf(rows: list[dict]) -> list[dict]:
    if not rows:
        return []
    soma = defaultdict(lambda: [0, 0.0])
    for r in rows:
        k = r.get("uf") or "—"
        soma[k][0] += 1
        soma[k][1] += float(r.get("valor_total") or 0)
    ordem = sorted(soma.items(), key=lambda kv: kv[1][1], reverse=True)
    fatos = [{"title": uf, "value": f"{n} {'item' if n == 1 else 'itens'} · {brl(v)}"} for uf, (n, v) in ordem[:15]]
    blocos = [texto("Novos por estado", weight="Bolder", size="Medium", spacing="Large", separator=True),
              {"type": "FactSet", "facts": fatos}]
    if len(ordem) > 15:
        blocos.append(texto(f"… e mais {len(ordem) - 15} estados.", isSubtle=True, spacing="Small"))
    return blocos


def _sit_curta(s: str | None) -> str:
    s = (s or "").replace("Proposta/Plano de Trabalho ", "").replace("Proposta Aprovada e Plano de Trabalho ", "Aprovada, plano ")
    return s or "—"


def linha_tg(r: dict, modo: str = "") -> str:
    local = r.get("uf") or "—"
    if r.get("municipio"):
        local = f"{str(r['municipio']).title()}/{local}"
    desc = (r.get("descricao") or "").strip()
    if len(desc) > 80:
        desc = desc[:79] + "…"
    vet = " (veterinário)" if r.get("segmento") == "Veterinário" else ""
    if modo == "etapa":
        sit = f"{r.get('etapa_anterior')} → **{r.get('etapa')}**"
    else:
        sit = r.get("etapa") or _sit_curta(r.get("situacao"))
    if r.get("fim_vigencia_convenio") and (r.get("etapa_ordem") or 9) <= 5:
        sit += f" · prazo do convênio {data_br(r['fim_vigencia_convenio'])}"
    if modo == "etapa" and r.get("fornecedores"):
        sit += f" · fornecedor: {r['fornecedores']}"
    return (f"**{brl(r.get('valor_total'))}** · {r.get('produto')}{vet} · {r.get('proponente')} ({local})"
            f"  \n{desc} · proposta {r.get('nr_proposta') or '—'} · {sit}")


def secao_tg_lista(titulo: str, rows: list[dict], modo: str = "", ordem=None) -> list[dict]:
    if not rows:
        return []
    rows = sorted(rows, key=ordem or (lambda r: -float(r.get("valor_total") or 0)))
    blocos = [texto(f"{titulo} ({len(rows)})", weight="Bolder", size="Medium", spacing="Medium")]
    for r in rows[:MAX_LINHAS]:
        blocos.append(texto("• " + linha_tg(r, modo), spacing="Small"))
    if len(rows) > MAX_LINHAS:
        blocos.append(texto(f"… e mais {len(rows) - MAX_LINHAS} no painel.", isSubtle=True, spacing="Small"))
    return blocos


def montar_tg(sb: "Supa") -> tuple[list[dict], list[dict]]:
    """Blocos e botões da seção Transferegov. Vazio se a coleta do Transferegov não terminou."""
    try:
        ult = (sb.get("coletas", {"select": "*", "fonte": "eq.transferegov",
                                   "order": "iniciada_em.desc", "limit": 1}) or [None])[0]
    except Exception as e:
        print(f"Transferegov: não foi possível ler a coleta ({e}). Seção omitida.")
        return [], []
    if not ult or ult.get("status") not in ("sucesso", "parcial"):
        print(f"Transferegov: última coleta {(ult or {}).get('status', 'inexistente')}. Seção omitida.")
        return [], []
    inicio = dt.datetime.fromisoformat(ult["iniciada_em"].replace("Z", "+00:00"))
    if dt.datetime.now(dt.timezone.utc) - inicio > dt.timedelta(hours=12):
        print("Transferegov: última coleta tem mais de 12 h. Seção omitida.")
        return [], []
    acoes = [{"type": "Action.OpenUrl", "title": "Ver Transferegov",
              "url": PAINEL + "transferegov.html#novidade=novos&etapa=todas"}]
    cab = [texto("Transferegov — propostas de convênio (filantrópicas, estados e municípios)",
                 weight="Bolder", size="Medium", spacing="ExtraLarge", separator=True)]
    if (ult.get("mensagem") or "") == "carga inicial":
        n = ult.get("itens_portfolio") or 0
        return cab + [texto(f"Primeira carga concluída: {n} itens do portfólio em {ult.get('propostas') or 0} "
                            "propostas. As novidades do Transferegov passam a aparecer aqui a partir da próxima coleta.")], acoes
    dia = sb.get("tg_itens", {"select": "visto_em", "order": "visto_em.desc.nullslast", "limit": 1})
    d = dia[0]["visto_em"] if dia else None
    if not d:
        return [], []
    novos = sb.get("tg_itens", {"select": CAMPOS_TG, "primeira_vez": f"eq.{d}", "ativo": "is.true"})
    mudou = sb.get("tg_itens", {"select": CAMPOS_TG, "alterado_em": f"eq.{d}",
                                "primeira_vez": f"neq.{d}", "ativo": "is.true"})
    aberta = lambda r: r.get("etapa_ordem") is None or r["etapa_ordem"] <= 5
    sit = [r for r in mudou if r.get("etapa_anterior") and r.get("etapa_anterior") != r.get("etapa")]
    outros = [r for r in mudou if r not in sit and aberta(r)]
    novos = [r for r in novos if aberta(r)]
    limite = (dt.date.fromisoformat(d) + dt.timedelta(days=PRAZO_DIAS)).isoformat()
    prazo = sb.get("tg_itens", {"select": CAMPOS_TG, "ativo": "is.true", "etapa_ordem": "in.(3,4,5)",
                                "fim_vigencia_convenio": f"gte.{d}", "and": f"(fim_vigencia_convenio.lte.{limite})"})
    soma = lambda rows: sum(float(r.get("valor_total") or 0) for r in rows)
    qtd = lambda rows: f"{len(rows)} {'item' if len(rows) == 1 else 'itens'}"
    print(f"Transferegov {d}: {len(novos)} novos, {len(sit)} mudaram de etapa, {len(outros)} outros alterados, "
          f"{len(prazo)} com prazo em até {PRAZO_DIAS} dias.")
    corpo = cab + [{"type": "FactSet", "facts": [
        {"title": "Novos", "value": f"{qtd(novos)} · {brl(soma(novos))}"},
        {"title": "Mudaram de etapa", "value": f"{qtd(sit)} · {brl(soma(sit))}"},
        {"title": "Outros alterados", "value": f"{qtd(outros)} · {brl(soma(outros))}"},
        {"title": f"Prazo do convênio em até {PRAZO_DIAS} dias", "value": f"{qtd(prazo)} · {brl(soma(prazo))}"},
    ]}]
    if ult.get("status") == "parcial":
        corpo.append(texto(f"⚠️ Coleta parcial: {ult.get('mensagem') or ''}.", color="Warning"))
    if not (novos or sit or outros):
        corpo.append(texto("Nenhuma mudança nas propostas do portfólio desde a coleta anterior."))
    corpo += secao_tg_lista("🆕 Novos itens em propostas", novos)
    corpo += secao_tg_lista("🔄 Mudaram de etapa", sit, modo="etapa")
    corpo += secao_tg_lista(f"⏳ Prazo do convênio acabando (até {PRAZO_DIAS} dias, compra ainda aberta)", prazo,
                            ordem=lambda r: r.get("fim_vigencia_convenio") or "9999")
    corpo += secao_tg_lista("✏️ Outros alterados", outros)
    return corpo, acoes


def cartao(corpo: list[dict], acoes: list[dict]) -> dict:
    return {
        "type": "message",
        "attachments": [{
            "contentType": "application/vnd.microsoft.card.adaptive",
            "content": {
                "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                "type": "AdaptiveCard", "version": "1.4", "msteams": {"width": "Full"},
                "body": corpo, "actions": acoes,
            },
        }],
    }


def montar_alerta(ult: str, novos: list, alterados: list, sairam: list, coleta: dict | None,
                  tg: tuple[list[dict], list[dict]] = ([], [])) -> dict:
    urg = [r for r in novos if float(r.get("valor_total") or 0) >= URGENTE]
    soma = lambda rows: sum(float(r.get("valor_total") or 0) for r in rows)
    qtd = lambda rows: f"{len(rows)} {'item' if len(rows) == 1 else 'itens'}"
    corpo = [
        texto("Painel PCA — VMI Médica", isSubtle=True, spacing="None"),
        texto(f"Novidades nos planos de compra — coleta de {data_br(ult)}", weight="Bolder", size="Large"),
        {"type": "FactSet", "facts": [
            {"title": "Novos", "value": f"{qtd(novos)} · {brl(soma(novos))}"},
            {"title": "Alterados", "value": f"{qtd(alterados)} · {brl(soma(alterados))}"},
            {"title": "Saíram do plano", "value": f"{qtd(sairam)} · {brl(soma(sairam))}"},
        ]},
    ]
    if coleta and coleta.get("status") == "parcial":
        corpo.append(texto(f"⚠️ Coleta parcial: {coleta.get('mensagem') or ''}. Os números podem estar incompletos.",
                           color="Warning"))
    if not (novos or alterados or sairam):
        corpo.append(texto("Nenhuma mudança nos planos do portfólio desde a coleta anterior.", spacing="Medium"))
    corpo += secao(f"🔴 URGENTE — novos acima de {brl(URGENTE)}", urg, "Attention")
    corpo += por_uf(novos)
    corpo += secao("🆕 Novos", [r for r in novos if r not in urg])
    corpo += secao("✏️ Alterados", alterados)
    corpo += secao("➖ Saíram do plano", sairam)
    corpo += tg[0]
    acoes = [
        {"type": "Action.OpenUrl", "title": "Ver novos no painel", "url": PAINEL + "#novidade=novos&ano="},
        {"type": "Action.OpenUrl", "title": "Ver alterados", "url": PAINEL + "#novidade=alterados&ano="},
        *tg[1],
        {"type": "Action.OpenUrl", "title": "Abrir painel", "url": PAINEL},
    ]
    return cartao(corpo, acoes)


def montar_falha(run_url: str | None, coleta: dict | None) -> dict:
    corpo = [
        texto("Painel PCA — VMI Médica", isSubtle=True, spacing="None"),
        texto("⚠️ A coleta semanal do PNCP não terminou", weight="Bolder", size="Large", color="Attention"),
        texto("O painel continua mostrando os dados da última coleta concluída. "
              "Nada foi apagado. A próxima execução tenta de novo automaticamente."),
    ]
    if coleta and coleta.get("mensagem"):
        corpo.append(texto("Detalhe: " + str(coleta["mensagem"])[:300], isSubtle=True))
    acoes = [{"type": "Action.OpenUrl", "title": "Ver execução no GitHub", "url": run_url}] if run_url else []
    return cartao(corpo, acoes)


# ---------------------------------------------------------------------------
# Versão em e-mail (HTML) do mesmo cartão — usada pelo passo "Enviar um email"
# do fluxo do Power Automate (campos "assunto" e "html" do pedido).
# ---------------------------------------------------------------------------
COR_MARCA = "#C09A47"
COR_TEXTO = "#1C1C1C"
COR_SUAVE = "#555555"
CORES = {"Attention": "#B3261E", "Warning": "#B26A00", "Good": "#2E7D32"}


def _md(t: str) -> str:
    """Converte o markdown simples dos cartões (**negrito**, quebra de linha) em HTML seguro."""
    t = html_lib.escape(t)
    t = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t)
    return t.replace("  \n", "<br>").replace("\n", "<br>")


def cartao_para_html(payload: dict) -> tuple[str, str]:
    card = payload["attachments"][0]["content"]
    partes, assunto = [], "Painel PCA — VMI Médica"
    grandes = [b for b in card["body"] if b.get("type") == "TextBlock" and b.get("size") == "Large"]
    if grandes:
        assunto = "Painel PCA — " + grandes[0]["text"].replace("⚠️ ", "")
    for b in card["body"]:
        if b.get("type") == "TextBlock":
            cor = CORES.get(b.get("color"), COR_TEXTO)
            txt = _md(b["text"])
            if b.get("size") == "Large":
                partes.append(f'<h2 style="margin:4px 0 12px;font-size:20px;color:{cor};">{txt}</h2>')
            elif b.get("size") == "Medium":
                cor_t = CORES.get(b.get("color"), "#8A6A1F")
                partes.append(f'<h3 style="margin:22px 0 8px;padding-top:12px;border-top:1px solid #E3D7BC;'
                              f'font-size:16px;color:{cor_t};">{txt}</h3>')
            elif b.get("isSubtle"):
                partes.append(f'<p style="margin:2px 0;font-size:12px;color:{COR_SUAVE};">{txt}</p>')
            else:
                partes.append(f'<p style="margin:6px 0;font-size:14px;line-height:1.45;color:{cor};">{txt}</p>')
        elif b.get("type") == "FactSet":
            linhas = "".join(
                f'<tr><td style="padding:6px 14px 6px 0;font-weight:bold;color:{COR_TEXTO};white-space:nowrap;">'
                f'{html_lib.escape(f["title"])}</td><td style="padding:6px 0;color:{COR_TEXTO};">'
                f'{html_lib.escape(f["value"])}</td></tr>' for f in b.get("facts", []))
            partes.append('<table role="presentation" style="border-collapse:collapse;font-size:14px;'
                          f'margin:6px 0 10px;">{linhas}</table>')
    botoes = "".join(
        f'<a href="{html_lib.escape(a["url"])}" style="display:inline-block;margin:0 8px 8px 0;padding:10px 16px;'
        f'background:{COR_MARCA};color:#FFFFFF;text-decoration:none;border-radius:6px;font-weight:bold;'
        f'font-size:14px;">{html_lib.escape(a["title"])}</a>'
        for a in card.get("actions", []) if a.get("url"))
    corpo = "".join(partes)
    html = (
        '<!DOCTYPE html><html lang="pt-BR"><head><meta charset="utf-8"></head>'
        '<body style="margin:0;padding:0;background:#F7F3EA;">'
        '<table role="presentation" width="100%" style="background:#F7F3EA;border-collapse:collapse;">'
        '<tr><td align="center" style="padding:20px 10px;">'
        '<table role="presentation" width="680" style="max-width:680px;width:100%;background:#FFFFFF;'
        f'border-collapse:collapse;border-top:5px solid {COR_MARCA};font-family:Calibri,Segoe UI,Arial,sans-serif;">'
        f'<tr><td style="padding:22px 26px;">{corpo}<div style="margin-top:22px;">{botoes}</div>'
        f'<p style="margin:18px 0 0;font-size:11px;color:{COR_SUAVE};border-top:1px solid #E3D7BC;padding-top:10px;">'
        'Mensagem automática do Painel PCA — VMI Médica. Fontes: PNCP e Transferegov (dados públicos). '
        'Valores são estimativas dos órgãos e entidades.</p>'
        '</td></tr></table></td></tr></table></body></html>')
    return assunto, html


def enviar(payload: dict) -> None:
    payload["assunto"], payload["html"] = cartao_para_html(payload)
    urls = [u.strip() for u in (os.environ.get("TEAMS_WEBHOOK_URL") or "").split(",") if u.strip()]
    if not urls:
        raise SystemExit("TEAMS_WEBHOOK_URL não definido.")
    for i, u in enumerate(urls, 1):
        r = requests.post(u, json=payload, timeout=60)
        if r.status_code >= 300:
            raise RuntimeError(f"Teams recusou o envio (canal {i}): HTTP {r.status_code} {r.text[:200]}")
        print(f"Alerta enviado ao canal {i} (HTTP {r.status_code}).")


def main() -> int:
    url, chave = os.environ.get("SUPABASE_URL", ""), os.environ.get("SUPABASE_SERVICE_KEY", "")
    if not url.startswith("https://") or not chave:
        print("Defina SUPABASE_URL e SUPABASE_SERVICE_KEY.")
        return 2
    sb = Supa(url, chave)
    run_url = None
    if os.environ.get("GITHUB_RUN_ID"):
        run_url = (f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/"
                   f"{os.environ.get('GITHUB_REPOSITORY')}/actions/runs/{os.environ['GITHUB_RUN_ID']}")

    ultima = (sb.get("coletas", {"select": "*", "fonte": "eq.pca", "order": "iniciada_em.desc", "limit": 1})
              or [None])[0]
    resultado = os.environ.get("COLETA_RESULTADO", "")
    recente = False
    if ultima and ultima.get("iniciada_em"):
        inicio = dt.datetime.fromisoformat(ultima["iniciada_em"].replace("Z", "+00:00"))
        recente = dt.datetime.now(dt.timezone.utc) - inicio < dt.timedelta(hours=8)
    if resultado != "skipped":
        # coleta "parcial" termina com código 1, mas gravou dados: manda o resumo com aviso
        parcial_ok = recente and ultima.get("status") == "parcial"
        if (resultado == "failure" and not parcial_ok) or (ultima and ultima.get("status") in ("erro", "executando")):
            # Falha de coleta NÃO vai para o Teams/e-mail da equipe. A etapa termina com erro,
            # e o próprio GitHub avisa por e-mail só o responsável pelo repositório.
            msg = (ultima or {}).get("mensagem") or "sem detalhe"
            print(f"Coleta não concluída ({msg}). Nenhum alerta enviado à equipe.")
            if run_url:
                print(f"Execução: {run_url}")
            return 1

    topo = sb.get("pca_itens", {"select": "visto_em", "order": "visto_em.desc.nullslast", "limit": 1})
    ult = topo[0]["visto_em"] if topo else None
    if not ult:
        print("Sem dados de coleta no Supabase.")
        return 1
    novos = sb.get("pca_itens", {"select": CAMPOS, "primeira_vez": f"eq.{ult}", "ativo": "is.true"})
    alterados = sb.get("pca_itens", {"select": CAMPOS, "alterado_em": f"eq.{ult}",
                                     "primeira_vez": f"neq.{ult}", "ativo": "is.true"})
    sairam = sb.get("pca_itens", {"select": CAMPOS, "saiu_em": f"eq.{ult}", "ativo": "is.false"})
    print(f"Coleta {ult}: {len(novos)} novos, {len(alterados)} alterados, {len(sairam)} saíram.")
    enviar(montar_alerta(ult, novos, alterados, sairam, ultima, montar_tg(sb)))
    return 0


if __name__ == "__main__":
    sys.exit(main())

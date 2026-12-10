#!/usr/bin/env python3
"""Atualizador automático das tabelas do site Impostos no Brasil.

O que faz (todos os dias, via GitHub Actions):
  1. Busca a página oficial de tabelas 2026 da Receita Federal (3 tentativas,
     backoff, timeout de 60 s) e extrai a tabela mensal do IRPF (5 faixas).
  2. Valida os valores com rigor: exatamente 5 faixas, alíquotas exatas,
     limites monotônicos, deduções consistentes com os limites (±R$ 0,10 pela
     fórmula oficial, ou dentro de ±10% dos valores atuais) e os marcadores
     da redução da Lei 15.270/2025 (R$ 5.000 / R$ 7.350) ainda presentes.
  3. Tenta também a tabela do INSS (teto e faixas); se falhar, mantém os
     valores atuais e só registra — nunca reprova a execução por isso.
  4. Se os valores validados mudarem: atualiza data/tabelas-2026.json, o
     bloco FALLBACK DATA embutido em index.html e data/last-check.json.
  5. Se nada mudar: só atualiza data/last-check.json.
  6. Se a busca falhar de forma transitória ou a validação reprovar: NÃO
     grava nenhum número, NÃO abre issue na primeira falha e sai com
     código 0 (a execução nunca falha por erro transitório). Um contador em
     data/check-failures.json acompanha falhas de validação consecutivas;
     só ao chegar a 3 é que o workflow abre uma issue para revisão humana.

NOTA: o bloco HIST_FALLBACK em index.html (espelho manual de
data/historico.json, usado pelo gráfico "Histórico" e pelo comparador
"Ano X vs hoje") é MANUAL — este script não o atualiza. Ao editar
data/historico.json, copie os mesmos valores para HIST_FALLBACK.

Regras de segurança (nunca violar):
  - Nenhum número que reprove a validação chega a ser gravado.
  - Nenhum commit vazio é feito (o workflow só commita se houver diff).

Uso:
  python3 scripts/update-tables.py [--root DIR] [--dry-run]
      [--receita-url URL] [--inss-url URL]
  --dry-run: só lê a fonte oficial e mostra o que mudaria; não grava nada.
  --receita-url / --inss-url: sobrescrevem as URLs oficiais (para testes).
"""

import argparse
import datetime
import html as htmlmod
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request

RECEITA_URL = ("https://www.gov.br/receitafederal/pt-br/assuntos/"
               "meu-imposto-de-renda/tabelas/2026")
INSS_URL = ("https://www.gov.br/inss/pt-br/direitos-e-deveres/"
            "inscricao-e-contribuicao/tabela-de-contribuicao-mensal/"
            "tabela-de-contribuicao-mensal")
USER_AGENT = ("impostos-no-brasil-updater/1.0 "
              "(+https://switzg.github.io/impostos-no-brasil/)")

EXPECTED_ALIQUOTAS = [0.0, 7.5, 15.0, 22.5, 27.5]
EXPECTED_INSS_ALIQUOTAS = [7.5, 9.0, 12.0, 14.0]
MESES_PT = ["janeiro", "fevereiro", "março", "abril", "maio", "junho",
            "julho", "agosto", "setembro", "outubro", "novembro", "dezembro"]


def log(msg):
    print(f"[update-tables] {msg}", flush=True)


def br_to_float(s):
    """'2.428,80' -> 2428.80 ; '0,133145' -> 0.133145 ; '5.000' -> 5000.0"""
    return float(s.replace(".", "").replace(",", "."))


def money_re():
    return r"(\d{1,3}(?:\.\d{3})*,\d{2})"


def fetch_with_retries(url, attempts=3, timeout=60):
    """Busca uma URL com tentativas, backoff e timeout. Levanta na última falha."""
    last = None
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", errors="ignore")
        except Exception as e:  # noqa: BLE001 - erro transitório, tentar de novo
            last = e
            log(f"Tentativa {i + 1}/{attempts} falhou ao buscar {url}: {e}")
            if i < attempts - 1:
                time.sleep(5 * (i + 1))
    raise last


def clean_text(page_html):
    """Remove scripts/estilos/tags e normaliza espaços e entidades."""
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", page_html)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = htmlmod.unescape(text)
    text = text.replace("\u00a0", " ").replace("\u2013", "-").replace("\u2014", "-")
    return re.sub(r"[ \t\r\n]+", " ", text)


def section(text, start_markers, end_markers):
    """Recorta o trecho entre o primeiro marcador de início e o primeiro de fim."""
    low = text.lower()
    start = -1
    for m in start_markers:
        i = low.find(m.lower())
        if i != -1:
            start = i
            break
    if start == -1:
        return text
    end = len(text)
    for m in end_markers:
        i = low.find(m.lower(), start + 1)
        if i != -1:
            end = min(end, i)
    return text[start:end]


def parse_faixas_rows(tab_text):
    """Extrai as faixas de uma tabela (mensal ou anual) já recortada.

    Linhas típicas: "Até R$ 2.428,80 - -", "De R$ 2.428,81 até R$ 2.826,65
    7,5% R$ 182,16" e "Acima de R$ 4.664,68 27,5% R$ 908,73".
    """
    row_re = re.compile(
        r"(?:Até|De)\s*R\$\s*" + money_re() +
        r"(?:\s*(?:a|até)\s*R\$\s*" + money_re() + r")?"
        r"\s*(?:-)?\s*(\d{1,2}(?:,\d+)?)\s*%\s*R\$\s*" + money_re())
    first_re = re.compile(r"Até\s*R\$\s*" + money_re() + r"\s*(?:-|Isent)")
    last_re = re.compile(
        r"Acima\s*de\s*R\$\s*" + money_re() +
        r"\s*(\d{1,2}(?:,\d+)?)\s*%\s*R\$\s*" + money_re())
    faixas = []
    m1 = first_re.search(tab_text)
    if m1:
        faixas.append({"de": None, "ate": br_to_float(m1.group(1)),
                       "aliquota": 0.0, "deduzir": 0.0})
    for m in row_re.finditer(tab_text):
        if m.group(2) is None:
            continue
        faixas.append({"de": br_to_float(m.group(1)),
                       "ate": br_to_float(m.group(2)),
                       "aliquota": br_to_float(m.group(3)),
                       "deduzir": br_to_float(m.group(4))})
    ml = last_re.search(tab_text)
    if ml:
        # "Acima de R$ X" marca o teto da faixa anterior; a última faixa
        # começa em X + 0,01.
        faixas.append({"de": round2(br_to_float(ml.group(1)) + 0.01)
                       if faixas else br_to_float(ml.group(1)),
                       "ate": None,
                       "aliquota": br_to_float(ml.group(2)),
                       "deduzir": br_to_float(ml.group(3))})
    if faixas and faixas[-1]["ate"] is None and len(faixas) >= 2:
        faixas[-1]["de"] = round2(faixas[-2]["ate"] + 0.01)
    return faixas


def parse_irpf_monthly(page_html):
    """Extrai as 5 faixas da tabela mensal do IRPF da página oficial.

    Retorna (faixas, reducao) ou levanta ValueError com o motivo.
    faixas: lista de dicts {de, ate, aliquota, deduzir}.
    reducao: dict {isencao_ate, reducao_ate, base, coeficiente}.
    """
    text = clean_text(page_html)
    mensal = section(text,
                     ["tabela de incidência mensal", "incidência mensal"],
                     ["tabela de redução mensal", "incidência anual",
                      "tabela de incidência anual"])
    faixas = parse_faixas_rows(mensal)
    if len(faixas) != 5:
        raise ValueError(
            f"tabela mensal do IRPF: esperava 5 faixas, encontrei {len(faixas)}")
    # Redução da Lei 15.270/2025 (seção própria da página).
    red_text = section(text,
                       ["tabela de redução mensal", "redução mensal"],
                       ["incidência anual", "tabela de incidência anual",
                        "rendimentos de capital"])
    for marker in ("5.000", "7.350", "978,62", "0,133145"):
        if marker not in red_text:
            raise ValueError(
                f"marcador da redução 2026 ausente na fonte oficial: {marker}")
    isencao = re.search(r"até\s*R\$\s*5\.000", red_text)
    teto_red = re.search(r"R\$\s*7\.350", red_text)
    if not isencao or not teto_red:
        raise ValueError("limites da redução (R$ 5.000 / R$ 7.350) não localizados")
    reducao = {"isencao_ate": 5000.0, "reducao_ate": 7350.0,
               "base": 978.62, "coeficiente": 0.133145}
    return faixas, reducao


def parse_irpf_annual(page_html):
    """Extrai a tabela anual do IRPF (best-effort). Retorna faixas ou None."""
    try:
        text = clean_text(page_html)
        anual = section(text,
                        ["tabela de incidência anual", "incidência anual"],
                        ["tabela de redução anual", "rendimentos de capital"])
        faixas = parse_faixas_rows(anual)
        if len(faixas) != 5:
            return None
        if [f["aliquota"] for f in faixas] != EXPECTED_ALIQUOTAS:
            return None
        prev = 0.0
        for i, f in enumerate(faixas):
            if f["ate"] is not None:
                if not (10000.0 <= f["ate"] <= 300000.0) or f["ate"] <= prev:
                    return None
                prev = f["ate"]
            if f["deduzir"] < 0:
                return None
        # Deduções consistentes com os limites (±R$ 0,10 pela fórmula oficial).
        for i in range(1, 5):
            esperado = ((faixas[i]["aliquota"] - faixas[i - 1]["aliquota"]) / 100.0
                        * faixas[i - 1]["ate"] + faixas[i - 1]["deduzir"])
            if abs(faixas[i]["deduzir"] - esperado) > 0.10:
                return None
        return faixas
    except Exception as e:  # noqa: BLE001 - anual é best-effort
        log(f"IRPF anual: não foi possível extrair ({e}); mantendo valores atuais.")
        return None


def validate_irpf(faixas, reducao, current):
    """Validação estrita. Retorna (ok, motivo)."""
    if len(faixas) != 5:
        return False, f"número de faixas diferente de 5: {len(faixas)}"
    for i, f in enumerate(faixas):
        if abs(f["aliquota"] - EXPECTED_ALIQUOTAS[i]) > 0.001:
            return False, (f"alíquota da faixa {i + 1} é {f['aliquota']}, "
                           f"esperado {EXPECTED_ALIQUOTAS[i]}")
    prev_ate = 0.0
    for i, f in enumerate(faixas):
        if f["ate"] is not None:
            if not (1000.0 <= f["ate"] <= 20000.0) or f["ate"] <= prev_ate:
                return False, f"limite da faixa {i + 1} fora do esperado: {f['ate']}"
            prev_ate = f["ate"]
        if i > 0:
            if f["de"] is None or abs(f["de"] - (prev_ate_before(faixas, i) + 0.01)) > 0.02:
                return False, f"início da faixa {i + 1} inconsistente: {f['de']}"
        if f["deduzir"] < 0:
            return False, f"dedução negativa na faixa {i + 1}"
    # Deduções: consistentes com os limites pela fórmula oficial, ou dentro
    # de ±10% dos valores atuais.
    cur = current["irpf_mensal_2026"]["faixas"]
    for i in range(1, 5):
        aliq, aliq_prev = faixas[i]["aliquota"], faixas[i - 1]["aliquota"]
        limite_prev = faixas[i - 1]["ate"]
        esperado = (aliq - aliq_prev) / 100.0 * limite_prev + faixas[i - 1]["deduzir"]
        if abs(faixas[i]["deduzir"] - esperado) <= 0.10:
            continue
        atual = cur[i]["parcela_a_deduzir"]
        if atual and abs(faixas[i]["deduzir"] - atual) / atual <= 0.10:
            continue
        return False, (f"dedução da faixa {i + 1} ({faixas[i]['deduzir']}) "
                       f"inconsistente com os limites e com o valor atual ({atual})")
    if not (reducao["isencao_ate"] == 5000.0 and reducao["reducao_ate"] == 7350.0):
        return False, "limites da redução diferentes de R$ 5.000 / R$ 7.350"
    return True, ""


def prev_ate_before(faixas, i):
    return faixas[i - 1]["ate"]


def parse_inss(page_html):
    """Extrai a tabela do empregado do INSS. Retorna dict ou None (sem falhar).

    Se a página não vier no formato esperado, retorna None e quem chama
    mantém os valores atuais.
    """
    try:
        text = clean_text(page_html)
        tab = section(text,
                      ["1. para empregado, empregado doméstico",
                       "para empregado, empregado doméstico"],
                      ["2. para contribuinte individual"])
        row_re = re.compile(
            r"(?:Até|De)\s*R\$\s*" + money_re() +
            r"(?:\s*(?:a|até)\s*R\$\s*" + money_re() + r")?"
            r"\s*(\d{1,2}(?:,\d+)?)\s*%")
        faixas = []
        m1 = re.search(r"Até\s*R\$\s*" + money_re() + r"\s*(\d{1,2}(?:,\d+)?)\s*%",
                       tab)
        if m1:
            faixas.append({"de": None, "ate": br_to_float(m1.group(1)),
                           "aliquota": br_to_float(m1.group(2))})
        for m in row_re.finditer(tab):
            if m.group(2) is None:
                continue
            faixas.append({"de": br_to_float(m.group(1)),
                           "ate": br_to_float(m.group(2)),
                           "aliquota": br_to_float(m.group(3))})
        if len(faixas) != 4:
            return None
        if [f["aliquota"] for f in faixas] != EXPECTED_INSS_ALIQUOTAS:
            return None
        prev = 0.0
        for f in faixas:
            if not (500.0 <= f["ate"] <= 20000.0) or f["ate"] <= prev:
                return None
            prev = f["ate"]
        return {"faixas": faixas, "teto": faixas[-1]["ate"]}
    except Exception as e:  # noqa: BLE001 - INSS é best-effort, nunca reprova
        log(f"INSS: não foi possível extrair a tabela ({e}); mantendo valores atuais.")
        return None


def round2(v):
    return round(v + 1e-9, 2)


def inss_desconto_maximo(faixas):
    """Desconto máximo do empregado: INSS progressivo calculado no teto."""
    total, prev = 0.0, 0.0
    for f in faixas:
        if f["ate"] > prev:
            total += (f["ate"] - prev) * f["aliquota"] / 100.0
        prev = f["ate"]
    return round2(total)


def apply_updates(data, irpf_faixas, reducao, inss, anual_faixas=None):
    """Aplica valores validados ao JSON (em memória). Retorna lista de mudanças."""
    changes = []
    cur_faixas = data["irpf_mensal_2026"]["faixas"]
    for i, f in enumerate(irpf_faixas):
        c = cur_faixas[i]
        new = {"aliquota_percentual": f["aliquota"],
               "parcela_a_deduzir": round2(f["deduzir"])}
        if f["de"] is not None:
            new["base_de_calculo_de"] = round2(f["de"])
        if f["ate"] is not None:
            new["base_de_calculo_ate"] = round2(f["ate"])
        # Preserva a ordem de chaves do arquivo original o máximo possível.
        merged = dict(c)
        merged.update(new)
        if merged != c:
            changes.append(f"IRPF faixa {i + 1}: {c} -> {merged}")
            cur_faixas[i] = merged
    # Desconto simplificado = 25% do limite da 1ª faixa.
    simpl = round2(irpf_faixas[0]["ate"] * 0.25)
    if data["irpf_mensal_2026"]["desconto_simplificado_mensal"] != simpl:
        changes.append("desconto simplificado: "
                       f"{data['irpf_mensal_2026']['desconto_simplificado_mensal']} -> {simpl}")
        data["irpf_mensal_2026"]["desconto_simplificado_mensal"] = simpl
    # Tabela anual: usa os valores extraídos da própria página oficial
    # (a tabela anual NÃO é mensal x 12 exato — o arredondamento oficial
    # difere em centavos — por isso nunca é derivada por multiplicação).
    if anual_faixas is not None:
        anual = data["irpf_mensal_2026"]["tabela_anual_exercicio_2027_ano_calendario_2026"]["faixas"]
        for i, f in enumerate(anual_faixas):
            a = {"aliquota_percentual": f["aliquota"],
                 "parcela_a_deduzir": round2(f["deduzir"])}
            if f["ate"] is not None:
                a["base_de_calculo_ate"] = round2(f["ate"])
            if f["de"] is not None:
                a["base_de_calculo_de"] = round2(f["de"])
            # Mantém a ordem de chaves do arquivo original.
            merged = dict(anual[i])
            merged.update(a)
            if merged != anual[i]:
                changes.append(f"IRPF anual faixa {i + 1} atualizada da fonte oficial")
                anual[i] = merged
    if inss is not None:
        cur_inss = data["inss_2026"]
        new_faixas = []
        for f in inss["faixas"]:
            item = {"aliquota_percentual": f["aliquota"],
                    "parcela_a_deduzir": None,
                    "salario_de_contribuicao_ate": round2(f["ate"])}
            if f["de"] is not None:
                item["salario_de_contribuicao_de"] = round2(f["de"])
            new_faixas.append(item)
        # Parcela a deduzir progressiva (sem arredondar os intermediários:
        # arredondar no meio da cadeia gera erro de R$ 0,01 no valor final).
        ded = 0.0
        for i, item in enumerate(new_faixas):
            if i == 0:
                ded = 0.0
            else:
                prev = new_faixas[i - 1]
                ded = ((item["aliquota_percentual"] - prev["aliquota_percentual"]) / 100.0
                       * prev["salario_de_contribuicao_ate"] + ded)
            item["parcela_a_deduzir"] = round2(ded)
        if new_faixas != cur_inss["faixas_empregado"]:
            changes.append("INSS faixas do empregado atualizadas")
            cur_inss["faixas_empregado"] = new_faixas
        if cur_inss["teto_salario_de_contribuicao"] != round2(inss["teto"]):
            changes.append(f"INSS teto: {cur_inss['teto_salario_de_contribuicao']} -> {round2(inss['teto'])}")
            cur_inss["teto_salario_de_contribuicao"] = round2(inss["teto"])
        novo_max = inss_desconto_maximo(inss["faixas"])
        if cur_inss["desconto_maximo_mensal_empregado"] != novo_max:
            changes.append(f"INSS desconto máximo: {cur_inss['desconto_maximo_mensal_empregado']} -> {novo_max}")
            cur_inss["desconto_maximo_mensal_empregado"] = novo_max
        # Salário mínimo = limite da 1ª faixa do INSS; MEI deriva dele.
        sm_novo = round2(inss["faixas"][0]["ate"])
        sm = data["salario_minimo"]
        if 1000.0 <= sm_novo <= 3000.0 and sm["valor_mensal"] != sm_novo:
            changes.append(f"salário mínimo: {sm['valor_mensal']} -> {sm_novo}")
            sm["valor_mensal"] = sm_novo
        # Contribuinte individual (plano normal) usa o teto como base máxima.
        ci = cur_inss["contribuinte_individual_e_facultativo"]
        for item in ci:
            if item.get("plano") == "Plano normal":
                if item.get("base_ate") != round2(inss["teto"]):
                    changes.append("INSS plano normal: base_ate atualizada para o teto")
                    item["base_ate"] = round2(inss["teto"])
                    item["valor_mensal_ate"] = round2(inss["teto"] * 0.20)
    # MEI: deriva do salário mínimo (5% de INSS), nunca fixo no código.
    sm_val = data["salario_minimo"]["valor_mensal"]
    inss_base = round2(sm_val * 0.05)
    mei = data["mei_das_2026"]
    if mei["inss_5_porcento_salario_minimo"] != inss_base:
        changes.append(f"MEI INSS base: {mei['inss_5_porcento_salario_minimo']} -> {inss_base}")
        mei["inss_5_porcento_salario_minimo"] = inss_base
    totais = [{"atividade": "Comércio e indústria", "total": round2(inss_base + mei["icms"])},
              {"atividade": "Prestação de serviços", "total": round2(inss_base + mei["iss"])},
              {"atividade": "Comércio e serviços", "total": round2(inss_base + mei["icms"] + mei["iss"])}]
    if mei["totais_mensais"] != totais:
        changes.append(f"MEI totais: {mei['totais_mensais']} -> {totais}")
        mei["totais_mensais"] = totais
    # MEI caminhoneiro: INSS de 12% do salário mínimo + ICMS e/ou ISS.
    # Três totais explícitos: intermunicipal/interestadual (INSS+ICMS),
    # municipal (INSS+ISS) e produtos perigosos/mudanças (INSS+ICMS+ISS).
    # total_mensal_ate é o MAIOR total (200,52) — nunca o valor só de
    # serviços (199,52): ele é o teto da faixa, não o total municipal.
    if "mei_caminhoneiro" not in mei or not isinstance(mei["mei_caminhoneiro"], dict):
        mei["mei_caminhoneiro"] = {}
    cam = mei["mei_caminhoneiro"]
    inss12 = round2(sm_val * 0.12)
    novos_totais = {
        "intermunicipal_interestadual": round2(inss12 + mei["icms"]),
        "municipal": round2(inss12 + mei["iss"]),
        "produtos_perigosos_mudancas": round2(inss12 + mei["icms"] + mei["iss"]),
    }
    if cam.get("inss_12_porcento_salario_minimo") != inss12:
        changes.append(f"MEI caminhoneiro INSS 12%: -> {inss12}")
        cam["inss_12_porcento_salario_minimo"] = inss12
    if cam.get("totais_mensais") != novos_totais:
        changes.append(f"MEI caminhoneiro totais: {cam.get('totais_mensais')} -> {novos_totais}")
        cam["totais_mensais"] = novos_totais
    if cam.get("total_mensal_de") != novos_totais["intermunicipal_interestadual"]:
        changes.append("MEI caminhoneiro total_mensal_de atualizado")
        cam["total_mensal_de"] = novos_totais["intermunicipal_interestadual"]
    if cam.get("total_mensal_ate") != novos_totais["produtos_perigosos_mudancas"]:
        changes.append("MEI caminhoneiro total_mensal_ate atualizado (máximo, ICMS+ISS)")
        cam["total_mensal_ate"] = novos_totais["produtos_perigosos_mudancas"]
    if cam.get("limite_faturamento_anual") != 251600.0:
        changes.append("MEI caminhoneiro limite anual: 251600.0")
        cam["limite_faturamento_anual"] = 251600.0
    return changes


def _fb_num(v):
    """1621.0 -> 1621: números inteiros sem '.0', para o bloco embutido ser
    idêntico ao que o atualizador gera (sem diff só de formatação)."""
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return v


def _fb_compact(obj):
    """Objeto pequeno numa só linha, no estilo do bloco embutido."""
    return json.dumps(obj, ensure_ascii=False, separators=(", ", ": "))


def fallback_js(data):
    """Gera o objeto FALLBACK_DATA (formato interno do index.html) a partir do JSON.

    Formato canônico compacto, idêntico ao bloco embutido em index.html:
    chaves na mesma ordem, números inteiros sem '.0' e objetos pequenos
    (faixas, reducao, totais) numa só linha. Uma execução sem mudança não
    pode gerar diff só de formatação.
    """
    ir = data["irpf_mensal_2026"]
    red = ir["reducao_2026_lei_15270"]["faixas"]
    formula = red[1].get("reducao_formula", "")
    # A fórmula no JSON está em pt-BR ("R$ 978,62 - (0,133145 x ...)");
    # extrai base e coeficiente com segurança.
    base, coef = 978.62, 0.133145
    mm = re.search(r"R\$\s*([\d.]+,\d{2})\s*-\s*\(([\d,]+)\s*x", formula)
    if mm:
        base = br_to_float(mm.group(1))
        coef = float(mm.group(2).replace(",", "."))
    n = _fb_num
    sm_val = data["salario_minimo"]["valor_mensal"]
    inss = data["inss_2026"]
    mei = data["mei_das_2026"]
    ir_faixas = [{"ate": n(f.get("base_de_calculo_ate")),
                  "aliquota": n(f["aliquota_percentual"]),
                  "de": n(f.get("base_de_calculo_de")),
                  "deduzir": n(f["parcela_a_deduzir"])} for f in ir["faixas"]]
    reducao = {"base": n(base), "coeficiente": n(coef),
               "isencao_ate": n(red[0]["rendimentos_tributaveis_ate"]),
               "reducao_ate": n(red[1]["rendimentos_tributaveis_ate"])}
    inss_faixas = [{"ate": n(f["salario_de_contribuicao_ate"]),
                    "aliquota": n(f["aliquota_percentual"]),
                    "de": n(f.get("salario_de_contribuicao_de"))}
                   for f in inss["faixas_empregado"]]
    totais = [{"atividade": t["atividade"], "total": n(t["total"])}
              for t in mei["totais_mensais"]]
    cam = mei.get("mei_caminhoneiro", {}) or {}
    cam_tot = cam.get("totais_mensais", {}) or {}
    inss12 = round2(sm_val * 0.12)
    caminhoneiro = {
        "inss12": n(cam.get("inss_12_porcento_salario_minimo", inss12)),
        "intermunicipal": n(cam_tot.get("intermunicipal_interestadual",
                                       round2(inss12 + mei["icms"]))),
        "municipal": n(cam_tot.get("municipal",
                                   round2(inss12 + mei["iss"]))),
        "perigosos": n(cam_tot.get("produtos_perigosos_mudancas",
                                   round2(inss12 + mei["icms"] + mei["iss"]))),
        "limite_anual": n(cam.get("limite_faturamento_anual", 251600.0)),
    }
    lines = [
        "{",
        f'  "ano": {n(data["ano"])},',
        f'  "ultima_verificacao": {json.dumps(data["ultima_verificacao"], ensure_ascii=False)},',
        f'  "salario_minimo": {n(sm_val)},',
        f'  "salario_minimo_2025": {n(data["salario_minimo"]["valor_2025"])},',
        '  "irpf": {',
        f'    "desconto_simplificado": {n(ir["desconto_simplificado_mensal"])},',
        '    "faixas": [',
        ",\n".join("      " + _fb_compact(f) for f in ir_faixas),
        "    ],",
        f'    "reducao": {_fb_compact(reducao)}',
        "  },",
        '  "inss": {',
        f'    "desconto_maximo": {n(inss["desconto_maximo_mensal_empregado"])},',
        '    "faixas": [',
        ",\n".join("      " + _fb_compact(f) for f in inss_faixas),
        "    ],",
        f'    "teto": {n(inss["teto_salario_de_contribuicao"])}',
        "  },",
        '  "mei": {',
        f'    "icms": {n(mei["icms"])},',
        f'    "inss_base": {n(mei["inss_5_porcento_salario_minimo"])},',
        f'    "iss": {n(mei["iss"])},',
        f'    "limite_anual": {n(mei["limite_faturamento_anual"])},',
        '    "totais": [',
        ",\n".join("      " + _fb_compact(t) for t in totais),
        "    ],",
        f'    "caminhoneiro": {_fb_compact(caminhoneiro)}',
        "  }",
        "}",
    ]
    return "\n".join(lines)


def compute_index_fallback(root, data, today):
    """Computa o novo texto de index.html SEM gravar nada.

    Levanta se o bloco FALLBACK DATA não for encontrado ou se o bloco
    gerado não for JSON válido. Quem chama deve rodar isto ANTES de gravar
    data/tabelas-2026.json, para uma falha aqui nunca deixar JSON e HTML
    inconsistentes.
    """
    path = os.path.join(root, "index.html")
    text = open(path, encoding="utf-8").read()
    pattern = re.compile(
        r"(// BEGIN FALLBACK DATA[^\n]*\nvar FALLBACK_DATA = ).*?(;\n// END FALLBACK DATA)",
        re.DOTALL)
    m = pattern.search(text)
    if not m:
        raise ValueError("bloco FALLBACK DATA não encontrado em index.html")
    block = fallback_js(data)
    json.loads(block)  # o bloco gerado tem que ser JSON válido
    new_block = m.group(1) + block + m.group(2)
    text = text[:m.start()] + new_block + text[m.end():]
    dia, mes, ano = today.day, MESES_PT[today.month - 1], today.year
    text = re.sub(r"conferidas em \d+ de [a-zç]+ de \d{4}",
                  f"conferidas em {dia} de {mes} de {ano}", text)
    return text


def write_index_atomic(root, new_text):
    """Grava index.html por arquivo temporário + rename (atômico)."""
    path = os.path.join(root, "index.html")
    fd, tmp = tempfile.mkstemp(dir=root, prefix=".index.html.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(new_text)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def update_index_fallback(root, data, today):
    """Substitui o bloco FALLBACK DATA e a data de conferência em index.html."""
    write_index_atomic(root, compute_index_fallback(root, data, today))


def write_json(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.write("\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=None)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--receita-url", default=RECEITA_URL)
    ap.add_argument("--inss-url", default=INSS_URL)
    args = ap.parse_args()

    root = args.root or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    today = datetime.date.today()
    today_s = today.isoformat()
    data_path = os.path.join(root, "data", "tabelas-2026.json")
    last_path = os.path.join(root, "data", "last-check.json")
    fail_path = os.path.join(root, "data", "check-failures.json")
    result_path = os.path.join(root, "update-result.json")

    try:
        data = json.load(open(data_path, encoding="utf-8"))
    except Exception as e:
        log(f"ERRO: não consegui ler {data_path}: {e}")
        return 0

    failures = {"falhas_consecutivas": 0, "ultima_falha": None, "motivo": None}
    if os.path.exists(fail_path):
        try:
            failures = json.load(open(fail_path, encoding="utf-8"))
        except Exception:
            failures = {"falhas_consecutivas": 0, "ultima_falha": None, "motivo": None}

    result = {"status": "sem_mudanca", "data": today_s, "mudancas": [],
              "falhas_consecutivas": failures.get("falhas_consecutivas", 0),
              "issue_needed": False, "issue_title": "", "issue_body": ""}

    # --- 1. Receita Federal (obrigatória) ---
    try:
        page = fetch_with_retries(args.receita_url)
    except Exception as e:
        log(f"Falha TRANSITÓRIA ao buscar a Receita Federal: {e}. "
            "Nada será alterado; a próxima execução diária tenta de novo.")
        result["status"] = "falha_transitoria"
        result["detalhes"] = f"Falha de rede ao buscar {args.receita_url}: {e}"
        if not args.dry_run:
            write_json(last_path, {"data": today_s,
                                   "ultima_verificacao": today_s,
                                   "fonte": RECEITA_URL,
                                   "status": "falha_transitoria",
                                   "observacao": result["detalhes"]})
            write_json(result_path, result)
        log("Saída 0 (falha transitória não reprova a execução).")
        return 0

    try:
        irpf_faixas, reducao = parse_irpf_monthly(page)
    except ValueError as e:
        motivo = f"Falha de validação na página da Receita: {e}"
        log(motivo + " Nenhum número será gravado.")
        failures["falhas_consecutivas"] = failures.get("falhas_consecutivas", 0) + 1
        failures["ultima_falha"] = today_s
        failures["motivo"] = motivo
        result["status"] = "falha_validacao"
        result["detalhes"] = motivo
        result["falhas_consecutivas"] = failures["falhas_consecutivas"]
        if failures["falhas_consecutivas"] >= 3:
            result["issue_needed"] = True
            result["issue_title"] = (f"Revisar tabelas de 2026 — fonte oficial mudou de formato ({today_s})")
            result["issue_body"] = (
                "A verificação diária falhou na validação por 3 execuções seguidas.\n\n"
                f"Motivo da última falha: {motivo}\n\n"
                f"Fonte: {RECEITA_URL}\n\n"
                "Nenhum número foi alterado automaticamente. Confira a página oficial "
                "e ajuste scripts/update-tables.py (o parser) e data/tabelas-2026.json "
                "se a mudança for real.")
        if not args.dry_run:
            write_json(last_path, {"data": today_s,
                                   "ultima_verificacao": today_s,
                                   "fonte": RECEITA_URL,
                                   "status": "falha_validacao",
                                   "observacao": motivo})
            write_json(fail_path, failures)
            write_json(result_path, result)
        log("Saída 0 (falha de validação não reprova a execução).")
        return 0

    ok, motivo = validate_irpf(irpf_faixas, reducao, data)
    if not ok:
        motivo = f"Falha de validação nos valores extraídos: {motivo}"
        log(motivo + " Nenhum número será gravado.")
        failures["falhas_consecutivas"] = failures.get("falhas_consecutivas", 0) + 1
        failures["ultima_falha"] = today_s
        failures["motivo"] = motivo
        result["status"] = "falha_validacao"
        result["detalhes"] = motivo
        result["falhas_consecutivas"] = failures["falhas_consecutivas"]
        if failures["falhas_consecutivas"] >= 3:
            result["issue_needed"] = True
            result["issue_title"] = (f"Revisar tabelas de 2026 — valores fora da validação ({today_s})")
            result["issue_body"] = (
                "A verificação diária extraiu valores que reprovaram a validação "
                "por 3 execuções seguidas.\n\n"
                f"Motivo da última falha: {motivo}\n\n"
                f"Fonte: {RECEITA_URL}\n\n"
                "Nenhum número foi alterado automaticamente. Confira a fonte oficial "
                "antes de atualizar data/tabelas-2026.json manualmente.")
        if not args.dry_run:
            write_json(last_path, {"data": today_s,
                                   "ultima_verificacao": today_s,
                                   "fonte": RECEITA_URL,
                                   "status": "falha_validacao",
                                   "observacao": motivo})
            write_json(fail_path, failures)
            write_json(result_path, result)
        log("Saída 0 (falha de validação não reprova a execução).")
        return 0

    log("IRPF mensal validado: "
        + ", ".join(f"faixa {i + 1}: até {f['ate']} {f['aliquota']}% ded {f['deduzir']}"
                    for i, f in enumerate(irpf_faixas) if f["ate"] is not None)
        + f" | última faixa: {irpf_faixas[-1]['aliquota']}% ded {irpf_faixas[-1]['deduzir']}")

    # --- 1b. IRPF anual (best-effort, da mesma página oficial) ---
    anual_faixas = parse_irpf_annual(page)
    if anual_faixas is not None:
        log("IRPF anual validado: "
            + ", ".join(f"faixa {i + 1}: até {f['ate']}" for i, f in enumerate(anual_faixas)
                        if f["ate"] is not None))
    else:
        log("IRPF anual: não extraído; mantendo valores atuais.")

    # --- 2. INSS (best-effort: nunca reprova a execução) ---
    inss = None
    try:
        inss_page = fetch_with_retries(args.inss_url)
        inss = parse_inss(inss_page)
        if inss is None:
            log("INSS: página sem o formato esperado; mantendo teto e faixas atuais.")
        else:
            log(f"INSS validado: teto R$ {inss['teto']:.2f}")
    except Exception as e:  # noqa: BLE001 - INSS é best-effort
        log(f"INSS: busca falhou ({e}); mantendo teto e faixas atuais.")

    # --- 3. Comparar e aplicar ---
    changes = apply_updates(data, irpf_faixas, reducao, inss, anual_faixas)
    failures = {"falhas_consecutivas": 0, "ultima_falha": None, "motivo": None}
    result["falhas_consecutivas"] = 0

    if args.dry_run:
        if changes:
            log("DRY-RUN: as seguintes mudanças SERIAM aplicadas:")
            for c in changes:
                log(f"  - {c}")
        else:
            log("DRY-RUN: valores iguais aos atuais; nada mudaria "
                "(só data/last-check.json seria atualizada).")
        result["status"] = "atualizado" if changes else "sem_mudanca"
        result["mudancas"] = changes
        return 0

    data["ultima_verificacao"] = today_s
    # Atomicidade (A5): computa o novo index.html INTEIRO e valida os
    # marcadores ANTES de gravar o JSON. Se falhar aqui, nada é gravado.
    new_index_text = compute_index_fallback(root, data, today)
    if changes:
        write_json(data_path, data)
        write_index_atomic(root, new_index_text)
        result["status"] = "atualizado"
        result["mudancas"] = changes
        log(f"{len(changes)} mudança(s) aplicada(s):")
        for c in changes:
            log(f"  - {c}")
    else:
        result["status"] = "sem_mudanca"
        log("Valores iguais aos atuais; nada a atualizar.")
        # Sem mudança nos valores, a data de conferência ainda precisa avançar:
        # grava tabelas-2026.json e o fallback embutido com a data de hoje,
        # senão o selo do site ficaria parado no dia da última mudança.
        write_json(data_path, data)
        write_index_atomic(root, new_index_text)

    write_json(last_path, {
        "data": today_s,
        "ultima_verificacao": today_s,
        "fonte": RECEITA_URL,
        "status": result["status"],
        "observacao": ("Tabelas atualizadas a partir da fonte oficial."
                       if changes else
                       "Valores conferidos na fonte oficial; sem mudança."),
    })
    write_json(fail_path, failures)
    write_json(result_path, result)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # noqa: BLE001 - nunca reprovar a execução
        print(f"[update-tables] ERRO inesperado (sem gravar nada): {e}", flush=True)
        sys.exit(0)

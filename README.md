# Impostos no Brasil

Site simples e sem cadastro sobre impostos no Brasil: valores, porcentagens,
simuladores e comparação com anos anteriores.

**Site no ar:** https://switzg.github.io/impostos-no-brasil/

> O GitHub Pages ainda precisa ser ativado, se ainda não estiver:
> repositório → **Settings → Pages** → **Build and deployment → Source:
> Deploy from a branch** → branch **main**, pasta **/(root)** → Save.
> Depois disso, o site passa a ser servido em
> https://switzg.github.io/impostos-no-brasil/

## O que tem no site

- **Simulador de salário líquido (CLT):** informe o salário bruto e veja o
  desconto do INSS (tabela progressiva de 2026) e o IR retido na fonte,
  com a nova isenção até R$ 5.000 e a redução decrescente até R$ 7.350
  (Lei nº 15.270/2025), comparando com as regras de 2025.
- **Simulador MEI:** DAS mensal de 2026 por tipo de atividade (comércio e
  indústria R$ 82,05; serviços R$ 86,05; comércio e serviços R$ 87,05).
- **Simulador Simples Nacional:** anexos I a V, alíquota nominal, alíquota
  efetiva e valor do DAS do mês, com Fator R.
- **ICMS por estado:** alíquota embutida por estado sobre um valor de compra.
- **Comparação histórica:** carga tributária, salário mínimo e faixa de
  isenção do IR ao longo dos anos.
- **Tabelas oficiais e cronograma da reforma tributária.**

Tudo roda no navegador: nenhum dado digitado nos simuladores é enviado ou
salvo. Não há login nem cadastro.

## Fontes

- Receita Federal — Tabelas de tributação 2026:
  https://www.gov.br/receitafederal/pt-br/assuntos/meu-imposto-de-renda/tabelas/2026
- INSS — Tabela de contribuição mensal 2026 (Portaria Interministerial
  MPS/MF nº 13, de 09/01/2026)
- Lei Complementar nº 123/2006 (Simples Nacional)
- Lei nº 15.270/2025 (redução do IRPF 2026)
- Decreto nº 12.797/2025 (salário mínimo 2026: R$ 1.621,00)

As tabelas de referência do site estão em `data/tabelas-2026.json`,
conferidas em **09/12/2026**. Os valores são estimativas a partir das
fontes oficiais e não substituem o cálculo oficial nem consultoria
tributária ou contábil.

## Como funciona a verificação diária

O arquivo `.github/workflows/check-taxes.yml` roda todo dia de graça
(GitHub Actions, em repositório público) e confere a página oficial de
tabelas da Receita Federal:

- **Se nada mudou:** só atualiza `data/last-check.json` com a data da
  verificação.
- **Se algum valor-chave sumir da página oficial:** abre uma issue com o
  rótulo `revisao-tabelas` para revisão humana. **Nenhum número é
  publicado automaticamente** — a mudança só entra no site depois de
  conferida e aprovada.

Para rodar a verificação fora do horário, vá em **Actions → Verificação
diária das tabelas → Run workflow**.

## Arquivos

- `index.html` — o site completo (página estática).
- `data/tabelas-2026.json` — tabelas de 2026 com fontes e data de
  verificação.
- `data/last-check.json` — registro da última verificação diária
  (criado pela rotina automática).
- `.github/workflows/check-taxes.yml` — rotina diária de verificação.

"""
Parser Adonai — formato SuasVendas (sistema de terceiro).
Empresa sempre = 2 (Distribuidora), pois não há CNPJ de fornecedor
identificável neste formato.

IMPORTANTE: SuasVendas sempre fatura na mesma unidade do pedido
original, nunca convertendo — o cliente exige a nota fiscal na mesma
unidade pedida.

09/12/2026 — ITENS EM CAIXA
  O pedido mudou: linguiça e feijoada passaram a vir em CAIXAS com preço
  POR CAIXA (ex.: "LINGUICA ... (CX C/25)  4,000  R$ 270,000  1.080,00" =
  4 caixas a R$ 270), mas na mesma coluna "Peso (Kg)" dos demais. O parser
  tratava tudo como kg e saía "4 kg a R$ 270/kg". Agora quem decide é o
  Perfil, item a item, como nos outros parsers SuasVendas: Unid. Fat. (col
  H) = 'cx' -> a quantidade é nº de caixas (kg = caixas x Kg/Cx) e o preço
  é por caixa; senão, kg.
"""

__cliente_nome__ = "Adonai Atacadista"

import io
import re
import pdfplumber
from perfil import processar_item, match_perfil


def parse(pdf_bytes, produtos):
    filiais = []
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        txt = '\n'.join(p.extract_text() or '' for p in pdf.pages)

    def fm(pat):
        m = re.search(pat, txt, re.I)
        return m.group(1).strip() if m else ''

    # Nº do pedido: usa o do RODAPÉ (Observação -> 'Pedido: NNNNNN'), que é o
    # número que o Henrique controla; cai no Nº do cabeçalho só se faltar
    # (alguns pedidos não trazem essa linha no rodapé, só uma observação livre).
    pedidoNum = (fm(r'Observaç[ãa]o\s*Pedido:\s*(\d+)')
                 or fm(r'\bPedido:\s*(\d+)')
                 or fm(r'Informações sobre PEDIDO.*?Nº\s*(\d+)'))
    dataPedido = fm(r'Data da Venda:\s*([\d/]+)')
    cnpj = fm(r'CNPJ/CPF:\s*([\d./\-]+)')
    filial_m = re.search(r'Endereço:\s*(.+?)CEP', txt)
    filial = filial_m.group(1).strip().rstrip(',') if filial_m else 'ADONAI'
    endereco = filial_m.group(1).strip() if filial_m else ''

    # itens: Seq  Cód  Nome  [colunas variáveis: Qtde/IPI%/Peso]  Preço/Kg  Total
    # Formatos antigos traziam Qtde+IPI%+Peso antes do preço; o formato atual
    # (14/09/2026 em diante) só traz "Peso (Kg)". Por isso ancoramos pelo "R$"
    # e capturamos apenas o ÚLTIMO número antes dele — funciona nos dois casos
    # sem precisar detectar qual formato é.
    reItem = re.compile(
        r'(\d+)\s+(\d+(?:-\d+)?)\s+([A-ZÁÉÍÓÚÂÊÎÔÛÃÕÇ][^\n]+?)\s+'
        r'(?:[\d.,]+\s+)*([\d.,]+)\s+R\$\s*([\d,.]+)\s+([\d,.]+)',
        re.M
    )
    itens = []
    for m in reItem.finditer(txt):
        nome = m.group(3).strip()
        qtde_ped = float(m.group(4).replace('.', '').replace(',', '.'))
        preco = float(m.group(5).replace('.', '').replace(',', '.'))
        total = float(m.group(6).replace('.', '').replace(',', '.'))
        # qtde e preço direto do PDF; a unidade (kg ou caixa) vem do Perfil
        pf = match_perfil(nome, produtos)
        emb_tipo = 'CX' if (pf and str(pf.get('unidFat', '')).lower() == 'cx') else 'KG'
        it = processar_item(m.group(2), nome, emb_tipo, 1, qtde_ped, preco, total, produtos)
        itens.append(it)

    if itens:
        filiais.append({'filial': 'PADRE MIGUEL', 'pedidoNum': pedidoNum, 'cnpj': cnpj,
                         'endereco': endereco, 'dataPedido': dataPedido, 'dataEntrega': '',
                         'condPgto': '', 'empresa': 2, 'itens': itens})
    return filiais

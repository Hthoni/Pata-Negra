"""
Parser DOM Atacarejo — formato TOTVS, multi-filial.
Páginas por filial VARIAM (1 ou 2) — agrupadas dinamicamente pelo Nº do
pedido repetido no cabeçalho de cada página (ver FIX 26/08/2026 abaixo).

CONVENÇÃO (11/08/2026): o nome do produto usado pro matching é SÓ o
fragmento que aparece na MESMA linha do código/valores (antes da coluna
Emb. KG/CX) — nunca o nome completo reconstruído das linhas de baixo.
Isso evita qualquer lógica de "juntar continuação + cortar REF" (frágil,
gera exceção atrás de exceção conforme cada produto quebra de um jeito
diferente entre as linhas). O perfil precisa cadastrar o produto com esse
MESMO fragmento curto — ver lista de referência no fim do arquivo.

11/12/2026 — LINHAS QUEBRADAS (pedido 705757 em diante)
  O TOTVS passou a quebrar o nome mais cedo. Dois efeitos:
  1) Sobra uma linha só com o número do REF ("REF:" / "53") logo antes do
     item seguinte. O regex aceitava QUALQUER espaço em branco entre as
     colunas, e isso inclui quebra de
     linha: o "53" virava o código, o código de verdade virava a sequência
     e o nome saía "219465 COPA LOMBO" -> "Produto não cadastrado". Agora
     as colunas são separadas só por espaço/tab, sempre na MESMA linha.
  2) O fragmento da linha ficou mais curto em alguns produtos ("BACON" em
     vez de "BACON BARRIGA", "BARRIGA"/"MASCARA" sem o "SUINA"). Quando o
     fragmento sozinho não existe no Perfil, o parser acrescenta as
     primeiras palavras da linha de baixo, uma a uma, até bater EXATAMENTE
     com um nome do Perfil. Continua sendo casamento exato — nada de
     aproximação — e o layout antigo segue funcionando sem mudar o Perfil.
  Os itens passam a ser lidos de todas as páginas do pedido (antes só da
  primeira).
"""

__cliente_nome__ = "DOM Atacarejo"

import io
import re
import pdfplumber
from perfil import processar_item, match_perfil



def _paginas_texto(pdf):
    """Extrai o texto de cada página e FECHA a página em seguida.

    FIX (16/09/2026): '[p.extract_text() for p in pdf.pages]' mantém a
    estrutura de todas as páginas viva na memória até o fim -- medido num
    pedido real do Atacadão (36 págs): +444 MB assim, +14 MB fechando cada
    página, texto idêntico. Foi o que derrubou a instância do Cloud Run
    (limite 512 MB, OOM aos 5 s, 'Failed to fetch' e nenhum pedido criado)."""
    textos = []
    for p in pdf.pages:
        textos.append(p.extract_text() or '')
        p.close()
    return textos

def parse(pdf_bytes, produtos):
    filiais = []
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        paginas_txt = _paginas_texto(pdf)

    # Agrupa páginas pelo Nº do pedido repetido no cabeçalho ("PEDIDO DE
    # COMPRAS NNNNNN/X"). FIX (26/08/2026): o PDF NÃO tem sempre 2 páginas
    # por filial -- pedido curto cabe numa página só (itens+totais+
    # assinatura); pedido longo estoura pra uma 2ª página (repete cabeçalho
    # + assinatura, sem itens novos). O código antigo assumia par fixo
    # (0,1)/(2,3)/... e desalinhava a cada filial de 1 página só, perdendo
    # a filial seguinte inteira (derrubou 15 de 26 filiais num teste real).
    grupos = []
    pedido_atual = None
    for txt in paginas_txt:
        m = re.search(r'PEDIDO DE COMPRAS\s+(\d{5,7}/[A-Z])', txt)
        num = m.group(1) if m else None
        if num and num == pedido_atual:
            grupos[-1].append(txt)
        else:
            grupos.append([txt])
            pedido_atual = num

    for paginas in grupos:
        txt1 = paginas[0]
        txt_all = '\n'.join(paginas)
        lines = txt1.split('\n')

        def fm(pat, txt=txt_all):
            m = re.search(pat, txt, re.I)
            return m.group(1).strip() if m else ''

        pedidoNum = fm(r'(\d{5,7}/[CL])')
        filial = ''
        for ln in lines:
            if 'DOM ATACAREJO SA' in ln:
                filial = re.sub(r'\s+R\..*$', '', re.sub(r'.*DOM ATACAREJO SA\s+', '', ln)).strip()
                break
        cnpj = ''
        for ln in lines:
            found = re.findall(r'\d{2}\.\d{3}\.\d{3}\s*/\s*\d{4}\s*-\s*\d{2}', ln)
            if len(found) >= 2:
                cnpj = found[1]
                break
            elif len(found) == 1:
                cnpj = found[0]
                break
        endereco = ''
        for i, ln in enumerate(lines):
            if 'ENDEREÇO PARA ENTREGA' in ln:
                for j in range(i + 1, min(i + 5, len(lines))):
                    if lines[j].startswith('Endereço'):
                        endereco = re.split(r'\s{2,}', lines[j].replace('Endereço', '').strip())[0].strip()
                        break
                break
        dataPedido = fm(r'Data da emiss[aã]o\s+([\d/]+)')
        dataEntrega = fm(r'Previs[aã]o de entrega\s+([\d/]+)')
        condPgto = fm(r'Prazo para pagamento\s+(\d+)')
        if condPgto:
            condPgto += ' dias'

        # Nome = só a mesma linha, até a coluna Emb. (KG|CX). Sem
        # reconstrução das linhas de continuação — ver docstring.
        # FIX (04/11/2026): o Cod Forn era \d{5,6} -- a LING MINEIRA veio
        # com código "9" (1 dígito) e a linha era descartada EM SILÊNCIO
        # (mesmo bug do Germans, 10/09). Nunca limitar dígitos do código:
        # quem ancora a linha é Seq (6 dígitos) + coluna Emb. (KG|CX).
        # FIX (11/12/2026): colunas separadas por [ \t]+ (nunca \s+, que casa
        # quebra de linha) e leitura linha a linha — ver docstring.
        reItem = re.compile(r'^(\d+)[ \t]+\d{5,}[ \t]+(.+?)[ \t]+(KG|CX)[ \t]+(\d+)[ \t]+([\d,.]+)[ \t]+([\d,.]+)[ \t]+([\d,.]+)')
        itens = []
        linhas_all = txt_all.split('\n')
        for idx, ln in enumerate(linhas_all):
            m = reItem.match(ln.strip())
            if not m:
                continue
            nome_raw = re.sub(r'\s+', ' ', m.group(2)).strip()
            if match_perfil(nome_raw, produtos) is None and idx + 1 < len(linhas_all):
                # fragmento curto demais: completa com as primeiras palavras
                # da linha de baixo até bater exatamente com o Perfil
                prox = linhas_all[idx + 1].strip()
                if not reItem.match(prox) and not prox.startswith('TOTAIS'):
                    tentativa = nome_raw
                    for palavra in prox.split()[:4]:
                        tentativa += ' ' + palavra
                        if match_perfil(tentativa, produtos) is not None:
                            nome_raw = tentativa
                            break
            qtde_ped = float(m.group(5).replace('.', '').replace(',', '.'))
            preco = float(m.group(6).replace('.', '').replace(',', '.'))
            total = float(m.group(7).replace('.', '').replace(',', '.'))
            it = processar_item(int(m.group(1)), nome_raw, m.group(3),
                                 int(m.group(4)), qtde_ped, preco, total, produtos)
            itens.append(it)

        if filial and itens:
            filiais.append({'filial': filial, 'pedidoNum': pedidoNum, 'cnpj': cnpj,
                             'endereco': endereco, 'dataPedido': dataPedido, 'dataEntrega': dataEntrega,
                             'condPgto': condPgto, 'empresa': 2, 'itens': itens})
    return filiais

"""
Pata Negra — Sistema de Processamento de Pedidos
# rebuild trigger summer
Servidor Flask: recebe pedidos de clientes em PDF, faz o parsing,
e gera Excel (upload interno) + PDF (expedição) padronizados.

Arquitetura modular:
  storage.py    -> persistência de perfis no Google Cloud Storage
  perfil.py     -> leitura do Perfil Excel + matching de produtos
  excel_gen.py  -> geração do Excel de upload
  pdf_gen.py    -> geração do PDF de expedição
  parsers/      -> um parser por cliente (isolados entre si)
"""
from flask import Flask, request, jsonify, send_file
import openpyxl
import io
import base64
import datetime
import traceback
from flask_cors import CORS

from storage import perfil_existe, salvar_perfil, carregar_perfil_bytes, perfil_filename, salvar_romaneio, listar_romaneios, deletar_romaneio, salvar_pedido_pdf, carregar_pedido_pdf, salvar_pedido_excel, carregar_pedido_excel, salvar_geofence, listar_geofences, deletar_geofence, salvar_master, master_existe, carregar_master_bytes, atualizar_status_romaneio, salvar_entrega, carregar_entrega, listar_entregas, deletar_entrega, registrar_desfecho_entrega, salvar_estoque, carregar_estoque, carregar_usuarios, salvar_usuarios, hash_senha, verifica_senha, registrar_login, criar_sessao, validar_sessao, encerrar_sessao
from perfil import ler_perfil, ler_filiais, buscar_filial, ler_operadores
from excel_gen import gerar_excel
from pdf_gen import gerar_pdf, _kg_pdf, gerar_pdf_totais
import master

import re
import re as _re
def _normaliza_cnpj(cnpj):
    """Remove formatação do CNPJ, deixando só dígitos. Definida aqui
    localmente pra não depender da versão do perfil.py no servidor."""
    return _re.sub(r'\D', '', str(cnpj or ''))


def _pacotes_por_caixa(embalagem):
    """FIX (29/07/2026): extrai o N de 'CX-N' (ex.: 'CX-40' -> 40), usado
    para converter itens vendidos em PACOTE ('pct') de nº de pacotes para
    kg reais. None se não achar um padrão CX-N na embalagem."""
    m = re.search(r'CX[-\s]?(\d+)', str(embalagem or '').upper())
    return int(m.group(1)) if m else None


import importlib
import pkgutil
import parsers
from avulso import ler_faturamento_avulso, calc_item_avulso
from motoristas import ler_motoristas
from storage import limpar_romaneios_entregues, arquivar_romaneios_entregues, buscar_romaneio_historico, _arquivar_um_romaneio, listar_romaneios_historico, deletar_romaneio_completo
import whatsapp

_CLIENTE_AVULSO_KEY = '_avulso_faturamento'
_MOTORISTAS_KEY = '_motoristas'

app = Flask(__name__)
CORS(app)

# Controle de validade das lojas Guanabara (NOVO 13/11/2026) — módulo
# separado, login próprio, rotas /validade/*. Ver server/validade.py.
import validade
app.register_blueprint(validade.bp)

# Descoberta automática de parsers: qualquer módulo em parsers/ que
# exponha uma função parse() é registrado automaticamente.
# O nome de exibição pode ser definido como __cliente_nome__ no módulo;
# caso contrário usa o nome do módulo com capitalização automática.
CLIENTES = {}
for _info in pkgutil.iter_modules(parsers.__path__):
    if _info.name.startswith('_'):
        continue
    try:
        _mod = importlib.import_module(f'parsers.{_info.name}')
        if not hasattr(_mod, 'parse'):
            continue
        _nome = getattr(_mod, '__cliente_nome__', _info.name.replace('_', ' ').title())
        CLIENTES[_info.name] = {'nome': _nome, 'parse': _mod.parse}
    except Exception as _e:
        print(f'[WARN] parser {_info.name} não carregado: {_e}')

# Registro de clientes sem PDF (pedido lançado manualmente no popup, ex:
# pedidos por telefone/WhatsApp). Mesma chave usada em /perfil/<cliente> e
# nos endpoints /operadores, /filiais, /produtos e /processar-manual abaixo.
# multiFilial=True: cliente tem várias lojas (tabela M:N:O:P:Q do Perfil),
# o popup pede pra escolher a filial pelo nome.
# multiFilial=False: cliente tem CNPJ/endereço único — vem direto do
# cabeçalho do Perfil (linhas 3-6), sem seleção nenhuma no popup.
CLIENTES_MANUAIS = {
    'guanabara_lojas': {'nome': 'Guanabara Lojas', 'multiFilial': True},
    'mundial_lojas': {'nome': 'Mundial Lojas', 'multiFilial': True},
    'guanabara_central': {'nome': 'Guanabara Central', 'multiFilial': False},
    'mundial_central': {'nome': 'Mundial Central', 'multiFilial': False},
    'prezunic': {'nome': 'Prezunic', 'multiFilial': False},
    'soberano': {'nome': 'Soberano', 'multiFilial': True},
    'publix': {'nome': 'Publix', 'multiFilial': True},
    # GPA (03/11/2026): deixou de mandar PDF — parser gpa.py removido, pedido
    # agora é lançado no formulário, no modelo do Guanabara Central (CD único).
    'gpa': {'nome': 'GPA', 'multiFilial': False},
}


def _cliente_meta(cliente):
    """Meta do cliente para o fluxo manual, aceitando tanto clientes só-manuais
    quanto clientes com parser (que agora tambem podem lancar pedido manual).
    Parser assume multiFilial=True (tem varias lojas no Perfil)."""
    if cliente in CLIENTES_MANUAIS:
        return CLIENTES_MANUAIS[cliente]
    if cliente in CLIENTES:
        return {'nome': CLIENTES[cliente]['nome'], 'multiFilial': True}
    return None


def _gerar_arquivos_por_empresa(dados, filiais, logo_bytes=None):
    """Detecta split por empresa (produtos de Indústria e Distribuidora no
    mesmo pedido) e gera os pares Excel+PDF correspondentes. Compartilhado
    entre /processar (pedidos parseados de PDF) e /processar-manual
    (pedidos lançados na tela, sem PDF) — a lógica de split não depende de
    como os itens chegaram, só do campo 'empresa' de cada item."""
    empresas_nos_itens = set(
        it.get('empresa') or dados.get('empresa', 2)
        for f in filiais for it in f['itens']
    )
    empresas_nos_itens.discard(None)
    if not empresas_nos_itens:
        empresas_nos_itens = {dados.get('empresa', 2)}

    arquivos = []
    eb_simples = pb_simples = None  # guarda o único par gerado quando não há split, p/ reaproveitar
    for emp_split in sorted(empresas_nos_itens):
        override = emp_split if len(empresas_nos_itens) > 1 else None
        eb = gerar_excel(dados, empresa_override=override)
        pb = gerar_pdf(dados, empresa_override=override, logo_bytes=logo_bytes)
        if len(empresas_nos_itens) == 1:
            eb_simples, pb_simples = eb, pb
        label = ('Indústria' if emp_split == 1 else 'Distribuidora') if len(empresas_nos_itens) > 1 else ''
        arquivos.append({
            'empresa': emp_split,
            'label': label,
            'excel': base64.b64encode(eb).decode(),
            'pdf': base64.b64encode(pb).decode(),
        })
    return arquivos, eb_simples, pb_simples, len(empresas_nos_itens) > 1


@app.route('/romaneios')
def get_romaneios():
    """Lista romaneios para o mapa/pedidos (sem os itens, p/ payload leve).
    Por padrao devolve os ATIVOS (pendente + em_rota). ?status=entregue,falhou
    devolve o historico."""
    try:
        filtro = request.args.get('status')
        alvos = set(s.strip() for s in filtro.split(',')) if filtro else {'pendente', 'em_rota'}
        roms = listar_romaneios()
        out = []
        for r in roms:
            r.setdefault('status', 'pendente')
            if r.get('status') in alvos:
                r.pop('itens', None)
                out.append(r)
        return jsonify(out)
    except Exception as e:
        return jsonify({'erro': str(e)}), 500


@app.route('/simular-totais', methods=['POST'])
def simular_totais():
    """Recebe IDs de romaneios do simulador, soma kg fisico por nome MASTER
    e devolve um PDF (lista de producao consolidada + pedidos incluidos)."""
    body = request.get_json(silent=True) or {}
    ids = body.get('ids', [])
    if not ids:
        return jsonify({'erro': 'Nenhum pedido selecionado'}), 400
    try:
        idx = {r['id']: r for r in listar_romaneios()}
        # FIX (09/09/2026): desde que romaneios entregues são arquivados NA
        # HORA (não ficam mais no bucket ativo), "Detalhar totais" de uma
        # entrega já finalizada não achava mais nada aqui -- completa com o
        # histórico só pros IDs que faltaram (não escaneia o histórico à toa
        # quando tudo já foi achado no ativo).
        faltantes = [rid for rid in ids if rid not in idx]
        if faltantes:
            hist_idx = {r['id']: r for r in listar_romaneios_historico()}
            for rid in faltantes:
                if rid in hist_idx:
                    idx[rid] = hist_idx[rid]
        agregado = {}     # nome_master -> kg
        sem_codigo = {}   # nome_cliente -> kg (itens sem codigo ou nao mapeados)
        pedidos_incl = []
        sem_itens = 0
        for rid in ids:
            r = idx.get(rid)
            if not r:
                continue
            pedidos_incl.append({'cliente': r.get('clienteNome') or r.get('cliente') or '',
                                 'filial': r.get('filial', '')})
            its = r.get('itens')
            if not its:
                sem_itens += 1
                continue
            for it in its:
                cod = str(it.get('cod') or '').strip()
                kg = float(it.get('kg') or 0)
                nome_cli = str(it.get('nome') or '').strip()
                nome = master.nome_master(cod, '') if cod else ''
                if nome:
                    agregado[nome] = agregado.get(nome, 0) + kg
                else:
                    chave = nome_cli or ('cod ' + cod if cod else '(sem nome)')
                    sem_codigo[chave] = sem_codigo.get(chave, 0) + kg
        produtos = [{'nome': n, 'kg': round(k, 1), 'alerta': False} for n, k in agregado.items()]
        produtos += [{'nome': n + '  (SEM CODIGO)', 'kg': round(k, 1), 'alerta': True} for n, k in sem_codigo.items()]
        produtos.sort(key=lambda p: p['nome'].lower())
        meta = {
            'data': datetime.datetime.utcnow().strftime('%d/%m/%Y %H:%M') + ' UTC',
            'nPedidos': len(pedidos_incl),
            'totalKg': round(sum(p['kg'] for p in produtos), 1),
            'semItens': sem_itens,
            'titulo': (body.get('titulo') or '').strip(),  # ex.: 'Relatório de Pedidos em Rota'
        }
        pdf = gerar_pdf_totais(produtos, pedidos_incl, meta)
        return send_file(io.BytesIO(pdf), mimetype='application/pdf',
                         as_attachment=False, download_name='simulacao_totais.pdf')
    except Exception as e:
        traceback.print_exc()
        return jsonify({'erro': str(e)}), 500


@app.route('/demandas')
def demandas():
    """Demanda de produção: soma o kg físico por produto (nome master) dos
    pedidos PENDENTES (em rota não entram), na ordem da planilha master.
    Opcional ?clientes=A,B para filtrar. Devolve também a raiz de cada produto
    (para o subtotal por agrupamento) e a lista de clientes disponível."""
    try:
        filtro = request.args.get('clientes')
        alvos = set(s.strip() for s in filtro.split('|') if s.strip()) if filtro else None

        pend = [r for r in listar_romaneios() if (r.get('status') or 'pendente') == 'pendente']
        clientes = sorted(set((r.get('clienteNome') or r.get('cliente') or '—') for r in pend))

        agregado = {}   # nome_master -> kg
        for r in pend:
            cli = r.get('clienteNome') or r.get('cliente') or '—'
            if alvos is not None and cli not in alvos:
                continue
            for it in (r.get('itens') or []):
                cod = str(it.get('cod') or '').strip()
                kg = float(it.get('kg') or 0)
                if not cod:
                    continue
                nome = master.nome_master(cod, '')
                if nome:
                    agregado[nome] = agregado.get(nome, 0) + kg

        ordem = master.get_ordem()
        linhas = [{'nome': n, 'raiz': master.raiz(n), 'vol': round(agregado.get(n, 0), 1)} for n in ordem]
        total = round(sum(l['vol'] for l in linhas), 1)
        return jsonify({'ordem': linhas, 'clientes': clientes, 'totalGeral': total})
    except Exception as e:
        traceback.print_exc()
        return jsonify({'erro': str(e)}), 500


@app.route('/estoque', methods=['GET'])
def get_estoque():
    """Estoque atual de produtos acabados (por nome master)."""
    try:
        return jsonify(carregar_estoque())
    except Exception as e:
        return jsonify({'erro': str(e)}), 500


@app.route('/estoque', methods=['POST'])
def set_estoque():
    """Salva o estoque. Body: {itens: {nome_master: kg}}. Carimba data/hora."""
    body = request.get_json(silent=True) or {}
    itens = body.get('itens') or {}
    try:
        limpo = {}
        for nome, kg in itens.items():
            try:
                v = float(kg)
            except (TypeError, ValueError):
                v = 0
            if v:
                limpo[nome] = v
        dados = {'itens': limpo, 'atualizadoEm': datetime.datetime.utcnow().isoformat()}
        salvar_estoque(dados)
        return jsonify({'ok': True, 'atualizadoEm': dados['atualizadoEm']})
    except Exception as e:
        traceback.print_exc()
        return jsonify({'erro': str(e)}), 500


@app.route('/embarque')
def embarque():
    """Painel de embarque: por produto (ordem da master, linha a linha),
    o estoque de produtos acabados, o volume a EMBARCAR (pedidos das entregas
    em PLANEJAMENTO — as já despachadas/em rota saem da conta, pois já deixaram
    a fábrica) e o quanto falta produzir (embarcar - estoque, mínimo 0).
    A key da resposta segue 'emRota' por compatibilidade com o front."""
    try:
        # pedidos das entregas ativas em planejamento (em rota já foi embarcado)
        ids_plan = set()
        for e in listar_entregas():
            if e.get('status', 'em_andamento') == 'finalizada':
                continue
            if (e.get('fase') or 'planejamento') != 'planejamento':
                continue
            for pid in e.get('pedidoIds', []):
                ids_plan.add(pid)
        agregado = {}
        for r in listar_romaneios():
            if r.get('id') not in ids_plan:
                continue
            for it in (r.get('itens') or []):
                cod = str(it.get('cod') or '').strip()
                kg = float(it.get('kg') or 0)
                if not cod:
                    continue
                nome = master.nome_master(cod, '')
                if nome:
                    agregado[nome] = agregado.get(nome, 0) + kg

        est = carregar_estoque()
        estoque_itens = est.get('itens', {})
        ordem = master.get_ordem()
        linhas = []
        total_falta = 0
        for n in ordem:
            emr = round(agregado.get(n, 0), 1)
            estq = round(float(estoque_itens.get(n, 0)), 1)
            falta = emr - estq
            if falta < 0:
                falta = 0
            total_falta += falta
            linhas.append({'nome': n, 'estoque': estq, 'emRota': emr, 'falta': round(falta, 1)})
        return jsonify({'linhas': linhas, 'totalFalta': round(total_falta, 1),
                        'atualizadoEm': est.get('atualizadoEm')})
    except Exception as e:
        traceback.print_exc()
        return jsonify({'erro': str(e)}), 500



@app.route('/romaneio/<romaneio_id>', methods=['DELETE'])
def delete_romaneio(romaneio_id):
    """Marca pedido como entregue deletando o pin do mapa."""
    try:
        ok = deletar_romaneio(romaneio_id)
        if ok:
            return jsonify({'ok': True})
        return jsonify({'erro': 'Romaneio não encontrado'}), 404
    except Exception as e:
        return jsonify({'erro': str(e)}), 500


@app.route('/romaneio/<romaneio_id>/status', methods=['POST'])
def set_status_romaneio(romaneio_id):
    """Atualiza o status do pedido sem apagar: pendente/em_rota/entregue/falhou.
    Substitui o antigo DELETE do botao 'Entregue' (agora arquiva em vez de destruir)."""
    body = request.get_json(silent=True) or {}
    novo = (body.get('status') or '').strip()
    if novo not in ('pendente', 'em_rota', 'entregue', 'falhou'):
        return jsonify({'erro': 'status invalido'}), 400
    try:
        # descobre se o pedido está numa entrega (para registrar o desfecho lá)
        idx = {r['id']: r for r in listar_romaneios()}
        rom = idx.get(romaneio_id)
        entrega_id = rom.get('entregaId') if rom else None

        if novo == 'falhou':
            # falha: pedido volta para PENDENTE (mantém data original), registra a falha.
            ok = atualizar_status_romaneio(romaneio_id, 'pendente', falha=True)
            resultado = 'pendente'
        else:
            ok = atualizar_status_romaneio(romaneio_id, novo)
            resultado = novo
        if not ok:
            return jsonify({'erro': 'Romaneio não encontrado'}), 404

        # NOVO (09/09/2026): assim que vira 'entregue', arquiva NA HORA pro
        # bucket de histórico -- não espera limpeza periódica nenhuma. O
        # bucket ativo (que listar_romaneios() varre o tempo todo) nunca
        # mais acumula pedido entregue, e nada se perde (só muda de lugar).
        if novo == 'entregue':
            try:
                _arquivar_um_romaneio(romaneio_id)
            except Exception as _e:
                print(f'[WARN] falha ao arquivar romaneio {romaneio_id} na hora: {_e}')

        # se estava numa entrega e o desfecho é definitivo, registra e arquiva se esvaziou
        finalizada = False
        if entrega_id and novo in ('entregue', 'falhou'):
            snap = {'cliente': (rom.get('clienteNome') or rom.get('cliente') or ''),
                    'filial': rom.get('filial', ''), 'kg': rom.get('kgPlanejados', 0)}
            _, finalizada = registrar_desfecho_entrega(entrega_id, romaneio_id, novo, snap)
        return jsonify({'ok': True, 'status': resultado, 'entregaFinalizada': finalizada})
    except Exception as e:
        traceback.print_exc()
        return jsonify({'erro': str(e)}), 500


@app.route('/entregas', methods=['GET'])
def get_entregas():
    """Lista entregas. Por padrão as ativas (em_andamento). ?fase=planejamento|em_rota
    filtra as ativas por fase (entrega sem fase conta como 'planejamento').
    ?status=finalizada devolve o histórico (últimos 20 dias)."""
    try:
        filtro = (request.args.get('status') or 'em_andamento').strip()
        fase = (request.args.get('fase') or '').strip()
        todas = listar_entregas()
        if filtro == 'finalizada':
            limite = datetime.datetime.utcnow() - datetime.timedelta(days=20)
            out = []
            for e in todas:
                if e.get('status') != 'finalizada':
                    continue
                try:
                    fim = datetime.datetime.fromisoformat(e.get('finalizadaEm', ''))
                    if fim >= limite:
                        out.append(e)
                except Exception:
                    out.append(e)
            out.sort(key=lambda x: x.get('finalizadaEm', ''), reverse=True)
            return jsonify(out)
        # ativas: em_andamento (default) — trata ausência de status como ativa
        ativas = [e for e in todas if e.get('status', 'em_andamento') != 'finalizada']
        if fase:
            ativas = [e for e in ativas if (e.get('fase') or 'planejamento') == fase]
        return jsonify(ativas)
    except Exception as e:
        return jsonify({'erro': str(e)}), 500


@app.route('/entregas', methods=['POST'])
def criar_entrega():
    """Cria uma entrega a partir de uma seleção do simulador.
    Body: {nome, pedidoIds:[...]}. Marca cada pedido como em_rota (com trava:
    pedido que ja esta em outra entrega e recusado)."""
    body = request.get_json(silent=True) or {}
    nome = (body.get('nome') or '').strip()
    ids = body.get('pedidoIds') or []
    if not nome:
        return jsonify({'erro': 'Dê um nome à entrega'}), 400
    if not ids:
        return jsonify({'erro': 'Nenhum pedido selecionado'}), 400
    try:
        # trava: verifica se algum pedido ja esta em rota (em outra entrega)
        idx = {r['id']: r for r in listar_romaneios()}
        conflitos = []
        for pid in ids:
            r = idx.get(pid)
            if r and r.get('status') == 'em_rota':
                conflitos.append({'id': pid, 'entrega': r.get('entregaNome', '?'),
                                  'cliente': r.get('clienteNome') or r.get('cliente'),
                                  'filial': r.get('filial', '')})
        if conflitos:
            return jsonify({'erro': 'Há pedidos já em outra entrega', 'conflitos': conflitos}), 409

        eid = f"ENT-{datetime.datetime.utcnow().strftime('%Y%m%d-%H%M%S')}"
        telefone_motorista_novo = (body.get('telefoneMotorista') or '').strip()
        # NOVO (23/08/2026) - trava de conflito: motorista não pode estar em
        # 2 entregas ativas ao mesmo tempo. Libera qualquer outra entrega
        # que já tivesse esse motorista, ANTES de criar esta.
        if telefone_motorista_novo:
            _liberar_motorista_conflito(telefone_motorista_novo, exceto_id=eid)
        entrega = {'id': eid, 'nome': nome, 'criadaEm': datetime.datetime.utcnow().isoformat(),
                   'status': 'em_andamento', 'fase': 'planejamento', 'pedidoIds': ids,
                   # NOVO (22/08/2026) - canal WhatsApp (whatsapp.py)
                   'motorista': (body.get('motorista') or '').strip(),
                   'telefoneMotorista': telefone_motorista_novo}
        salvar_entrega(eid, entrega)
        # marca os pedidos como em_rota, carimbando a entrega
        for pid in ids:
            r = idx.get(pid)
            if not r:
                continue
            r['status'] = 'em_rota'
            r['entregaId'] = eid
            r['entregaNome'] = nome
            salvar_romaneio(pid, r)
        return jsonify({'ok': True, 'entrega': entrega})
    except Exception as e:
        traceback.print_exc()
        return jsonify({'erro': str(e)}), 500


@app.route('/entregas/<entrega_id>', methods=['DELETE'])
def excluir_entrega(entrega_id):
    """Desfaz uma entrega: devolve os pedidos para pendente e apaga a entrega."""
    try:
        ent = carregar_entrega(entrega_id)
        if not ent:
            return jsonify({'erro': 'Entrega não encontrada'}), 404
        idx = {r['id']: r for r in listar_romaneios()}
        for pid in ent.get('pedidoIds', []):
            r = idx.get(pid)
            if r and r.get('status') == 'em_rota':
                r['status'] = 'pendente'
                r.pop('entregaId', None)
                r.pop('entregaNome', None)
                salvar_romaneio(pid, r)
        deletar_entrega(entrega_id)
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'erro': str(e)}), 500


@app.route('/entregas/<entrega_id>/adicionar', methods=['POST'])
def adicionar_pedido_entrega(entrega_id):
    """Adiciona UM pedido a uma entrega já salva. Body: {pedidoId}.
    Marca o pedido em_rota carimbando a entrega. Trava: recusa se o pedido
    já está em outra entrega."""
    body = request.get_json(silent=True) or {}
    pid = (body.get('pedidoId') or '').strip()
    if not pid:
        return jsonify({'erro': 'pedidoId ausente'}), 400
    try:
        ent = carregar_entrega(entrega_id)
        if not ent:
            return jsonify({'erro': 'Entrega não encontrada'}), 404
        idx = {r['id']: r for r in listar_romaneios()}
        r = idx.get(pid)
        if not r:
            return jsonify({'erro': 'Pedido não encontrado'}), 404
        if r.get('status') == 'em_rota' and r.get('entregaId') != entrega_id:
            return jsonify({'erro': 'Pedido já está em outra entrega',
                            'entrega': r.get('entregaNome', '?')}), 409
        ids = ent.get('pedidoIds', [])
        if pid not in ids:
            ids.append(pid)
            ent['pedidoIds'] = ids
            salvar_entrega(entrega_id, ent)
        r['status'] = 'em_rota'
        r['entregaId'] = entrega_id
        r['entregaNome'] = ent.get('nome', '')
        salvar_romaneio(pid, r)
        return jsonify({'ok': True, 'entregaNome': ent.get('nome', '')})
    except Exception as e:
        traceback.print_exc()
        return jsonify({'erro': str(e)}), 500


@app.route('/entregas/<entrega_id>/remover', methods=['POST'])
def remover_pedido_entrega(entrega_id):
    """Remove UM pedido de uma entrega. Body: {pedidoId}. O pedido volta a
    pendente. Se a entrega ficar vazia, é apagada."""
    body = request.get_json(silent=True) or {}
    pid = (body.get('pedidoId') or '').strip()
    if not pid:
        return jsonify({'erro': 'pedidoId ausente'}), 400
    try:
        ent = carregar_entrega(entrega_id)
        if not ent:
            return jsonify({'erro': 'Entrega não encontrada'}), 404
        ids = [x for x in ent.get('pedidoIds', []) if x != pid]
        # devolve o pedido para pendente
        idx = {r['id']: r for r in listar_romaneios()}
        r = idx.get(pid)
        if r and r.get('status') == 'em_rota':
            r['status'] = 'pendente'
            r.pop('entregaId', None)
            r.pop('entregaNome', None)
            salvar_romaneio(pid, r)
        # entrega vazia -> apaga; senão salva
        if not ids:
            deletar_entrega(entrega_id)
            return jsonify({'ok': True, 'entregaVazia': True})
        ent['pedidoIds'] = ids
        salvar_entrega(entrega_id, ent)
        return jsonify({'ok': True, 'entregaVazia': False})
    except Exception as e:
        traceback.print_exc()
        return jsonify({'erro': str(e)}), 500


@app.route('/entregas/<entrega_id>/fase', methods=['POST'])
def set_fase_entrega(entrega_id):
    """Alterna a fase de uma entrega: 'planejamento' <-> 'em_rota'.
    'em_rota' = despachada (saiu da fábrica) -> deixa de contar no /embarque.
    Os pedidos continuam com status 'em_rota' nas duas fases (mapa/pedidos
    não mudam); a fase vive só na entrega."""
    body = request.get_json(silent=True) or {}
    nova = (body.get('fase') or '').strip()
    if nova not in ('planejamento', 'em_rota'):
        return jsonify({'erro': 'fase invalida'}), 400
    try:
        ent = carregar_entrega(entrega_id)
        if not ent:
            return jsonify({'erro': 'Entrega não encontrada'}), 404
        ent['fase'] = nova
        carimbo = datetime.datetime.utcnow().isoformat()
        if nova == 'em_rota':
            ent['despachadaEm'] = carimbo
        else:
            ent.pop('despachadaEm', None)
        salvar_entrega(entrega_id, ent)

        # NOVO (22/08/2026) - dispara as mensagens de despacho (canal WhatsApp)
        # só quando a entrega REALMENTE sai pra rota, e só se tiver motorista
        # definido (ver notificar_despacho_entrega -> pula tudo se não tiver).
        if nova == 'em_rota':
            try:
                whatsapp.notificar_despacho_entrega(ent)
            except Exception as _e:
                print(f'[WARN] falha ao notificar despacho da entrega {entrega_id}: {_e}')
        return jsonify({'ok': True, 'fase': nova})
    except Exception as e:
        traceback.print_exc()
        return jsonify({'erro': str(e)}), 500


def _empresas_da_filial(fd, dados):
    """Empresas de faturamento presentes nos itens da filial (1=Indústria,
    2=Distribuidora). Ex.: [2] só distribuidora; [1, 2] pedido dividido."""
    return sorted({(i.get('empresa') or dados.get('empresa', 2)) for i in fd.get('itens', [])})


def _persistir_arquivos_romaneio(rid, dados, fd, emps, logo_bytes=None):
    """Salva o PDF e o Excel do romaneio. Se a filial tem as DUAS empresas,
    salva um par por empresa (ids sufixados '{rid}__e{N}', com empresa_override)
    — pra bater com o split do index e servir NF separada por emitente. Com uma
    empresa só, salva um arquivo único ('{rid}'), como antes. O front decide se
    baixa 1 ou 2 arquivos pelo campo 'empresas' do romaneio."""
    try:
        if len(emps) > 1:
            for e in emps:
                salvar_pedido_pdf(f'{rid}__e{e}', gerar_pdf({**dados, 'filiais': [fd]}, empresa_override=e, logo_bytes=logo_bytes))
        else:
            salvar_pedido_pdf(rid, gerar_pdf({**dados, 'filiais': [fd]}, logo_bytes=logo_bytes))
    except Exception as _e:
        print(f'[WARN] falha ao salvar PDF do romaneio {rid}: {_e}')
    try:
        if len(emps) > 1:
            for e in emps:
                salvar_pedido_excel(f'{rid}__e{e}', gerar_excel({**dados, 'filiais': [fd]}, empresa_override=e))
        else:
            salvar_pedido_excel(rid, gerar_excel({**dados, 'filiais': [fd]}))
    except Exception as _e:
        print(f'[WARN] falha ao salvar Excel do romaneio {rid}: {_e}')


@app.route('/faturamento-avulso', methods=['POST'])
def upload_faturamento_avulso():
    """Sobe/atualiza a planilha de faturamento de clientes avulsos
    (CNPJ | Razão Social | Condição Pagto | Vendedor | Endereço)."""
    sess = _exige_escritorio()            # 05/12/2026 (2): exige login e registra quem enviou
    if not sess:
        return jsonify({'erro': _ERRO_LOGIN_EXCEL}), 401
    f = request.files.get('faturamento') or request.files.get('file')
    if not f:
        return jsonify({'erro': 'Envie o arquivo de faturamento'}), 400
    try:
        file_bytes = f.read()
        dados = ler_faturamento_avulso(file_bytes)  # valida o formato antes de salvar
        anterior = carregar_perfil_bytes(_CLIENTE_AVULSO_KEY) if perfil_existe(_CLIENTE_AVULSO_KEY) else None
        salvar_perfil(_CLIENTE_AVULSO_KEY, file_bytes, f.filename or 'faturamento_avulso.xlsx')
        _excel_registra(_CLIENTE_AVULSO_KEY, sess, f.filename or 'faturamento_avulso.xlsx', anterior)
        return jsonify({'ok': True, 'cnpjs': len(dados), 'mensagem': f'{len(dados)} CNPJs carregados'})
    except Exception as e:
        return jsonify({'erro': f'Não consegui ler a planilha: {e}'}), 400


@app.route('/faturamento-avulso/<cnpj>')
def buscar_faturamento_avulso(cnpj):
    """Busca os dados de faturamento de um CNPJ na planilha avulsa."""
    if not perfil_existe(_CLIENTE_AVULSO_KEY):
        return jsonify({'erro': 'Planilha de faturamento avulso ainda não foi cadastrada'}), 404
    try:
        dados = ler_faturamento_avulso(carregar_perfil_bytes(_CLIENTE_AVULSO_KEY))
        cnpj_norm = _normaliza_cnpj(cnpj)
        info = dados.get(cnpj_norm)
        if not info:
            return jsonify({'encontrado': False}), 404
        return jsonify({'encontrado': True, **info})
    except Exception as e:
        return jsonify({'erro': str(e)}), 500


def _sem_acento_min(s):
    """Minúsculas, sem acento, espaços colapsados — só pra comparar nomes."""
    import unicodedata
    s = unicodedata.normalize('NFKD', str(s or '')).encode('ASCII', 'ignore').decode('ASCII')
    return re.sub(r'\s+', ' ', s).strip().lower()


def _buscar_avulso_por_nome(dados, termo):
    """Lojas da planilha avulsa cuja Razão Social CONTÉM o termo (sem
    diferenciar maiúscula/acento). Devolve lista ordenada por nome, no máximo
    50. Uma linha por CNPJ (a planilha já é indexada por CNPJ, então linhas
    duplicadas não aparecem duas vezes)."""
    alvo = _sem_acento_min(termo)
    achados = [info for info in dados.values()
               if alvo and alvo in _sem_acento_min(info.get('razaoSocial'))]
    achados.sort(key=lambda i: (_sem_acento_min(i.get('razaoSocial')), i.get('endereco') or ''))
    return achados[:50]


@app.route('/faturamento-avulso-busca')
def buscar_faturamento_avulso_nome():
    """Busca lojas na planilha avulsa por PARTE da Razão Social (?q=..., mín.
    3 letras). NOVO (09/11/2026): as operadoras recebem o pedido pelo nome
    e tinham que procurar o CNPJ no sistema legado. 1 resultado -> o popup
    preenche direto; 2+ (mesmo nome, lojas diferentes) -> o popup mostra um
    dropdown pra escolher. Rota separada (não '/faturamento-avulso/<x>') pra
    não colidir com a busca por CNPJ."""
    termo = (request.args.get('q') or '').strip()
    if len(_sem_acento_min(termo)) < 3:
        return jsonify({'erro': 'Digite pelo menos 3 letras do nome'}), 400
    if not perfil_existe(_CLIENTE_AVULSO_KEY):
        return jsonify({'erro': 'Planilha de faturamento avulso ainda não foi cadastrada'}), 404
    try:
        dados = ler_faturamento_avulso(carregar_perfil_bytes(_CLIENTE_AVULSO_KEY))
        lojas = _buscar_avulso_por_nome(dados, termo)
        print(f'[INFO] busca avulso por nome "{termo}": {len(lojas)} loja(s)')
        return jsonify({'lojas': lojas, 'total': len(lojas)})
    except Exception as e:
        return jsonify({'erro': str(e)}), 500


@app.route('/master/produtos')
def master_produtos_lista():
    """Árvore de produtos da MASTER pro popup de Cliente Avulso:
    {familia: {formato: {emb: {faturar:{Kg,Cx,Pct}, pesoCaixa, pesoPct, nome}}}}.
    Os 4 dropdowns encadeados do popup (Produto->Formato->Embalagem->Faturar por)
    leem direto essa estrutura; a folha traz o código e os pesos, sem o front
    precisar adivinhar nada. 'Do Seu Jeito' fica de fora (linha Zona Sul).
    FIX (18/09/2026): antes devolvia lista plana {codigo, nome} da coluna B;
    o operador escolhia o produto completo num dropdown só de ~50 opções e
    digitava peso/embalagem à mão. Agora vem tudo da MASTER (colunas Formato
    e Peso Pct novas)."""
    try:
        return jsonify({'produtos': master.arvore_avulso()})
    except Exception as e:
        return jsonify({'erro': str(e)}), 500


# 21/12/2026: COORDENADA DO PEDIDO AVULSO
# O pedido avulso só recebia lat/lng da planilha de faturamento avulso
# (colunas I/J). Quando a loja não tinha coordenada lá — mas TINHA no perfil
# de um cliente (tabela de lojas, colunas M-T) — o pedido era gravado sem
# coordenada: aparecia na lista e não no mapa, sem aviso. Agora, faltando a
# coordenada, o servidor procura o CNPJ nas lojas de TODOS os perfis e usa a
# de lá (e a região, se também faltar). Se nem assim achar, a resposta leva
# 'semCoordenada' e a tela avisa o operador.
_cache_coord = {'t': 0, 'd': None}


def _lojas_de_todos_os_perfis():
    """{cnpj só dígitos: {'lat','lng','regiao','nome','cliente'}} das lojas
    COM coordenada de todos os perfis de cliente. Cache de 5 min."""
    import time
    if _cache_coord['d'] is not None and time.time() - _cache_coord['t'] < 300:
        return _cache_coord['d']
    import storage
    from concurrent.futures import ThreadPoolExecutor
    blobs = []
    for b in storage._bucket().list_blobs(prefix='perfis/'):
        base = b.name.split('/')[-1]
        if base.endswith('.xlsx') and not base.startswith('_'):
            blobs.append((base[:-5], b))

    def _le(par):
        chave, b = par
        try:
            return chave, ler_filiais(b.download_as_bytes())
        except Exception as e:
            print(f'[INFO] coordenadas: perfil {chave!r} ignorado ({type(e).__name__})')
            return chave, {}
    out = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        for chave, fmap in ex.map(_le, blobs):
            for cnpj_n, f in (fmap or {}).items():
                if f.get('lat') is not None and f.get('lng') is not None and cnpj_n not in out:
                    out[cnpj_n] = {'lat': f['lat'], 'lng': f['lng'], 'regiao': f.get('regiao', ''),
                                   'nome': f.get('nome', ''), 'cliente': chave}
    _cache_coord.update(t=time.time(), d=out)
    return out


@app.route('/processar-avulso', methods=['POST'])
def processar_avulso():
    """Gera Excel+PDF de um pedido de Cliente Avulso. Body:
    {cnpj, pedidoNum, operador, razaoSocial, condPgto, vendedor, endereco,
     itens: [{codigoMaster, nomeProduto, quantidade, unidade (kg|pct|cx),
               pesoUnitKg, embalagem, precoUnit, empresa (1|2)}]}
    razaoSocial/condPgto/vendedor/endereco vêm da planilha (auto-preenchido
    no popup) mas podem chegar sobrescritos se o CNPJ não foi encontrado e
    o operador preencheu manualmente — o backend não busca de novo, confia
    no que o front mandou."""
    try:
        body = request.get_json(force=True) or {}
        cnpj = (body.get('cnpj') or '').strip()
        pedido_num = (body.get('pedidoNum') or '').strip()
        operador = (body.get('operador') or '').strip()
        razao = (body.get('razaoSocial') or '').strip()
        cond = (body.get('condPgto') or '').strip()
        cod_cond = (body.get('codCondPgto') or '').strip()
        vendedor = (body.get('vendedor') or '').strip()
        cod_vendedor = (body.get('codVendedor') or '').strip()
        endereco = (body.get('endereco') or '').strip()
        regiao = (body.get('regiao') or '').strip()
        lat = body.get('lat')
        lng = body.get('lng')
        try:
            lat = float(lat) if lat not in (None, '') else None
        except (ValueError, TypeError):
            lat = None
        try:
            lng = float(lng) if lng not in (None, '') else None
        except (ValueError, TypeError):
            lng = None
        itens_form = body.get('itens', [])

        # 21/12/2026: sem coordenada na planilha avulsa -> tenta a do perfil
        coord_do_perfil = ''
        if cnpj and (lat is None or lng is None):
            try:
                achou = _lojas_de_todos_os_perfis().get(_normaliza_cnpj(cnpj))
                if achou:
                    lat, lng = achou['lat'], achou['lng']
                    regiao = regiao or achou.get('regiao', '')
                    coord_do_perfil = achou['cliente']
                    print(f'[INFO] avulso: coordenada de {cnpj} veio do perfil {achou["cliente"]} ({achou.get("nome", "")})')
                else:
                    print(f'[WARN] avulso: {cnpj} SEM coordenada (nem na planilha avulsa, nem em perfil) — fica fora do mapa')
            except Exception as _e:
                print(f'[WARN] avulso: falha buscando coordenada nos perfis: {_e}')

        if not cnpj:
            return jsonify({'erro': 'CNPJ obrigatório'}), 400
        if not pedido_num:
            return jsonify({'erro': 'Nº do pedido obrigatório'}), 400
        if not razao:
            return jsonify({'erro': 'Razão social obrigatória (CNPJ não encontrado — preencha manualmente)'}), 400
        if not itens_form:
            return jsonify({'erro': 'Adicione pelo menos um item'}), 400

        itens = []
        for it in itens_form:
            qtde = it.get('quantidade')
            if not qtde:
                continue
            unidade = (it.get('unidade') or 'kg').strip().lower()
            peso_unit_kg = it.get('pesoUnitKg')
            preco = it.get('precoUnit')
            kg, valor = calc_item_avulso(qtde, unidade, peso_unit_kg, preco)
            if kg <= 0:
                continue
            empresa_item = int(it.get('empresa') or 2)
            itens.append({
                'empresa': empresa_item,
                'codInterno': it.get('codigoMaster') or '',
                'nomeProduto': it.get('nomeProduto') or '',
                'formato': '',
                'embalagem': it.get('embalagem') or '',
                'kgCx': float(peso_unit_kg or 0) if unidade in ('cx', 'pct') else 0,
                'kgPlanejados': kg,
                'nrCaixas': round(kg / peso_unit_kg, 1) if unidade in ('cx', 'pct') and peso_unit_kg else 0,
                'obs': '',
                'qtdeMultipl': float(qtde),
                'precoUnit': float(preco or 0),
                'valorPedido': valor,
                'precoSistema': float(preco or 0),  # sem perfil de referência -> nunca dispara alerta de preço
                'unidFat': 'cx' if unidade in ('cx', 'pct') else 'kg',
            })

        if not itens:
            return jsonify({'erro': 'Nenhum item com quantidade preenchida'}), 400

        agora = datetime.datetime.now()

        filial_dict = {
            'filial': razao,
            'numFilial': None,
            'pedidoNum': pedido_num,
            'cnpj': cnpj,
            'endereco': endereco,
            'dataPedido': agora.strftime('%d/%m/%Y'),
            'dataEntrega': '',
            'condPgto': cond,
            'solicitante': operador,
            'empresa': itens[0]['empresa'],
            'regiao': regiao,
            'itens': itens,
            'lat': lat,
            'lng': lng,
        }

        # codVend/codCond seguem a mesma convenção do fluxo com perfil (ler_perfil
        # em perfil.py já expõe meta['codVend']/meta['codCond'] pro cabeçalho do
        # Excel/PDF) — aqui vêm da planilha de faturamento avulso em vez do perfil.
        dados = {'filiais': [filial_dict], 'clienteNome': razao, 'vendedor': vendedor,
                 'telefone': '', 'codVend': cod_vendedor, 'codCond': cod_cond}

        logo_bytes = None  # cliente avulso não tem logo própria no PDF

        ts = datetime.datetime.utcnow().strftime('%Y%m%d_%H%M%S_%f')
        rid = f"avulso_{ts}"
        emps = _empresas_da_filial(filial_dict, dados)

        salvar_romaneio(rid, {
            'id': rid,
            'cliente': 'avulso',
            'clienteNome': razao,
            'filial': razao,
            'numero': None,
            'regiao': regiao,
            'cnpj': cnpj,
            'lat': lat,
            'lng': lng,
            'dataPedido': agora.strftime('%d/%m/%Y'),
            'dataGeracao': datetime.datetime.utcnow().isoformat(),
            'kgPlanejados': round(sum(i['kgPlanejados'] for i in itens), 1),
            'itens': [{'cod': str(i.get('codInterno') or '').strip(), 'nome': str(i.get('nomeProduto') or ''), 'kg': round(_kg_pdf(i), 3)} for i in itens],
            'pedidoNum': pedido_num,
            'empresas': emps,
        })
        _persistir_arquivos_romaneio(rid, dados, filial_dict, emps, logo_bytes)

        arquivos, eb_simples, pb_simples, split = _gerar_arquivos_por_empresa(dados, [filial_dict], logo_bytes=logo_bytes)

        return jsonify({
            'ok': True,
            'split': split,
            'filiais': 1,
            'itens': len(itens),
            'totalKg': round(sum(i['kgPlanejados'] for i in itens), 1),
            'totalValor': round(sum(i['valorPedido'] for i in itens), 2),
            'pedidoNum': pedido_num,
            'semCoordenada': lat is None or lng is None,
            'coordenadaDoPerfil': coord_do_perfil,
            # FIX: 'resumo' é exigido pelo mostrarResultados() do front (já usado
            # por /processar e /processar-manual) — sem isso, data.resumo.map()
            # quebra na tela de resultado. Reaproveita o mesmo formato deles.
            'resumo': [{'filial': razao, 'pedidoNum': pedido_num,
                        'itens': len(itens),
                        'kg': round(sum(i['kgPlanejados'] for i in itens), 1),
                        'valor': round(sum(i['valorPedido'] for i in itens), 2)}],
            'arquivos': arquivos,
            'excel': base64.b64encode(eb_simples).decode() if eb_simples is not None else '',
            'pdf': base64.b64encode(pb_simples).decode() if pb_simples is not None else '',
        })

    except Exception as e:
        traceback.print_exc()
        return jsonify({'erro': str(e)}), 500


@app.route('/motoristas', methods=['POST'])
def upload_motoristas():
    """Sobe/atualiza a planilha de motoristas (Nome | Telefone)."""
    sess = _exige_escritorio()            # 05/12/2026 (2): exige login e registra quem enviou
    if not sess:
        return jsonify({'erro': _ERRO_LOGIN_EXCEL}), 401
    f = request.files.get('motoristas') or request.files.get('file')
    if not f:
        return jsonify({'erro': 'Envie o arquivo de motoristas'}), 400
    try:
        file_bytes = f.read()
        lista = ler_motoristas(file_bytes)  # valida o formato antes de salvar
        anterior = carregar_perfil_bytes(_MOTORISTAS_KEY) if perfil_existe(_MOTORISTAS_KEY) else None
        salvar_perfil(_MOTORISTAS_KEY, file_bytes, f.filename or 'motoristas.xlsx')
        _excel_registra(_MOTORISTAS_KEY, sess, f.filename or 'motoristas.xlsx', anterior)
        return jsonify({'ok': True, 'motoristas': len(lista)})
    except Exception as e:
        return jsonify({'erro': f'Não consegui ler a planilha: {e}'}), 400


@app.route('/motoristas')
def listar_motoristas_rota():
    """Lista motoristas cadastrados, pro dropdown de Plano de Entrega."""
    if not perfil_existe(_MOTORISTAS_KEY):
        return jsonify({'motoristas': []})
    try:
        lista = ler_motoristas(carregar_perfil_bytes(_MOTORISTAS_KEY))
        return jsonify({'motoristas': lista})
    except Exception as e:
        return jsonify({'erro': str(e)}), 500


@app.route('/whatsapp/webhook', methods=['POST'])
def whatsapp_webhook():
    """Ponto de entrada único do canal WhatsApp (Botconversa -> Bloco de
    Integração, que agora fecha o ciclo: Integração -> Conteúdo (exibe
    resposta + SALVA a próxima mensagem em 'texto') -> volta pra
    Integração). Recebe {"telefone": "...", "texto": "..."}, devolve
    {"mensagem": "..."}. Sempre devolve algo, mesmo em erro — o
    Botconversa precisa de resposta síncrona pra continuar o fluxo."""
    try:
        body = request.get_json(force=True) or {}
        telefone = (body.get('telefone') or '').strip()
        texto = (body.get('texto') or '').strip()
        if not telefone:
            return jsonify({'mensagem': 'Não recebi seu telefone corretamente. Tenta de novo?'})
        mensagem = whatsapp.processar_mensagem_entrada(telefone, texto)
        return jsonify({'mensagem': mensagem})
    except Exception as e:
        traceback.print_exc()
        return jsonify({'mensagem': 'Desculpa, tive um problema — tenta de novo em instantes.'})


@app.route('/whatsapp/agente-async', methods=['POST'])
def whatsapp_agente_async():
    """02/12/2026: chamada INTERNA, disparada pelo próprio webhook (ver
    agente.agendar). Monta a resposta do agente de IA e manda pelo
    Botconversa — o Botconversa não espera os 3-5 s da IA dentro do
    webhook. Só aceita chamada assinada (agente._assinatura)."""
    try:
        import agente
        body = request.get_json(force=True) or {}
        ok = agente.executar_assincrono((body.get('telefone') or '').strip(), (body.get('texto') or '').strip(),
                                        body.get('assinatura'))
        return jsonify({'ok': ok}), (200 if ok else 403)
    except Exception:
        traceback.print_exc()
        return jsonify({'ok': False}), 500


@app.route('/cron/fila-lojas', methods=['GET', 'POST'])
def cron_fila_lojas():
    """Chamado periodicamente por um Cloud Scheduler (26/08/2026) — manda
    no máximo 1 mensagem pendente da fila de encarregados/gerentes de loja
    por chamada (ver whatsapp.processar_fila_lojas: nunca antes das 8:00,
    espaçamento mínimo de 2 min entre disparos). Idempotente e seguro de
    chamar a qualquer momento, mesmo com a fila vazia."""
    try:
        resultado = whatsapp.processar_fila_lojas()
        return jsonify(resultado)
    except Exception as e:
        traceback.print_exc()
        return jsonify({'erro': str(e)}), 500


@app.route('/romaneios/arquivar', methods=['POST'])
def arquivar_romaneios_rota():
    """NOVO (09/09/2026) -- substitui /romaneios/limpar como forma
    preferida de aliviar o bucket: MOVE (nunca apaga) romaneios
    'entregue' antigos pro bucket de histórico separado. Chamar como:
    POST /romaneios/arquivar?confirmar=sim&dias=30
    (dias >= 7, obrigatório; sem ?confirmar=sim não faz nada, só avisa)."""
    if request.args.get('confirmar') != 'sim':
        return jsonify({'erro': 'Chame com ?confirmar=sim&dias=N pra confirmar o arquivamento '
                                '(ex.: /romaneios/arquivar?confirmar=sim&dias=30).'}), 400
    try:
        dias = int(request.args.get('dias', 30))
    except ValueError:
        return jsonify({'erro': 'dias precisa ser um número'}), 400
    if dias < 7:
        return jsonify({'erro': 'Por segurança, dias mínimo é 7.'}), 400
    try:
        resultado = arquivar_romaneios_entregues(dias_minimo=dias)
        return jsonify({'ok': True, **resultado})
    except Exception as e:
        traceback.print_exc()
        return jsonify({'erro': str(e)}), 500


@app.route('/romaneios/historico/<romaneio_id>')
def buscar_romaneio_historico_rota(romaneio_id):
    """Consulta pontual de um romaneio já arquivado (não aparece na
    listagem ativa, que é sempre só pendente/em_rota/entregue recente)."""
    try:
        r = buscar_romaneio_historico(romaneio_id)
        if not r:
            return jsonify({'erro': 'Não encontrado no histórico'}), 404
        return jsonify(r)
    except Exception as e:
        return jsonify({'erro': str(e)}), 500


@app.route('/romaneios/historico')
def listar_romaneios_historico_rota():
    """Lista TODOS os romaneios já arquivados -- a tela de 'Ver
    Entregas' passa a chamar essa rota em vez de /romaneios."""
    try:
        out = listar_romaneios_historico()
        for r in out:
            r.pop('itens', None)  # mesmo padrão de payload leve do /romaneios
        return jsonify(out)
    except Exception as e:
        traceback.print_exc()
        return jsonify({'erro': str(e)}), 500


@app.route('/romaneio/<romaneio_id>/apagar', methods=['POST'])
def apagar_romaneio_de_vez_rota(romaneio_id):
    """Apaga um romaneio DE VEZ -- ativo ou já arquivado, não importa.
    Diferente de marcar 'entregue' (que move pro histórico): isso apaga
    mesmo. Pedido explícito: existia só o 'apagar de mentira' (marcar
    entregue) e faltava um apagar de verdade, com confirmação (a
    confirmação é feita no frontend antes de chamar essa rota)."""
    try:
        ok = deletar_romaneio_completo(romaneio_id)
        if not ok:
            return jsonify({'erro': 'Romaneio não encontrado (nem ativo, nem no histórico)'}), 404
        return jsonify({'ok': True})
    except Exception as e:
        traceback.print_exc()
        return jsonify({'erro': str(e)}), 500


@app.route('/romaneios/limpar', methods=['POST'])
def limpar_romaneios_rota():
    """Apaga romaneios 'entregue' com N+ dias. Chamar como:
    POST /romaneios/limpar?confirmar=sim&dias=30
    (dias >= 7, obrigatório; sem ?confirmar=sim não faz nada, só avisa)."""
    if request.args.get('confirmar') != 'sim':
        return jsonify({'erro': 'Chame com ?confirmar=sim&dias=N pra confirmar a limpeza '
                                '(ex.: /romaneios/limpar?confirmar=sim&dias=30).'}), 400
    try:
        dias = int(request.args.get('dias', 30))
    except ValueError:
        return jsonify({'erro': 'dias precisa ser um número'}), 400
    if dias < 7:
        return jsonify({'erro': 'Por segurança, dias mínimo é 7.'}), 400
    try:
        resultado = limpar_romaneios_entregues(dias_minimo=dias)
        return jsonify({'ok': True, **resultado})
    except Exception as e:
        traceback.print_exc()
        return jsonify({'erro': str(e)}), 500


def _liberar_motorista_conflito(telefone_motorista, exceto_id):
    """Um motorista não pode estar em duas entregas ativas ao mesmo
    tempo. Se telefone_motorista já está atribuído a alguma OUTRA
    entrega ativa (não finalizada), libera essa outra (motorista vira
    'Indefinido') antes de atribuir à nova/editada — evita duplicidade
    sem travar o operador com um erro, só resolve automaticamente."""
    if not telefone_motorista:
        return []
    alvo = re.sub(r'\D', '', telefone_motorista)
    liberadas = []
    for e in listar_entregas():
        if e.get('id') == exceto_id or e.get('status') == 'finalizada':
            continue
        tel_e = re.sub(r'\D', '', e.get('telefoneMotorista') or '')
        if tel_e and tel_e == alvo:
            e['motorista'] = ''
            e['telefoneMotorista'] = ''
            salvar_entrega(e['id'], e)
            liberadas.append(e['id'])
    return liberadas


@app.route('/entregas/<entrega_id>/motorista', methods=['POST'])
def editar_motorista_entrega(entrega_id):
    """Edita o motorista de uma entrega já criada, ainda em planejamento
    (o operador corrige/define antes de despachar). Resolve conflito
    automaticamente se o motorista escolhido já estiver noutra entrega."""
    body = request.get_json(silent=True) or {}
    motorista = (body.get('motorista') or '').strip()
    telefone = (body.get('telefoneMotorista') or '').strip()
    idx = {e['id']: e for e in listar_entregas()}
    ent = idx.get(entrega_id)
    if not ent:
        return jsonify({'erro': 'Entrega não encontrada'}), 404

    liberadas = []
    if telefone:
        liberadas = _liberar_motorista_conflito(telefone, exceto_id=entrega_id)

    ent['motorista'] = motorista
    ent['telefoneMotorista'] = telefone
    salvar_entrega(entrega_id, ent)
    return jsonify({'ok': True, 'entregasLiberadas': liberadas})


@app.route('/romaneio-pdf/<rid>')
def romaneio_pdf(rid):
    """Serve inline o PDF da filial associado a um romaneio (abre no navegador)."""
    try:
        b = carregar_pedido_pdf(rid)
        if b is None:
            return jsonify({'erro': 'PDF não encontrado'}), 404
        return send_file(io.BytesIO(b), mimetype='application/pdf')
    except Exception as e:
        return jsonify({'erro': str(e)}), 500


@app.route('/romaneio-excel/<rid>')
def romaneio_excel(rid):
    """Baixa o Excel da filial associado a um romaneio."""
    try:
        b = carregar_pedido_excel(rid)
        if b is None:
            return jsonify({'erro': 'Excel não encontrado (pedido antigo, sem Excel salvo)'}), 404
        return send_file(io.BytesIO(b),
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True, download_name=f'pedido_{rid}.xlsx')
    except Exception as e:
        return jsonify({'erro': str(e)}), 500


@app.route('/geofences')
def get_geofences():
    """Lista as zonas (geofences) salvas para o mapa."""
    try:
        return jsonify(listar_geofences())
    except Exception as e:
        return jsonify({'erro': str(e)}), 500


@app.route('/geofence', methods=['POST'])
def post_geofence():
    """Cria ou atualiza uma zona. Se vier 'id', sobrescreve (edição de geometria/nome/cor)."""
    try:
        body = request.get_json(force=True) or {}
        geojson = body.get('geojson')
        if not geojson:
            return jsonify({'erro': 'geojson ausente'}), 400
        gid = body.get('id') or f"zona_{datetime.datetime.utcnow().strftime('%Y%m%d_%H%M%S')}"
        dados = {
            'id': gid,
            'nome': body.get('nome', gid),
            'cor': body.get('cor', '#8B1C1C'),
            'geojson': geojson,
        }
        salvar_geofence(gid, dados)
        return jsonify({'ok': True, 'geofence': dados})
    except Exception as e:
        return jsonify({'erro': str(e)}), 500


@app.route('/geofence/<geofence_id>', methods=['DELETE'])
def del_geofence(geofence_id):
    """Remove uma zona pelo id."""
    try:
        ok = deletar_geofence(geofence_id)
        if ok:
            return jsonify({'ok': True})
        return jsonify({'erro': 'Geofence não encontrada'}), 404
    except Exception as e:
        return jsonify({'erro': str(e)}), 500


# ─────────────────────────────────────────────────────────────────────
# AUTENTICAÇÃO
# ─────────────────────────────────────────────────────────────────────
_cache_usr = {'t': 0, 'd': None}


def _usuarios_vivos():
    """{login minúsculo: papel} dos usuários ATIVOS. Guardado por 60 s e
    zerado sempre que a tela de usuários grava ou apaga alguém."""
    import time as _t
    if _cache_usr['d'] is None or _t.time() - _cache_usr['t'] > 60:
        _cache_usr.update(t=_t.time(), d={str(u.get('usuario', '')).lower(): u.get('papel', 'operador')
                                          for u in carregar_usuarios() if u.get('ativo')})
    return _cache_usr['d']


def _sessao_atual():
    """Lê o token do header Authorization: Bearer <token> e valida.

    06/12/2026: além do token, confere se o usuário AINDA EXISTE e está
    ATIVO. O token é autossuficiente e vale 12 h; sem essa conferência,
    quem fosse apagado ou desativado continuava entrando até o token
    vencer. O papel também passa a ser o do cadastro atual (rebaixou de
    admin pra operador -> vale na hora). Se o cadastro estiver
    indisponível, não tranca ninguém: vale o token."""
    auth = request.headers.get('Authorization', '')
    token = auth[7:].strip() if auth.startswith('Bearer ') else ''
    if not token:
        return '', None
    sess = validar_sessao(token)
    if sess:
        try:
            vivos = _usuarios_vivos()
            login = str(sess.get('usuario', '')).lower()
            if login not in vivos:
                return token, None
            sess = dict(sess, papel=vivos[login])
        except Exception as e:
            print(f'[WARN] sessão: não consegui conferir o cadastro de usuários ({e}) — vale o token')
    return token, sess


def _exige_admin():
    _, s = _sessao_atual()
    return s if (s and s.get('papel') == 'admin') else None


@app.route('/login', methods=['POST'])
def login():
    body = request.get_json(silent=True) or {}
    usuario = (body.get('usuario') or '').strip()
    senha = body.get('senha') or ''
    if not usuario or not senha:
        return jsonify({'erro': 'Informe usuário e senha'}), 400
    users = carregar_usuarios()
    u = next((x for x in users if str(x.get('usuario', '')).lower() == usuario.lower()), None)
    ok = bool(u and u.get('ativo', True) and verifica_senha(senha, u.get('senhaHash', '')))
    try: registrar_login(usuario, ok)
    except Exception: pass
    if not ok:
        return jsonify({'erro': 'Usuário ou senha inválidos, ou usuário inativo'}), 401
    token = criar_sessao(u['usuario'], u.get('papel', 'operador'), u.get('codRepresentante', ''))
    return jsonify({'token': token, 'usuario': u['usuario'],
                    'papel': u.get('papel', 'operador'),
                    'nome': u.get('nome', u['usuario'])})


@app.route('/logout', methods=['POST'])
def logout():
    token, _ = _sessao_atual()
    encerrar_sessao(token)
    return jsonify({'ok': True})


@app.route('/me')
def me():
    _, s = _sessao_atual()
    if not s:
        return jsonify({'erro': 'sessão inválida'}), 401
    return jsonify({'usuario': s['usuario'], 'papel': s['papel'],
                    'codRepresentante': s.get('codRepresentante', '')})


@app.route('/admin/usuarios', methods=['GET'])
def admin_listar_usuarios():
    if not _exige_admin():
        return jsonify({'erro': 'acesso restrito'}), 403
    users = carregar_usuarios()
    # nunca devolve o hash da senha
    return jsonify([{k: v for k, v in u.items() if k != 'senhaHash'} for u in users])


@app.route('/admin/usuarios', methods=['POST'])
def admin_salvar_usuario():
    """Cria ou atualiza um usuário. Body: {usuario, nome, papel, ativo,
    codRepresentante, telefone?, senha?}. Se 'senha' vier, gera novo hash;
    senão mantém. 05/12/2026: 'telefone' — pra admin/operador ativo, é o
    que libera no agente de IA do WhatsApp a consulta de tudo (agente.py)."""
    if not _exige_admin():
        return jsonify({'erro': 'acesso restrito'}), 403
    body = request.get_json(silent=True) or {}
    usuario = (body.get('usuario') or '').strip()
    if not usuario:
        return jsonify({'erro': 'usuário obrigatório'}), 400
    users = carregar_usuarios()
    u = next((x for x in users if str(x.get('usuario', '')).lower() == usuario.lower()), None)
    novo = u is None
    if novo:
        u = {'usuario': usuario, 'senhaHash': ''}
        users.append(u)
    u['nome'] = body.get('nome', u.get('nome', usuario))
    u['papel'] = body.get('papel', u.get('papel', 'operador'))
    u['ativo'] = bool(body.get('ativo', u.get('ativo', True)))
    u['codRepresentante'] = body.get('codRepresentante', u.get('codRepresentante', ''))
    if 'telefone' in body:
        tel = str(body.get('telefone') or '').strip()
        if tel and not _ed_tel_ok(tel):
            return jsonify({'erro': 'Telefone inválido — use DDD + número (ex.: 21 99999-9999)'}), 400
        if tel:
            alvo = re.sub(r'\D', '', tel)[-11:]
            outro = next((x for x in users if x is not u and re.sub(r'\D', '', str(x.get('telefone') or ''))[-11:] == alvo), None)
            if outro:
                return jsonify({'erro': f'Este telefone já está no usuário {outro.get("usuario")}'}), 400
        u['telefone'] = tel
    if body.get('senha'):
        u['senhaHash'] = hash_senha(body['senha'])
    if novo and not u['senhaHash']:
        return jsonify({'erro': 'defina uma senha para o novo usuário'}), 400
    salvar_usuarios(users)
    _usuarios_mudaram()
    return jsonify({'ok': True, 'novo': novo})


def _usuarios_mudaram():
    """Zera o que guarda a lista de usuários em memória: a conferência de
    sessão (60 s) e a lista do escritório no agente de IA (5 min)."""
    _cache_usr['d'] = None
    try:
        import agente
        agente._cache_esc['d'] = None
    except Exception:
        pass


@app.route('/admin/usuarios/apagar', methods=['POST'])
def admin_apagar_usuario():
    """06/12/2026: apaga DE VEZ um usuário (o "desativar" continua
    existindo e é reversível; este não). Body: {usuario}. Travas: ninguém
    apaga a si mesmo, e o sistema nunca fica sem um admin ativo."""
    sess = _exige_admin()
    if not sess:
        return jsonify({'erro': 'acesso restrito'}), 403
    alvo = str((request.get_json(silent=True) or {}).get('usuario') or '').strip().lower()
    users = carregar_usuarios()
    u = next((x for x in users if str(x.get('usuario', '')).lower() == alvo), None)
    if not u:
        return jsonify({'erro': 'Usuário não encontrado'}), 404
    if alvo == str(sess.get('usuario', '')).lower():
        return jsonify({'erro': 'Você não pode apagar o seu próprio usuário'}), 400
    resto = [x for x in users if x is not u]
    if not any(x.get('ativo') and x.get('papel') == 'admin' for x in resto):
        return jsonify({'erro': 'Não dá pra apagar: o sistema ficaria sem nenhum admin ativo'}), 400
    salvar_usuarios(resto)
    _usuarios_mudaram()
    print(f'[INFO] usuários: {u.get("usuario")} ({u.get("papel")}) APAGADO por {sess.get("usuario")}')
    return jsonify({'ok': True})


@app.route('/health')
def health():
    # DIAGNÓSTICO TEMPORÁRIO (18/06): captura erro por cliente em vez de
    # deixar uma exceção silenciosa esconder o motivo de um perfil não
    # aparecer. Reverter pra versão simples depois de identificar a causa.
    perfis = {}
    erros = {}
    for c in {**CLIENTES, **CLIENTES_MANUAIS}:
        try:
            if perfil_existe(c):
                perfis[c] = perfil_filename(c)
        except Exception as e:
            erros[c] = f'{type(e).__name__}: {e}'
    # Lista de clientes disponíveis (PDF + manuais) para o frontend
    clientes_info = {}
    for cid, cdata in CLIENTES.items():
        clientes_info[cid] = {
            'nome': cdata['nome'],
            'tipo': 'proprio',
            'manual': False,
        }
    for cid, cdata in CLIENTES_MANUAIS.items():
        clientes_info[cid] = {
            'nome': cdata['nome'],
            'tipo': 'manual',
            'manual': True,
            'multiFilial': cdata.get('multiFilial', True),
        }

    resp = {'status': 'ok', 'perfis': perfis, 'clientes': clientes_info}
    if erros:
        resp['erros'] = erros
    return jsonify(resp)


def _validar_perfil(cliente, perfil_bytes):
    """Confere o perfil no momento do upload e devolve uma lista de AVISOS
    (não bloqueia o salvamento; é para corrigir o perfil na fonte). Foca no
    que faz o pedido sumir/ficar torto: filial sem lat/lng (não plota no mapa),
    tabela de filiais vazia e perfil sem produtos."""
    avisos = []
    try:
        _, produtos = ler_perfil(perfil_bytes)
        filiais = ler_filiais(perfil_bytes)
        multi = _cliente_meta(cliente).get('multiFilial', True) if _cliente_meta(cliente) else True
        if not produtos:
            avisos.append('O perfil não tem nenhum produto cadastrado (coluna C a partir da linha 8).')
        if multi and not filiais:
            avisos.append('A tabela de filiais (colunas M–T) está vazia — os pedidos não vão casar filial/região/coordenada.')
        for cnpj, info in filiais.items():
            nome = info.get('nome') or f'CNPJ {cnpj}'
            if info.get('lat') is None or info.get('lng') is None:
                avisos.append(f'Filial "{nome}" sem lat/lng (colunas S e T) — o pedido entra na lista, mas NÃO aparece no mapa.')
    except Exception as e:
        avisos.append(f'Não consegui validar o perfil por completo: {e}')
    return avisos


@app.route('/perfil/<cliente>', methods=['POST'])
def upload_perfil(cliente):
    """Salva ou atualiza o perfil de um cliente no servidor. Valida e devolve
    'avisos' (ex.: filial sem coordenada) para o front mostrar na tela."""
    if cliente not in CLIENTES and cliente not in CLIENTES_MANUAIS:
        return jsonify({'erro': f'Cliente inválido: {cliente}'}), 400
    # 05/12/2026 (2): envio de Excel agora EXIGE login (admin/operador) e
    # registra quem enviou. Antes a rota aceitava de qualquer um.
    sess = _exige_escritorio()
    if not sess:
        return jsonify({'erro': _ERRO_LOGIN_EXCEL}), 401
    f = request.files.get('perfil')
    if not f:
        return jsonify({'erro': 'Envie o arquivo perfil'}), 400
    filename = f.filename or ''
    perfil_bytes = f.read()
    anterior = carregar_perfil_bytes(cliente) if perfil_existe(cliente) else None
    salvar_perfil(cliente, perfil_bytes, filename)
    _excel_registra(cliente, sess, filename, anterior)
    _ed_limpa_caches()
    avisos = _validar_perfil(cliente, perfil_bytes)
    return jsonify({'ok': True, 'cliente': cliente, 'filename': filename,
                    'mensagem': 'Perfil salvo com sucesso', 'avisos': avisos})


# ─────────────────────────────────────────────────────────────────────
# EDIÇÃO DO PERFIL NA TELA (05/12/2026)
# ─────────────────────────────────────────────────────────────────────
# Botões "Editar perfil" e "Baixar Excel" da tela Criar Pedidos.
# O perfil CONTINUA sendo o mesmo arquivo Excel no bucket (decisão de
# 05/12/2026: nessa escala não compensa banco de dados) — a tela só abre o
# arquivo, troca as células e grava de volta. Tudo que lê o perfil
# (parsers, mapa, validade, alertas, agente) segue igual.
# Editável por aqui, de propósito, só:
#   - preço de cada produto            (coluna I, linha 8 em diante)
#   - telefone do vendedor             (célula J3)
#   - encarregados de cada loja        (U/V, W/X, Y/Z = nome/telefone)
# O resto (produto novo, loja nova, código, embalagem...) segue pelo Excel.
# Antes de cada gravação a versão anterior fica em perfis/_bak_<cliente>.xlsx
# (um passo de "desfazer") e o autor em perfis/_hist_<cliente>.json.
import json   # (o main.py não importava json; usado só neste bloco)
# (05/12/2026 09h: linha acrescentada só pra gerar um commit novo e refazer o deploy)
_ED_COL_PRECO = 9                                   # I
_ED_COLS_ENC = ((21, 22), (23, 24), (25, 26))       # U/V, W/X, Y/Z


def _exige_escritorio():
    """Sessão de admin ou operador (quem usa o BELLOTAS no escritório)."""
    _, sess = _sessao_atual()
    return sess if (sess and sess.get('papel') in ('admin', 'operador')) else None


def _ed_blob(nome):
    import storage as _st
    return _st._bucket().blob(f'perfis/{nome}')


def _ed_historico(cliente):
    try:
        b = _ed_blob(f'_hist_{cliente}.json')
        if b.exists():
            return json.loads(b.download_as_bytes().decode('utf-8'))
    except Exception as e:
        print(f'[WARN] editar perfil: histórico ilegível ({cliente}): {e}')
    return {}


def _ed_grava_historico(cliente, sess, acao, n, arquivo=None):
    import datetime as _dt
    agora = _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=-3)))
    h = {'quando': agora.strftime('%d/%m %H:%M'), 'quem': (sess or {}).get('usuario') or '(sem login)', 'acao': acao, 'alteracoes': n}
    if arquivo:
        h['arquivo'] = arquivo
    _ed_blob(f'_hist_{cliente}.json').upload_from_string(json.dumps(h, ensure_ascii=False), content_type='application/json')
    return h


def _ed_abre(cliente):
    wb = openpyxl.load_workbook(io.BytesIO(carregar_perfil_bytes(cliente)))
    return wb, wb[wb.sheetnames[0]]


def _ed_linhas_produtos(ws):
    """Linhas (1-based) dos produtos — mesma regra do ler_perfil: da linha
    8 até a primeira com a coluna C vazia."""
    linhas = []
    for r in range(8, ws.max_row + 1):
        if not ws.cell(r, 3).value:
            break
        linhas.append(r)
    return linhas


def _ed_linhas_lojas(ws):
    """Linhas (1-based) das lojas — mesma regra do ler_filiais: da linha 9
    em diante, as que têm CNPJ válido na coluna M."""
    from perfil import _normaliza_cnpj
    return [r for r in range(9, ws.max_row + 1) if ws.cell(r, 13).value and _normaliza_cnpj(ws.cell(r, 13).value)]


_ERRO_LOGIN_EXCEL = 'Sessão expirada — recarregue a página (Ctrl+F5) e entre de novo'


def _excel_registra(chave, sess, arquivo, anterior=None):
    """05/12/2026 (2): QUEM SUBIU CADA EXCEL. Chamado pelas rotas que
    recebem planilha (perfil, motoristas, faturamento avulso, master):
    guarda a versão anterior em perfis/_bak_<chave>.xlsx (quando existe —
    vira o "desfazer" da tela), grava autor/arquivo em
    perfis/_hist_<chave>.json e deixa uma linha no log. Nunca derruba o
    envio: se o registro falhar, só avisa no log."""
    try:
        if anterior:
            _ed_blob(f'_bak_{chave}.xlsx').upload_from_string(
                anterior, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        _ed_grava_historico(chave, sess, 'excel', 0, arquivo=arquivo or '')
        print(f'[INFO] excel {chave}: arquivo {arquivo!r} enviado por {(sess or {}).get("usuario") or "(sem login)"}')
    except Exception as e:
        print(f'[WARN] excel {chave}: não consegui registrar o envio: {e}')


def _ed_limpa_caches():
    """Validade (2 min) e agente (5 min) guardam o perfil em memória; depois
    de editar, zera pra mudança valer na hora."""
    for mod, attr, chave in (('validade', '_cache_cat', 'cat'), ('agente', '_cache_dir', 'd')):
        try:
            m = __import__(mod)
            getattr(m, attr)[chave] = None
        except Exception:
            pass
    _cache_coord['d'] = None      # coordenadas das lojas (pedido avulso)


def _ed_cliente_ok(cliente):
    return (cliente in CLIENTES or cliente in CLIENTES_MANUAIS) and perfil_existe(cliente)


@app.route('/perfil/<cliente>/download')
def perfil_download(cliente):
    """Baixa o Excel do perfil QUE ESTÁ VALENDO (com as edições da tela)."""
    if not _exige_escritorio():
        return jsonify({'erro': 'Sessão inválida — entre de novo'}), 401
    if not _ed_cliente_ok(cliente):
        return jsonify({'erro': 'Cliente sem perfil no servidor'}), 404
    nome = perfil_filename(cliente) or f'{cliente}_perfil.xlsx'
    return send_file(io.BytesIO(carregar_perfil_bytes(cliente)), as_attachment=True, download_name=nome,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@app.route('/perfil/<cliente>/editar', methods=['GET'])
def perfil_editar_ler(cliente):
    if not _exige_escritorio():
        return jsonify({'erro': 'Sessão inválida — entre de novo'}), 401
    if not _ed_cliente_ok(cliente):
        return jsonify({'erro': 'Cliente sem perfil no servidor'}), 404
    try:
        from perfil import _cel_para_texto
        _, ws = _ed_abre(cliente)
        produtos = [{'linha': r, 'cod': _cel_para_texto(ws.cell(r, 2).value), 'nome': str(ws.cell(r, 3).value or '').strip(),
                     'embalagem': str(ws.cell(r, 5).value or '').strip(), 'unid': str(ws.cell(r, 8).value or 'kg').strip(),
                     'preco': float(ws.cell(r, _ED_COL_PRECO).value or 0)} for r in _ed_linhas_produtos(ws)]
        lojas = [{'linha': r, 'numero': _cel_para_texto(ws.cell(r, 15).value), 'nome': str(ws.cell(r, 14).value or '').strip(),
                  'encarregados': [{'nome': _cel_para_texto(ws.cell(r, cn).value), 'telefone': _cel_para_texto(ws.cell(r, ct).value)}
                                   for cn, ct in _ED_COLS_ENC]} for r in _ed_linhas_lojas(ws)]
        hist = _ed_historico(cliente)
        return jsonify({'ok': True, 'cliente': cliente, 'arquivo': perfil_filename(cliente),
                        'vendedor': _cel_para_texto(ws.cell(3, 9).value), 'telefone': _cel_para_texto(ws.cell(3, 10).value),
                        'produtos': produtos, 'lojas': lojas, 'historico': hist,
                        'podeDesfazer': _ed_blob(f'_bak_{cliente}.xlsx').exists()})
    except Exception as e:
        traceback.print_exc()
        return jsonify({'erro': f'Não consegui abrir o perfil: {e}'}), 500


def _ed_tel_ok(t):
    d = re.sub(r'\D', '', t)
    if d.startswith('55') and len(d) > 11:
        d = d[2:]
    return len(d) in (10, 11)


@app.route('/perfil/<cliente>/editar', methods=['POST'])
def perfil_editar_salvar(cliente):
    """Grava no Excel do perfil os preços e telefones vindos da tela.
    Valida TUDO antes de mexer; qualquer erro -> nada é gravado."""
    sess = _exige_escritorio()
    if not sess:
        return jsonify({'erro': 'Sessão inválida — entre de novo'}), 401
    if not _ed_cliente_ok(cliente):
        return jsonify({'erro': 'Cliente sem perfil no servidor'}), 404
    body = request.get_json(silent=True) or {}
    try:
        from perfil import _cel_para_texto
        atual = carregar_perfil_bytes(cliente)
        wb = openpyxl.load_workbook(io.BytesIO(atual))
        ws = wb[wb.sheetnames[0]]
        lin_prod, lin_loja = set(_ed_linhas_produtos(ws)), set(_ed_linhas_lojas(ws))
        erros, mud = [], []

        for p in body.get('precos') or []:
            r = int(p.get('linha') or 0)
            if r not in lin_prod:
                erros.append(f'Produto da linha {r} não existe mais no perfil — feche e abra de novo.')
                continue
            nome = str(ws.cell(r, 3).value or '').strip()
            try:
                v = round(float(str(p.get('preco')).replace('R$', '').replace(' ', '').replace('.', '').replace(',', '.')
                                if isinstance(p.get('preco'), str) else p.get('preco')), 4)
                if v < 0:
                    raise ValueError
            except Exception:
                erros.append(f'Preço inválido em {nome}.')
                continue
            if abs(float(ws.cell(r, _ED_COL_PRECO).value or 0) - v) > 1e-9:
                mud.append((r, _ED_COL_PRECO, v))

        if 'telefone' in body:
            tel = str(body.get('telefone') or '').strip()
            if tel and not _ed_tel_ok(tel):
                erros.append('Telefone do vendedor inválido (use DDD + número).')
            elif tel != _cel_para_texto(ws.cell(3, 10).value):
                mud.append((3, 10, tel or None))

        for l in body.get('lojas') or []:
            r = int(l.get('linha') or 0)
            if r not in lin_loja:
                erros.append(f'Loja da linha {r} não existe mais no perfil — feche e abra de novo.')
                continue
            loja = str(ws.cell(r, 14).value or '').strip()
            encs = (l.get('encarregados') or [])[:3]
            for i, (cn, ct) in enumerate(_ED_COLS_ENC):
                if i >= len(encs):
                    break
                nome = str(encs[i].get('nome') or '').strip()
                tel = str(encs[i].get('telefone') or '').strip()
                if bool(nome) != bool(tel):
                    erros.append(f'{loja}: encarregado {i + 1} precisa de nome E telefone (ou os dois vazios).')
                    continue
                if tel and not _ed_tel_ok(tel):
                    erros.append(f'{loja}: telefone do encarregado {i + 1} inválido (use DDD + número).')
                    continue
                if nome != _cel_para_texto(ws.cell(r, cn).value):
                    mud.append((r, cn, nome or None))
                if tel != _cel_para_texto(ws.cell(r, ct).value):
                    mud.append((r, ct, tel or None))

        if erros:
            return jsonify({'erro': 'Corrija antes de salvar', 'erros': erros[:12]}), 400
        if not mud:
            return jsonify({'ok': True, 'alteracoes': 0, 'mensagem': 'Nada foi alterado'})

        for r, c, v in mud:
            cel = ws.cell(r, c)
            cel.value = v
            if c != _ED_COL_PRECO and v is not None:
                cel.number_format = '@'          # telefone/nome sempre como TEXTO
        saida = io.BytesIO()
        wb.save(saida)
        novo = saida.getvalue()
        ler_perfil(novo)                          # prova de leitura: se o arquivo novo
        ler_filiais(novo)                         # não abrir, NÃO substitui o atual
        _ed_blob(f'_bak_{cliente}.xlsx').upload_from_string(
            atual, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        salvar_perfil(cliente, novo, perfil_filename(cliente) or f'{cliente}_perfil.xlsx')
        hist = _ed_grava_historico(cliente, sess, 'edição', len(mud))
        _ed_limpa_caches()
        print(f'[INFO] perfil {cliente}: {len(mud)} célula(s) alterada(s) na tela por {sess.get("usuario")}')
        return jsonify({'ok': True, 'alteracoes': len(mud), 'historico': hist, 'avisos': _validar_perfil(cliente, novo)})
    except Exception as e:
        traceback.print_exc()
        return jsonify({'erro': f'Não consegui salvar: {e}'}), 500


@app.route('/perfil/<cliente>/desfazer', methods=['POST'])
def perfil_editar_desfazer(cliente):
    """Volta UM passo: troca o perfil atual pela cópia guardada na última
    edição (e guarda o atual no lugar — desfazer de novo refaz)."""
    sess = _exige_escritorio()
    if not sess:
        return jsonify({'erro': 'Sessão inválida — entre de novo'}), 401
    if not _ed_cliente_ok(cliente):
        return jsonify({'erro': 'Cliente sem perfil no servidor'}), 404
    try:
        bak = _ed_blob(f'_bak_{cliente}.xlsx')
        if not bak.exists():
            return jsonify({'erro': 'Não há versão anterior guardada'}), 400
        anterior, atual = bak.download_as_bytes(), carregar_perfil_bytes(cliente)
        ler_perfil(anterior)
        salvar_perfil(cliente, anterior, perfil_filename(cliente) or f'{cliente}_perfil.xlsx')
        bak.upload_from_string(atual, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        hist = _ed_grava_historico(cliente, sess, 'desfeito', 0)
        _ed_limpa_caches()
        print(f'[INFO] perfil {cliente}: última edição DESFEITA por {sess.get("usuario")}')
        return jsonify({'ok': True, 'historico': hist})
    except Exception as e:
        traceback.print_exc()
        return jsonify({'erro': f'Não consegui desfazer: {e}'}), 500


# ─────────────────────────────────────────────────────────────────────
# MOTORISTAS NA TELA DE ADMINISTRAÇÃO (05/12/2026)
# ─────────────────────────────────────────────────────────────────────
# Quadro "Motoristas" do admin.html: adicionar, apagar e editar na tela, e
# baixar o Excel. O dado continua onde sempre esteve — a planilha
# perfis/_motoristas.xlsx (Nome | Telefone) — então Plano de Entrega, Mapa,
# WhatsApp e o botão "↑ Motoristas" da Lista Pedidos seguem iguais.
# Mesma proteção da edição de perfil: cópia da versão anterior em
# perfis/_bak__motoristas.xlsx (um passo de desfazer) + quem alterou.
def _mot_lista():
    return ler_motoristas(carregar_perfil_bytes(_MOTORISTAS_KEY)) if perfil_existe(_MOTORISTAS_KEY) else []


def _mot_tel(t):
    d = re.sub(r'\D', '', str(t or ''))
    return d[2:] if (d.startswith('55') and len(d) > 11) else d


def _mot_em_entrega():
    """Telefones (só dígitos, sem 55) de motoristas com entrega NÃO finalizada."""
    try:
        return sorted({_mot_tel(e.get('telefoneMotorista')) for e in listar_entregas()
                       if e.get('status') != 'finalizada' and e.get('telefoneMotorista')})
    except Exception as e:
        print(f'[WARN] motoristas: não consegui ler as entregas: {e}')
        return []


def _mot_xlsx(lista):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Motoristas'
    ws.append(['Nome', 'Telefone'])
    for m in lista:
        ws.append([m['nome'], m['telefone']])
    for linha in ws.iter_rows(min_row=1):
        for c in linha:
            c.number_format = '@'                 # telefone como TEXTO, sempre
    ws['A1'].font = ws['B1'].font = openpyxl.styles.Font(bold=True)
    ws.column_dimensions['A'].width = 32
    ws.column_dimensions['B'].width = 22
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


@app.route('/admin/motoristas', methods=['GET'])
def admin_motoristas_ler():
    if not _exige_admin():
        return jsonify({'erro': 'acesso restrito'}), 403
    try:
        return jsonify({'ok': True, 'motoristas': _mot_lista(), 'emEntrega': _mot_em_entrega(),
                        'historico': _ed_historico(_MOTORISTAS_KEY),
                        'podeDesfazer': _ed_blob(f'_bak_{_MOTORISTAS_KEY}.xlsx').exists()})
    except Exception as e:
        traceback.print_exc()
        return jsonify({'erro': f'Não consegui ler os motoristas: {e}'}), 500


@app.route('/admin/motoristas', methods=['POST'])
def admin_motoristas_salvar():
    """Body: {motoristas: [{nome, telefone}, ...]} = a lista COMPLETA, na
    ordem da tela. Valida tudo antes; com erro, nada é gravado."""
    sess = _exige_admin()
    if not sess:
        return jsonify({'erro': 'acesso restrito'}), 403
    body = request.get_json(silent=True) or {}
    try:
        lista, erros, vistos = [], [], {}
        for i, m in enumerate(body.get('motoristas') or [], 1):
            nome, tel = str(m.get('nome') or '').strip(), str(m.get('telefone') or '').strip()
            if not nome and not tel:
                continue                              # linha em branco: ignora
            if not nome or not tel:
                erros.append(f'Linha {i}: preencha nome E telefone.')
                continue
            if not _ed_tel_ok(tel):
                erros.append(f'{nome}: telefone inválido (use DDD + número).')
                continue
            if _mot_tel(tel) in vistos:
                erros.append(f'{nome}: mesmo telefone de {vistos[_mot_tel(tel)]}.')
                continue
            vistos[_mot_tel(tel)] = nome
            lista.append({'nome': nome, 'telefone': tel})
        if erros:
            return jsonify({'erro': 'Corrija antes de salvar', 'erros': erros[:12]}), 400
        antes = _mot_lista()
        if [(m['nome'], m['telefone']) for m in antes] == [(m['nome'], m['telefone']) for m in lista]:
            return jsonify({'ok': True, 'alteracoes': 0, 'mensagem': 'Nada foi alterado'})
        novo = _mot_xlsx(lista)
        if [(m['nome'], _mot_tel(m['telefone'])) for m in ler_motoristas(novo)] != [(m['nome'], _mot_tel(m['telefone'])) for m in lista]:
            return jsonify({'erro': 'A planilha gerada não confere com a tela — nada foi gravado'}), 500
        if perfil_existe(_MOTORISTAS_KEY):
            _ed_blob(f'_bak_{_MOTORISTAS_KEY}.xlsx').upload_from_string(
                carregar_perfil_bytes(_MOTORISTAS_KEY),
                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        salvar_perfil(_MOTORISTAS_KEY, novo, 'motoristas.xlsx')
        a, d = {_mot_tel(m['telefone']) for m in antes}, {_mot_tel(m['telefone']) for m in lista}
        n = len(a ^ d) + sum(1 for m in lista if _mot_tel(m['telefone']) in a and
                             next(x['nome'] for x in antes if _mot_tel(x['telefone']) == _mot_tel(m['telefone'])) != m['nome'])
        hist = _ed_grava_historico(_MOTORISTAS_KEY, sess, 'edição', max(n, 1))
        print(f'[INFO] motoristas: lista alterada na tela por {sess.get("usuario")} ({len(antes)} -> {len(lista)})')
        return jsonify({'ok': True, 'alteracoes': max(n, 1), 'total': len(lista), 'historico': hist})
    except Exception as e:
        traceback.print_exc()
        return jsonify({'erro': f'Não consegui salvar: {e}'}), 500


@app.route('/admin/motoristas/download')
def admin_motoristas_download():
    if not _exige_admin():
        return jsonify({'erro': 'acesso restrito'}), 403
    if not perfil_existe(_MOTORISTAS_KEY):
        return jsonify({'erro': 'Ainda não há planilha de motoristas'}), 404
    return send_file(io.BytesIO(carregar_perfil_bytes(_MOTORISTAS_KEY)), as_attachment=True, download_name='motoristas.xlsx',
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@app.route('/admin/motoristas/desfazer', methods=['POST'])
def admin_motoristas_desfazer():
    sess = _exige_admin()
    if not sess:
        return jsonify({'erro': 'acesso restrito'}), 403
    try:
        bak = _ed_blob(f'_bak_{_MOTORISTAS_KEY}.xlsx')
        if not bak.exists():
            return jsonify({'erro': 'Não há versão anterior guardada'}), 400
        anterior, atual = bak.download_as_bytes(), carregar_perfil_bytes(_MOTORISTAS_KEY)
        ler_motoristas(anterior)
        salvar_perfil(_MOTORISTAS_KEY, anterior, 'motoristas.xlsx')
        bak.upload_from_string(atual, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        hist = _ed_grava_historico(_MOTORISTAS_KEY, sess, 'desfeito', 0)
        return jsonify({'ok': True, 'historico': hist})
    except Exception as e:
        traceback.print_exc()
        return jsonify({'erro': f'Não consegui desfazer: {e}'}), 500


@app.route('/master', methods=['POST'])
def upload_master():
    """Salva/atualiza a tabela mestra de produtos (MASTER.xlsx) e recarrega o cache."""
    sess = _exige_escritorio()            # 05/12/2026 (2): exige login e registra quem enviou
    if not sess:
        return jsonify({'erro': _ERRO_LOGIN_EXCEL}), 401
    f = request.files.get('master') or request.files.get('file')
    if not f:
        return jsonify({'erro': 'Envie o arquivo master'}), 400
    try:
        anterior = carregar_master_bytes() if master_existe() else None
        salvar_master(f.read())
        _excel_registra('_master', sess, f.filename or 'MASTER.xlsx', anterior)
        n = len(master.recarregar())
        return jsonify({'ok': True, 'codigos': n, 'mensagem': f'Tabela mestra salva ({n} códigos)'})
    except Exception as e:
        return jsonify({'erro': str(e)}), 500


@app.route('/master/status')
def master_status():
    """Informa se a tabela mestra existe e quantos códigos mapeia."""
    try:
        existe = master_existe()
        return jsonify({'existe': existe, 'codigos': len(master.get_mapa()) if existe else 0})
    except Exception as e:
        return jsonify({'erro': str(e)}), 500


@app.route('/logo/<cliente>')
def logo(cliente):
    """Retorna a logo extraída do perfil Excel do cliente."""
    if not perfil_existe(cliente):
        return jsonify({'erro': 'Perfil não encontrado'}), 404
    try:
        perfil_bytes = carregar_perfil_bytes(cliente)
        wb = openpyxl.load_workbook(io.BytesIO(perfil_bytes))
        ws = wb[wb.sheetnames[0]]
        if not ws._images:
            return jsonify({'erro': 'Sem imagem no perfil'}), 404
        img = ws._images[0]
        img.ref.seek(0)
        data = img.ref.read()
        return send_file(io.BytesIO(data), mimetype='image/png')
    except Exception as e:
        return jsonify({'erro': str(e)}), 500


def _fmt_data_prog(iso):
    """Converte '2026-07-10T08:00:00' -> '10/07/2026' para o campo Data Entrega."""
    if not iso:
        return ''
    try:
        return datetime.datetime.fromisoformat(iso).strftime('%d/%m/%Y')
    except Exception:
        try:
            return datetime.fromisoformat(iso).strftime('%d/%m/%Y')
        except Exception:
            return ''


@app.route('/processar', methods=['POST'])
def processar():
    try:
        perfil_file = request.files.get('perfil')
        pedido_file = request.files.get('pedido')
        cliente = request.form.get('cliente', 'dom_atacarejo')
        data_prog = (request.form.get('dataEntregaProgramada') or '').strip() or None

        if not pedido_file:
            return jsonify({'erro': 'Envie o pedido'}), 400

        if cliente not in CLIENTES:
            return jsonify({'erro': f'Cliente {cliente} não implementado'}), 400

        # Perfil: usa o enviado agora (e salva) ou o salvo no servidor
        if perfil_file:
            perfil_bytes = perfil_file.read()
            _anterior = carregar_perfil_bytes(cliente) if perfil_existe(cliente) else None
            salvar_perfil(cliente, perfil_bytes, perfil_file.filename)
            # 05/12/2026 (2): perfil enviado junto com o pedido -> registra quem
            _excel_registra(cliente, _sessao_atual()[1], perfil_file.filename, _anterior)
            _ed_limpa_caches()
        elif perfil_existe(cliente):
            perfil_bytes = carregar_perfil_bytes(cliente)
        else:
            return jsonify({'erro': f'Nenhum perfil disponível para {cliente}. Faça upload do perfil primeiro.'}), 400

        meta, produtos = ler_perfil(perfil_bytes)
        filiais_map = ler_filiais(perfil_bytes)
        pdf_bytes = pedido_file.read()

        parse_fn = CLIENTES[cliente]['parse']
        filiais = parse_fn(pdf_bytes, produtos)
        if cliente == 'assai' and filiais:
            meta['empresa'] = filiais[0]['empresa']

        if not filiais:
            return jsonify({'erro': 'Nenhuma filial encontrada no pedido'}), 400

        # Enriquecer cada filial com nome oficial e número, buscando pelo CNPJ
        # (regra única para todos os clientes: CNPJ é o dado mais confiável)
        for fd in filiais:
            nome_oficial, num_filial = buscar_filial(fd.get('cnpj', ''), filiais_map)
            if nome_oficial:
                fd['filial'] = nome_oficial
            if num_filial is not None:
                fd['numFilial'] = num_filial
            # Enriquecer com lat/lng do Perfil
            cnpj_norm = fd.get('cnpj', '').replace('.','').replace('/','').replace('-','')
            if cnpj_norm in filiais_map:
                fd['lat'] = filiais_map[cnpj_norm].get('lat')
                fd['lng'] = filiais_map[cnpj_norm].get('lng')
                fd['regiao'] = filiais_map[cnpj_norm].get('regiao')

        dados = {**meta, 'filiais': filiais, 'clienteNome': CLIENTES[cliente]['nome']}

        # Extrair logo do perfil para o PDF
        logo_bytes = None
        try:
            wb_logo = openpyxl.load_workbook(io.BytesIO(perfil_bytes))
            ws_logo = wb_logo[wb_logo.sheetnames[0]]
            if ws_logo._images:
                ws_logo._images[0].ref.seek(0)
                logo_bytes = ws_logo._images[0].ref.read()
        except Exception:
            pass

        arquivos, eb_simples, pb_simples, split = _gerar_arquivos_por_empresa(dados, filiais, logo_bytes=logo_bytes)

        # Salvar o romaneio de cada filial. O romaneio alimenta a LISTA e o
        # mapa; salvamos SEMPRE que houver itens, mesmo sem lat/lng (aí o
        # pedido aparece na lista e o mapa só não plota o pino — o mapa já
        # ignora romaneio sem coordenada). Antes, sem coordenada o pedido
        # sumia da lista também (bug: filial sem lat/lng no perfil).
        from datetime import datetime
        for fd in filiais:
            lat = fd.get('lat')
            lng = fd.get('lng')
            its = fd.get('itens', [])
            if not its:
                continue
            emps = _empresas_da_filial(fd, dados)
            # FIX (01/08/2026): o nome do arquivo usava a filial/razão social
            # extraída do PDF do pedido (ex.: "EMANUEL COMERCIO DE GENEROS
            # ALIMENTICIOS LTDA" para clientes SuasVendas), deixando o nome
            # longo e quebrando a importação em outro sistema. Voltou a usar
            # só o nome curto do cliente (a chave do parser, ex.: 'obom',
            # 'superprix') + timestamp com MICROSSEGUNDOS — suficiente pro
            # operador reconhecer o cliente de cara, e nunca repete mesmo
            # processando várias filiais do mesmo cliente quase juntas.
            ts = datetime.utcnow().strftime('%Y%m%d_%H%M%S_%f')
            rid = f"{cliente}_{ts}"
            cnpj_norm_wa = fd.get('cnpj', '').replace('.', '').replace('/', '').replace('-', '')
            salvar_romaneio(rid, {
                'id': rid,
                'cliente': cliente,
                'clienteNome': CLIENTES[cliente]['nome'],
                'filial': fd['filial'],
                'numero': fd.get('numFilial', ''),
                'regiao': fd.get('regiao', ''),
                'cnpj': fd.get('cnpj', ''),
                'lat': lat,
                'lng': lng,
                'dataPedido': fd.get('dataPedido', fd.get('dataEmissao', '')),
                'dataGeracao': datetime.utcnow().isoformat(),
                'kgPlanejados': round(sum(float(i.get('kgPlanejados', 0)) for i in its), 1),
                'itens': [{'cod': str(i.get('codInterno') or '').strip(), 'nome': str(i.get('nomeProduto') or ''), 'kg': round(_kg_pdf(i), 3)} for i in its],
                'pedidoNum': fd.get('pedidoNum', ''),
                'empresas': emps,
                'dataEntregaProgramada': data_prog,
                # NOVO (22/08/2026) - canal WhatsApp (whatsapp.py)
                'vendedor': meta.get('vendedor', ''),
                'telefoneVendedor': meta.get('telefone', ''),
                'encarregados': filiais_map.get(cnpj_norm_wa, {}).get('encarregados', []),
            })
            # Se o pedido foi programado, usa a data programada no campo Data Entrega
            if data_prog:
                fd['dataEntrega'] = _fmt_data_prog(data_prog)
            # Persistir PDF+Excel do romaneio (separados por empresa se for pedido dividido)
            _persistir_arquivos_romaneio(rid, dados, fd, emps, logo_bytes)

        todos_itens = [i for f in filiais for i in f['itens']]
        return jsonify({
            'ok': True,
            'split': split,
            'filiais': len(filiais),
            'itens': len(todos_itens),
            'totalKg': round(sum(i['kgPlanejados'] for i in todos_itens), 1),
            'totalValor': round(sum(i['valorPedido'] for i in todos_itens), 2),
            'resumo': [{'filial': f['filial'], 'pedidoNum': f.get('pedidoNum', ''),
                        'itens': len(f['itens']),
                        'kg': round(sum(i['kgPlanejados'] for i in f['itens']), 1),
                        'valor': round(sum(i['valorPedido'] for i in f['itens']), 2)}
                       for f in filiais],
            'arquivos': arquivos,
            # compatibilidade retroativa (caso simples) — reaproveita o que já foi gerado acima
            'excel': base64.b64encode(eb_simples).decode() if eb_simples is not None else '',
            'pdf': base64.b64encode(pb_simples).decode() if pb_simples is not None else '',
        })

    except Exception as e:
        traceback.print_exc()
        return jsonify({'erro': str(e)}), 500


@app.route('/operadores/<cliente>')
def operadores_cliente(cliente):
    """Lista os operadores cadastrados no Perfil de um cliente do fluxo
    manual, pra alimentar o dropdown de quem está lançando o pedido."""
    if cliente not in CLIENTES_MANUAIS and cliente not in CLIENTES:
        return jsonify({'erro': f'Cliente {cliente} não encontrado'}), 400
    if not perfil_existe(cliente):
        return jsonify({'erro': 'Perfil não encontrado'}), 404
    perfil_bytes = carregar_perfil_bytes(cliente)
    return jsonify({'operadores': ler_operadores(perfil_bytes)})


@app.route('/filiais/<cliente>')
def filiais_cliente(cliente):
    """Lista as filiais disponíveis pro popup de pedido manual.
    Clientes multiFilial=True: lê a tabela M:N:O:P:Q do Perfil (várias lojas).
    Clientes multiFilial=False (ex: Guanabara Central): não existe tabela —
    devolve uma única filial sintetizada a partir do cabeçalho do Perfil
    (CNPJ/Filial/Endereço únicos), pra manter o mesmo formato de resposta
    e o frontend não precisar de um caminho de código totalmente separado."""
    if cliente not in CLIENTES_MANUAIS and cliente not in CLIENTES:
        return jsonify({'erro': f'Cliente {cliente} não encontrado'}), 400
    if not perfil_existe(cliente):
        return jsonify({'erro': 'Perfil não encontrado'}), 404
    perfil_bytes = carregar_perfil_bytes(cliente)
    if _cliente_meta(cliente).get('multiFilial', True):
        filiais_map = ler_filiais(perfil_bytes)
        lista = [{'cnpj': cnpj, 'nome': info['nome'], 'numero': info['numero'],
                  'endereco': info['endereco'], 'cidade': info['cidade']}
                 for cnpj, info in filiais_map.items()]
    else:
        meta, _ = ler_perfil(perfil_bytes)
        lista = [{
            'cnpj': _normaliza_cnpj(meta.get('cnpjPerfil', '')),
            'nome': meta.get('filialPerfil') or meta.get('clienteNomePerfil') or _cliente_meta(cliente)['nome'],
            'numero': None,
            'endereco': meta.get('enderecoPerfil', ''),
            'cidade': '',
        }]
    lista.sort(key=lambda f: f['nome'])
    return jsonify({'filiais': lista, 'multiFilial': _cliente_meta(cliente).get('multiFilial', True)})


@app.route('/produtos/<cliente>')
def produtos_cliente(cliente):
    """Lista os produtos cadastrados no Perfil de um cliente do fluxo
    manual, pra pré-popular as linhas do popup (nome, formato, embalagem
    e a unidade em que a quantidade deve ser digitada — cx ou kg)."""
    if cliente not in CLIENTES_MANUAIS and cliente not in CLIENTES:
        return jsonify({'erro': f'Cliente {cliente} não encontrado'}), 400
    if not perfil_existe(cliente):
        return jsonify({'erro': 'Perfil não encontrado'}), 404
    perfil_bytes = carregar_perfil_bytes(cliente)
    _, produtos = ler_perfil(perfil_bytes)
    lista = [{
        'index': i,
        'codInterno': p['codInterno'],
        'nomePerfil': p['nomePerfil'],
        'formato': p['formato'],
        'embalagem': p['embalagem'],
        'unidFat': p['unidFat'],
        'kgCx': p['kgCx'],
        'precoUnit': p['precoUnit'],
    } for i, p in enumerate(produtos)]
    return jsonify({'produtos': lista})


@app.route('/processar-manual', methods=['POST'])
def processar_manual():
    """Gera Excel+PDF a partir de um pedido lançado manualmente no popup
    (clientes sem PDF de pedido — pedidos por telefone/WhatsApp em formato
    livre). O operador escolhe a filial pelo nome e digita a quantidade de
    cada produto já pré-carregado do Perfil; nenhum parsing de texto livre
    é necessário, já que o produto e a filial vêm de seleção direta."""
    try:
        body = request.get_json(force=True) or {}
        data_prog = (body.get('dataEntregaProgramada') or '') or None
        cliente = body.get('cliente', '')
        operador = body.get('operador', '')
        filial_nome = body.get('filialNome', '')
        itens_form = body.get('itens', [])

        if cliente not in CLIENTES_MANUAIS and cliente not in CLIENTES:
            return jsonify({'erro': f'Cliente {cliente} não encontrado'}), 400
        if not perfil_existe(cliente):
            return jsonify({'erro': f'Nenhum perfil disponível para {cliente}'}), 400
        if not operador:
            return jsonify({'erro': 'Selecione o operador'}), 400

        multi_filial = _cliente_meta(cliente).get('multiFilial', True)
        if multi_filial and not filial_nome:
            return jsonify({'erro': 'Selecione a filial'}), 400

        perfil_bytes = carregar_perfil_bytes(cliente)
        meta, produtos = ler_perfil(perfil_bytes)
        operadores_validos = ler_operadores(perfil_bytes)

        if operador not in operadores_validos:
            return jsonify({'erro': f'Operador "{operador}" não cadastrado no perfil'}), 400

        if multi_filial:
            # encontra a filial selecionada pelo nome (a seleção é direta, não por CNPJ extraído de PDF)
            filiais_map = ler_filiais(perfil_bytes)
            cnpj_sel, filial_info = None, None
            for cnpj, info in filiais_map.items():
                if info['nome'] == filial_nome:
                    cnpj_sel, filial_info = cnpj, info
                    break
            if not filial_info:
                return jsonify({'erro': f'Filial "{filial_nome}" não encontrada no perfil'}), 400
        else:
            # cliente 'Central': CNPJ/Filial/Endereço únicos, vêm do cabeçalho do Perfil
            cnpj_sel = _normaliza_cnpj(meta.get('cnpjPerfil', ''))
            _central = ler_filiais(perfil_bytes).get(cnpj_sel, {})
            filial_info = {
                'nome': meta.get('filialPerfil') or meta.get('clienteNomePerfil') or _cliente_meta(cliente)['nome'],
                'numero': _central.get('numero'),
                'endereco': meta.get('enderecoPerfil', ''),
                'lat': _central.get('lat'),
                'lng': _central.get('lng'),
                'regiao': _central.get('regiao'),
            }

        itens = []
        for it in itens_form:
            qtde = it.get('quantidade')
            if not qtde:
                continue  # linha em branco, produto não pedido nessa ligação
            qtde = float(qtde)
            if qtde <= 0:
                continue
            idx = it.get('index')
            produto = produtos[idx] if isinstance(idx, int) and 0 <= idx < len(produtos) else None
            if not produto:
                continue
            kgCx = produto['kgCx']
            unidFat = produto['unidFat']
            # FIX (29/07/2026): itens vendidos em PACOTE ('pct') não tinham
            # nenhuma conversão aqui — kgPlan ficava com o Nº de pacotes
            # digitado, tratado como se já fosse kg. Isso inflava o total
            # em qualquer lugar que usa kgPlanejados direto (card de pedido
            # na lista/mapa, Excel de upload, Demanda de Produção); só o PDF
            # de expedição corrigia isoladamente na hora de desenhar
            # (pdf_gen.py, _kg_pdf). Convertendo aqui, na origem, kgPlan já
            # nasce em kg reais e todo o resto do sistema fica consistente
            # automaticamente.
            if unidFat == 'cx':
                kgPlan = qtde * kgCx
            elif unidFat == 'pct':
                n = _pacotes_por_caixa(produto.get('embalagem', ''))
                kgPlan = qtde * (kgCx / n) if n else qtde  # sem N legível: mantém como estava (não piora)
            else:
                kgPlan = qtde
            preco = produto['precoUnit']
            itens.append({
                'empresa': produto.get('empresa'),
                'codInterno': produto['codInterno'],
                'nomeProduto': produto['nomePerfil'],
                'formato': produto.get('formato', ''),
                'embalagem': produto.get('embalagem', ''),
                'kgCx': kgCx,
                'kgPlanejados': kgPlan,
                'nrCaixas': round(kgPlan / kgCx, 1) if kgCx else 0,
                'obs': produto.get('obs', ''),
                'qtdeMultipl': qtde if unidFat == 'cx' else kgPlan,
                'precoUnit': preco,
                'valorPedido': round(kgPlan * preco, 2),
                'precoSistema': preco,
                'unidFat': unidFat,
            })

        if not itens:
            return jsonify({'erro': 'Nenhum item com quantidade preenchida'}), 400

        agora = datetime.datetime.now()
        pedido_num = body.get('pedidoNum', '').strip() or f"MANUAL-{agora.strftime('%Y%m%d-%H%M%S')}"

        lat = filial_info.get('lat')
        lng = filial_info.get('lng')

        filiais = [{
            'filial': filial_info['nome'],
            'numFilial': filial_info['numero'],
            'pedidoNum': pedido_num,
            'cnpj': cnpj_sel,
            'endereco': filial_info['endereco'],
            'dataPedido': agora.strftime('%d/%m/%Y'),
            'dataEntrega': '',
            'condPgto': '',
            'solicitante': operador,
            'empresa': meta.get('empresa', 2),
            'regiao': filial_info.get('regiao'),
            'itens': itens,
            'lat': lat,
            'lng': lng,
        }]

        dados = {**meta, 'filiais': filiais, 'clienteNome': _cliente_meta(cliente)['nome']}

        # Extrair logo do perfil para o PDF (antes de salvar o romaneio, pois o
        # PDF do romaneio também precisa da logo)
        logo_bytes = None
        try:
            import openpyxl, io as _io
            wb_logo = openpyxl.load_workbook(_io.BytesIO(perfil_bytes))
            ws_logo = wb_logo[wb_logo.sheetnames[0]]
            if ws_logo._images:
                ws_logo._images[0].ref.seek(0)
                logo_bytes = ws_logo._images[0].ref.read()
        except Exception:
            pass

        # Salvar pin de mapa se tiver coordenadas
        if lat is not None and lng is not None:
            # FIX (01/08/2026): ver comentário equivalente em /processar.
            ts = datetime.datetime.utcnow().strftime('%Y%m%d_%H%M%S_%f')
            rid = f"{cliente}_{ts}"
            salvar_romaneio(rid, {
                'id': rid,
                'cliente': cliente,
                'clienteNome': _cliente_meta(cliente)['nome'],
                'filial': filial_info['nome'],
                'numero': filial_info.get('numero'),
                'regiao': filial_info.get('regiao', ''),
                'cnpj': cnpj_sel,
                'lat': lat,
                'lng': lng,
                'dataPedido': agora.strftime('%d/%m/%Y'),
                'dataGeracao': datetime.datetime.utcnow().isoformat(),
                'dataEntregaProgramada': data_prog,
                'kgPlanejados': round(sum(float(i.get('kgPlanejados', 0)) for i in itens), 1),
                'itens': [{'cod': str(i.get('codInterno') or '').strip(), 'nome': str(i.get('nomeProduto') or ''), 'kg': round(_kg_pdf(i), 3)} for i in itens],
                'pedidoNum': pedido_num,
                'empresas': _empresas_da_filial(filiais[0], dados),
                # NOVO (22/08/2026) - canal WhatsApp (whatsapp.py)
                'vendedor': meta.get('vendedor', ''),
                'telefoneVendedor': meta.get('telefone', ''),
                'encarregados': filial_info.get('encarregados', []),
            })
            # Persistir PDF+Excel do romaneio (separados por empresa se dividido)
            if data_prog:
                filiais[0]['dataEntrega'] = _fmt_data_prog(data_prog)
            _persistir_arquivos_romaneio(rid, dados, filiais[0],
                                         _empresas_da_filial(filiais[0], dados), logo_bytes)
        else:
            print(f'[INFO] romaneio não salvo — lat={lat} lng={lng}')

        arquivos, eb_simples, pb_simples, split = _gerar_arquivos_por_empresa(dados, filiais, logo_bytes=logo_bytes)

        return jsonify({
            'ok': True,
            'split': split,
            'filiais': 1,
            'itens': len(itens),
            'totalKg': round(sum(i['kgPlanejados'] for i in itens), 1),
            'totalValor': round(sum(i['valorPedido'] for i in itens), 2),
            'pedidoNum': pedido_num,
            'resumo': [{'filial': filial_info['nome'], 'pedidoNum': pedido_num,
                        'itens': len(itens),
                        'kg': round(sum(i['kgPlanejados'] for i in itens), 1),
                        'valor': round(sum(i['valorPedido'] for i in itens), 2)}],
            'arquivos': arquivos,
            'excel': base64.b64encode(eb_simples).decode() if eb_simples is not None else '',
            'pdf': base64.b64encode(pb_simples).decode() if pb_simples is not None else '',
        })

    except Exception as e:
        traceback.print_exc()
        return jsonify({'erro': str(e)}), 500


if __name__ == '__main__':
    import os
    port = int(os.environ.get('PORT', 8080))
    app.run(host='0.0.0.0', port=port)

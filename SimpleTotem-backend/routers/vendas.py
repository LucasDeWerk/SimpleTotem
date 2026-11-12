import logging
import unicodedata
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from core.database import get_db
from core.security import get_current_user
from models.orm import Empresa
from models.schemas import (
    IniciaVendaRequest, IniciaVendaResponse, ItemVendaCalculado,
    IniciaTransacaoRequest, IniciaTransacaoStartResponse, TransacaoStatusResponse,
    ConfirmarPagamentoRequest, EstornarPedidoRequest, ConfirmarCancelamentoTransacaoRequest,
)
from fastapi.concurrency import run_in_threadpool

from services import api_session, impressora_service, sitef_service, ticketera, vendas_store
from services.sitef_session import store
from services.terminal_service import resolver_terminal_atual

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/vendas", tags=["vendas"])

# Mensagens por motivo — o cliente do totem não deve ver jargão de hardware,
# mas o operador precisa saber o que resolver (vai no detail do 409).
_MSG_IMPRESSORA = {
    "nao_configurada": "Impressora não configurada no totem.",
    "desconectada": "Impressora desconectada.",
    "sem_permissao": "Sem permissão de acesso à impressora.",
}


def _validar_impressora_pronta() -> None:
    """409 se a impressora não estiver apta a imprimir o comprovante TEF.

    Só valida o que o backend consegue verificar (configurada/conectada/
    permissão de acesso). O sensor de papel é lido no Electron, que detém o
    canal USB — ver electron/printer.js e a checagem em PaymentView.vue.
    """
    try:
        st = impressora_service.status_impressora()
    except Exception as exc:
        # Falha ao consultar não deve derrubar a venda — só registra.
        logger.warning("[Transacao] Não foi possível checar a impressora: %s", exc)
        return

    if st.get("pronta"):
        return

    motivo = st.get("motivo_indisponivel") or "indisponivel"
    detalhe = _MSG_IMPRESSORA.get(motivo, "Impressora indisponível.")
    logger.warning("[Transacao] Bloqueado: impressora indisponível (%s)", motivo)
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=f"{detalhe} Chame um atendente — o comprovante não poderia ser impresso.",
    )

# ─── Inicia Venda — cálculo do total ─────────────────────────────────────────

@router.post("/iniciavenda", response_model=IniciaVendaResponse)
def inicia_venda(
    req: IniciaVendaRequest,
    _: str = Depends(get_current_user),
):
    """
    Calcula o total da venda a partir dos itens recebidos.
    No futuro, calculará tributos e devoluções fiscais.
    Não grava nada no banco de dados ainda.
    """
    itens_calculados = []
    for item in req.itens:
        total_item = round(item.quantidade * item.preco_unitario, 2)
        itens_calculados.append(
            ItemVendaCalculado(
                produto_id=item.produto_id,
                descricao=item.descricao,
                quantidade=item.quantidade,
                preco_unitario=item.preco_unitario,
                total_item=total_item,
            )
        )

    subtotal = round(sum(i.total_item for i in itens_calculados), 2)
    desconto = 0.0  # futuro: calcular descontos/promoções
    total    = round(subtotal - desconto, 2)

    return IniciaVendaResponse(
        subtotal=subtotal,
        desconto=desconto,
        total=total,
        itens=itens_calculados,
    )


# ─── Inicia Transação — SiTef + gravação + impressão ─────────────────────────

@router.post("/iniciatransacao", response_model=IniciaTransacaoStartResponse)
def inicia_transacao(
    req: IniciaTransacaoRequest,
    request: Request,
    db: Session = Depends(get_db),
    _: str = Depends(get_current_user),
):
    """
    Inicia transação SiTef (cartão ou PIX) em background.
    O frontend deve consultar GET /vendas/transacao/{id} para QR Code e status.
    """
    # Sem impressora não se inicia pagamento: uma venda aprovada sem cupom
    # impresso nunca é confirmada (item 8.1.1 exige imprimir antes de
    # FinalizaFuncaoSiTefInterativo) e fica pendente no SiTef. O frontend já
    # checa antes, isto é a rede de proteção caso ele falhe.
    _validar_impressora_pronta()

    # LOG DIAGNÓSTICO — visível mesmo sem debug habilitado
    logger.warning(
        "[Transacao] >>> PAYLOAD RAW total_cliente=%r  itens=%r",
        req.total_cliente,
        [(i.produto_id, float(i.quantidade), float(i.preco_unitario)) for i in req.itens],
    )

    # 1. Re-calcular total
    # arredonda por item (como /iniciavenda e o carrinho) — evita 1 centavo de
    # divergência com quantidades fracionadas (produto pesável)
    total_recalculado = round(
        sum(round(float(i.quantidade) * float(i.preco_unitario), 2) for i in req.itens), 2
    )

    logger.info(
        "[Transacao] itens recebidos: %s",
        [(i.produto_id, i.quantidade, i.preco_unitario) for i in req.itens]
    )
    logger.info(
        "[Transacao] total_cliente=%.4f total_recalculado=%.4f",
        req.total_cliente, total_recalculado,
    )
    # 2. Definir total autoritativo
    if abs(total_recalculado - req.total_cliente) < 0.01:
        total_final = req.total_cliente
    else:
        logger.warning(
            "[Transacao] Divergência de total: cliente=%.2f recalculado=%.2f — usando recalculado",
            req.total_cliente, total_recalculado,
        )
        total_final = total_recalculado

    # Converter para centavos (SiTef espera inteiro em centavos)
    valor_centavos = int(round(total_final * 100))

    # 3. Cupom fiscal único (AAAAMMDDHHMMSS — exigência PIX/homologação)
    cupom = req.cupom or datetime.now().strftime("%Y%m%d%H%M%S")

    # 4. CNPJ do estabelecimento para ConfiguraIntSiTefInterativoEx
    empresa = api_session.empresa_atual(db)
    cnpj_estabelecimento = (empresa.cpf_cnpj or "") if empresa else ""

    # 5. Mapear método de pagamento para código SiTef
    # Tenta mapeamento direto pelo ID numérico (SimplesFique: 3=crédito, 4=débito, 17/20=PIX)
    # Confirmado no pinpad real: função SiTef 3=crédito, 2=débito (invertido do que a
    # documentação da CliSiTef sugere à primeira vista — vale reconferir se a Fiserv
    # atualizar a doc).
    _SFIQUE_ID_MAP = {"3": 3, "4": 2, "17": 122, "20": 122}
    mid = req.metodo_pagamento_id.strip().lstrip("0") or "0"
    if mid in _SFIQUE_ID_MAP:
        funcao_sitef = _SFIQUE_ID_MAP[mid]
        descricao_pag = mid
    else:
        descricao_pag = mid
        funcao_sitef = _metodo_para_funcao(descricao_pag)
    logger.info(
        "[Transacao] valor_centavos=%d total_final=%.2f valor_sitef=%s funcao_sitef=%d desc=%s cupom=%s",
        valor_centavos,
        total_final,
        _formatar_valor_sitef(valor_centavos),
        funcao_sitef,
        descricao_pag,
        cupom,
    )

    id_terminal = req.id_terminal
    if not id_terminal:
        terminal = resolver_terminal_atual(db, request.client.host if request.client else None)
        id_terminal = terminal["id"] if terminal else None

    restricao = ""
    num_parcelas = req.num_parcelas
    if funcao_sitef == 3:  # crédito
        restricao = _montar_restricao_parcelamento(req.tipo_parcelamento, num_parcelas)

    contexto_venda = {
        "itens": [i.model_dump() for i in req.itens],
        "total": total_final,
        "metodo_pagamento_id": req.metodo_pagamento_id,
        "id_terminal": id_terminal,
    }

    try:
        transacao_id = sitef_service.iniciar_transacao_async(
            funcao=funcao_sitef,
            valor_centavos=valor_centavos,
            cupom=cupom,
            cnpj_estabelecimento=cnpj_estabelecimento,
            total_cobrado=total_final,
            contexto_venda=contexto_venda,
            restricao=restricao,
            num_parcelas=num_parcelas,
        )
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"CliSiTef não disponível: {exc}",
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        )

    return IniciaTransacaoStartResponse(transacao_id=transacao_id, status="processando")


@router.get("/transacao/{transacao_id}", response_model=TransacaoStatusResponse)
def status_transacao(
    transacao_id: str,
    _: str = Depends(get_current_user),
):
    """Status em tempo real — mensagens CliSiTef, QR Code PIX e resultado final."""
    data = sitef_service.obter_status_transacao(transacao_id)
    if not data:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transação não encontrada")
    return TransacaoStatusResponse(**data)


@router.post("/transacao/{transacao_id}/confirmar-cancelamento")
def confirmar_cancelamento_transacao(
    transacao_id: str,
    body: ConfirmarCancelamentoTransacaoRequest,
    _: str = Depends(get_current_user),
):
    """Responde de verdade a pergunta da CliSiTef disparada pelo ANULA físico
    do pinpad (Seq. 9) — o worker está bloqueado esperando essa decisão."""
    try:
        sitef_service.responder_confirmacao_cancelamento(transacao_id, body.confirma)
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    return {"ok": True}


def _montar_restricao_parcelamento(tipo: str, num_parcelas: int) -> str:
    """Monta restrição para IniciaFuncaoSiTefInterativo conforme tipo de crédito."""
    if num_parcelas == 1 or tipo == "a_vista":
        return "{TransacoesHabilitadas=26}"
    elif tipo == "parcelado_estabelecimento":
        return "{TransacoesHabilitadas=27}"
    elif tipo == "parcelado_administradora":
        return "{TransacoesHabilitadas=39}"
    return ""


def _normalize_ascii_lower(texto: str) -> str:
    texto = unicodedata.normalize("NFKD", texto or "")
    return texto.encode("ascii", "ignore").decode().lower()


def _formatar_valor_sitef(valor_centavos: int) -> str:
    """Formata centavos para o padrão CliSiTef: '34,90'."""
    return f"{valor_centavos // 100},{valor_centavos % 100:02d}"


def _metodo_para_funcao(descricao: str) -> int:
    """
    Mapeia o ID ou descrição do tipo de pagamento para o código de função SiTef.
    IDs numéricos do SimplesFique têm prioridade: 3=crédito, 4=débito, 17/20=PIX.
    Fallback por descrição para compatibilidade com banco local.
    """
    # Mapeamento direto por ID numérico (SimplesFique)
    # Função SiTef 3=crédito, 2=débito — confirmado no pinpad real.
    _ID_MAP = {"3": 3, "4": 2, "17": 122, "20": 122}
    if str(descricao).strip() in _ID_MAP:
        return _ID_MAP[str(descricao).strip()]

    m = _normalize_ascii_lower(descricao)
    if "cred" in m:
        return 3  # Crédito
    if "deb" in m:
        return 2  # Débito
    if "voucher" in m or "beneficio" in m or "bene" in m:
        return 4
    if "pix" in m or "carteira" in m or "digital" in m or "qr" in m or "instantaneo" in m:
        return 122  # Carteira Digital — Venda (PIX)
    return 0  # Menu geral


# ─── Confirmação pós-impressão (Item 8.1.1 CliSiTef AA) ──────────────────────

@router.post("/confirmar")
def confirmar_pagamento(
    body: ConfirmarPagamentoRequest,
    _: str = Depends(get_current_user),
):
    """
    Confirma ou desfaz a transação SiTef após impressão do cupom TEF e XML fiscal.
    Regra: confirma=1 apenas se impressao_ok=True E xml_emitido=True.
    """
    deve_confirmar = body.impressao_ok and body.xml_emitido
    confirma = 1 if deve_confirmar else 0

    try:
        sitef_service.confirmar_pagamento_sitef(confirma, transacao_id=body.transacao_id)
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc))

    store.marcar_confirmada(body.transacao_id)
    vendas_store.registrar_venda(body.transacao_id, {
        "confirmado": bool(confirma),
        "impressao_ok": body.impressao_ok,
        "xml_emitido": body.xml_emitido,
        "codigo_senha": body.codigo_senha,
        "cupom_fiscal": body.cupom_fiscal,
    })

    return {"confirmado": bool(confirma), "confirma": confirma}


# ─── Base de vendas para evidência de homologação (NSU, cupom, etc.) ─────────

@router.get("/homologacao")
def listar_vendas_homologacao(_: str = Depends(get_current_user)):
    """Todas as vendas registradas (aprovadas, negadas e com erro), com dados
    completos de pagamento SiTef/Fiserv — usado como base local para a
    homologação (sem depender de nenhum backend externo)."""
    return {"vendas": vendas_store.listar_vendas()}


# ─── Painel de cancelamento — base local (JSON) enquanto não há SimplesFique ──

@router.get("/pedidos")
def listar_pedidos_aprovados(
    terminal_id: Optional[int] = None,
    codigo_senha: Optional[str] = None,
    data_operacao: Optional[str] = None,
    _: str = Depends(get_current_user),
):
    """Pagamentos aprovados no pinpad (dados de vendas_homologacao.json),
    usados pelo painel de cancelamento como base local temporária."""
    pedidos = vendas_store.listar_pedidos_aprovados(
        terminal_id=terminal_id,
        codigo_senha=codigo_senha,
        data_operacao=data_operacao,
    )
    return {"pedidos": pedidos}


@router.patch("/pedidos/{transacao_id}/estornar")
async def estornar_pedido(
    transacao_id: str,
    body: EstornarPedidoRequest,
    request: Request,
    db: Session = Depends(get_db),
    _: str = Depends(get_current_user),
):
    """Cancela a venda na Fiserv (função SiTef 200 — Menu de Cancelamento, via NSU host da transação
    original) e só marca como estornada na base local se a Fiserv confirmar."""
    if not body.senha_supervisor or not body.senha_supervisor.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Senha do supervisor é obrigatória para autorizar o cancelamento",
        )

    venda = vendas_store.obter_venda(transacao_id)
    if not venda or venda.get("status") != "aprovada":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Pedido aprovado não encontrado")
    if venda.get("estornado"):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Pedido já estornado")

    motivo = body.motivo.strip()
    if not 15 <= len(motivo) <= 255:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="O motivo deve ter entre 15 e 255 caracteres (mínimo exigido pela SEFAZ).",
        )

    # Ordem correta: localizar a venda na Ticketera -> estornar o cartão -> cancelar a venda/NFC-e.
    venda_ticketera = await _localizar_venda_ticketera(db, request, venda)

    contexto = venda.get("contexto_venda") or {}
    pagamento = venda.get("pagamento_sitef") or {}
    cupom_original = venda.get("cupom") or ""
    if not cupom_original:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Venda sem cupom original registrado — não é possível cancelar na Fiserv",
        )

    valor_centavos = int(round(float(pagamento.get("total_cobrado") or contexto.get("total") or 0) * 100))
    nsu_host = pagamento.get("nsu_host") or pagamento.get("nsu_sitef") or ""

    try:
        resultado = await run_in_threadpool(
            sitef_service.cancelar_transacao_sitef,
            valor_centavos=valor_centavos,
            cupom_original=cupom_original,
            data_original=cupom_original[:8],
            nsu_host=nsu_host,
            cnpj_estabelecimento=venda.get("cnpj_estabelecimento") or "",
            senha_supervisor=body.senha_supervisor,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=f"CliSiTef não disponível: {exc}")
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"Falha ao cancelar na Fiserv: {exc}")

    if not resultado.get("aprovada"):
        detail = resultado.get("erro") or f"Cancelamento recusado pela Fiserv (código {resultado.get('resultado')})"
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=detail)

    pedido = vendas_store.marcar_estornada(transacao_id, motivo, resultado_cancelamento=resultado)
    if not pedido:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Pedido já estornado")

    # Cartão já estornado: cancela a venda (e a NFC-e) na Ticketera. Falha aqui não desfaz o estorno.
    return {"pedido": pedido, "ticketera": await _cancelar_venda_ticketera(db, request, venda_ticketera, motivo)}


async def _localizar_venda_ticketera(db: Session, request: Request, venda: dict) -> Optional[dict]:
    """Venda paga na Ticketera correspondente à senha do pedido, ou None se não houver."""
    senha = venda.get("codigo_senha")
    if not senha:
        return None
    sessao = api_session.get_session(db)
    params = {"codigo_senha": str(senha), "data": (venda.get("data_hora") or "")[:10]}
    if sessao and sessao.terminal_id:
        params["terminal_id"] = sessao.terminal_id
    try:
        dados = await ticketera.call(db, request, "GET", "terminal/vendas", params=params)
    except HTTPException as exc:
        if exc.status_code >= 500:
            # Sem conexão: não estorna o cartão para não deixar a venda ativa na Ticketera.
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Sem comunicação com a Ticketera — estorno não iniciado. Tente novamente.",
            )
        return None
    return next((v for v in dados.get("vendas", []) if v.get("status") == "pago"), None)


async def _cancelar_venda_ticketera(db: Session, request: Request, venda_ticketera: Optional[dict], motivo: str) -> dict:
    if not venda_ticketera:
        return {"cancelada": False, "aviso": "Venda não localizada na Ticketera — nada a cancelar lá."}
    try:
        r = await ticketera.call(
            db, request, "PATCH", f"terminal/vendas/{venda_ticketera['id']}/cancelar", json={"motivo": motivo}
        )
    except HTTPException as exc:
        logger.error("Cartão estornado mas cancelamento na Ticketera falhou: %s", exc.detail)
        detalhe = exc.detail.get("mensagem") if isinstance(exc.detail, dict) else exc.detail
        return {
            "cancelada": False,
            "aviso": f"Cartão estornado, mas a venda NÃO foi cancelada na Ticketera: {detalhe}. Cancele pela retaguarda.",
        }
    return {"cancelada": True, "nfce_cancelada": r.get("nfce_cancelada"), "protocolo": r.get("protocolo_cancelamento")}


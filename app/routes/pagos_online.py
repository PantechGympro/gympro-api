"""
routes/pagos_online.py — Checkout y webhooks de PayPal / Mercado Pago.

Cubre los cuatro contextos de cobro de GymPro:

  membresia       el miembro paga su membresía    -> cuenta del GIMNASIO
  producto        venta de productos (POS)        -> cuenta del GIMNASIO
  suscripcion     el gimnasio paga su plan SaaS    -> cuenta de la PLATAFORMA
  lote_capacidad  el gimnasio compra mas capacidad -> cuenta de la PLATAFORMA
                  (ver models/pg/complemento_capacidad.py: por que es un
                  cobro unico atado al ciclo, no un cargo recurrente aparte)

Endpoints:
  GET  /api/pagos/metodos                 métodos disponibles para el gimnasio
  POST /api/pagos/checkout                crea el cobro y devuelve la URL de pago
  GET  /api/pagos/estado/<id>             consulta y confirma una transacción
  POST /api/pagos/webhook/<proveedor>     notificación asíncrona de la pasarela

Los webhooks están exentos de JWT (ver utils/tenant.py): la pasarela no envía
token. Se identifican por la transacción referenciada en el payload.
"""
import logging
import os
from datetime import datetime, timezone, timedelta
from decimal import Decimal

from flask import Blueprint, request, jsonify, g
from flask_jwt_extended import jwt_required, get_jwt, get_jwt_identity

from app.extensions import db
from app.models.pg.pasarela_pago import TransaccionPago
from app.utils.tenant import require_tenant
from app.services.payments import (
    PasarelaError, pasarela_de_gimnasio, pasarela_de_plataforma, proveedores_disponibles,
)
from app.utils.recibos import (
    enviar_recibo_membresia, enviar_recibo_venta, enviar_recibo_lote_capacidad,
    registrar_evento_transaccion,
)

logger = logging.getLogger(__name__)

pagos_online_bp = Blueprint("pagos_online", __name__, url_prefix="/api/pagos")

_CONTEXTOS = ("membresia", "producto", "suscripcion", "lote_capacidad")

# Estos dos se cobran con las credenciales de la PLATAFORMA (variables de
# entorno PLATAFORMA_*), nunca con las del gimnasio -- ver pasarela_de_plataforma()
# en services/payments. El resto (membresia, producto) cobra a la cuenta propia
# de cada gimnasio via pasarela_de_gimnasio().
_CONTEXTOS_PLATAFORMA = ("suscripcion", "lote_capacidad")


def _url_base_front() -> str:
    """URL pública del frontend, usada para las páginas de retorno."""
    return os.getenv("FRONTEND_URL", "http://localhost:8080").rstrip("/")


def _url_base_api() -> str:
    """URL pública de la API, usada para las notificaciones (webhooks)."""
    return os.getenv("PUBLIC_API_URL", "").rstrip("/")


# ── Métodos disponibles ──────────────────────────────────────────────────────

@pagos_online_bp.route("/metodos", methods=["GET"])
@jwt_required()
@require_tenant
def metodos_disponibles():
    """Métodos de pago en línea activos en el gimnasio actual."""
    return jsonify({"metodos": proveedores_disponibles(g.tenant_id)}), 200


@pagos_online_bp.route("/metodos-plataforma", methods=["GET"])
@jwt_required()
def metodos_plataforma():
    """
    Métodos con los que la PLATAFORMA puede cobrar la suscripción SaaS.
    Se derivan de las variables de entorno, no de la configuración del gimnasio.
    """
    modo = os.getenv("PLATAFORMA_PAGOS_MODO", "sandbox")
    moneda = os.getenv("PLATAFORMA_PAGOS_MONEDA", "MXN")
    metodos = []
    if os.getenv("PLATAFORMA_PAYPAL_CLIENT_ID"):
        metodos.append({"proveedor": "paypal", "nombre": "PayPal",
                        "modo": modo, "moneda": moneda})
    if os.getenv("PLATAFORMA_MP_ACCESS_TOKEN"):
        metodos.append({"proveedor": "mercadopago", "nombre": "Mercado Pago",
                        "modo": modo, "moneda": moneda})
    return jsonify({"metodos": metodos}), 200


# ── Crear checkout ───────────────────────────────────────────────────────────

@pagos_online_bp.route("/checkout", methods=["POST"])
@jwt_required()
@require_tenant
def crear_checkout():
    """
    Crea un cobro en línea y devuelve la URL a la que redirigir al pagador.

    Body JSON:
      {
        "proveedor": "paypal" | "mercadopago",
        "contexto":  "membresia" | "producto" | "suscripcion",
        "monto": 499.00,
        "descripcion": "Membresía mensual",
        "referencia_local": "id del miembro / venta / suscripción"
      }
    """
    data = request.get_json() or {}
    proveedor = (data.get("proveedor") or "").lower()
    contexto  = (data.get("contexto") or "").lower()

    if contexto not in _CONTEXTOS:
        return jsonify({"msg": f"Contexto inválido. Usa uno de: {', '.join(_CONTEXTOS)}"}), 400

    try:
        monto = round(float(data.get("monto") or 0), 2)
    except (TypeError, ValueError):
        return jsonify({"msg": "Monto inválido"}), 400
    if monto <= 0:
        return jsonify({"msg": "El monto debe ser mayor que cero"}), 400

    descripcion = (data.get("descripcion") or "Pago GymPro").strip()
    referencia_local = str(data.get("referencia_local") or "") or None

    # Plan: cobrar a miembros en línea (membresía/producto) es una función del
    # plan del gimnasio. La suscripción SaaS y los lotes los paga el propietario
    # a la plataforma, así que NUNCA se bloquean por plan.
    if contexto not in _CONTEXTOS_PLATAFORMA:
        from app.utils.capacidad import permite_funcion
        if not permite_funcion(g.tenant_id, "cobros_en_linea"):
            return jsonify({
                "msg": "El cobro en línea no está incluido en el plan de este gimnasio. Puedes cobrar en recepción o pedir al propietario que mejore su plan.",
                "funcion_requerida": "cobros_en_linea", "upgrade_requerido": True,
            }), 402

    # Resolver de dónde salen las credenciales según el contexto
    try:
        if contexto in _CONTEXTOS_PLATAFORMA:
            pasarela = pasarela_de_plataforma(proveedor)
            moneda = pasarela.moneda
        else:
            pasarela, cfg = pasarela_de_gimnasio(g.tenant_id, proveedor)
            moneda = cfg.moneda or pasarela.moneda
    except PasarelaError as exc:
        return jsonify({"msg": str(exc)}), 400

    # Registrar la transacción antes de llamar a la pasarela
    try:
        id_usuario = int(get_jwt_identity())
    except (TypeError, ValueError):
        id_usuario = None

    tx = TransaccionPago(
        id_gimnasio=g.tenant_id,
        proveedor=proveedor,
        contexto=contexto,
        estado="pendiente",
        monto=Decimal(str(monto)),
        moneda=moneda,
        descripcion=descripcion[:255],
        referencia_local=referencia_local,
        id_usuario=id_usuario,
        # 'extra' transporta lo necesario para aplicar el efecto del pago cuando
        # se confirme: a qué miembro renovar, o qué artículos vender.
        metadatos={
            "origen": data.get("origen") or "web",
            **(data.get("metadatos") if isinstance(data.get("metadatos"), dict) else {}),
        },
    )
    db.session.add(tx)
    db.session.flush()   # obtiene tx.id sin cerrar la transacción

    # ── URLs de retorno ──────────────────────────────────────────────────────
    # Desde la app móvil no sirve FRONTEND_URL si apunta a localhost: en el
    # teléfono 'localhost' es el propio teléfono. Se usa el host con el que la
    # app llamó a la API (la IP de la máquina en la red local), que sí es
    # alcanzable, y se marca 'app=1' para que la página de retorno devuelva el
    # control a la aplicación mediante el deep link gympro://
    es_movil = (data.get("origen") or "").lower() == "mobile"
    if es_movil:
        front = request.host_url.rstrip("/")
        sufijo = "&app=1"
    else:
        front = _url_base_front()
        sufijo = ""

    url_exito       = f"{front}/pago/exito?tx={tx.id}{sufijo}"
    url_cancelacion = f"{front}/pago/cancelado?tx={tx.id}{sufijo}"

    extra = {"brand_name": "GymPro"}
    api_publica = _url_base_api()
    if api_publica:
        extra["notification_url"] = f"{api_publica}/api/pagos/webhook/{proveedor}"
    if data.get("email_pagador"):
        extra["email_pagador"] = data["email_pagador"]

    try:
        resultado = pasarela.crear_checkout(
            monto=monto, descripcion=descripcion,
            url_exito=url_exito, url_cancelacion=url_cancelacion,
            referencia=str(tx.id), extra=extra,
        )
    except PasarelaError as exc:
        db.session.rollback()
        logger.warning("Checkout %s falló: %s", proveedor, exc)
        return jsonify({"msg": str(exc)}), 400
    except Exception as exc:
        db.session.rollback()
        logger.exception("Error inesperado creando checkout")
        return jsonify({"msg": f"No se pudo iniciar el pago: {exc}"}), 500

    tx.referencia_externa = resultado.referencia_externa
    db.session.commit()

    return jsonify({
        "transaccion_id": tx.id,
        "url_pago":       resultado.url_pago,
        "proveedor":      proveedor,
        "monto":          monto,
        "moneda":         moneda,
    }), 201


# ── Consultar / confirmar estado ─────────────────────────────────────────────

@pagos_online_bp.route("/estado/<int:tx_id>", methods=["GET"])
@jwt_required()
@require_tenant
def estado_transaccion(tx_id):
    """
    Consulta el estado real del pago en la pasarela y actualiza la transacción.
    Se llama desde la página de retorno tras completar el checkout.
    """
    tx = TransaccionPago.query.filter_by(id=tx_id, id_gimnasio=g.tenant_id).first()
    if not tx:
        return jsonify({"msg": "Transacción no encontrada"}), 404

    estado_actual = tx.estado.value if hasattr(tx.estado, "value") else tx.estado
    if estado_actual in ("aprobado", "reembolsado"):
        return jsonify({"transaccion": tx.to_dict()}), 200

    proveedor = tx.proveedor.value if hasattr(tx.proveedor, "value") else tx.proveedor
    contexto  = tx.contexto.value if hasattr(tx.contexto, "value") else tx.contexto

    try:
        pasarela = (pasarela_de_plataforma(proveedor) if contexto in _CONTEXTOS_PLATAFORMA
                    else pasarela_de_gimnasio(tx.id_gimnasio, proveedor)[0])
        resultado = pasarela.confirmar_pago(tx.referencia_externa)
    except PasarelaError as exc:
        return jsonify({"msg": str(exc), "transaccion": tx.to_dict()}), 400
    except Exception as exc:
        logger.exception("Error consultando pago")
        return jsonify({"msg": f"No se pudo consultar el pago: {exc}"}), 500

    _aplicar_resultado(tx, resultado)
    db.session.commit()
    return jsonify({"transaccion": tx.to_dict()}), 200


# ── Webhooks ─────────────────────────────────────────────────────────────────

@pagos_online_bp.route("/reconciliar", methods=["POST"])
@jwt_required()
@require_tenant
def reconciliar():
    """
    Confirma contra la pasarela las transacciones que quedaron pendientes.

    Es la red de seguridad del cobro en línea: si el pagador cerró la pestaña,
    la pasarela no devolvió al sitio (habitual en desarrollo local, donde
    Mercado Pago no puede redirigir a localhost) o el webhook no llegó, el pago
    igual queda registrado la próxima vez que se abra una pantalla de cobro.

    Revisa las últimas 24 horas del gimnasio actual y aplica los efectos de las
    que resulten aprobadas (renovar membresía, registrar venta, activar plan).
    """
    desde = datetime.now(timezone.utc) - timedelta(hours=24)
    pendientes = (TransaccionPago.query
                  .filter(TransaccionPago.id_gimnasio == g.tenant_id,
                          TransaccionPago.estado == "pendiente",
                          TransaccionPago.referencia_externa.isnot(None),
                          TransaccionPago.created_at >= desde)
                  .order_by(TransaccionPago.created_at.desc())
                  .limit(25)
                  .all())

    confirmadas, revisadas = [], 0
    for tx in pendientes:
        proveedor = tx.proveedor.value if hasattr(tx.proveedor, "value") else tx.proveedor
        contexto  = tx.contexto.value if hasattr(tx.contexto, "value") else tx.contexto
        try:
            pasarela = (pasarela_de_plataforma(proveedor) if contexto in _CONTEXTOS_PLATAFORMA
                        else pasarela_de_gimnasio(tx.id_gimnasio, proveedor)[0])
            resultado = pasarela.confirmar_pago(tx.referencia_externa)
            revisadas += 1
        except PasarelaError:
            continue
        except Exception as exc:
            logger.warning("Reconciliación: no se pudo revisar la tx %s: %s", tx.id, exc)
            continue

        anterior = tx.estado.value if hasattr(tx.estado, "value") else tx.estado
        _aplicar_resultado(tx, resultado)
        nuevo = tx.estado.value if hasattr(tx.estado, "value") else tx.estado
        if anterior != nuevo and nuevo == "aprobado":
            confirmadas.append(tx.to_dict())

    if confirmadas:
        db.session.commit()
        logger.info("Reconciliación gym %s: %s pago(s) confirmado(s)",
                    g.tenant_id, len(confirmadas))
    else:
        db.session.commit()

    return jsonify({
        "revisadas":   revisadas,
        "confirmadas": confirmadas,
    }), 200


@pagos_online_bp.route("/webhook/<proveedor>", methods=["POST"])
def webhook(proveedor):
    """
    Recibe notificaciones asíncronas de la pasarela. Sin JWT: la petición
    proviene del proveedor, no del navegador del usuario.
    """
    proveedor = (proveedor or "").lower()
    payload = request.get_json(silent=True) or {}
    logger.info("Webhook %s recibido: %s", proveedor, str(payload)[:300])

    # ── Cobro recurrente ─────────────────────────────────────────────────────
    # Se comprueba primero porque estos cargos NO tienen transacción local: los
    # inicia la pasarela por su cuenta cada periodo, sin que nadie pulse nada en
    # GymPro. Buscarles una transacción sería inútil y se descartarían.
    if _es_evento_recurrente(proveedor, payload):
        return _procesar_webhook_recurrente(proveedor, payload)

    # La transacción se localiza por la referencia externa del proveedor
    tx = _localizar_transaccion(proveedor, payload)
    if not tx:
        # Se responde 200 para que la pasarela no reintente indefinidamente
        return jsonify({"msg": "Sin transacción asociada"}), 200

    contexto = tx.contexto.value if hasattr(tx.contexto, "value") else tx.contexto
    try:
        pasarela = (pasarela_de_plataforma(proveedor) if contexto in _CONTEXTOS_PLATAFORMA
                    else pasarela_de_gimnasio(tx.id_gimnasio, proveedor)[0])
        resultado = pasarela.interpretar_webhook(payload, dict(request.headers))
    except Exception as exc:
        logger.error("Webhook %s no procesado: %s", proveedor, exc)
        return jsonify({"msg": "Error procesando webhook"}), 200

    if resultado:
        _aplicar_resultado(tx, resultado)
        db.session.commit()

    return jsonify({"msg": "ok"}), 200


# ── Helpers de cobro recurrente ──────────────────────────────────────────────

def _es_evento_recurrente(proveedor: str, payload: dict) -> bool:
    """
    ¿La notificación corresponde a un acuerdo de cobro recurrente?

    Se distingue por la forma del evento, no por el importe: un cargo recurrente
    y uno puntual pueden valer lo mismo, pero llegan con estructuras distintas.
    """
    if proveedor == "paypal":
        evento  = (payload or {}).get("event_type", "")
        recurso = (payload or {}).get("resource", {}) or {}
        # Las renovaciones traen el acuerdo que las originó; los pagos sueltos no.
        return (evento.startswith("BILLING.SUBSCRIPTION.")
                or bool(recurso.get("billing_agreement_id")))

    if proveedor == "mercadopago":
        tipo = (payload or {}).get("type") or (payload or {}).get("topic")
        return tipo in ("subscription_preapproval", "preapproval",
                        "subscription_authorized_payment")

    return False


def _procesar_webhook_recurrente(proveedor: str, payload: dict):
    """
    Registra una renovación o refleja el cambio de estado de un acuerdo.

    Siempre responde 200: un error nuestro no debe provocar que la pasarela
    reintente en bucle. Lo que no se pueda procesar aquí queda a la espera de la
    reconciliación manual, que consulta el estado real del acuerdo.
    """
    from app.routes.owner_gym.suscripcion_recurrente import registrar_cobro_recurrente
    from app.models.pg.suscripcion import Suscripcion

    try:
        pasarela  = pasarela_de_plataforma(proveedor)
        resultado = pasarela.interpretar_webhook(payload, dict(request.headers))
    except Exception as exc:
        logger.error("Webhook recurrente %s no interpretado: %s", proveedor, exc)
        return jsonify({"msg": "Error procesando webhook"}), 200

    if not resultado or not resultado.referencia_externa:
        return jsonify({"msg": "Evento recurrente sin acuerdo asociado"}), 200

    if resultado.estado == "aprobado":
        registrado = registrar_cobro_recurrente(
            resultado.referencia_externa, resultado.monto, resultado.referencia_pago,
        )
        return jsonify({"msg": "cobro registrado" if registrado else "duplicado"}), 200

    # El acuerdo dejó de cobrar. No se corta el servicio: la suscripción sigue
    # vigente hasta la fecha ya pagada y el ciclo diario decide después.
    sub = Suscripcion.query.filter_by(
        referencia_recurrente=resultado.referencia_externa).first()
    if sub:
        sub.estado_recurrente = "cancelado"
        sub.auto_renovar      = False
        db.session.commit()
        logger.info("Acuerdo recurrente %s dejó de cobrar; suscripcion %s",
                    resultado.referencia_externa, sub.id)

    return jsonify({"msg": "estado del acuerdo actualizado"}), 200


# ── Helpers ──────────────────────────────────────────────────────────────────

def _localizar_transaccion(proveedor: str, payload: dict) -> TransaccionPago | None:
    """Encuentra la transacción local referida por el payload del webhook."""
    recurso = (payload or {}).get("resource", {}) or {}
    candidatos = [
        recurso.get("id"),
        (recurso.get("supplementary_data", {}) or {}).get("related_ids", {}).get("order_id"),
        ((payload or {}).get("data") or {}).get("id"),
        (payload or {}).get("id"),
    ]
    # PayPal envía reference_id = id de nuestra transacción
    ref_local = None
    try:
        ref_local = (recurso.get("purchase_units") or [{}])[0].get("reference_id")
    except (IndexError, AttributeError):
        pass
    if ref_local and str(ref_local).isdigit():
        tx = TransaccionPago.query.get(int(ref_local))
        if tx:
            return tx
    for c in candidatos:
        if not c:
            continue
        tx = TransaccionPago.query.filter_by(referencia_externa=str(c)).first()
        if tx:
            return tx
    # Mercado Pago: external_reference lleva el id de nuestra transacción
    ext = (payload or {}).get("external_reference")
    if ext and str(ext).isdigit():
        return TransaccionPago.query.get(int(ext))
    return None


def _aplicar_resultado(tx: TransaccionPago, resultado) -> None:
    """Vuelca el resultado de la pasarela sobre la transacción local."""
    if not resultado or not resultado.estado:
        return
    anterior = tx.estado.value if hasattr(tx.estado, "value") else tx.estado
    tx.estado = resultado.estado
    if resultado.referencia_pago:
        tx.referencia_pago = str(resultado.referencia_pago)[:120]
    if resultado.estado == "aprobado" and not tx.fecha_pago:
        tx.fecha_pago = datetime.now(timezone.utc)

    meta = dict(tx.metadatos or {})
    meta["ultimo_estado_pasarela"] = resultado.datos.get("status") if resultado.datos else None
    tx.metadatos = meta

    if anterior != "aprobado" and resultado.estado == "aprobado":
        _registrar_pago_aprobado(tx)


def _registrar_pago_aprobado(tx: TransaccionPago) -> None:
    """
    Efecto de negocio al aprobarse un pago; se ejecuta UNA sola vez por
    transacción (al pasar de no-aprobado a aprobado):

        membresia    renueva la membresía del miembro y registra el pago
        producto     registra la venta y descuenta inventario
        suscripcion  activa la suscripción SaaS del gimnasio

    Es idempotente: si ya se aplicó (marca en metadatos), no vuelve a hacerlo.
    """
    contexto = tx.contexto.value if hasattr(tx.contexto, "value") else tx.contexto
    meta = dict(tx.metadatos or {})
    if meta.get("aplicado"):
        return

    try:
        if contexto == "suscripcion" and tx.referencia_local:
            from app.models.pg.suscripcion import Suscripcion
            sus = Suscripcion.query.get(int(tx.referencia_local))
            if sus:
                sus.estado = "active"

        elif contexto == "membresia":
            _aplicar_membresia(tx, meta)

        elif contexto == "producto":
            _aplicar_venta(tx, meta)

        elif contexto == "lote_capacidad":
            _aplicar_lote_capacidad(tx, meta)

        meta["aplicado"] = True
        tx.metadatos = meta
    except Exception as exc:
        logger.exception("No se pudo aplicar el efecto del pago %s: %s", tx.id, exc)


def _aplicar_lote_capacidad(tx: TransaccionPago, meta: dict) -> None:
    """
    Activa (o extiende, si ya habia uno del mismo tamano vigente) el lote
    de capacidad comprado. Igual que _aplicar_membresia(): recibo por
    correo al propietario + fila de bitacora -- toda compra de dinero
    real deja los dos rastros (ver utils/recibos.py).
    """
    from app.models.pg.complemento_capacidad import ComplementoCapacidad, precio_lote_mxn

    try:
        cantidad = int(meta.get("cantidad_miembros"))
    except (TypeError, ValueError):
        cantidad = None
    ciclo = meta.get("ciclo") if meta.get("ciclo") in ("mensual", "anual") else "mensual"

    precio_cat = precio_lote_mxn(cantidad, ciclo) if cantidad else None
    if precio_cat is None:
        logger.error("Pago %s: lote de capacidad invalido (cantidad=%s)", tx.id, cantidad)
        return

    dias = 365 if ciclo == "anual" else 30
    ahora = datetime.now(timezone.utc)

    # Si ya hay un lote del MISMO tamano vigente para esta sucursal, se
    # extiende su vigencia en vez de abrir una fila aparte -- comprar el
    # mismo lote dos veces en un ciclo no debe duplicar la capacidad,
    # solo adelantar su vencimiento.
    existente = (ComplementoCapacidad.query
                 .filter_by(id_gimnasio=tx.id_gimnasio, cantidad_miembros=cantidad, estado="activo")
                 .first())
    if existente and existente.vigente(ahora):
        base = existente.fecha_fin
        if base.tzinfo is None:
            base = base.replace(tzinfo=timezone.utc)
        existente.fecha_fin = base + timedelta(days=dias)
        existente.ciclo = ciclo
        existente.precio_mxn = precio_cat
        existente.id_transaccion = tx.id
        lote = existente
    else:
        lote = ComplementoCapacidad(
            id_gimnasio=tx.id_gimnasio, cantidad_miembros=cantidad, ciclo=ciclo,
            precio_mxn=precio_cat, estado="activo",
            fecha_inicio=ahora, fecha_fin=ahora + timedelta(days=dias),
            id_transaccion=tx.id,
        )
        db.session.add(lote)

    proveedor = tx.proveedor.value if hasattr(tx.proveedor, "value") else tx.proveedor
    metodo_pago_str = "PayPal" if proveedor == "paypal" else "Mercado Pago"

    try:
        enviar_recibo_lote_capacidad(
            tx.id_gimnasio,
            numero=str(tx.id), fecha_str=datetime.now().strftime("%d/%m/%Y %H:%M"),
            cantidad_miembros=cantidad, ciclo=ciclo, monto=float(tx.monto),
            metodo_pago=metodo_pago_str,
            fecha_inicio_str=lote.fecha_inicio.strftime("%d/%m/%Y"),
            fecha_fin_str=lote.fecha_fin.strftime("%d/%m/%Y"),
            referencia_pasarela=tx.referencia_pago or tx.referencia_externa,
        )
    except Exception:
        logger.exception("Pago %s: no se pudo enviar el recibo del lote de capacidad", tx.id)

    registrar_evento_transaccion(
        "capacidad.lote_comprado",
        id_usuario_actor=tx.id_usuario, id_gimnasio=tx.id_gimnasio,
        detalle={
            "id_transaccion": tx.id, "cantidad_miembros": cantidad, "ciclo": ciclo,
            "monto": float(tx.monto), "metodo_pago": metodo_pago_str, "proveedor": proveedor,
        },
    )

    logger.info("Pago %s: lote de +%s miembros (%s) activado para gimnasio %s",
                tx.id, cantidad, ciclo, tx.id_gimnasio)


def _aplicar_membresia(tx: TransaccionPago, meta: dict) -> None:
    """
    Renueva la membresía pagada: cierra la vigente, crea la nueva y deja el
    pago en el historial. Replica la lógica de /api/user/membership/renew.
    """
    from datetime import timedelta
    from app.mongo import get_db
    from app.models.pg.tipo_membresia import TipoMembresia

    mdb = get_db()

    # El plan comprado viaja en referencia_local (id del TipoMembresia)
    tm = None
    if tx.referencia_local:
        try:
            tm = TipoMembresia.query.filter_by(
                id=int(tx.referencia_local), id_gimnasio=tx.id_gimnasio).first()
        except (TypeError, ValueError):
            tm = None
    if not tm:
        logger.error("Pago %s: no se encontró el tipo de membresía %s",
                     tx.id, tx.referencia_local)
        return

    # A quién se le renueva: el miembro indicado por el cobrador, o quien pagó
    miembro = None
    id_miembro_mongo = meta.get("id_miembro_mongo")
    if id_miembro_mongo:
        from bson.objectid import ObjectId
        try:
            miembro = mdb.miembros.find_one({"_id": ObjectId(str(id_miembro_mongo))})
        except Exception:
            miembro = None
    if not miembro and tx.id_usuario:
        miembro = mdb.miembros.find_one({
            "id_usuario_pg": tx.id_usuario, "id_gimnasio_pg": tx.id_gimnasio})
    if not miembro:
        logger.error("Pago %s: no se identificó al miembro a renovar", tx.id)
        return

    # La nueva vigencia arranca al terminar la actual, si sigue vigente
    ahora = datetime.now()
    fecha_inicio = ahora
    activa = mdb.miembro_membresia.find_one(
        {"id_miembro": miembro["_id"], "estado": "Activa"})
    if activa:
        fin = activa.get("fecha_fin")
        if isinstance(fin, str):
            try:
                fin = datetime.strptime(fin[:10], "%Y-%m-%d")
            except ValueError:
                fin = None
        if isinstance(fin, datetime) and fin > ahora:
            fecha_inicio = fin + timedelta(days=1)
        mdb.miembro_membresia.update_one(
            {"_id": activa["_id"]}, {"$set": {"estado": "Vencida"}})

    fecha_fin_calc = tm.fecha_fin_desde(fecha_inicio)
    mdb.miembro_membresia.insert_one({
        "id_miembro":   miembro["_id"],
        "id_membresia": tm.id,
        "fecha_inicio": fecha_inicio,
        "fecha_fin":    fecha_fin_calc,
        "estado":       "Activa",
    })

    proveedor = tx.proveedor.value if hasattr(tx.proveedor, "value") else tx.proveedor
    metodo_pago_str = "PayPal" if proveedor == "paypal" else "Mercado Pago"
    fecha_fin_nueva = fecha_fin_calc
    mdb.pagos.insert_one({
        "id_miembro":  miembro["_id"],
        "id_gimnasio": tx.id_gimnasio,
        "monto":       float(tx.monto),
        "metodo_pago": metodo_pago_str,
        "concepto":    f"Renovación {tm.nombre}",
        "fecha_pago":  datetime.now(),
        "referencia_pasarela": tx.referencia_pago or tx.referencia_externa,
        "id_transaccion":      tx.id,
        # Para que este pago tambien se pueda filtrar por tipo de membresia
        # en /api/pagos/todos (ver owner_gym/pagos.py). Sin actor: lo dispara
        # el webhook de la pasarela, no un usuario de GymPro.
        "id_membresia": tm.id,
        "id_usuario_actor": None,
        # Igual que en pagos_pendientes.py::activar_renovacion: se persisten
        # explicitos en vez de dejar que Pago.__init__ los rellene solo en
        # memoria al reconstruir el documento -- aqui son correctos porque la
        # pasarela ya confirmo el cobro antes de llegar a este webhook.
        "estado": "Pagado",
        "tipo_pago": "renovacion",
    })

    # Si ese miembro tenía una solicitud de renovación por confirmar (efectivo /
    # transferencia), la renovación en línea ya la cubre: se cancela la solicitud.
    try:
        from app.utils.pagos_pendientes import cancelar_renovaciones_abiertas
        cancelar_renovaciones_abiertas(
            mdb, tx.id_gimnasio, miembro["_id"], "Pagaste en línea", id_actor=tx.id_usuario)
    except Exception:
        logger.exception("Pago %s: no se pudo cerrar la solicitud pendiente", tx.id)

    # -- Recibo por correo al miembro Y al propietario, mas bitacora de
    #    seguridad -- antes de esto, una renovacion pagada en linea (webhook
    #    de PayPal/Mercado Pago) no mandaba ningun correo en absoluto.
    try:
        enviar_recibo_membresia(
            tx.id_gimnasio,
            numero=str(tx.id), fecha_str=datetime.now().strftime("%d/%m/%Y %H:%M"),
            membresia_nombre=tm.nombre, monto=float(tx.monto), metodo_pago=metodo_pago_str,
            fecha_inicio_str=fecha_inicio.strftime("%d/%m/%Y"),
            fecha_fin_str=fecha_fin_nueva.strftime("%d/%m/%Y"),
            nombre_miembro=miembro.get("nombre", "") or "",
            email_miembro=miembro.get("email"),
            referencia_pasarela=tx.referencia_pago or tx.referencia_externa,
        )
    except Exception:
        logger.exception("Pago %s: no se pudo enviar el recibo de membresía", tx.id)

    registrar_evento_transaccion(
        "membresia.renovada_en_linea",
        id_usuario_actor=tx.id_usuario, id_gimnasio=tx.id_gimnasio,
        detalle={
            "id_transaccion": tx.id, "id_membresia": tm.id, "membresia_nombre": tm.nombre,
            "monto": float(tx.monto), "metodo_pago": metodo_pago_str, "proveedor": proveedor,
        },
    )

    logger.info("Pago %s: membresía '%s' renovada al miembro %s",
                tx.id, tm.nombre, miembro.get("nombre"))


def _aplicar_venta(tx: TransaccionPago, meta: dict) -> None:
    """
    Registra la venta pagada en línea y descuenta el inventario, incluyendo
    los componentes de los combos.
    """
    from bson.objectid import ObjectId
    from app.mongo import get_db

    items = meta.get("items") or []
    if not items:
        logger.warning("Pago %s: venta sin artículos, no se registra", tx.id)
        return

    mdb = get_db()
    proveedor = tx.proveedor.value if hasattr(tx.proveedor, "value") else tx.proveedor

    # ── Comprador ────────────────────────────────────────────────────────────
    # El historial del miembro (GET /api/ventas) filtra por el ObjectId del
    # documento de la colección `miembros`, mientras que el frontend envía en
    # los metadatos el id de PostgreSQL del usuario. Si se guarda tal cual, la
    # compra se cobra pero nunca aparece en "Mis compras". Se resuelven ambos,
    # igual que hace el POST /api/ventas.
    id_miembro_oid = None
    id_miembro_pg  = None
    miembro_doc    = None
    crudo = meta.get("id_miembro")
    if crudo is not None and crudo != "":
        try:
            id_miembro_pg = int(crudo)
            miembro_doc = mdb.miembros.find_one({
                "id_usuario_pg":  id_miembro_pg,
                "id_gimnasio_pg": tx.id_gimnasio,
            }) or mdb.miembros.find_one({"id_usuario_pg": id_miembro_pg})
        except (TypeError, ValueError):
            # Ya venía como ObjectId en texto (POS del staff)
            try:
                miembro_doc = mdb.miembros.find_one({"_id": ObjectId(str(crudo))})
            except Exception:
                miembro_doc = None
        if miembro_doc:
            id_miembro_oid = miembro_doc["_id"]
            if id_miembro_pg is None:
                id_miembro_pg = miembro_doc.get("id_usuario_pg")

    # HU-39: dia/hora de recogida, si vinieron en los metadatos del cobro.
    # El pago ya se realizo -- una hora invalida nunca rechaza la venta, solo
    # se omite (recepcion la reprograma con el miembro).
    fecha_recogida = (meta.get("fecha_recogida") or "").strip() or None
    hora_recogida  = (meta.get("hora_recogida") or "").strip() or None
    if fecha_recogida and hora_recogida:
        from app.routes.owner_gym.ventas import _validar_hora_recogida
        _error = _validar_hora_recogida(tx.id_gimnasio, fecha_recogida, hora_recogida)
        if _error:
            logger.warning("Pago %s: hora de recogida invalida (%s), se omite", tx.id, _error[0])
            fecha_recogida = None
            hora_recogida  = None

    venta = {
        "id_gimnasio":    tx.id_gimnasio,
        "items":          items,
        "total":          float(tx.monto),
        "metodo_pago":    "PayPal" if proveedor == "paypal" else "Mercado Pago",
        "id_miembro":     id_miembro_oid,
        "id_miembro_pg":  id_miembro_pg,
        "nombre_miembro": meta.get("nombre_miembro", ""),
        "fecha":          datetime.now(),
        "referencia_pasarela": tx.referencia_pago or tx.referencia_externa,
        "id_transaccion":      tx.id,
        # HU-39: entrega del producto comprado.
        "estado_entrega": "pendiente" if (fecha_recogida and hora_recogida) else None,
        "fecha_recogida": fecha_recogida,
        "hora_recogida":  hora_recogida,
        # nov/2026: pago siempre confirmado aqui -- esta funcion solo se
        # llama cuando la pasarela (PayPal/Mercado Pago) ya aprobo el cobro.
        "estado_pago":    "pagado",
    }
    _result_venta = mdb.ventas.insert_one(venta)

    if venta["estado_entrega"] == "pendiente":
        try:
            from app.routes.owner_gym.ventas import _notificar_compra_pendiente
            _notificar_compra_pendiente(
                mdb, tx.id_gimnasio, str(_result_venta.inserted_id),
                nombre_comprador=venta.get("nombre_miembro") or (miembro_doc or {}).get("nombre"),
                items=items, total=venta["total"], metodo=venta["metodo_pago"],
                fecha_recogida=fecha_recogida, hora_recogida=hora_recogida,
                id_entrenador_pg=(miembro_doc or {}).get("id_entrenador_pg"),
            )
        except Exception:
            logger.exception("Pago %s: no se pudo notificar compra pendiente", tx.id)

    # -- Recibo por correo al miembro Y al propietario, mas bitacora de
    #    seguridad -- mismo tratamiento que POST /api/ventas (en persona).
    metodo_pago_str = "PayPal" if proveedor == "paypal" else "Mercado Pago"
    try:
        enviar_recibo_venta(
            tx.id_gimnasio, venta_num=str(tx.id),
            fecha_str=venta["fecha"].strftime("%d/%m/%Y %H:%M"),
            items=items, total=venta["total"], metodo_pago=metodo_pago_str,
            nombre_miembro=venta.get("nombre_miembro", ""),
            email_miembro=(miembro_doc.get("email") if miembro_doc else None),
            referencia_pasarela=tx.referencia_pago or tx.referencia_externa,
        )
    except Exception:
        logger.exception("Pago %s: no se pudo enviar el recibo de venta", tx.id)

    registrar_evento_transaccion(
        "pos.venta_registrada_en_linea",
        id_usuario_actor=tx.id_usuario, id_gimnasio=tx.id_gimnasio,
        detalle={
            "id_transaccion": tx.id, "total": venta["total"],
            "metodo_pago": metodo_pago_str, "items": len(items),
            "id_miembro_pg": id_miembro_pg,
        },
    )

    # Descuento de inventario (los combos descuentan sus componentes)
    for item in items:
        try:
            oid = ObjectId(str(item["id"]))
            qty = max(1, int(item.get("qty", 1)))
            prod = mdb.productos.find_one(
                {"_id": oid, "id_gimnasio": tx.id_gimnasio},
                {"es_combo": 1, "items_combo": 1})
            if prod and prod.get("es_combo"):
                for comp in (prod.get("items_combo") or []):
                    try:
                        mdb.productos.update_one(
                            {"_id": ObjectId(str(comp["id_producto"])),
                             "id_gimnasio": tx.id_gimnasio},
                            [{"$set": {"stock": {"$max": [0, {"$subtract": [
                                "$stock", max(1, int(comp.get("cantidad", 1))) * qty]}]}}}])
                    except Exception:
                        continue
            else:
                mdb.productos.update_one(
                    {"_id": oid, "id_gimnasio": tx.id_gimnasio},
                    [{"$set": {"stock": {"$max": [0, {"$subtract": ["$stock", qty]}]}}}])
        except Exception:
            continue

    logger.info("Pago %s: venta registrada por %s", tx.id, tx.monto)

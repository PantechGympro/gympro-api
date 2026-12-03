from flask import Blueprint, request, jsonify, g
from flask_jwt_extended import jwt_required, get_jwt_identity
from datetime import date, datetime, timedelta
from bson import ObjectId
from bson.errors import InvalidId
import math

from app.utils.pagos_pendientes import FILTRO_VENTA_COBRADA, cancelar_renovaciones_abiertas
from app.mongo import get_db
from app.models.pago import Pago
from app.models.miembro_membresia import MiembroMembresia
from app.models.miembro import Miembro
from app.models.pg.tipo_membresia import TipoMembresia
from app.models.pg.gimnasio import Gimnasio
from app.models.pg.usuario import Usuario
from app.utils.tenant import require_tenant
from app.utils.luhn import validar_luhn
from app.utils.tenant import get_tenant_filter
from app.utils.recibos import enviar_recibo_membresia, registrar_evento_transaccion
from app.utils.security import require_role
from app.constants.roles import ROL_PROPIETARIO, ROL_ADMINISTRADOR, ROL_RECEPCIONISTA
from app.models.pg.pasarela_pago import ConfiguracionPasarela
from app.services.payments import PasarelaError, pasarela_de_gimnasio
from app.services.payments.mercadopago import MercadoPagoPasarela

pagos_bp = Blueprint("pagos", __name__)


def _fecha_apertura_gimnasio(gym_id):
    """Fecha mas antigua en la que puede registrarse un pago en esta
    sucursal (Fix 4 -- pedido del dueño: el pago no debe poder fecharse
    antes de que la sucursal abriera). Usa `fecha_apertura` (editable, ver
    owner_gym/owner_profile.py y owner_gym/sucursales.py) y, si una
    sucursal vieja aun no la tiene capturada, cae a `created_at` -- nunca
    None, para que la validacion de abajo siempre tenga con que comparar."""
    gym = Gimnasio.query.get(gym_id)
    if not gym:
        return None
    if gym.fecha_apertura:
        return gym.fecha_apertura
    return gym.created_at.date() if gym.created_at else None

@pagos_bp.route("/api/pagos", methods=["POST"])
@jwt_required()
@require_role(ROL_PROPIETARIO, ROL_ADMINISTRADOR, ROL_RECEPCIONISTA)
@require_tenant
def registrar_pago():
    """Cobro manual de membresia en la sucursal (Efectivo) o via pasarela.

    Peticion explicita del usuario: el cobro manual (para quien paga en
    efectivo en la sucursal) debe distinguir si es una RENOVACION (el
    miembro ya tenia membresia) o una INSCRIPCION Y PRIMER PAGO (alta
    nueva), porque la inscripcion lleva un costo adicional que el staff
    captura a mano en cada cobro -- varia por promocion/negociacion y no
    es un precio fijo del catalogo de TipoMembresia.

    id_miembro es OPCIONAL (pedido del gym, nov/2026 -- "Sin miembro /
    General"): alguien que solo viene de visita y no va a inscribirse no
    debe obligar al staff a elegir un miembro que no existe, mismo
    criterio ya usado en ventas.py para el POS. Sin miembro no se crea
    MiembroMembresia (no hay a quien darle seguimiento de vigencia/check-in);
    el cobro queda registrado solo como Pago, con tipo_pago="visita".
    """
    try:
        mdb    = get_db()
        data   = request.json
        gym_id = g.tenant_id

        # 1. Validaciones básicas
        required = ["id_membresia", "metodo_pago"]
        for field in required:
            if field not in data:
                return jsonify({"error": f"Falta el campo {field}"}), 400

        id_miembro_raw = data.get("id_miembro")
        sin_miembro = id_miembro_raw in (None, "", "null")

        # 2. Validar TipoMembresia desde PG (id entero)
        try:
            tm = TipoMembresia.query.filter_by(
                id=int(data["id_membresia"]),
                id_gimnasio=gym_id,
                activo=True
            ).first()
        except (ValueError, TypeError):
            tm = None
        if not tm:
            return jsonify({"error": "Membresía no válida"}), 404

        # 3. Validar Miembro en Mongo (si se mando uno -- ver nota de arriba)
        miembro = None
        if not sin_miembro:
            miembro = Miembro.find_by_id(id_miembro_raw)
            if not miembro:
                return jsonify({"error": "Miembro no encontrado"}), 404

        # 4. Validar tarjeta
        if data["metodo_pago"] == "Tarjeta":
            tarjeta = data.get("numero_tarjeta", "")
            if not validar_luhn(tarjeta):
                return jsonify({"error": "Número de tarjeta inválido"}), 400

        # 4a. Transferencia: la referencia (folio o clave de rastreo) es
        #     obligatoria -- es lo único que permite ubicar el movimiento en
        #     el estado de cuenta del banco si hace falta conciliarlo después.
        referencia = (data.get("referencia") or "").strip()
        if data["metodo_pago"] == "Transferencia" and not referencia:
            return jsonify({"error": "Falta la referencia de la transferencia"}), 400

        # 4b2. Fecha del pago: por defecto es ahora, pero el staff puede
        #      indicar que el pago ocurrió en otro día (p. ej. una
        #      transferencia ya hecha que no se pudo registrar antes por no
        #      existir todavía ese método) -- la renovación y el conteo de
        #      días de la membresía deben arrancar desde esa fecha, no desde
        #      hoy. Acepta "YYYY-MM-DD" (hora opcional, se usa la hora
        #      actual) o "YYYY-MM-DDTHH:MM".
        fecha_pago_raw = (data.get("fecha_pago") or "").strip()
        fecha_pago_dt  = None
        if fecha_pago_raw:
            try:
                if "T" in fecha_pago_raw:
                    fecha_pago_dt = datetime.strptime(fecha_pago_raw[:16], "%Y-%m-%dT%H:%M")
                else:
                    fecha_pago_dt = datetime.combine(
                        datetime.strptime(fecha_pago_raw[:10], "%Y-%m-%d").date(),
                        datetime.now().time().replace(microsecond=0),
                    )
            except ValueError:
                return jsonify({"error": "Fecha de pago inválida"}), 400
            if fecha_pago_dt.date() > date.today():
                return jsonify({"error": "La fecha del pago no puede ser futura"}), 400
            fecha_min = _fecha_apertura_gimnasio(gym_id)
            if fecha_min and fecha_pago_dt.date() < fecha_min:
                return jsonify({
                    "error": f"La fecha del pago no puede ser anterior a la apertura de la sucursal ({fecha_min.strftime('%d/%m/%Y')})",
                }), 400

        # 4b. Renovación vs. inscripción y primer pago -- la inscripción
        #     lleva un costo adicional que el staff teclea a mano (no un
        #     precio de catálogo), sumado al precio normal de la membresía.
        #     "visita" es el cobro Sin miembro: no es una renovacion (no hay
        #     membresia previa) ni una inscripcion (no se va a dar de alta a
        #     nadie), asi que se fuerza sin importar lo que mande el cliente.
        tipo_pago_raw = data.get("tipo_pago")
        if sin_miembro:
            tipo_pago = "visita"
        else:
            # Regla estricta (dic/2026, tras la mitigación de datos en Santa
            # Ana): un miembro sin NINGÚN pago ni membresía previa es, por
            # definición, una alta nueva. Dejar "renovacion" como default
            # silencioso fue exactamente el origen del 73% (128/176) de
            # inscripciones mal etiquetadas que se corrigieron en esa
            # mitigación -- el staff simplemente no cambiaba el combo. Ahora
            # se exige elegir "inscripcion" explícitamente; si no, se
            # rechaza en vez de guardar mal el dato.
            es_primera_vez = (
                mdb.pagos.find_one({"id_miembro": miembro._id}) is None
                and mdb.miembro_membresia.find_one({"id_miembro": miembro._id}) is None
            )
            if es_primera_vez and tipo_pago_raw != "inscripcion":
                return jsonify({
                    "error": "Este miembro no tiene pagos ni membresías previas: "
                             "debe registrarse como 'Inscripción y primer pago', no 'Renovación'.",
                }), 400
            tipo_pago = tipo_pago_raw or "renovacion"

        if tipo_pago not in ("renovacion", "inscripcion", "visita"):
            return jsonify({"error": "tipo_pago inválido (usar renovacion, inscripcion o visita)"}), 400

        monto_membresia   = float(tm.precio)
        monto_inscripcion = 0.0
        if tipo_pago == "inscripcion":
            try:
                monto_inscripcion = float(data.get("costo_inscripcion"))
            except (TypeError, ValueError):
                monto_inscripcion = -1.0
            # Antes exigía > 0: eso empujaba al staff a usar "renovacion" como
            # workaround cuando la inscripción era gratuita (promoción). Ahora
            # solo se exige que el campo venga informado (>= 0).
            if monto_inscripcion < 0:
                return jsonify({"error": "Falta el costo de inscripción"}), 400
        monto_total = monto_membresia + monto_inscripcion

        concepto = (
            f"Visita — {tm.nombre}" if tipo_pago == "visita"
            else f"Inscripción y primer pago — {tm.nombre}" if tipo_pago == "inscripcion"
            else f"Renovación de membresía — {tm.nombre}"
        )

        # Quien hace el cobro -- se calcula aqui (antes de crear el Pago, no
        # solo mas abajo para la bitacora) para poder guardarlo en el propio
        # documento: antes no quedaba registrado en ningun lado quien habia
        # registrado un pago en particular, solo en la bitacora general y sin
        # vinculo directo al id del Pago.
        try:
            id_actor = int(get_jwt_identity())
        except (TypeError, ValueError):
            id_actor = None

        # 5. Crear el Pago con datos de PG TipoMembresia
        pago = Pago(
            id_miembro=(miembro._id if miembro else None),
            monto=monto_total,
            metodo_pago=data["metodo_pago"],
            concepto=concepto,
            id_gimnasio=gym_id,
            tipo_pago=tipo_pago,
            costo_inscripcion=(monto_inscripcion if tipo_pago == "inscripcion" else None),
            referencia=(referencia or None),
            fecha_pago=fecha_pago_dt,
            id_membresia=tm.id,
            id_usuario_actor=id_actor,
        )
        pago.save()

        # 6. Calcular fechas -- si el staff indicó que el pago ocurrió en otro
        #    día, la renovación y el conteo de días de la membresía arrancan
        #    desde esa fecha, no desde hoy. Se calculan tambien para "visita"
        #    (solo para mostrar la vigencia en el recibo): sin miembro no hay
        #    a quien darle seguimiento, asi que no se crea MiembroMembresia.
        inicio   = fecha_pago_dt.date() if fecha_pago_dt else date.today()
        fin      = tm.fecha_fin_desde(inicio)

        if miembro:
            # 7. Expirar membresía activa anterior (si existe) antes de crear la nueva
            #    El índice único en id_miembro impediría insertar si no se elimina/actualiza.
            mdb.miembro_membresia.update_many(
                {"id_miembro": miembro._id, "estado": "Activa"},
                {"$set": {"estado": "Expirada"}}
            )

            # 8. Crear la nueva relación Miembro-Membresía (id_membresia = entero PG)
            mm = MiembroMembresia(
                id_miembro=miembro._id,
                id_membresia=tm.id,
                fecha_inicio=datetime.combine(inicio, datetime.min.time()),
                fecha_fin=datetime.combine(fin, datetime.min.time()),
                estado="Activa"
            )
            mm.save()

            # Si el miembro había pedido renovar desde su cuenta (pago por confirmar),
            # este cobro es el que vale: se cancela esa solicitud para no dejar nada
            # abierto ni poder activar/cobrar dos veces. No-bloqueante.
            try:
                cancelar_renovaciones_abiertas(
                    mdb, gym_id, miembro._id, "Pago registrado en recepción",
                    id_actor=int(get_jwt_identity()))
            except Exception as e:
                print(f"[pagos] No se pudo cerrar la solicitud pendiente: {e}")

        # -- Recibo por correo al miembro Y al propietario, mas bitacora de
        #    seguridad (misma peticion que ya cubre ventas.py: una renovacion
        #    antes no mandaba ningun correo en absoluto). No-bloqueante: un
        #    fallo de correo o de bitacora nunca debe deshacer el pago, que
        #    ya quedo guardado arriba. Sin miembro, el recibo igual se manda
        #    (solo al propietario -- email_miembro=None, enviar_recibo_membresia
        #    ya filtra destinatarios vacios) para que quede registro del cobro.
        try:
            enviar_recibo_membresia(
                gym_id,
                numero=str(pago._id)[-8:].upper() if pago._id else "N/A",
                fecha_str=pago.fecha_pago.strftime("%d/%m/%Y %H:%M"),
                membresia_nombre=tm.nombre, monto=pago.monto, metodo_pago=pago.metodo_pago,
                fecha_inicio_str=inicio.strftime("%d/%m/%Y"), fecha_fin_str=fin.strftime("%d/%m/%Y"),
                nombre_miembro=(getattr(miembro, "nombre", "") or "") if miembro else "Visita (sin miembro)",
                email_miembro=(getattr(miembro, "email", None) if miembro else None),
                tipo_pago=tipo_pago,
                costo_inscripcion=(monto_inscripcion if tipo_pago == "inscripcion" else None),
            )
        except Exception as e:
            print(f"[pagos] Error enviando recibo: {e}")

        accion_evento = (
            "membresia.visita_cobrada" if tipo_pago == "visita"
            else "membresia.inscripcion_manual" if tipo_pago == "inscripcion"
            else "membresia.renovada"
        )
        registrar_evento_transaccion(
            accion_evento,
            id_usuario_actor=id_actor, id_gimnasio=gym_id,
            detalle={
                "id_membresia": tm.id, "membresia_nombre": tm.nombre,
                "monto": pago.monto, "metodo_pago": pago.metodo_pago,
                "id_miembro": str(miembro._id) if miembro else None,
                "tipo_pago": tipo_pago,
                "costo_inscripcion": (monto_inscripcion if tipo_pago == "inscripcion" else None),
            },
        )

        return jsonify(pago.to_dict()), 201

    except Exception as e:
        print(f"Error en registrar_pago: {str(e)}")
        return jsonify({"error": "Error interno del servidor", "detalle": str(e)}), 500


def _pago_mas_reciente_del_miembro(mdb, id_miembro):
    """El Pago más RECIÉN REGISTRADO de un miembro (por orden de inserción,
    vía _id -- no por fecha_pago, que puede venir retroactiva a propósito
    por la función de backdating de arriba, y entonces no sirve para saber
    qué se registró después de qué)."""
    return mdb.pagos.find_one({"id_miembro": id_miembro}, sort=[("_id", -1)])


# ---------------------------------------------------------------------------
# PUT /api/pagos/<id_pago> — corregir un pago mal capturado
# ---------------------------------------------------------------------------
@pagos_bp.route("/api/pagos/<id_pago>", methods=["PUT"])
@jwt_required()
@require_role(ROL_PROPIETARIO, ROL_ADMINISTRADOR, ROL_RECEPCIONISTA)
@require_tenant
def editar_pago(id_pago):
    """
    Corrige un pago de membresía ya registrado (monto, método, referencia,
    concepto o fecha capturados mal).

    Si se corrige fecha_pago Y este es el pago MÁS RECIÉN REGISTRADO de
    ese miembro (nadie volvió a renovar después), la membresía activa que
    ese pago generó se recorre la misma cantidad de días -- así la fecha
    de vencimiento queda consistente con la fecha corregida. Si ya hay un
    pago posterior de ese miembro, la fecha del Pago se corrige igual pero
    la membresía NO se toca (ese pago ya no es el que la generó).
    """
    try:
        mdb    = get_db()
        gym_id = g.tenant_id
        try:
            oid = ObjectId(id_pago)
        except (InvalidId, TypeError):
            return jsonify({"error": "Id de pago inválido"}), 400

        doc = mdb.pagos.find_one({"_id": oid, "id_gimnasio": gym_id})
        if not doc:
            return jsonify({"error": "Pago no encontrado"}), 404

        data    = request.json or {}
        cambios = {}

        if "metodo_pago" in data:
            metodo = (data.get("metodo_pago") or "").strip()
            if metodo not in ("Efectivo", "Tarjeta", "Transferencia"):
                return jsonify({"error": "Método de pago inválido"}), 400
            cambios["metodo_pago"] = metodo

        metodo_final = cambios.get("metodo_pago", doc.get("metodo_pago"))
        if "referencia" in data or metodo_final == "Transferencia":
            referencia = (data.get("referencia") if "referencia" in data else doc.get("referencia")) or ""
            referencia = referencia.strip()
            if metodo_final == "Transferencia" and not referencia:
                return jsonify({"error": "Falta la referencia de la transferencia"}), 400
            cambios["referencia"] = referencia or None

        if "monto" in data:
            try:
                monto = float(data["monto"])
            except (TypeError, ValueError):
                return jsonify({"error": "Monto inválido"}), 400
            if monto <= 0:
                return jsonify({"error": "El monto debe ser mayor a 0"}), 400
            cambios["monto"] = monto

        if "concepto" in data:
            concepto = (data.get("concepto") or "").strip()
            if concepto:
                cambios["concepto"] = concepto

        fecha_vieja = doc.get("fecha_pago")
        if isinstance(fecha_vieja, str):
            try:
                fecha_vieja = datetime.fromisoformat(fecha_vieja)
            except ValueError:
                fecha_vieja = None

        fecha_nueva_dt = None
        if "fecha_pago" in data and (data.get("fecha_pago") or "").strip():
            fecha_pago_raw = data["fecha_pago"].strip()
            try:
                if "T" in fecha_pago_raw:
                    fecha_nueva_dt = datetime.strptime(fecha_pago_raw[:16], "%Y-%m-%dT%H:%M")
                else:
                    hora_vieja = fecha_vieja.time() if fecha_vieja else datetime.now().time().replace(microsecond=0)
                    fecha_nueva_dt = datetime.combine(
                        datetime.strptime(fecha_pago_raw[:10], "%Y-%m-%d").date(), hora_vieja,
                    )
            except ValueError:
                return jsonify({"error": "Fecha de pago inválida"}), 400
            if fecha_nueva_dt.date() > date.today():
                return jsonify({"error": "La fecha del pago no puede ser futura"}), 400
            fecha_min = _fecha_apertura_gimnasio(gym_id)
            if fecha_min and fecha_nueva_dt.date() < fecha_min:
                return jsonify({
                    "error": f"La fecha del pago no puede ser anterior a la apertura de la sucursal ({fecha_min.strftime('%d/%m/%Y')})",
                }), 400
            cambios["fecha_pago"] = fecha_nueva_dt

        if not cambios:
            return jsonify({"error": "No hay cambios que aplicar"}), 400

        # -- Si se corrigió la fecha y nadie renovó después, recorrer
        #    también la membresía que este pago activó (misma diferencia
        #    de días, sin tocar la duración).
        if fecha_nueva_dt and fecha_vieja and doc.get("tipo_pago") in ("renovacion", "inscripcion"):
            es_el_mas_reciente = (
                _pago_mas_reciente_del_miembro(mdb, doc["id_miembro"]) or {}
            ).get("_id") == doc["_id"]
            if es_el_mas_reciente:
                mm = mdb.miembro_membresia.find_one(
                    {"id_miembro": doc["id_miembro"], "estado": "Activa"}
                )
                if mm:
                    delta_dias = (fecha_nueva_dt.date() - fecha_vieja.date()).days
                    if delta_dias:
                        try:
                            mm_inicio = datetime.strptime(str(mm["fecha_inicio"])[:10], "%Y-%m-%d").date()
                            mm_fin    = datetime.strptime(str(mm["fecha_fin"])[:10],    "%Y-%m-%d").date()
                            mdb.miembro_membresia.update_one(
                                {"_id": mm["_id"]},
                                {"$set": {
                                    "fecha_inicio": datetime.combine(mm_inicio + timedelta(days=delta_dias), datetime.min.time()),
                                    "fecha_fin":    datetime.combine(mm_fin    + timedelta(days=delta_dias), datetime.min.time()),
                                }},
                            )
                        except (ValueError, TypeError):
                            pass  # fecha de membresía con formato inesperado -- no bloqueante

        mdb.pagos.update_one({"_id": oid}, {"$set": cambios})

        try:
            id_actor = int(get_jwt_identity())
        except (TypeError, ValueError):
            id_actor = None
        def _jsonable(v):
            if isinstance(v, datetime):
                return v.isoformat()
            if hasattr(v, "isoformat"):  # date
                return v.isoformat()
            return v

        cambios_antes_despues = {
            campo: {"antes": _jsonable(doc.get(campo)), "despues": _jsonable(valor)}
            for campo, valor in cambios.items()
        }
        registrar_evento_transaccion(
            "membresia.pago_editado", id_usuario_actor=id_actor, id_gimnasio=gym_id,
            detalle={"id_pago": str(oid), "cambios": cambios_antes_despues},
        )

        actualizado = Pago(**mdb.pagos.find_one({"_id": oid}))
        return jsonify(actualizado.to_dict()), 200

    except Exception as e:
        print(f"Error en editar_pago: {e}")
        return jsonify({"error": "Error interno del servidor", "detalle": str(e)}), 500


# ---------------------------------------------------------------------------
# DELETE /api/pagos/<id_pago> — eliminar un pago registrado por error
# ---------------------------------------------------------------------------
@pagos_bp.route("/api/pagos/<id_pago>", methods=["DELETE"])
@jwt_required()
@require_role(ROL_PROPIETARIO, ROL_ADMINISTRADOR, ROL_RECEPCIONISTA)
@require_tenant
def eliminar_pago(id_pago):
    """
    Elimina un pago de membresía registrado por error. Si fue una
    renovación/inscripción, también revierte la membresía que activó: la
    deja "Expirada" y reactiva la que estaba vigente justo antes (si
    existía) -- el mismo efecto que tenía el miembro antes de este cobro.

    La membresía SOLO se revierte si este es el pago MÁS RECIÉN REGISTRADO
    de ese miembro: es el único que sostiene la membresía vigente. Si ya
    hay un pago posterior, la membresía vigente depende de ese otro pago y
    no se toca -- el pago se elimina igual del historial (mismo criterio
    que editar_pago() con fecha_pago). Antes se rechazaba con 409 y se
    obligaba a borrar primero todos los más nuevos, lo que volvía
    impráctico corregir un cobro antiguo o limpiar datos de prueba.

    La respuesta incluye `membresia_revertida` para que la interfaz diga
    qué ocurrió realmente.
    """
    try:
        mdb    = get_db()
        gym_id = g.tenant_id
        try:
            oid = ObjectId(id_pago)
        except (InvalidId, TypeError):
            return jsonify({"error": "Id de pago inválido"}), 400

        doc = mdb.pagos.find_one({"_id": oid, "id_gimnasio": gym_id})
        if not doc:
            return jsonify({"error": "Pago no encontrado"}), 404

        mas_reciente = _pago_mas_reciente_del_miembro(mdb, doc["id_miembro"])
        es_el_ultimo = not mas_reciente or mas_reciente["_id"] == doc["_id"]
        membresia_revertida = False

        if es_el_ultimo and doc.get("tipo_pago") in ("renovacion", "inscripcion"):
            mm_activa = mdb.miembro_membresia.find_one(
                {"id_miembro": doc["id_miembro"], "estado": "Activa"}
            )
            if mm_activa:
                mdb.miembro_membresia.update_one(
                    {"_id": mm_activa["_id"]}, {"$set": {"estado": "Expirada"}}
                )
                membresia_revertida = True
                # Reactivar la que estaba vigente justo antes de este cobro
                # -- la más recién marcada "Expirada" distinta de la que
                # acabamos de expirar (es la que registrar_pago() expiró en
                # su momento, paso 7, al crear esta misma membresía).
                anteriores = list(
                    mdb.miembro_membresia.find({
                        "id_miembro": doc["id_miembro"], "estado": "Expirada",
                        "_id": {"$ne": mm_activa["_id"]},
                    }).sort("_id", -1).limit(1)
                )
                if anteriores:
                    mdb.miembro_membresia.update_one(
                        {"_id": anteriores[0]["_id"]}, {"$set": {"estado": "Activa"}}
                    )

        mdb.pagos.delete_one({"_id": oid})

        try:
            id_actor = int(get_jwt_identity())
        except (TypeError, ValueError):
            id_actor = None
        _fecha_pago_doc = doc.get("fecha_pago")
        registrar_evento_transaccion(
            "membresia.pago_eliminado", id_usuario_actor=id_actor, id_gimnasio=gym_id,
            detalle={
                "id_pago": str(oid), "id_miembro": str(doc["id_miembro"]),
                "monto": doc.get("monto"), "tipo_pago": doc.get("tipo_pago"),
                "metodo_pago": doc.get("metodo_pago"), "concepto": doc.get("concepto"),
                "costo_inscripcion": doc.get("costo_inscripcion"),
                "fecha_pago": (_fecha_pago_doc.isoformat()
                               if hasattr(_fecha_pago_doc, "isoformat") else _fecha_pago_doc),
                "era_el_ultimo": es_el_ultimo, "membresia_revertida": membresia_revertida,
            },
        )

        return jsonify({"msg": "Pago eliminado", "membresia_revertida": membresia_revertida}), 200

    except Exception as e:
        print(f"Error en eliminar_pago: {e}")
        return jsonify({"error": "Error interno del servidor", "detalle": str(e)}), 500


@pagos_bp.route("/api/pagos", methods=["GET"])
@jwt_required()
def listar_pagos():
    try:
        db            = get_db()
        tenant_filter = get_tenant_filter()
        page          = request.args.get("page", 1, type=int)
        per_page      = 6
        skip          = (page - 1) * per_page

        filtro = {}
        if tenant_filter:
            filtro["id_gimnasio"] = tenant_filter["id_gimnasio"]

        total_pagos  = db.pagos.count_documents(filtro)
        pagos_cursor = db.pagos.find(filtro).sort("fecha_pago", -1).skip(skip).limit(per_page)
        pages        = math.ceil(total_pagos / per_page) if total_pagos > 0 else 0

        pagos_lista = []
        for p_data in pagos_cursor:
            p        = Pago(**p_data)
            dict_data = p.to_dict()
            dict_data["id_pago"] = str(p_data["_id"])
            pagos_lista.append(dict_data)

        return jsonify({
            "pagos": pagos_lista,
            "total": total_pagos,
            "pages": pages,
            "page":  page,
        }), 200
    except Exception as e:
        print(f"Error listando pagos: {e}")
        return jsonify({"pagos": [], "total": 0}), 500


# ─────────────────────────────────────────────────────────────────────────────
# GET /api/pagos/categorias — Categorías únicas con ventas en este gimnasio
# ─────────────────────────────────────────────────────────────────────────────
@pagos_bp.route("/api/pagos/categorias", methods=["GET"])
@jwt_required()
@require_tenant
def listar_categorias_ventas():
    """Devuelve las categorías distintas presentes en ventas POS del gimnasio."""
    try:
        db     = get_db()
        gym_id = g.tenant_id

        pipeline = [
            {"$match": {"id_gimnasio": gym_id}},
            {"$unwind": "$items"},
            {"$group": {"_id": "$items.categoria"}},
            {"$match": {"_id": {"$ne": None}}},
            {"$sort": {"_id": 1}},
        ]
        cats = [r["_id"] for r in db.ventas.aggregate(pipeline) if r.get("_id")]
        return jsonify({"categorias": cats}), 200

    except Exception as e:
        print(f"Error en listar_categorias_ventas: {e}")
        return jsonify({"categorias": []}), 500


# ─────────────────────────────────────────────────────────────────────────────
# GET /api/pagos/todos — Feed unificado: membresías + ventas POS
#   ?tipo=todos|membresia|venta   (default: todos)
#   ?categoria=<str>              (sólo cuando tipo=venta, filtra por categoría de ítem)
#   ?anio=<int>&mes=<int>         (periodo; mes=0 o ausente = año completo)
#   ?desde=<YYYY-MM-DD>&hasta=<YYYY-MM-DD>  (rango libre; tiene prioridad
#                                  sobre anio/mes -- así la app puede pedir
#                                  un día o una semana concretos sin que el
#                                  backend tenga que adivinar "qué es una
#                                  semana" en cada selector)
#   ?page=<int>                   (default: 1)
#   ?per_page=<int>               (default: 10, máximo 50)
#
# Devuelve, además de la página pedida, el TOTAL EN DINERO de todo el filtro
# (no solo de la página) y los periodos con movimientos, para que la app pueda
# ofrecer el selector de mes y año sin adivinar.
# ─────────────────────────────────────────────────────────────────────────────
@pagos_bp.route("/api/pagos/todos", methods=["GET"])
@jwt_required()
@require_tenant
def listar_todos_movimientos():
    """Feed paginado unificado de membresías y ventas POS con filtros opcionales."""
    try:
        db        = get_db()
        gym_id    = g.tenant_id
        page      = max(1, request.args.get("page", 1, type=int))
        tipo      = request.args.get("tipo", "todos")          # todos | membresia | venta
        categoria = (request.args.get("categoria") or "").strip()
        # Filtro por tipo de membresia (id de TipoMembresia en PG). Solo tiene
        # sentido sobre pagos de membresia -- se aplica al lado "membresia" del
        # pipeline tanto si tipo=membresia como si tipo=todos; el lado "venta"
        # de la union no se toca.
        id_membresia = request.args.get("id_membresia", type=int)
        per_page  = min(50, max(1, request.args.get("per_page", 10, type=int)))
        skip      = (page - 1) * per_page

        # ── Periodo ───────────────────────────────────────────────────────────
        # desde/hasta (rango libre) tiene prioridad sobre anio/mes -- mismo
        # criterio que _resolver_periodo() en reportes_negocio.py, para que
        # "hoy" o "esta semana" en Pagos y en Reportes filtren igual.
        # anio sin mes filtra el año entero; sin anio no se filtra por fecha.
        anio = request.args.get("anio", type=int)
        mes  = request.args.get("mes",  type=int)
        desde_txt = (request.args.get("desde") or "").strip()
        hasta_txt = (request.args.get("hasta") or "").strip()
        rango_fechas = None
        if desde_txt and hasta_txt:
            try:
                desde = datetime.strptime(desde_txt[:10], "%Y-%m-%d")
                hasta = datetime.strptime(hasta_txt[:10], "%Y-%m-%d") + timedelta(days=1)
                rango_fechas = {"$gte": desde, "$lt": hasta}
            except ValueError:
                pass
        if rango_fechas is None and anio:
            if mes and 1 <= mes <= 12:
                desde = datetime(anio, mes, 1)
                hasta = datetime(anio + (mes == 12), (mes % 12) + 1, 1)
            else:
                desde = datetime(anio, 1, 1)
                hasta = datetime(anio + 1, 1, 1)
            rango_fechas = {"$gte": desde, "$lt": hasta}

        # El filtro de periodo se aplica DESPUÉS de normalizar la fecha, porque
        # las dos colecciones la guardan en campos distintos y a veces como texto.
        filtro_periodo = [{"$match": {"_fecha_dt": rango_fechas}}] if rango_fechas else []

        # $facet resuelve en una sola pasada las tres cosas que necesita la app:
        # el conteo de documentos, el importe total del filtro completo y la
        # página pedida. Antes el importe se sumaba en el cliente sobre la página
        # visible, así que "Monto en esta vista" no era el total del filtro.
        facet = {
            "metadata": [{"$count": "total"}],
            "importe":  [{"$group": {"_id": None, "suma": {"$sum": "$_monto"}}}],
            "data":     [{"$skip": skip}, {"$limit": per_page}],
        }

        # ── Construir pipeline según filtro de tipo ───────────────────────────
        match_membresia = {"id_gimnasio": gym_id}
        if id_membresia:
            match_membresia["id_membresia"] = id_membresia

        if tipo == "membresia":
            # Solo pagos de membresías
            pipeline = [
                {"$match": match_membresia},
                {"$addFields": {
                    "_tipo":     {"$literal": "membresia"},
                    "_fecha_dt": {"$toDate": "$fecha_pago"},
                    "_monto":    "$monto",
                }},
                *filtro_periodo,
                {"$sort": {"_fecha_dt": -1}},
                {"$facet": facet},
            ]
            agg   = list(db.pagos.aggregate(pipeline))

        elif tipo == "venta":
            # Solo ventas POS (con filtro opcional de categoría)
            venta_match: dict = {"id_gimnasio": gym_id, **FILTRO_VENTA_COBRADA}
            if categoria:
                venta_match["items.categoria"] = categoria

            pipeline = [
                {"$match": venta_match},
                {"$addFields": {
                    "_tipo":     {"$literal": "venta"},
                    # $toDate también aquí: algunas ventas antiguas guardaron la
                    # fecha como texto y sin convertir se ordenaban aparte.
                    "_fecha_dt": {"$toDate": "$fecha"},
                    "_monto":    "$total",
                }},
                *filtro_periodo,
                {"$sort": {"_fecha_dt": -1}},
                {"$facet": facet},
            ]
            agg = list(db.ventas.aggregate(pipeline))

        else:
            # Todos: union de ambas colecciones
            pipeline = [
                {"$match": match_membresia},
                {"$addFields": {
                    "_tipo":     {"$literal": "membresia"},
                    "_fecha_dt": {"$toDate": "$fecha_pago"},
                    "_monto":    "$monto",
                }},
                {"$unionWith": {
                    "coll": "ventas",
                    "pipeline": [
                        {"$match": {"id_gimnasio": gym_id, **FILTRO_VENTA_COBRADA}},
                        {"$addFields": {
                            "_tipo":     {"$literal": "venta"},
                            "_fecha_dt": {"$toDate": "$fecha"},
                            "_monto":    "$total",
                        }},
                    ],
                }},
                *filtro_periodo,
                {"$sort": {"_fecha_dt": -1}},
                {"$facet": facet},
            ]
            agg = list(db.pagos.aggregate(pipeline))

        total = agg[0]["metadata"][0]["total"] if agg and agg[0]["metadata"] else 0
        docs  = agg[0]["data"] if agg else []
        monto_total = (
            float(agg[0]["importe"][0]["suma"])
            if agg and agg[0].get("importe") and agg[0]["importe"][0].get("suma") is not None
            else 0.0
        )

        # ── Batch-lookup nombres para pagos de membresía ──────────────────────
        ids_lookup = set()
        for doc in docs:
            if doc.get("_tipo") == "membresia" and doc.get("id_miembro"):
                try:
                    ids_lookup.add(ObjectId(str(doc["id_miembro"])))
                except Exception:
                    pass

        nombre_cache: dict = {}
        if ids_lookup:
            for m in db.miembros.find({"_id": {"$in": list(ids_lookup)}}):
                full = f"{m.get('nombre', '')} {m.get('apellido', '')}".strip()
                nombre_cache[str(m["_id"])] = full or "—"

        # ── Batch-lookup de nombres de tipo de membresía ───────────────────────
        # Los pagos guardados antes de este cambio no tienen id_membresia (queda
        # None) -- membresia_cache.get(None) da None sin romper nada, el front
        # simplemente no muestra la etiqueta para esos renglones históricos.
        ids_membresia = {
            doc["id_membresia"] for doc in docs
            if doc.get("_tipo") == "membresia" and doc.get("id_membresia")
        }
        membresia_cache: dict = {}
        if ids_membresia:
            for tm_row in TipoMembresia.query.filter(
                TipoMembresia.id.in_(ids_membresia), TipoMembresia.id_gimnasio == gym_id,
            ).all():
                membresia_cache[tm_row.id] = tm_row.nombre

        # ── Serializar ────────────────────────────────────────────────────────
        movimientos = []
        for doc in docs:
            doc_tipo  = doc.get("_tipo", "membresia")
            fecha     = doc.get("_fecha_dt")
            fecha_str = fecha.isoformat() if hasattr(fecha, "isoformat") else str(fecha or "")

            if doc_tipo == "membresia":
                id_m   = doc.get("id_miembro")
                nombre = nombre_cache.get(str(id_m), "—") if id_m else "—"
                id_memb = doc.get("id_membresia")
                movimientos.append({
                    "id":          str(doc["_id"]),
                    "tipo":        "membresia",
                    "titulo":      nombre,
                    "monto":       float(doc.get("_monto", 0)),
                    "metodo_pago": doc.get("metodo_pago", ""),
                    "concepto":    doc.get("concepto", ""),
                    "referencia":  doc.get("referencia") or None,
                    "fecha":       fecha_str,
                    "categoria":   None,
                    "id_membresia":     id_memb,
                    "membresia_nombre": membresia_cache.get(id_memb),
                })
            else:
                nombre  = (doc.get("nombre_miembro") or "").strip() or "Cliente general"
                items   = doc.get("items", [])
                resumen = items[0].get("nombre", "Venta POS") if items else "Venta POS"
                if len(items) > 1:
                    resumen = f"{resumen} +{len(items) - 1} más"
                # Categorías presentes en la venta (únicas)
                cats = list(dict.fromkeys(
                    i.get("categoria", "") for i in items if i.get("categoria")
                ))
                movimientos.append({
                    "id":          str(doc["_id"]),
                    "tipo":        "venta",
                    "titulo":      nombre,
                    "monto":       float(doc.get("_monto", 0)),
                    "metodo_pago": doc.get("metodo_pago", ""),
                    "concepto":    resumen,
                    "referencia":  doc.get("referencia") or None,
                    "fecha":       fecha_str,
                    "categoria":   cats[0] if len(cats) == 1 else (", ".join(cats) if cats else None),
                })

        # ── Años con movimientos ──────────────────────────────────────────────
        # Alimenta el selector de periodo: solo se ofrecen años que existen.
        anios = sorted(
            {
                *(
                    d["_id"] for d in db.pagos.aggregate([
                        {"$match": {"id_gimnasio": gym_id}},
                        {"$group": {"_id": {"$year": {"$toDate": "$fecha_pago"}}}},
                    ]) if d.get("_id")
                ),
                *(
                    d["_id"] for d in db.ventas.aggregate([
                        {"$match": {"id_gimnasio": gym_id}},
                        {"$group": {"_id": {"$year": {"$toDate": "$fecha"}}}},
                    ]) if d.get("_id")
                ),
            },
            reverse=True,
        )

        pages = math.ceil(total / per_page) if total > 0 else 0
        return jsonify({
            "movimientos": movimientos,
            "total":       total,
            "pages":       pages,
            "page":        page,
            "per_page":    per_page,
            # Importe de TODO el filtro, no solo de esta página.
            "monto_total": monto_total,
            "anios":       anios,
            "filtro":      {"tipo": tipo, "anio": anio, "mes": mes,
                            "desde": desde_txt or None, "hasta": hasta_txt or None,
                            "id_membresia": id_membresia},
        }), 200

    except Exception as e:
        print(f"Error en listar_todos_movimientos: {e}")
        return jsonify({"movimientos": [], "total": 0, "pages": 0, "page": 1}), 500


def _formatear_fecha_corta(valor):
    """"YYYY-MM-DD" o datetime -> "DD/MM/AAAA" (formato que usa el correo de
    enviar_recibo_membresia). Cadena vacía si no hay nada que formatear."""
    if isinstance(valor, datetime):
        return valor.strftime("%d/%m/%Y")
    if isinstance(valor, str) and valor:
        try:
            return datetime.strptime(valor[:10], "%Y-%m-%d").strftime("%d/%m/%Y")
        except ValueError:
            return valor
    return ""


@pagos_bp.route("/api/pagos/<id_pago>/detalle", methods=["GET"])
@jwt_required()
@require_tenant
def detalle_pago(id_pago):
    """
    Vista ampliada de un pago de membresía para el panel de Pagos.

    /api/pagos/todos ya trae lo necesario para la tabla (monto, método,
    concepto como texto libre); esta ruta junta además quién es el miembro,
    qué tipo de membresía pagó (de PG, no el texto libre de `concepto`),
    quién registró el cobro y con qué vigencia quedó la membresía -- datos
    que antes solo se podían reconstruir cruzando 3 colecciones a mano.
    """
    try:
        oid = ObjectId(id_pago)
    except (InvalidId, TypeError):
        return jsonify({"error": "Id de pago inválido"}), 400

    mdb = get_db()
    gym_id = g.tenant_id
    doc = mdb.pagos.find_one({"_id": oid, "id_gimnasio": gym_id})
    if not doc:
        return jsonify({"error": "Pago no encontrado"}), 404

    miembro_info = None
    if doc.get("id_miembro"):
        m = mdb.miembros.find_one({"_id": doc["id_miembro"]})
        if m:
            miembro_info = {
                "id":            str(m["_id"]),
                "nombre":        f"{m.get('nombre', '')} {m.get('apellido', '')}".strip() or "—",
                "email":         m.get("email"),
                "id_usuario_pg": m.get("id_usuario_pg"),
            }

    membresia_info = None
    if doc.get("id_membresia"):
        tm = TipoMembresia.query.filter_by(id=doc["id_membresia"], id_gimnasio=gym_id).first()
        if tm:
            membresia_info = {
                "id": tm.id, "nombre": tm.nombre, "precio": float(tm.precio),
                "duracion_meses": tm.duracion_meses, "unidad_duracion": tm.unidad_duracion,
            }

    actor_info = None
    if doc.get("id_usuario_actor"):
        u = Usuario.query.get(doc["id_usuario_actor"])
        if u:
            actor_info = {"id": u.id, "nombre": u.nombre}

    # Vigencia resultante: la membresía que este pago activó. Se enlaza por
    # mejor esfuerzo (id_miembro + id_membresia + fecha_inicio más cercana a
    # la fecha del pago) porque Pago no guarda un FK directo a
    # MiembroMembresia -- son dos escrituras separadas del mismo request que
    # nunca se vincularon entre sí con un id compartido.
    vigencia = None
    if doc.get("id_miembro") and doc.get("id_membresia"):
        candidatas = list(mdb.miembro_membresia.find({
            "id_miembro": doc["id_miembro"], "id_membresia": doc["id_membresia"],
        }))
        if candidatas:
            fecha_pago = doc.get("fecha_pago")
            if isinstance(fecha_pago, str):
                try:
                    fecha_pago = datetime.strptime(fecha_pago[:10], "%Y-%m-%d")
                except ValueError:
                    fecha_pago = None

            def _inicio(mm):
                f = mm.get("fecha_inicio")
                if isinstance(f, str):
                    try:
                        return datetime.strptime(f[:10], "%Y-%m-%d")
                    except ValueError:
                        return None
                return f

            if fecha_pago:
                candidatas.sort(
                    key=lambda mm: abs(((_inicio(mm) or fecha_pago) - fecha_pago).total_seconds())
                )
            mm = candidatas[0]
            vigencia = {
                "fecha_inicio": _formatear_fecha_corta(mm.get("fecha_inicio")),
                "fecha_fin":    _formatear_fecha_corta(mm.get("fecha_fin")),
                "estado":       mm.get("estado"),
            }

    fecha_pago = doc.get("fecha_pago")
    return jsonify({
        "id":                  str(doc["_id"]),
        "monto":               doc.get("monto"),
        "metodo_pago":         doc.get("metodo_pago"),
        "concepto":            doc.get("concepto"),
        "tipo_pago":           doc.get("tipo_pago", "renovacion"),
        "costo_inscripcion":   doc.get("costo_inscripcion"),
        "referencia":          doc.get("referencia"),
        "referencia_pasarela": doc.get("referencia_pasarela"),
        "fecha_pago":          fecha_pago.isoformat() if hasattr(fecha_pago, "isoformat") else str(fecha_pago or ""),
        "miembro":             miembro_info,
        "membresia":           membresia_info,
        "registrado_por":      actor_info,
        "vigencia":            vigencia,
    }), 200


@pagos_bp.route("/api/pagos/<id_pago>/reenviar-recibo", methods=["POST"])
@jwt_required()
@require_role(ROL_PROPIETARIO, ROL_ADMINISTRADOR, ROL_RECEPCIONISTA)
@require_tenant
def reenviar_recibo_pago(id_pago):
    """
    Reenvía por correo el comprobante de un pago de membresía ya registrado.

    Pedido explícito del dueño: hasta ahora el recibo solo salía UNA vez, en
    el momento del cobro (ver registrar_pago/activar_renovacion), así que si
    el miembro lo perdió o dio un correo equivocado no había forma de
    volver a mandarlo sin editar el pago para disparar el envío otra vez.
    """
    try:
        oid = ObjectId(id_pago)
    except (InvalidId, TypeError):
        return jsonify({"error": "Id de pago inválido"}), 400

    mdb = get_db()
    gym_id = g.tenant_id
    doc = mdb.pagos.find_one({"_id": oid, "id_gimnasio": gym_id})
    if not doc:
        return jsonify({"error": "Pago no encontrado"}), 404
    if not doc.get("id_miembro"):
        return jsonify({"error": "Este cobro no está asociado a un miembro con correo"}), 400

    miembro = mdb.miembros.find_one({"_id": doc["id_miembro"]})
    if not miembro or not miembro.get("email"):
        return jsonify({"error": "El miembro no tiene correo registrado"}), 400

    tm = None
    if doc.get("id_membresia"):
        tm = TipoMembresia.query.filter_by(id=doc["id_membresia"], id_gimnasio=gym_id).first()
    membresia_nombre = tm.nombre if tm else (doc.get("concepto") or "Membresía")

    # La vigencia más reciente del miembro -- lo más cercano a "con qué
    # quedó" sin el enlace exacto que describe detalle_pago() arriba.
    mm = mdb.miembro_membresia.find_one(
        {"id_miembro": doc["id_miembro"]}, sort=[("fecha_inicio", -1)]
    )
    fecha_inicio_str = _formatear_fecha_corta(mm.get("fecha_inicio")) if mm else ""
    fecha_fin_str    = _formatear_fecha_corta(mm.get("fecha_fin")) if mm else ""

    fecha_pago = doc.get("fecha_pago")
    fecha_dt = fecha_pago if isinstance(fecha_pago, datetime) else datetime.now()

    try:
        enviar_recibo_membresia(
            gym_id,
            numero=str(doc["_id"])[-8:].upper(),
            fecha_str=fecha_dt.strftime("%d/%m/%Y %H:%M"),
            membresia_nombre=membresia_nombre,
            monto=doc.get("monto", 0),
            metodo_pago=doc.get("metodo_pago", ""),
            fecha_inicio_str=fecha_inicio_str, fecha_fin_str=fecha_fin_str,
            nombre_miembro=miembro.get("nombre", "") or "",
            email_miembro=miembro.get("email"),
            referencia_pasarela=doc.get("referencia_pasarela") or doc.get("referencia"),
            tipo_pago=doc.get("tipo_pago", "renovacion"),
            costo_inscripcion=doc.get("costo_inscripcion"),
        )
    except Exception as e:
        print(f"[pagos] Error reenviando recibo: {e}")
        return jsonify({"error": "No se pudo enviar el correo. Intenta de nuevo en un momento."}), 502

    try:
        id_actor = int(get_jwt_identity())
    except (TypeError, ValueError):
        id_actor = None
    registrar_evento_transaccion(
        "membresia.recibo_reenviado", id_usuario_actor=id_actor, id_gimnasio=gym_id,
        detalle={"id_pago": str(oid), "email": miembro.get("email")},
    )

    return jsonify({"msg": "Comprobante reenviado"}), 200


@pagos_bp.route("/api/pagos/<id_pago>/imprimir-point", methods=["POST"])
@jwt_required()
@require_role(ROL_PROPIETARIO, ROL_ADMINISTRADOR, ROL_RECEPCIONISTA)
@require_tenant
def imprimir_pago_en_terminal(id_pago):
    """
    Envía el monto de un pago ya cobrado a la terminal física Mercado Pago
    Point del gimnasio, para que imprima el comprobante al instante para
    quien lo pida en papel. Requiere que el gimnasio ya tenga Mercado Pago
    configurado y una terminal vinculada (ver device_id_point en
    ConfiguracionPasarela y owner_gym/pasarelas.py).

    OJO: esto NO vuelve a cobrar nada -- el pago ya está hecho (efectivo,
    tarjeta u otro medio) y registrado en `pagos`. Lo único que hace la
    terminal aquí es IMPRIMIR un comprobante con ese monto, vía la Point
    Integration API de Mercado Pago (services/payments/mercadopago.py).
    """
    try:
        oid = ObjectId(id_pago)
    except (InvalidId, TypeError):
        return jsonify({"error": "Id de pago inválido"}), 400

    mdb = get_db()
    gym_id = g.tenant_id
    doc = mdb.pagos.find_one({"_id": oid, "id_gimnasio": gym_id})
    if not doc:
        return jsonify({"error": "Pago no encontrado"}), 404

    cfg = ConfiguracionPasarela.query.filter_by(id_gimnasio=gym_id, proveedor="mercadopago").first()
    if not cfg or not cfg.device_id_point:
        return jsonify({
            "error": "No hay una terminal Mercado Pago Point vinculada. "
                     "Configúrala en Configuración → Pagos en línea.",
        }), 409

    try:
        pasarela, _cfg = pasarela_de_gimnasio(gym_id, "mercadopago")
        if not isinstance(pasarela, MercadoPagoPasarela):
            raise PasarelaError("Proveedor inesperado")
        resultado = pasarela.crear_intento_pago_point(
            device_id=cfg.device_id_point,
            monto=float(doc.get("monto", 0)),
            referencia=str(doc["_id"]),
            descripcion=(doc.get("concepto") or "Pago GymPro")[:100],
        )
    except PasarelaError as exc:
        return jsonify({"error": str(exc)}), 502

    return jsonify({"msg": "Comprobante enviado a la terminal", "intento": resultado}), 200

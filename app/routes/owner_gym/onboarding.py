"""
routes/onboarding.py -- Registro de nuevo gimnasio en la plataforma (Sprint 3 / US16).

Flujo completo en un solo endpoint:
  1. Valida datos del gimnasio y del administrador.
  2. Crea Gimnasio en PG.
  3. Crea Usuario administrador vinculado al gimnasio.
  4. Crea Suscripcion en estado trialing (14 dias) con el plan elegido
     (o starter -- el gratuito -- si no se especifica ninguno).
  5. Genera factura pendiente por el primer periodo.
  6. Envia email de bienvenida al admin.
  7. Devuelve JWT listo para usar (el admin queda logueado).

Ruta: POST /api/onboarding/register-gym
      (exenta de autenticacion JWT -- es la puerta de entrada de nuevos clientes)
"""
import logging
from datetime import datetime, timezone, timedelta
from flask import Blueprint, request, jsonify
from flask_jwt_extended import create_access_token, jwt_required, get_jwt, get_jwt_identity
from flask_mail import Message

from app.extensions import db, mail, limiter
from app.constants.planes import DIAS_PRUEBA
from app.utils.antiabuso import evaluar_alta, registrar_intento
from app.models.pg.rol                 import Rol
from app.models.pg.gimnasio            import Gimnasio
from app.models.pg.usuario             import Usuario
from app.models.pg.plan_suscripcion    import PlanSuscripcion
from app.models.pg.suscripcion         import Suscripcion
from app.models.pg.factura_suscripcion import FacturaSuscripcion
from app.utils.gym_types               import GYM_TYPES, get_gym_type_config, seed_default_memberships
from app.utils.alcance                 import crear_organizacion_para_gimnasio, crear_asignacion
from app.utils.email_remitentes        import remitente, correo_contacto
from app.constants.roles               import ROL_PROPIETARIO, roles_equivalentes
from app.utils.horarios_gym            import normalizar_horarios

logger = logging.getLogger(__name__)

onboarding_bp = Blueprint("onboarding", __name__, url_prefix="/api/onboarding")


# ─────────────────────────────────────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────────────────────────────────────

def _enviar_bienvenida(email: str, nombre_gym: str, nombre_admin: str, nombre_plan: str = "Starter",
                       dias_prueba: int | None = None) -> None:
    """Envia email de bienvenida. Falla silenciosamente si Mail no esta configurado."""
    # El texto se arma segun lo que REALMENTE se contrato. Antes esta
    # plantilla prometia "periodo de prueba de 14 dias" a todo el mundo,
    # incluido quien se registraba en el plan gratuito -- y ademas nada
    # terminaba esa prueba, asi que la promesa era doblemente falsa.
    if dias_prueba:
        texto_prueba = (f"Tu cuenta incluye <strong>{dias_prueba} dias de prueba gratis</strong> "
                        f"con el plan {nombre_plan}.")
    else:
        texto_prueba = f"Tu cuenta quedo activa con el plan <strong>{nombre_plan}</strong>."
    try:
        msg = Message(
            subject  = f"Bienvenido a GymPro SaaS — {nombre_gym}",
            sender   = remitente("MAIL_SENDER_CUENTAS"),
            recipients = [email],
            html     = f"""
<html><body style="font-family:sans-serif;color:#333;max-width:600px;margin:auto">
  <div style="background:#1a1a2e;padding:32px;border-radius:12px 12px 0 0;text-align:center">
    <h1 style="color:#fff;margin:0">GYM<span style="color:#6c63ff">PRO</span></h1>
    <p style="color:#aaa;margin-top:8px">Plataforma de gestion de gimnasios</p>
  </div>
  <div style="background:#f9f9f9;padding:32px;border-radius:0 0 12px 12px">
    <h2>Bienvenido, {nombre_admin}!</h2>
    <p>Tu gimnasio <strong>{nombre_gym}</strong> ha sido registrado exitosamente en GymPro SaaS.</p>
    <p>{texto_prueba}</p>
    <div style="background:#fff;border:1px solid #e0e0e0;border-radius:8px;padding:20px;margin:24px 0">
      <h3 style="margin-top:0">Proximos pasos</h3>
      <ol style="line-height:2">
        <li>Inicia sesion con tu correo y la contrasena que elegiste</li>
        <li>Completa el perfil de tu gimnasio en el panel de administracion</li>
        <li>Agrega a tu equipo (entrenadores, recepcionistas)</li>
        <li>Registra tus primeros miembros</li>
      </ol>
    </div>
    <p style="color:#888;font-size:13px">
      Si tienes dudas escribe a {correo_contacto()}<br>
      Equipo GymPro SaaS
    </p>
  </div>
</body></html>
""",
        )
        mail.send(msg)
        logger.info("Email de bienvenida enviado a %s", email)
    except Exception as exc:
        logger.warning("No se pudo enviar email de bienvenida: %s", exc)


# ─────────────────────────────────────────────────────────────────────────────
# ENDPOINT
# ─────────────────────────────────────────────────────────────────────────────

@onboarding_bp.route("/gym-types", methods=["GET"])
def list_gym_types():
    """Devuelve el catálogo de tipos de gimnasio para poblar el selector en el onboarding."""
    tipos = [
        {
            "id":          key,
            "label":       cfg["label"],
            "description": cfg["description"],
            "icon":        cfg["icon"],
        }
        for key, cfg in GYM_TYPES.items()
    ]
    return jsonify({"tipos": tipos}), 200


@onboarding_bp.route("/planes", methods=["GET"])
def list_planes_publico():
    """
    Catálogo publico de planes SaaS para el selector del wizard de registro
    (sin JWT: en este paso el gimnasio todavia no existe, no hay token que
    validar). Solo expone los planes activos, ordenados como se muestran en
    la pagina de precios.
    """
    planes = (
        PlanSuscripcion.query
        .filter_by(activo=True)
        .order_by(PlanSuscripcion.orden)
        .all()
    )
    return jsonify({"planes": [p.to_dict() for p in planes]}), 200


@onboarding_bp.route("/register-gym", methods=["POST"])
@limiter.limit("3 per hour; 10 per day")
def register_gym():
    """
    Registra un nuevo gimnasio y su administrador en un solo request.

    Body JSON:
    {
      "gym": {
        "nombre":         "FitZone Monterrey",
        "email_contacto": "contacto@fitzone.mx",
        "telefono":       "+52-81-1234-5678"
      },
      "admin": {
        "nombre":   "Juan Perez",
        "email":    "juan@fitzone.mx",
        "password": "Segura1234!"
      },
      "id_plan": 1   (opcional -- default: plan starter, el gratuito)
    }

    Response 201:
    {
      "msg":          "Gimnasio registrado exitosamente",
      "access_token": "eyJ...",
      "gym":          { ...to_dict() },
      "admin":        { id, nombre, email, role },
      "suscripcion":  { ...to_dict() }
    }
    """
    data = request.get_json() or {}

    # Validar estructura
    gym_data   = data.get("gym",   {})
    admin_data = data.get("admin", {})

    gym_nombre = (gym_data.get("nombre") or "").strip()
    gym_email  = (gym_data.get("email_contacto") or "").strip().lower()
    gym_tipo   = (gym_data.get("tipo_gimnasio") or "gimnasio_tradicional").strip()
    adm_nombre = (admin_data.get("nombre") or "").strip()
    adm_email  = (admin_data.get("email") or "").strip().lower()
    adm_pass   = admin_data.get("password", "")

    # Normalizar tipo: si viene uno no reconocido, default a tradicional
    if gym_tipo not in GYM_TYPES:
        gym_tipo = "gimnasio_tradicional"
    tipo_config = get_gym_type_config(gym_tipo)

    errores = []
    if not gym_nombre:          errores.append("gym.nombre es requerido")
    if not gym_email:           errores.append("gym.email_contacto es requerido")
    if not adm_nombre:          errores.append("admin.nombre es requerido")
    if not adm_email:           errores.append("admin.email es requerido")
    if len(adm_pass) < 8:       errores.append("admin.password debe tener al menos 8 caracteres")
    if errores:
        return jsonify({"msg": "Datos incompletos", "errores": errores}), 400

    # Altas repetidas para no pagar (ver utils/antiabuso.py). Va DESPUES de
    # validar los datos -- para no ensuciar la bitacora con formularios a
    # medio llenar -- y ANTES de cualquier otra verificacion de duplicados:
    # su diagnostico es mas preciso que "ese correo ya existe" (sabe si la
    # cuenta se dio de baja, si vienen varias altas del mismo equipo) y es el
    # unico que deja constancia revisable. La IP no bloquea: solo se registra.
    permitido, motivo, mensaje, ctx = evaluar_alta(adm_email, gym_data.get("telefono"))
    if not permitido:
        registrar_intento(ctx, resultado="bloqueado", motivo=motivo)
        db.session.commit()          # el registro del bloqueo se guarda igual
        return jsonify({"msg": mensaje, "codigo": motivo}), 409

    # Respaldo: un correo que ya pertenece a CUALQUIER usuario (staff de otro
    # gimnasio, por ejemplo) no puede abrir una cuenta nueva aunque la
    # bitacora antiabuso no tenga nada suyo.
    if Usuario.query.filter_by(email=adm_email).first():
        return jsonify({"msg": "El correo del administrador ya esta registrado"}), 409

    # Obtener rol Propietario (antes "owner_gym" -- migración 019)
    rol_admin = Rol.query.filter_by(nombre=ROL_PROPIETARIO).first()
    if not rol_admin:
        return jsonify({"msg": "Error interno: rol Propietario no encontrado"}), 500

    # Obtener plan (default: basico)
    id_plan = data.get("id_plan")
    if id_plan:
        plan = PlanSuscripcion.query.filter_by(id=id_plan, activo=True).first()
        if not plan:
            return jsonify({"msg": "Plan no encontrado"}), 404
    else:
        # Default: plan starter (gratuito) -- es el que el wizard de registro
        # preselecciona cuando el usuario no elige uno explicitamente.
        plan = PlanSuscripcion.query.filter_by(nombre="starter", activo=True).first()
        if not plan:
            return jsonify({"msg": "Plan starter no configurado en la plataforma"}), 500

    try:
        ahora = datetime.now(timezone.utc)

        # 1. Crear Gimnasio
        nuevo_gym = Gimnasio(
            nombre         = gym_nombre,
            plan           = plan.nombre,
            activo         = True,
            email_contacto = gym_email,
            telefono       = gym_data.get("telefono", ""),
            tipo_gimnasio  = gym_tipo,
            # Fix 5: fecha de apertura explicita, igual a la fecha de alta
            # por defecto (el dueño la puede corregir despues desde "Perfil
            # del Gym" si el negocio ya operaba antes de registrarse aqui).
            # Sirve de piso para fecha_pago -- ver owner_gym/pagos.py.
            fecha_apertura = ahora.date(),
            configuracion  = {
                "etiqueta_sesion": tipo_config["etiqueta_sesion"],
                "modulos":         tipo_config["modulos"],
                "label":           tipo_config["label"],
            },
        )
        # 1b. Organización 1:1 del gimnasio nuevo (HU-41 / SCRUM-212).
        # gimnasios.id_organizacion es NOT NULL (migración 017), así que
        # esto debe resolverse ANTES del primer flush del gimnasio -- no
        # después. crear_organizacion_para_gimnasio() solo lee
        # nuevo_gym.nombre (ya puesto por el constructor) y escribe
        # nuevo_gym.id_organizacion/es_sucursal_principal en memoria; no
        # necesita nuevo_gym.id para nada. Si se llama DESPUÉS de
        # db.session.add(nuevo_gym) + flush() (como sugería antes el
        # docstring de la función, y como quedó también en los 4 seeds que
        # crean gimnasios), el flush() de la propia Organizacion() de
        # adentro arrastra también el INSERT pendiente de nuevo_gym -- con
        # id_organizacion todavía en None -- y revienta el NOT NULL antes
        # de que esta función alcance a resolverlo. Bug real: así fallaba
        # el registro de cualquier gimnasio nuevo (ver bitácora técnica).
        # SCRUM-223: la organización arranca con el mismo plan que se
        # acaba de resolver para el gimnasio (plan.nombre), no con el
        # default del modelo -- evita un desfase de 1 escritura entre
        # 'el plan que el usuario eligió' y 'el plan que de verdad gobierna
        # los límites de su organización'.
        crear_organizacion_para_gimnasio(nuevo_gym, plan=plan.nombre)

        db.session.add(nuevo_gym)
        db.session.flush()  # obtener nuevo_gym.id (id_organizacion ya resuelto)

        # 2. Crear Usuario administrador (primer_login=True para forzar onboarding)
        nuevo_admin = Usuario(
            nombre       = adm_nombre,
            email        = adm_email,
            id_rol       = rol_admin.id,
            id_gimnasio  = nuevo_gym.id,
            activo       = True,
            primer_login = True,
        )
        nuevo_admin.set_password(adm_pass)
        db.session.add(nuevo_admin)
        db.session.flush()

        # 2b. Asignación de alcance del administrador (HU-41 / SCRUM-212).
        crear_asignacion(nuevo_admin, gimnasio=nuevo_gym)

        # 3. Suscripción inicial. El periodo de prueba no cobra nada, así que
        # el ciclo (mensual/anual) todavía no se decide aquí -- se elige hasta
        # la primera renovación real, en OwnerSubscription.jsx.
        # ciclo_facturacion queda explícito en "mensual" para que se vea que
        # es la condición de partida, no un olvido.
        #
        # La prueba gratuita solo tiene sentido en un plan de PAGO: el
        # gratuito no tiene nada que probar. Y se concede una sola vez por
        # organización (organizaciones.prueba_usada_en), que es lo que impide
        # encadenar pruebas dando de baja la cuenta y volviéndola a crear.
        # Aquí la organización acaba de nacer, así que siempre es la primera;
        # la comprobación queda igual porque este mismo criterio lo reusa
        # billing.crear_suscripcion.
        es_de_pago = (plan.precio_mensual_mxn or 0) > 0
        con_prueba = es_de_pago and nuevo_gym.organizacion.prueba_usada_en is None
        prueba_fin = (ahora + timedelta(days=DIAS_PRUEBA)) if con_prueba else None
        if con_prueba:
            nuevo_gym.organizacion.prueba_usada_en = ahora

        suscripcion = Suscripcion(
            id_gimnasio         = nuevo_gym.id,
            id_plan             = plan.id,
            estado              = "trialing" if con_prueba else "active",
            ciclo_facturacion   = "mensual",
            fecha_inicio        = ahora,
            prueba_fin          = prueba_fin,
            # El cobro se intenta justo cuando termina lo gratis. En el plan
            # gratuito no hay próximo cobro que agendar.
            fecha_proximo_cobro = prueba_fin,
        )
        db.session.add(suscripcion)
        db.session.flush()

        # 3b. Sembrar TipoMembresia por defecto según tipo de gimnasio
        seed_default_memberships(db.session, nuevo_gym.id, gym_tipo)

        # 4. Factura inicial pendiente -- solo si hay algo que cobrar. Emitir
        # una factura de $0 al plan gratuito ensuciaba el historial de pagos
        # del propietario con un cobro que no existe.
        # Deja el rastro del alta en la bitacora antiabuso, en la MISMA
        # transaccion: si el alta se revierte, el rastro tambien, y no queda
        # una identidad "quemada" por un gimnasio que nunca existio.
        registrar_intento(ctx, resultado="creado", id_organizacion=nuevo_gym.id_organizacion)

        if es_de_pago:
            db.session.add(FacturaSuscripcion(
                id_suscripcion    = suscripcion.id,
                monto             = plan.precio_mensual_mxn,
                moneda            = "MXN",
                estado            = "pendiente",
                fecha_emision     = ahora,
                fecha_vencimiento = prueba_fin or ahora,
            ))
        db.session.commit()

        # 5. Email de bienvenida (no bloquea si falla)
        _enviar_bienvenida(adm_email, gym_nombre, adm_nombre,
                            nombre_plan=plan.titulo_comercial or plan.nombre.capitalize(),
                            dias_prueba=DIAS_PRUEBA if con_prueba else None)

        # 6. Generar JWT para login inmediato (primer_login=True → fuerza onboarding)
        # El claim "plan" sale del resolutor único (utils/capacidad.py), que
        # ya ve la suscripción recién creada en esta misma transacción.
        from app.utils.capacidad import nombre_plan_vigente
        _plan_val = nombre_plan_vigente(nuevo_gym.id, default=plan.nombre)
        token = create_access_token(
            identity = str(nuevo_admin.id),
            additional_claims = {
                "email":           adm_email,
                "role":            ROL_PROPIETARIO,
                "id_gimnasio":     nuevo_gym.id,
                "plan":            _plan_val,
                "access_level":    "basico",
                "perfil_completo": True,
                "primer_login":    True,
                "fuente":          "pg",
            },
        )

        return jsonify({
            "msg":          "Gimnasio registrado exitosamente",
            "access_token": token,
            "gym":          nuevo_gym.to_dict(),
            "admin": {
                "id":          nuevo_admin.id,
                "nombre":      nuevo_admin.nombre,
                "email":       nuevo_admin.email,
                "role":        ROL_PROPIETARIO,
                "primer_login": True,
            },
            "suscripcion": suscripcion.to_dict(),
            "dias_prueba": 14,
        }), 201

    except Exception as exc:
        db.session.rollback()
        logger.exception("Error en onboarding de gimnasio")
        return jsonify({"msg": "Error interno al registrar el gimnasio", "detalle": str(exc)}), 500


# ─────────────────────────────────────────────────────────────────────────────
# COMPLETE SETUP — primer login del dueño
# ─────────────────────────────────────────────────────────────────────────────

@onboarding_bp.route("/complete-setup", methods=["PUT"])
@jwt_required()
def complete_setup():
    """
    Completa el onboarding del dueño en su primer inicio de sesión.

    Body JSON:
    {
      "nueva_password": "NuevaSegura1234!",   (requerido)
      "gym": {
        "tipo_gimnasio":    "crossfit_functional",
        "descripcion":      "El mejor gym de la ciudad",
        "direccion":        "Av. Principal 123, Monterrey",
        "horarios": {
          "lunes":    { "cerrado": false, "apertura": "06:00", "cierre": "22:00" },
          "...":      "... (martes..domingo, misma forma)",
        },
        "capacidad_maxima": 80,
        "redes": {
          "instagram": "@migym",
          "facebook":  "fb.com/migym",
          "website":   "https://migym.mx"
        }
      }
    }
    """
    claims      = get_jwt()
    user_id     = get_jwt_identity()
    id_gimnasio = claims.get("id_gimnasio")

    # roles_equivalentes() resuelve alias/mayúsculas (SCRUM-107) -- antes
    # esto comparaba contra una tupla fija de literales, que un token
    # nuevo con "role": "Propietario" no hubiera igualado nunca.
    if not roles_equivalentes(claims.get("role"), ROL_PROPIETARIO):
        return jsonify({"msg": "Acceso denegado"}), 403

    data          = request.get_json() or {}
    nueva_pass    = (data.get("nueva_password") or "").strip()
    gym_info      = data.get("gym", {})

    # nueva_password es opcional: el admin pudo haber establecido su contraseña
    # directamente en el formulario de registro del gimnasio.
    if nueva_pass and len(nueva_pass) < 8:
        return jsonify({"msg": "La contraseña debe tener al menos 8 caracteres"}), 400

    usuario = Usuario.query.get(int(user_id))
    if not usuario:
        return jsonify({"msg": "Usuario no encontrado"}), 404

    gym = Gimnasio.query.get(id_gimnasio) if id_gimnasio else None

    try:
        # 1. Cambiar contraseña (solo si se envió)
        if nueva_pass:
            usuario.set_password(nueva_pass)
        usuario.primer_login = False

        # 2. Actualizar configuración del gimnasio
        if gym and gym_info:
            # Tipo de gimnasio (y reconfigurar módulos si cambió)
            nuevo_tipo = (gym_info.get("tipo_gimnasio") or "").strip()
            if nuevo_tipo and nuevo_tipo in GYM_TYPES:
                cfg_tipo = get_gym_type_config(nuevo_tipo)
                gym.tipo_gimnasio = nuevo_tipo
                config_base = {
                    "etiqueta_sesion": cfg_tipo["etiqueta_sesion"],
                    "modulos":         cfg_tipo["modulos"],
                    "label":           cfg_tipo["label"],
                }
            else:
                config_base = dict(gym.configuracion or {})

            # Mezclar campos de preferencias en configuracion JSON
            #
            # SCRUM-224 (item B): horario_apertura/horario_cierre (un solo
            # par para los 7 dias) se reemplaza por "horarios", un dict con
            # una entrada por dia -- ver utils/horarios_gym.py. Si el
            # gimnasio ya tenia el par legacy (onboarding incompleto de una
            # version anterior) y el frontend aun no manda "horarios", se
            # usa ese par como base para los 7 dias en vez de perderlo.
            config_base.update({
                "descripcion":      gym_info.get("descripcion", config_base.get("descripcion", "")),
                "direccion":        gym_info.get("direccion",   config_base.get("direccion", "")),
                "horarios":         normalizar_horarios(
                    gym_info.get("horarios"),
                    legacy_apertura=config_base.get("horario_apertura"),
                    legacy_cierre=config_base.get("horario_cierre"),
                ),
                "capacidad_maxima": gym_info.get("capacidad_maxima", config_base.get("capacidad_maxima", 0)),
                "redes":            gym_info.get("redes",       config_base.get("redes", {})),
            })
            # Los campos planos quedan obsoletos: una sola fuente de verdad
            # para el horario evita que un consumidor viejo lea el par
            # global mientras otro ya lee "horarios" y queden desincronizados.
            config_base.pop("horario_apertura", None)
            config_base.pop("horario_cierre", None)
            gym.configuracion = config_base

        db.session.commit()

        # 3. Emitir nuevo JWT con primer_login=False
        # El plan sale del resolutor único (ver utils/capacidad.py).
        from app.utils.capacidad import nombre_plan_vigente
        plan = nombre_plan_vigente(id_gimnasio)
        nuevo_token = create_access_token(
            identity = str(usuario.id),
            additional_claims = {
                "email":           usuario.email,
                "role":            claims.get("role"),
                "id_gimnasio":     id_gimnasio,
                "plan":            plan,
                "access_level":    "premium" if plan in ("pro", "enterprise") else "basico",
                "perfil_completo": True,
                "primer_login":    False,
                "fuente":          "pg",
            },
        )

        return jsonify({
            "msg":          "Configuración completada",
            "access_token": nuevo_token,
            "gym":          gym.to_dict() if gym else None,
        }), 200

    except Exception as exc:
        db.session.rollback()
        logger.exception("Error en complete-setup")
        return jsonify({"msg": "Error interno", "detalle": str(exc)}), 500

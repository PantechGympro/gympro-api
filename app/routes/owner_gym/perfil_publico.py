"""
owner_gym/perfil_publico.py -- Fotos y testimonios que el gimnasio muestra
en la pagina comercial publica (ver routes/publico/landing.py).

Dos recursos independientes, con criterios de acceso DISTINTOS (antes eran
iguales -- ver HU de "testimonios para todos los roles", 2026-11-30):

  - Imagenes: fotos del local. Solo Propietario/Administrador de la
    sucursal, igual que "Perfil del Gym" en owner_profile.py. Se guardan
    en disco (no en la fila, a diferencia de Gimnasio.logo que es
    base64) porque puede haber varias y pesan mas. Carpeta PROPIA
    (gimnasios_publico/), separada del resto de /app/storage/uploads/,
    porque estas fotos se sirven SIN sesion (/api/uploads/publico/<archivo>,
    ver app/__init__.py) -- nunca deben mezclarse con fotos de perfil o
    certificados, que siguen siendo privados.

  - Testimonios: texto corto + calificacion opcional. Abierto a CUALQUIER
    rol del gimnasio (Propietario, Administrador, Entrenador,
    Recepcionista, Miembro) -- no solo quien administra el negocio, tambien
    quien lo vive del otro lado del mostrador. autor_nombre/autor_cargo ya
    NO se aceptan del cliente: se derivan siempre del usuario autenticado
    (Usuario.nombre + el rol de su token, via ROL_LABEL) para que nadie
    pueda firmar un testimonio con una identidad que no es la suya.
    Aparecen en la landing en cuanto se guardan, sin moderacion todavia
    (ver nota en el modelo Testimonio). El DELETE lo puede hacer el propio
    autor (retractarse) o Propietario/Administrador (moderar); cualquier
    otro rol que no sea el autor recibe 403.
"""
import os
from datetime import datetime, timezone

from flask import Blueprint, request, jsonify, g
from flask_jwt_extended import jwt_required, get_jwt_identity, get_jwt
from werkzeug.utils import secure_filename

from app.extensions import db
from app.models.pg.gimnasio_imagen import GimnasioImagen
from app.models.pg.testimonio import Testimonio
from app.models.pg.usuario import Usuario
from app.utils.tenant import require_tenant
from app.utils.security import require_role
from app.constants.roles import (
    ROL_PROPIETARIO, ROL_ADMINISTRADOR, ROL_ENTRENADOR, ROL_RECEPCIONISTA,
    ROL_MIEMBRO, ROL_LABEL, normalizar_rol,
)

perfil_publico_bp = Blueprint("perfil_publico", __name__)

ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "webp"}
MAX_IMAGENES_POR_GIMNASIO = 4
MAX_BYTES_POR_IMAGEN      = 15 * 1024 * 1024  # 15 MB: fotos de celular pueden pesar mas que 5 MB
UPLOAD_DIR = "/app/storage/uploads/gimnasios_publico"

# Quien puede dejar/ver/borrar (si es el autor) un testimonio del gimnasio:
# cualquier rol ligado a esa sucursal, no solo quien la administra.
ROLES_TESTIMONIO = (
    ROL_PROPIETARIO, ROL_ADMINISTRADOR, ROL_ENTRENADOR, ROL_RECEPCIONISTA, ROL_MIEMBRO,
)


def _allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def _cargo_del_usuario(usuario):
    """Etiqueta de presentación del rol actual del usuario (p.ej. "Entrenador"),
    para usar como autor_cargo. Nunca None salvo que el usuario no tenga rol
    cargado (no debería pasar: id_rol es NOT NULL)."""
    if not usuario or not usuario.rol:
        return None
    return ROL_LABEL.get(normalizar_rol(usuario.rol.nombre), usuario.rol.nombre)


# ─────────────────────────────────────────────────────────────────────────────
# Imágenes
# ─────────────────────────────────────────────────────────────────────────────

@perfil_publico_bp.route("/perfil-publico/imagenes", methods=["GET"])
@jwt_required()
@require_role(ROL_PROPIETARIO, ROL_ADMINISTRADOR)
@require_tenant
def listar_imagenes():
    imagenes = (
        GimnasioImagen.query
        .filter_by(id_gimnasio=g.tenant_id)
        .order_by(GimnasioImagen.orden, GimnasioImagen.creado_en)
        .all()
    )
    return jsonify([i.to_dict() for i in imagenes]), 200


@perfil_publico_bp.route("/perfil-publico/imagenes", methods=["POST"])
@jwt_required()
@require_role(ROL_PROPIETARIO, ROL_ADMINISTRADOR)
@require_tenant
def subir_imagen():
    actuales = GimnasioImagen.query.filter_by(id_gimnasio=g.tenant_id).count()
    if actuales >= MAX_IMAGENES_POR_GIMNASIO:
        return jsonify({
            "msg": f"Ya tienes el máximo de {MAX_IMAGENES_POR_GIMNASIO} fotos. "
                   "Borra alguna antes de subir otra."
        }), 409

    file = request.files.get("file")
    if not file or file.filename == "":
        return jsonify({"msg": "No se recibió ningún archivo"}), 400
    if not _allowed_file(file.filename):
        return jsonify({"msg": "Formato no permitido. Usa PNG, JPG, GIF o WEBP."}), 400

    file.stream.seek(0, os.SEEK_END)
    tamano = file.stream.tell()
    file.stream.seek(0)
    if tamano > MAX_BYTES_POR_IMAGEN:
        return jsonify({"msg": "La imagen no puede pasar de 5 MB."}), 400

    os.makedirs(UPLOAD_DIR, exist_ok=True)
    nombre_seguro    = secure_filename(file.filename)
    nombre_unico     = f"{g.tenant_id}_{datetime.now().strftime('%Y%m%d%H%M%S%f')}_{nombre_seguro}"
    file.save(os.path.join(UPLOAD_DIR, nombre_unico))

    imagen = GimnasioImagen(
        id_gimnasio=g.tenant_id,
        archivo=nombre_unico,
        orden=actuales,
    )
    db.session.add(imagen)
    db.session.commit()

    return jsonify(imagen.to_dict()), 201


@perfil_publico_bp.route("/perfil-publico/imagenes/<int:id_imagen>", methods=["DELETE"])
@jwt_required()
@require_role(ROL_PROPIETARIO, ROL_ADMINISTRADOR)
@require_tenant
def eliminar_imagen(id_imagen):
    imagen = GimnasioImagen.query.filter_by(id=id_imagen, id_gimnasio=g.tenant_id).first()
    if not imagen:
        return jsonify({"msg": "Imagen no encontrada"}), 404

    ruta = os.path.join(UPLOAD_DIR, imagen.archivo)
    try:
        if os.path.exists(ruta):
            os.remove(ruta)
    except OSError:
        pass

    db.session.delete(imagen)
    db.session.commit()
    return jsonify({"msg": "Imagen eliminada"}), 200


# ─────────────────────────────────────────────────────────────────────────────
# Testimonios
# ─────────────────────────────────────────────────────────────────────────────

@perfil_publico_bp.route("/perfil-publico/testimonios", methods=["GET"])
@jwt_required()
@require_role(*ROLES_TESTIMONIO)
@require_tenant
def listar_testimonios_propios():
    testimonios = (
        Testimonio.query
        .filter_by(id_gimnasio=g.tenant_id)
        .order_by(Testimonio.creado_en.desc())
        .all()
    )

    rol_actual        = normalizar_rol(get_jwt().get("role", ""))
    es_moderador      = rol_actual in (ROL_PROPIETARIO, ROL_ADMINISTRADOR)
    id_usuario_actual = int(get_jwt_identity())

    return jsonify([
        t.to_dict(puede_borrar=es_moderador or t.id_usuario == id_usuario_actual)
        for t in testimonios
    ]), 200


@perfil_publico_bp.route("/perfil-publico/testimonios", methods=["POST"])
@jwt_required()
@require_role(*ROLES_TESTIMONIO)
@require_tenant
def crear_testimonio():
    data = request.get_json(silent=True) or {}
    texto        = (data.get("texto") or "").strip()
    calificacion = data.get("calificacion")

    if not texto:
        return jsonify({"msg": "Falta el texto del testimonio"}), 400
    if len(texto) > 500:
        return jsonify({"msg": "El testimonio no puede pasar de 500 caracteres"}), 400
    if calificacion is not None:
        try:
            calificacion = int(calificacion)
        except (TypeError, ValueError):
            return jsonify({"msg": "La calificación debe ser un número del 1 al 5"}), 400
        if not (1 <= calificacion <= 5):
            return jsonify({"msg": "La calificación debe ser del 1 al 5"}), 400

    # autor_nombre/autor_cargo NUNCA vienen del cliente (ver docstring del
    # módulo): se derivan del usuario autenticado para que nadie pueda
    # publicar un testimonio firmado con un nombre que no es el suyo.
    id_usuario_actual = int(get_jwt_identity())
    usuario = Usuario.query.get(id_usuario_actual)
    if not usuario:
        return jsonify({"msg": "Usuario no encontrado"}), 404

    testimonio = Testimonio(
        id_gimnasio=g.tenant_id,
        id_usuario=id_usuario_actual,
        autor_nombre=usuario.nombre,
        autor_cargo=_cargo_del_usuario(usuario),
        texto=texto,
        calificacion=calificacion,
    )
    db.session.add(testimonio)
    db.session.commit()

    return jsonify(testimonio.to_dict(puede_borrar=True)), 201


@perfil_publico_bp.route("/perfil-publico/testimonios/<int:id_testimonio>", methods=["DELETE"])
@jwt_required()
@require_role(*ROLES_TESTIMONIO)
@require_tenant
def eliminar_testimonio(id_testimonio):
    testimonio = Testimonio.query.filter_by(id=id_testimonio, id_gimnasio=g.tenant_id).first()
    if not testimonio:
        return jsonify({"msg": "Testimonio no encontrado"}), 404

    # Puede borrar: quien lo escribió (retractarse) o Propietario/
    # Administrador (moderar). Cualquier otro rol, aunque pueda crear
    # testimonios, no puede borrar el de alguien más.
    rol_actual   = normalizar_rol(get_jwt().get("role", ""))
    es_moderador = rol_actual in (ROL_PROPIETARIO, ROL_ADMINISTRADOR)
    es_autor     = testimonio.id_usuario == int(get_jwt_identity())
    if not (es_moderador or es_autor):
        return jsonify({"msg": "Solo puedes borrar tu propio testimonio"}), 403

    db.session.delete(testimonio)
    db.session.commit()
    return jsonify({"msg": "Testimonio eliminado"}), 200

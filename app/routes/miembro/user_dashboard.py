from flask import Blueprint, jsonify, request, g
from flask_jwt_extended import jwt_required, get_jwt_identity
from datetime import datetime, timedelta
from bson.objectid import ObjectId

from app.mongo import get_db
from app.models.pg.usuario import Usuario
from app.models.pg.tipo_membresia import TipoMembresia
from app.utils.tenant import require_tenant
from app.utils.sync import resolver_capturado_en
from app.utils.logros import calcular_logros_miembro, resumen_recientes
from app.utils.racha import calcular_racha
from app.utils.checkin_qr import validar_token, QrTokenExpirado, QrTokenInvalido

user_dashboard_bp = Blueprint('user_dashboard', __name__)

# Registrar entrada por QR exige membresía vigente; el resto del dashboard (inicio,
# racha, asistencias de la semana) sigue disponible para quien necesita renovar.
from app.utils.membresia import proteger_con_membresia
proteger_con_membresia(user_dashboard_bp, reglas=[(r"/checkin/qr$", {"POST"})])


@user_dashboard_bp.route('/api/user/dashboard', methods=['GET'])
@jwt_required()
@require_tenant
def get_user_dashboard():
    """Endpoint principal del dashboard del miembro autenticado."""
    try:
        mdb        = get_db()
        user_pg_id = int(get_jwt_identity())
        gym_id     = g.tenant_id

        miembro = mdb.miembros.find_one({
            "id_usuario_pg":  user_pg_id,
            "id_gimnasio_pg": gym_id
        })
        if not miembro:
            return jsonify({"error": "Miembro no encontrado"}), 404

        # Datos base desde PG (fuente de verdad tras Sprint 2)
        usuario = Usuario.query.get(user_pg_id)

        user_data = {
            "id":         str(miembro["_id"]),
            "nombre":     usuario.nombre     if usuario else miembro.get("nombre", "Usuario"),
            "email":      usuario.email      if usuario else miembro.get("email", ""),
            "role":       "Miembro",
            "foto_perfil":miembro.get("foto_perfil")
        }

        workout_stats       = _get_workout_stats(mdb, miembro["_id"])
        today_workout       = _get_today_workout(mdb, miembro["_id"])
        weekly_progress     = _get_weekly_progress(mdb, miembro["_id"])
        recent_achievements = _get_recent_achievements(mdb, miembro["_id"])
        membership_info     = _get_active_membership(mdb, miembro["_id"])

        return jsonify({
            "user":          user_data,
            "workoutStats":  workout_stats,
            "todayWorkout":  today_workout,
            "weeklyProgress":weekly_progress,
            "achievements":  recent_achievements,
            "membership":    membership_info
        }), 200

    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({"error": str(e)}), 500


# ─── Registrar asistencia (check-in por QR general) ────────────────────────
#
# Reemplaza el antiguo POST /api/user/checkin (auto-registro sin ninguna
# prueba de presencia -- el miembro lo podia disparar desde cualquier lugar,
# incluso con la llamada fallando: ver historial de mobile/app/(member)/
# index.tsx antes de este cambio). Ahora el check-in solo se acepta si viene
# acompanado de un token de corta vigencia emitido por el QR que el
# recepcionista muestra en pantalla (ver utils/checkin_qr.py y
# recepcionista_routes.py::get_checkin_qr_token) -- certifica que el
# escaneo ocurrio frente a esa pantalla hace pocos segundos.

@user_dashboard_bp.route('/api/user/checkin/qr', methods=['POST'])
@jwt_required()
@require_tenant
def checkin_por_qr():
    """
    Body JSON: { "token": "<leido del QR general del recepcionista>" }
    """
    try:
        mdb        = get_db()
        user_pg_id = int(get_jwt_identity())
        gym_id     = g.tenant_id

        data  = request.json or {}
        token = (data.get("token") or "").strip()
        if not token:
            return jsonify({"error": "token requerido"}), 400

        try:
            validar_token(token, gym_id)
        except QrTokenExpirado as exc:
            return jsonify({"error": str(exc), "expirado": True}), 410
        except QrTokenInvalido as exc:
            return jsonify({"error": str(exc)}), 400

        miembro = mdb.miembros.find_one({
            "id_usuario_pg":  user_pg_id,
            "id_gimnasio_pg": gym_id
        })
        if not miembro:
            return jsonify({"error": "Miembro no encontrado"}), 404

        # Hora local del gimnasio (no UTC del servidor): evita que un check-in
        # nocturno se registre con la fecha del día siguiente.
        from app.utils.timezone import local_now_naive
        now         = local_now_naive()
        hoy_inicio  = datetime.combine(now.date(), datetime.min.time())
        hoy_fin     = hoy_inicio + timedelta(days=1)

        asistencia_hoy = mdb.asistencias.find_one({
            "id_miembro": miembro["_id"],
            "fecha":      {"$gte": hoy_inicio, "$lt": hoy_fin}
        })
        if asistencia_hoy:
            return jsonify({"message": "Ya registraste tu asistencia hoy"}), 200

        mdb.asistencias.insert_one({
            "id_miembro":  miembro["_id"],
            "id_gimnasio": gym_id,
            "fecha":       now,
            "hora_entrada":now.strftime('%H:%M:%S'),
            "origen":      "qr_miembro",
        })
        return jsonify({
            "message": "Asistencia registrada exitosamente",
            "fecha":   now.strftime('%Y-%m-%d')
        }), 201

    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({"error": str(e)}), 500


# ─── Asistencias de la semana en curso ──────────────────────────────────────
# Para que la app móvil sepa qué días (lunes-domingo) ya tienen check-in y
# habilite, en "Empezar entrenamiento", los chips de día correspondientes
# (ver start-workout.tsx): solo se puede loguear la rutina de un día si ese
# día ya tiene asistencia registrada.

_DIAS_ES = ["lunes", "martes", "miercoles", "jueves", "viernes", "sabado", "domingo"]


@user_dashboard_bp.route('/api/user/checkins/semana', methods=['GET'])
@jwt_required()
@require_tenant
def checkins_semana():
    try:
        mdb        = get_db()
        user_pg_id = int(get_jwt_identity())
        gym_id     = g.tenant_id

        miembro = mdb.miembros.find_one({
            "id_usuario_pg":  user_pg_id,
            "id_gimnasio_pg": gym_id
        })
        if not miembro:
            return jsonify({"error": "Miembro no encontrado"}), 404

        from app.utils.timezone import local_now_naive
        hoy_local = local_now_naive()
        lunes = (hoy_local - timedelta(days=hoy_local.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0)

        asistencias = list(mdb.asistencias.find({
            "id_miembro": miembro["_id"],
            "fecha":      {"$gte": lunes, "$lt": lunes + timedelta(days=7)},
        }, {"fecha": 1}))
        dias_con_asistencia = {a["fecha"].date() for a in asistencias if a.get("fecha")}

        semana = []
        for i in range(7):
            fecha_i = (lunes + timedelta(days=i)).date()
            semana.append({
                "fecha":   fecha_i.strftime("%Y-%m-%d"),
                "dia":     _DIAS_ES[i],
                "asistio": fecha_i in dias_con_asistencia,
                "futuro":  fecha_i > hoy_local.date(),
            })

        return jsonify({
            "semana": semana,
            "hoy":    hoy_local.date().strftime("%Y-%m-%d"),
        }), 200

    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({"error": str(e)}), 500


# ─── Registrar progreso físico ──────────────────────────────────────────────

@user_dashboard_bp.route('/api/user/progress', methods=['POST'])
@jwt_required()
@require_tenant
def register_progress():
    try:
        mdb        = get_db()
        user_pg_id = int(get_jwt_identity())
        gym_id     = g.tenant_id
        data       = request.json or {}

        miembro = mdb.miembros.find_one({
            "id_usuario_pg":  user_pg_id,
            "id_gimnasio_pg": gym_id
        })
        if not miembro:
            return jsonify({"error": "Miembro no encontrado"}), 404

        # SCRUM-168 / HU-30: si la app móvil encoló esta medición sin conexión,
        # `_capturado_en` trae la hora real en que el socio la registró en el
        # dispositivo — se usa esa en vez de "ahora" para que el historial
        # quede ordenado por cuándo pasó, no por cuándo se sincronizó.
        nuevo_progreso = {
            "id_miembro":    miembro["_id"],
            "peso":          float(data.get('peso', 0)),
            "cintura":       float(data['cintura'])  if data.get('cintura')  else None,
            "cadera":        float(data['cadera'])   if data.get('cadera')   else None,
            "fecha_registro":resolver_capturado_en(data)
        }

        estatura = float(miembro.get("estatura") or 0)
        if estatura > 3:  # talla en cm en algunos registros antiguos
            estatura = estatura / 100
        bmi      = data.get('bmi')
        if not bmi and estatura > 0 and nuevo_progreso["peso"]:
            bmi = round(nuevo_progreso["peso"] / (estatura ** 2), 2)
        # Campo canónico "imc" (no "bmi"): es el que leen los modelos de IA y
        # los reportes de entrenador/dueño.
        nuevo_progreso["imc"] = float(bmi) if bmi else None

        result = mdb.progreso_fisico.insert_one(nuevo_progreso)

        return jsonify({
            "message": "Progreso registrado exitosamente",
            "progreso": {
                "_id":            str(result.inserted_id),
                "id_miembro":     str(miembro["_id"]),
                "peso":           nuevo_progreso["peso"],
                "fecha_registro": nuevo_progreso["fecha_registro"].strftime('%Y-%m-%d')
            }
        }), 201

    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({"error": str(e)}), 500


# ─── Registrar entrenamiento completado (bitácora real) ─────────────────────

@user_dashboard_bp.route('/api/user/workout/complete', methods=['POST'])
@jwt_required()
@require_tenant
def complete_workout():
    """
    Registra un entrenamiento realizado por el miembro (bitácora detallada).

    Body JSON:
        nombre_rutina   str            nombre de la rutina/día (opcional)
        grupo_muscular  str            grupo trabajado (opcional)
        id_rutina       str(ObjectId)  rutina origen (opcional)
        duracion_min    int            duración en minutos (opcional)
        notas           str            notas del miembro (opcional)
        peso_corporal   number         peso del día (opcional) → actualiza métricas
        ejercicios: [
            { "nombre": "Press banca",
              "series": [ {"repeticiones": 12, "peso": 40}, ... ] }
        ]

    Efectos:
      - Guarda el entrenamiento en `entrenamientos_realizados` (con volumen total).
      - Registra la asistencia del día (si aún no hay) → cuenta y racha.
      - Si viene `peso_corporal`, crea un registro de progreso físico + snapshot
        analítico → las gráficas y predicciones se actualizan automáticamente.
    """
    try:
        mdb        = get_db()
        user_pg_id = int(get_jwt_identity())
        gym_id     = g.tenant_id
        miembro    = mdb.miembros.find_one({"id_usuario_pg": user_pg_id, "id_gimnasio_pg": gym_id})
        if not miembro:
            return jsonify({"error": "Miembro no encontrado"}), 404

        from app.utils.timezone import local_now_naive
        data = request.json or {}
        hoy_local = local_now_naive()

        # "Registrar rutina de otro día de la semana" (no solo hoy): el
        # socio puede loguear, desde la app, el día que elija con los chips
        # de start-workout.tsx -- pero solo si ya hizo check-in ese día (se
        # valida más abajo) y solo dentro de la semana en curso (lunes de
        # esta semana en adelante, sin incluir días futuros). `dia` es
        # independiente de `_capturado_en` (que es para sincronía offline,
        # ver sync.py): aquí el socio elige deliberadamente qué día de su
        # semana está completando, conectado y en el momento.
        dia_objetivo = (data.get("dia") or "").strip()
        if dia_objetivo:
            try:
                fecha_dia = datetime.strptime(dia_objetivo, "%Y-%m-%d")
            except ValueError:
                return jsonify({"error": "Formato de 'dia' inválido, usa YYYY-MM-DD"}), 400

            lunes = (hoy_local - timedelta(days=hoy_local.weekday())).replace(
                hour=0, minute=0, second=0, microsecond=0)
            fin_semana = lunes + timedelta(days=7)
            if not (lunes <= fecha_dia < fin_semana) or fecha_dia.date() > hoy_local.date():
                return jsonify({
                    "error": "Solo puedes registrar días de esta semana, sin incluir días futuros.",
                }), 400

            ahora = fecha_dia.replace(
                hour=hoy_local.hour, minute=hoy_local.minute,
                second=hoy_local.second, microsecond=hoy_local.microsecond,
            )
        else:
            # SCRUM-168 / HU-30: si la sesión se registró sin conexión y se
            # sincroniza después, `_capturado_en` trae el momento real en que
            # se entrenó — se usa para la fecha del entrenamiento y el
            # registro de peso corporal, en vez de la hora de sincronía.
            ahora = resolver_capturado_en(data, ahora=hoy_local)

        # Anti-fraude (misma motivación que el QR general de check-in):
        # un entrenamiento solo se puede registrar para un día en el que YA
        # existe asistencia (check-in por QR o recepción) -- antes este
        # mismo endpoint creaba la asistencia del día si no existía, lo que
        # permitía "entrenar" (con series inventadas) sin haber pisado el
        # gimnasio. Ahora la asistencia es un prerrequisito, no un efecto
        # colateral del entrenamiento.
        dia_ini = datetime.combine(ahora.date(), datetime.min.time())
        dia_fin = dia_ini + timedelta(days=1)
        asistencia_dia = mdb.asistencias.find_one({
            "id_miembro": miembro["_id"],
            "fecha":      {"$gte": dia_ini, "$lt": dia_fin},
        })
        if not asistencia_dia:
            return jsonify({
                "error": "No puedes registrar una rutina de un día en el que no hiciste check-in en el gimnasio.",
                "requiere_checkin": True,
            }), 409

        # Normalizar ejercicios + calcular volumen (sum reps*peso).
        # Reps y peso pueden ser multivalor (ej. "7,7,7" y "10,20,30" = drop set),
        # y el peso puede venir en kg o en libras (unidad). Todo se convierte a kg
        # para el volumen. Se guarda el valor original para mostrarlo tal cual.
        import re as _re
        LB_A_KG = 0.453592

        # "Modo de carga" (ver utils/peso.js / utils/peso.ts en web y mobile):
        # el peso de un ejercicio puede ser "total" o "por_lado" (lo que se
        # carga de CADA lado de una barra, sin contar la barra). En ese
        # segundo caso el volumen real debe calcularse sobre
        # peso_por_lado*2 + peso_de_la_barra (20kg/45lb por defecto), no
        # sobre el valor crudo que el socio tecleó -- si no, el volumen
        # guardado (y todo lo que depende de él: dashboard, logros,
        # desglose por grupo muscular) queda subestimado para estos
        # ejercicios.
        BARRA_DEFAULT_KG = 20
        BARRA_DEFAULT_LB = 45

        def _peso_barra_por_defecto(unidad):
            return BARRA_DEFAULT_LB if str(unidad).lower().startswith("lb") else BARRA_DEFAULT_KG

        def _peso_total_lista(valor, modo_carga, peso_barra, unidad):
            if valor in (None, ""):
                return valor
            if modo_carga != "por_lado":
                return valor
            try:
                barra = float(peso_barra)
            except (TypeError, ValueError):
                barra = _peso_barra_por_defecto(unidad)
            partes = []
            for tok in str(valor).split(","):
                t = tok.strip()
                if t == "":
                    partes.append(t)
                    continue
                try:
                    n = float(t)
                except ValueError:
                    partes.append(t)
                    continue
                partes.append(str(round(n * 2 + barra, 1)))
            return ",".join(partes)

        def _nums(v):
            out = []
            for part in str(v if v is not None else "").replace(";", ",").split(","):
                m = _re.search(r"[-+]?\d*\.?\d+", part)
                if m:
                    try: out.append(float(m.group()))
                    except ValueError: pass
            return out

        total_series = 0
        volumen      = 0.0
        ejercicios   = []
        for ej in (data.get("ejercicios") or []):
            unidad_ej     = (ej.get("unidad") or "kg")
            modo_carga_ej = (ej.get("modoCarga") or "total")
            peso_barra_ej = str(ej.get("pesoBarra") or "")
            series  = []
            vol_ej  = 0.0  # volumen de ESTE ejercicio (no solo el de la sesion
                           # completa) -- lo necesita el desglose por grupo
                           # muscular / mapa 2D (Fix 11, retro de Miguel
                           # 29/nov): un dia puede combinar varios grupos
                           # (p.ej. Pecho + Espalda) y antes todo el volumen
                           # de la sesion se atribuia a un unico grupo.
            for s in (ej.get("series") or []):
                rep_raw  = s.get("repeticiones")
                peso_raw = s.get("peso")
                unidad   = (s.get("unidad") or unidad_ej or "kg")
                factor   = LB_A_KG if str(unidad).lower().startswith("lb") else 1.0
                reps_l   = _nums(rep_raw)
                peso_real = _peso_total_lista(peso_raw, modo_carga_ej, peso_barra_ej, unidad)
                peso_kg  = [p * factor for p in _nums(peso_real)]
                if reps_l and peso_kg:
                    if len(reps_l) == len(peso_kg):
                        vol = sum(r * p for r, p in zip(reps_l, peso_kg))
                    else:
                        vol = sum(reps_l) * (sum(peso_kg) / len(peso_kg))
                else:
                    vol = 0.0
                series.append({
                    "repeticiones": rep_raw if (rep_raw not in (None, "")) else 0,
                    "peso":         peso_raw if (peso_raw not in (None, "")) else 0,
                    "unidad":       unidad,
                })
                total_series += 1
                volumen      += vol
                vol_ej       += vol
            if ej.get("nombre"):
                ejercicios.append({
                    "nombre":     str(ej.get("nombre")),
                    "grupo":      str(ej.get("grupo") or ""),
                    "modoCarga":  modo_carga_ej,
                    "pesoBarra":  peso_barra_ej,
                    "series":     series,
                    "volumen":    round(vol_ej, 1),
                    "completado": True,
                })

        id_rutina = None
        if data.get("id_rutina"):
            try:    id_rutina = ObjectId(data["id_rutina"])
            except: id_rutina = None

        peso_corporal = None
        if data.get("peso_corporal"):
            try:    peso_corporal = float(data["peso_corporal"])
            except: peso_corporal = None

        # ── Calorías quemadas (automático, sin que el miembro se pese) ──────────
        # Se usa el ÚLTIMO peso conocido del miembro como base. Estimación por MET:
        #   kcal = MET * peso_kg * horas. (fuerza ≈ 5; cardio/piernas ≈ 6)
        ultimo_peso = mdb.progreso_fisico.find_one(
            {"id_miembro": miembro["_id"], "peso": {"$ne": None}},
            sort=[("fecha_registro", -1)],
        )
        peso_base = float((ultimo_peso or {}).get("peso") or miembro.get("peso_inicial") or 70)
        dur_indicada = int(data["duracion_min"]) if data.get("duracion_min") else 0
        # Si no indican duración, se estima ~3.5 min por serie (entre 15 y 150 min).
        dur_efectiva = dur_indicada or max(15, min(150, round(total_series * 3.5))) or 30
        met = 6.0 if str(data.get("grupo_muscular") or "").lower() in ("cardio", "piernas") else 5.0
        calorias = round(met * peso_base * (dur_efectiva / 60.0))

        doc = {
            "id_miembro":     miembro["_id"],
            "id_gimnasio_pg": gym_id,
            "id_rutina":      id_rutina,
            "nombre_rutina":  str(data.get("nombre_rutina") or "Entrenamiento libre"),
            "grupo_muscular": str(data.get("grupo_muscular") or ""),
            "fecha":          ahora,
            "duracion_min":   dur_indicada or None,
            "duracion_estimada_min": dur_efectiva,
            "ejercicios":     ejercicios,
            "total_ejercicios": len(ejercicios),
            "total_series":   total_series,
            "volumen_total":  round(volumen, 1),
            "calorias_estimadas": calorias,
            "peso_corporal":  peso_corporal,
            "notas":          str(data.get("notas")) if data.get("notas") else None,
        }
        mdb.entrenamientos_realizados.insert_one(doc)

        # Nota: ya NO se crea aquí la asistencia del día -- es al revés,
        # arriba se exige que ya exista (ver bloque "Anti-fraude") antes de
        # llegar a este punto, así que `asistencia_dia` ya está garantizada.

        # Registrar peso del día → mueve métricas, gráficas y predicciones.
        progreso_registrado = False
        if peso_corporal and peso_corporal > 0:
            estatura = float(miembro.get("estatura") or 0)
            if estatura > 3:
                estatura = estatura / 100
            imc = round(peso_corporal / (estatura ** 2), 2) if estatura > 0 else None
            nuevo_progreso = {
                "id_miembro":     miembro["_id"],
                "peso":           peso_corporal,
                "imc":            imc,
                "fecha_registro": ahora,
                "origen":         "entrenamiento",
            }
            mdb.progreso_fisico.insert_one(nuevo_progreso)
            try:
                from app.routes.miembro.user_body_progress import _append_historial_metricas
                _append_historial_metricas(mdb, miembro, nuevo_progreso)
            except Exception as ex:
                print(f"[workout] historial_metricas no-bloqueante: {ex}")
            progreso_registrado = True

        return jsonify({
            "message":             "Entrenamiento registrado correctamente",
            "total_ejercicios":    len(ejercicios),
            "total_series":        total_series,
            "volumen_total":       round(volumen, 1),
            "calorias_estimadas":  calorias,
            "peso_registrado":     progreso_registrado,
            "fecha":               ahora.strftime('%Y-%m-%d'),
        }), 201

    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({"error": str(e)}), 500


@user_dashboard_bp.route('/api/user/workouts', methods=['GET'])
@jwt_required()
@require_tenant
def list_workouts():
    """
    Bitácora de entrenamientos del miembro (más recientes primero) + resumen.

    Query:
        page      página, 1-based (default 1)
        per_page  tamaño de página, máx. 50 (default 10)
        limit     alias de per_page, por compatibilidad con clientes anteriores

    El resumen se calcula sobre TODOS los entrenamientos, no sobre la página:
    antes se sumaba lo que venía en la respuesta, de modo que "volumen total"
    cambiaba según cuántos se hubieran traído.
    """
    try:
        mdb        = get_db()
        user_pg_id = int(get_jwt_identity())
        gym_id     = g.tenant_id
        miembro    = mdb.miembros.find_one({"id_usuario_pg": user_pg_id, "id_gimnasio_pg": gym_id})
        if not miembro:
            return jsonify({"error": "Miembro no encontrado"}), 404

        filtro   = {"id_miembro": miembro["_id"]}
        per_page = request.args.get("per_page", type=int) or request.args.get("limit", type=int) or 10
        per_page = max(1, min(50, per_page))
        page     = max(1, request.args.get("page", 1, type=int))

        total_docs = mdb.entrenamientos_realizados.count_documents(filtro)
        paginas    = max(1, -(-total_docs // per_page))   # techo de la división
        # Si piden una página que ya no existe (p. ej. tras borrar registros),
        # se devuelve la última en lugar de una lista vacía sin explicación.
        page       = min(page, paginas)

        cursor = mdb.entrenamientos_realizados.find(filtro) \
            .sort("fecha", -1) \
            .skip((page - 1) * per_page) \
            .limit(per_page)

        items = []
        for w in cursor:
            f = w.get("fecha")
            items.append({
                "id":              str(w["_id"]),
                "nombre_rutina":   w.get("nombre_rutina", ""),
                "grupo_muscular":  w.get("grupo_muscular", ""),
                "fecha":           f.strftime('%Y-%m-%d') if isinstance(f, datetime) else str(f),
                "duracion_min":    w.get("duracion_min"),
                "total_ejercicios":w.get("total_ejercicios", len(w.get("ejercicios", []))),
                "total_series":    w.get("total_series", 0),
                "volumen_total":   w.get("volumen_total", 0),
                "calorias_estimadas": w.get("calorias_estimadas", 0),
                "peso_corporal":   w.get("peso_corporal"),
                "ejercicios":      w.get("ejercicios", []),
                "notas":           w.get("notas"),
            })

        # ── Resumen sobre el histórico completo ────────────────────────────────
        ahora      = datetime.now()
        inicio_mes = datetime(ahora.year, ahora.month, 1)
        este_mes   = mdb.entrenamientos_realizados.count_documents(
            {**filtro, "fecha": {"$gte": inicio_mes}}
        )

        agregado = list(mdb.entrenamientos_realizados.aggregate([
            {"$match": filtro},
            {"$group": {
                "_id": None,
                "volumen":  {"$sum": {"$ifNull": ["$volumen_total", 0]}},
                "calorias": {"$sum": {"$ifNull": ["$calorias_estimadas", 0]}},
            }},
        ]))
        totales = agregado[0] if agregado else {}

        # ── Último peso conocido ───────────────────────────────────────────────
        # La pantalla de registro precarga con él el campo de peso corporal: el
        # miembro solo confirma o corrige, en lugar de dejarlo vacío y quedarse
        # sin registros de progreso (y por tanto sin predicción).
        ult = mdb.progreso_fisico.find_one(
            {"id_miembro": miembro["_id"], "peso": {"$ne": None}},
            sort=[("fecha_registro", -1)],
        )
        if ult:
            f_ult = ult.get("fecha_registro")
            ultimo_peso = {
                "valor":  round(float(ult["peso"]), 1),
                "fecha":  f_ult.strftime('%Y-%m-%d') if isinstance(f_ult, datetime) else None,
                "origen": ult.get("origen") or "progreso",
            }
        elif miembro.get("peso_inicial"):
            # Sin historial todavía: se ofrece el peso del perfil como punto de
            # partida, marcado como tal para no confundirlo con una medición.
            ultimo_peso = {
                "valor":  round(float(miembro["peso_inicial"]), 1),
                "fecha":  None,
                "origen": "perfil",
            }
        else:
            ultimo_peso = None

        return jsonify({
            "workouts": items,
            "ultimo_peso": ultimo_peso,
            "paginacion": {
                "page":     page,
                "per_page": per_page,
                "total":    total_docs,
                "paginas":  paginas,
            },
            "resumen": {
                "total":          total_docs,
                "este_mes":       este_mes,
                "volumen_total":  round(float(totales.get("volumen") or 0), 1),
                "calorias_total": int(totales.get("calorias") or 0),
            },
        }), 200

    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({"error": str(e)}), 500


# ─── Trabajo por grupo muscular ─────────────────────────────────────────────

# Nombres con los que puede llegar un mismo grupo desde las rutinas (propias,
# importadas o del catálogo del gimnasio). Se normalizan para que "Bíceps",
# "biceps" y "Brazo" no aparezcan como tres grupos distintos en la gráfica.
_GRUPOS_CANONICOS = {
    "pierna": "Piernas", "piernas": "Piernas", "cuadriceps": "Piernas",
    "cuadricep": "Piernas", "femoral": "Piernas", "gluteo": "Piernas",
    "gluteos": "Piernas", "pantorrilla": "Piernas", "pantorrillas": "Piernas",
    # "Isquiotibiales" (hamstrings) faltaba aquí -- quedaba en "General" y
    # nunca iluminaba la región Piernas del mapa muscular 2D ni sumaba a su
    # logro por volumen, aunque es una opcion real del catalogo de grupos
    # musculares (Fix 6, retro de Miguel 28/nov).
    "isquiotibial": "Piernas", "isquiotibiales": "Piernas",
    "pecho": "Pecho", "pectoral": "Pecho", "pectorales": "Pecho",
    "espalda": "Espalda", "dorsal": "Espalda", "dorsales": "Espalda",
    "hombro": "Hombros", "hombros": "Hombros", "deltoides": "Hombros",
    "biceps": "Brazos", "bicep": "Brazos", "triceps": "Brazos",
    "tricep": "Brazos", "brazo": "Brazos", "brazos": "Brazos",
    "antebrazo": "Brazos", "antebrazos": "Brazos",
    "abdomen": "Core", "abdominales": "Core", "core": "Core",
    "oblicuos": "Core", "lumbar": "Core",
    "cardio": "Cardio",
}


def _canon_grupo(texto):
    """Grupo muscular normalizado; 'General' si no se reconoce."""
    import unicodedata
    t = (texto or "").strip().lower()
    if not t:
        return "General"
    t = "".join(c for c in unicodedata.normalize("NFD", t)
                if unicodedata.category(c) != "Mn")
    if t in _GRUPOS_CANONICOS:
        return _GRUPOS_CANONICOS[t]
    # Coincidencia parcial: "Día 1 · Piernas y glúteos" → Piernas.
    for clave, canon in _GRUPOS_CANONICOS.items():
        if clave in t:
            return canon
    return "General"


@user_dashboard_bp.route('/api/user/workouts/muscle-groups', methods=['GET'])
@jwt_required()
@require_tenant
def workouts_por_grupo():
    """
    Trabajo acumulado por grupo muscular, derivado de la bitácora.

    Es la métrica que SÍ se puede deducir de un entrenamiento registrado:
    cuántas sesiones, series y kilos de volumen ha movido el miembro en cada
    grupo. Las circunferencias corporales no se derivan de aquí —entrenar
    pierna no dice cuánto mide el muslo— y siguen midiéndose a mano.

    Query: dias (ventana en días; 0 = todo el histórico, default 90).
    """
    try:
        mdb        = get_db()
        user_pg_id = int(get_jwt_identity())
        gym_id     = g.tenant_id
        miembro    = mdb.miembros.find_one({"id_usuario_pg": user_pg_id, "id_gimnasio_pg": gym_id})
        if not miembro:
            return jsonify({"error": "Miembro no encontrado"}), 404

        dias   = request.args.get("dias", 90, type=int)
        filtro = {"id_miembro": miembro["_id"]}
        desde  = None
        if dias and dias > 0:
            desde = datetime.now() - timedelta(days=dias)
            filtro["fecha"] = {"$gte": desde}

        def _acc(grupo):
            return acumulado.setdefault(grupo, {
                "grupo": grupo, "sesiones": 0, "series": 0,
                "volumen": 0.0, "ultima_fecha": None,
            })

        acumulado = {}
        for w in mdb.entrenamientos_realizados.find(filtro).sort("fecha", -1):
            f   = w.get("fecha")
            iso = f.strftime('%Y-%m-%d') if isinstance(f, datetime) else None

            # Desglose por ejercicio (Fix 11, retro de Miguel 29/nov): un día
            # de rutina puede combinar varios grupos musculares distintos
            # (p.ej. Pecho + Espalda en el mismo día, ver "Agregar grupo
            # muscular al día" en el creador) y antes TODO el volumen de la
            # sesión se atribuía a un único grupo (el del día completo), así
            # que el mapa 2D solo iluminaba uno de los dos aunque se hubiera
            # entrenado ambos. Ahora, si el registro trae volumen calculado
            # por ejercicio (ver complete_workout), cada ejercicio aporta su
            # propio volumen a SU propio grupo. Los registros viejos (antes
            # de este fix, sin "volumen" por ejercicio) siguen el camino de
            # respaldo: todo el volumen de la sesión a un solo grupo
            # canónico, igual que antes.
            ejercicios_w   = w.get("ejercicios") or []
            tiene_desglose = any(ej.get("volumen") is not None for ej in ejercicios_w)

            if tiene_desglose:
                grupos_sesion = set()
                for ej in ejercicios_w:
                    crudo = ej.get("grupo") or w.get("grupo_muscular") or w.get("nombre_rutina") or ""
                    grupo = _canon_grupo(crudo)
                    g_acc = _acc(grupo)
                    g_acc["series"]   += len(ej.get("series") or [])
                    g_acc["volumen"]  += float(ej.get("volumen") or 0)
                    if iso and (not g_acc["ultima_fecha"] or iso > g_acc["ultima_fecha"]):
                        g_acc["ultima_fecha"] = iso
                    grupos_sesion.add(grupo)
                # Una sesión que tocó 2 grupos cuenta como 1 sesión para
                # CADA grupo que de verdad trabajó, no 1 sesión repartida.
                for grupo in grupos_sesion:
                    _acc(grupo)["sesiones"] += 1
            else:
                crudo = w.get("grupo_muscular") or w.get("nombre_rutina") or ""
                grupo = _canon_grupo(crudo)
                g_acc = _acc(grupo)
                g_acc["sesiones"] += 1
                g_acc["series"]   += int(w.get("total_series") or 0)
                g_acc["volumen"]  += float(w.get("volumen_total") or 0)
                if iso and (not g_acc["ultima_fecha"] or iso > g_acc["ultima_fecha"]):
                    g_acc["ultima_fecha"] = iso

        grupos = sorted(acumulado.values(), key=lambda x: -x["volumen"])
        for gr in grupos:
            gr["volumen"] = round(gr["volumen"], 1)

        vol_total = sum(gr["volumen"] for gr in grupos)
        for gr in grupos:
            gr["porcentaje"] = round(gr["volumen"] / vol_total * 100, 1) if vol_total else 0.0

        con_trabajo = [gr for gr in grupos if gr["volumen"] > 0 or gr["series"] > 0]

        return jsonify({
            "grupos": grupos,
            "resumen": {
                "dias":            dias,
                "desde":           desde.strftime('%Y-%m-%d') if desde else None,
                "sesiones":        sum(gr["sesiones"] for gr in grupos),
                "series":          sum(gr["series"] for gr in grupos),
                "volumen_total":   round(vol_total, 1),
                # Solo se comparan grupos con trabajo real: un "Entrenamiento
                # libre" sin series entra en la lista como General con cero
                # volumen y saldría siempre como el menos trabajado, que no
                # dice nada útil.
                "grupo_mas_trabajado": con_trabajo[0]["grupo"] if con_trabajo else None,
                "grupo_menos_trabajado": con_trabajo[-1]["grupo"] if len(con_trabajo) > 1 else None,
            },
        }), 200

    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({"error": str(e)}), 500


# ─── Helpers ───────────────────────────────────────────────────────────────

def _get_workout_stats(mdb, id_miembro):
    try:
        now              = datetime.now()
        start_of_month   = datetime(now.year, now.month, 1)
        start_of_next    = datetime(now.year + 1, 1, 1) if now.month == 12 \
                           else datetime(now.year, now.month + 1, 1)

        asistencias_mes = mdb.asistencias.count_documents({
            "id_miembro": id_miembro,
            "fecha":      {"$gte": start_of_month, "$lt": start_of_next}
        })
        racha            = calcular_racha(mdb, id_miembro)

        progreso = list(mdb.progreso_fisico.find(
            {"id_miembro": id_miembro}
        ).sort("fecha_registro", -1).limit(1))
        if progreso and progreso[0].get("peso"):
            peso_actual = float(progreso[0]["peso"])
        else:
            m = mdb.miembros.find_one({"_id": id_miembro})
            peso_actual = float(m.get("peso_inicial", 0) or 0) if m else 0

        primera = list(mdb.asistencias.find(
            {"id_miembro": id_miembro}
        ).sort("fecha", 1).limit(1))
        semana_actual = 1
        if primera:
            f = primera[0].get("fecha")
            if isinstance(f, str):   f = datetime.strptime(f[:10], "%Y-%m-%d").date()
            elif isinstance(f, datetime): f = f.date()
            semana_actual = ((now.date() - f).days // 7) + 1

        return {
            "currentWeek":    semana_actual,
            "totalWorkouts":  asistencias_mes,
            "caloriesBurned": asistencias_mes * 300,
            "streakDays":     racha,
            "currentWeight":  peso_actual
        }
    except Exception as e:
        print(f"Error _get_workout_stats: {e}")
        return {"currentWeek": 0, "totalWorkouts": 0,
                "caloriesBurned": 0, "streakDays": 0, "currentWeight": 0}


def _get_today_workout(mdb, id_miembro):
    """Obtiene la rutina real del miembro para el día de hoy."""
    DIAS_ES = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]
    dia_hoy = DIAS_ES[datetime.now().weekday()]
    try:
        # Buscar la rutina activa del miembro
        rutina = mdb.rutinas.find_one({
            "id_miembro": id_miembro,
            "activa": True
        })
        if not rutina:
            # Fallback: buscar cualquier rutina del miembro
            rutina = mdb.rutinas.find_one(
                {"id_miembro": id_miembro},
                sort=[("_id", -1)]
            )
        if not rutina:
            return {"type": "Sin rutina asignada", "exercises": []}

        # Buscar el día correspondiente a hoy
        dia_doc = mdb.rutina_dias.find_one({
            "id_rutina": rutina["_id"],
            "dia_semana": dia_hoy
        })
        if not dia_doc:
            return {"type": "Descanso", "exercises": []}

        grupo = dia_doc.get("grupo_muscular", "")
        if grupo == "descanso":
            return {"type": "Descanso", "exercises": []}

        ejercicios = list(mdb.rutina_ejercicios.find(
            {"id_rutina_dia": dia_doc["_id"]}
        ).sort("orden", 1))

        exs = [
            {
                "name":      ej.get("nombre_ejercicio", ""),
                "sets":      f"{ej.get('series', '3')}x{ej.get('repeticiones', '12')}",
                "completed": False
            }
            for ej in ejercicios
            if ej.get("nombre_ejercicio")
        ]

        # Nombre legible del grupo muscular
        GRUPO_LABELS = {
            "pecho": "Pecho", "espalda": "Espalda", "hombros": "Hombros",
            "biceps": "Bíceps", "triceps": "Tríceps", "piernas": "Piernas",
            "gluteos": "Glúteos", "abdomen": "Abdomen / Core",
            "cardio": "Cardio", "descanso": "Descanso",
        }
        tipo = GRUPO_LABELS.get(grupo, grupo.capitalize())
        return {"type": tipo, "exercises": exs}

    except Exception as e:
        print(f"Error _get_today_workout: {e}")
        return {"type": "Descanso", "exercises": []}


def _get_weekly_progress(mdb, id_miembro):
    try:
        now           = datetime.now()
        inicio_semana = datetime.combine(
            now.date() - timedelta(days=now.weekday()), datetime.min.time()
        )
        return [
            100 if mdb.asistencias.count_documents({
                "id_miembro": id_miembro,
                "fecha":      {"$gte": inicio_semana + timedelta(days=i),
                               "$lt":  inicio_semana + timedelta(days=i + 1)}
            }) > 0 else 0
            for i in range(7)
        ]
    except Exception as e:
        print(f"Error _get_weekly_progress: {e}")
        return [0] * 7


def _get_recent_achievements(mdb, id_miembro):
    """
    Logros recientes para el widget del home (HU-26 / SCRUM-206).

    Antes recalculaba aquí mismo, en cada carga del dashboard, una versión
    ad-hoc y NO persistida de "racha"/"asistencias del mes" -- sin catálogo
    de niveles, sin fecha de obtención guardada, sin "rutinas completadas"
    ni "superación de carga previa" (pedidos explícitos de HU-26), y con
    colores en formato CSS ("var(--accent)") que el cliente móvil no puede
    interpretar (React Native no entiende var(), así que el ícono de racha
    salía sin color ahí). Se delega al motor real de logros
    (app/utils/logros.py), que persiste cada medalla con su fecha en
    `logros_miembro` y cubre las 5 categorías del alcance de HU-26; este
    widget solo toma los 3 conseguidos más recientes en el mismo shape de
    siempre para no tener que tocar la pantalla del home.
    """
    try:
        logros = calcular_logros_miembro(mdb, id_miembro)
        return resumen_recientes(logros, limite=3)
    except Exception as e:
        print(f"Error _get_recent_achievements: {e}")
        return []


def _get_active_membership(mdb, id_miembro):
    try:
        membresia_activa = mdb.miembro_membresia.find_one({
            "id_miembro": id_miembro,
            "estado":     "Activa"
        })
        if not membresia_activa: return None

        # Dual lookup: id_membresia puede ser int (PG) u ObjectId (legado Mongo)
        id_mem     = membresia_activa.get("id_membresia")
        nombre_plan = "N/A"
        if isinstance(id_mem, int):
            tm = TipoMembresia.query.get(id_mem)
            if tm: nombre_plan = tm.nombre
        elif id_mem:
            plan_doc = mdb.membresias.find_one({"_id": id_mem})
            if plan_doc: nombre_plan = plan_doc.get("nombre", "N/A")

        fecha_fin = membresia_activa.get("fecha_fin")
        if isinstance(fecha_fin, str):
            fecha_fin = datetime.strptime(fecha_fin[:10], "%Y-%m-%d").date()
        elif isinstance(fecha_fin, datetime):
            fecha_fin = fecha_fin.date()

        dias_restantes = (fecha_fin - datetime.now().date()).days
        return {
            "plan":           nombre_plan,
            "fecha_fin":      fecha_fin.strftime('%Y-%m-%d'),
            "dias_restantes": dias_restantes,
            "estado":         "activa" if dias_restantes > 0 else "por_vencer"
        }
    except Exception as e:
        print(f"Error _get_active_membership: {e}")
        return None

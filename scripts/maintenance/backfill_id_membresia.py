"""
Backfill: agrega "id_membresia" a documentos historicos de `pagos` que no
lo tienen.

Contexto (dic/2026): el feature de filtro por tipo de membresia / detalle de
pago / reenvio de recibo (owner_gym/pagos.py) agrego "id_membresia" como
campo persistido en Pago, pero solo en los inserts nuevos (registrar_pago,
activar_renovacion, pagos_online.py). Los pagos ya existentes -- incluidos
los de datos de demo (seed_demo_gym.py, que tambien se corrigio para
escribir el campo desde ahora, ver commit hermano) -- se quedaron sin el
campo, asi que el filtro por membresia no los encuentra y el detalle de
pago no puede mostrar el tipo de membresia ni la vigencia para ellos.

Estrategia de inferencia: "concepto" (texto libre) siempre fue construido
con un prefijo fijo + el nombre de la membresia en ese momento, segun el
camino que creo el pago. Se intenta, en orden del prefijo mas especifico al
mas generico (para no recortar de mas con un prefijo que es sub-cadena de
otro mas largo):

  1. "Inscripcion y primer pago — {nombre}"   (registrar_pago, tipo_pago=inscripcion)
  2. "Renovacion de membresia — {nombre}"      (registrar_pago, default)
  3. "Visita — {nombre}"                       (registrar_pago, tipo_pago=visita)
  4. "Renovacion {nombre}"                        (activar_renovacion / pagos_online.py)
  5. "Membresia {nombre}"                         (seed_demo_gym.py, datos de demo)

Tras quitar el prefijo que coincida, el resto se busca por nombre EXACTO
(recortado) contra TipoMembresia del mismo gimnasio del pago (el propio
documento ya trae "id_gimnasio"). Solo se aplica si hay exactamente una
coincidencia -- cero o varias coincidencias se reportan para revision
manual, nunca se adivina.

Uso:
  python backfill_id_membresia.py            # dry-run: solo reporta, no escribe
  python backfill_id_membresia.py --apply    # aplica los cambios

Variables de entorno esperadas (las mismas que usa la app -- correr este
script DENTRO del contenedor/entorno de la API para heredarlas):
  MONGO_URI, MONGO_DB, DATABASE_URL (o las que arme la app de Flask/PG)
"""
import argparse

from pymongo import UpdateOne

from app import create_app
from app.mongo import get_db
from app.models.pg.tipo_membresia import TipoMembresia

# Orden importa: el mas largo/especifico primero, para que un prefijo corto
# (p.ej. "Renovacion ") no se coma por error el principio de uno mas largo
# que lo contiene (p.ej. "Renovacion de membresia — ").
PREFIJOS = [
    "Inscripción y primer pago — ",
    "Renovación de membresía — ",
    "Visita — ",
    "Renovación ",
    "Membresia ",
]


def nombre_desde_concepto(concepto):
    """Quita el prefijo conocido mas largo que calce; None si ninguno calza."""
    if not concepto:
        return None
    for prefijo in PREFIJOS:
        if concepto.startswith(prefijo):
            nombre = concepto[len(prefijo):].strip()
            return nombre or None
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply", action="store_true",
        help="Escribe los cambios. Sin esta bandera es dry-run (solo reporta).",
    )
    parser.add_argument(
        "--batch-size", type=int, default=500,
        help="Tamano de lote para bulk_write al aplicar (default 500).",
    )
    args = parser.parse_args()

    app = create_app()
    with app.app_context():
        db = get_db()

        # Cache simple de (id_gimnasio, nombre) -> lista de ids de
        # TipoMembresia que calzan, para no repetir la consulta a PG por
        # cada pago con el mismo nombre dentro del mismo gimnasio.
        cache_tm = {}

        def tipos_membresia_que_calzan(id_gimnasio, nombre):
            clave = (id_gimnasio, nombre)
            if clave not in cache_tm:
                filas = TipoMembresia.query.filter_by(
                    id_gimnasio=id_gimnasio, nombre=nombre,
                ).all()
                cache_tm[clave] = [f.id for f in filas]
            return cache_tm[clave]

        cursor = db.pagos.find(
            {"id_membresia": {"$exists": False}},
            {"concepto": 1, "id_gimnasio": 1},
        )

        total = 0
        resueltos = 0
        sin_prefijo = []
        sin_coincidencia = []
        coincidencia_ambigua = []
        operaciones = []

        for doc in cursor:
            total += 1
            id_gym = doc.get("id_gimnasio")
            nombre = nombre_desde_concepto(doc.get("concepto"))

            if not id_gym or not nombre:
                sin_prefijo.append(doc["_id"])
                continue

            candidatos = tipos_membresia_que_calzan(id_gym, nombre)

            if len(candidatos) == 1:
                resueltos += 1
                operaciones.append(
                    UpdateOne({"_id": doc["_id"]}, {"$set": {"id_membresia": candidatos[0]}})
                )
            elif len(candidatos) == 0:
                sin_coincidencia.append((doc["_id"], id_gym, nombre))
            else:
                coincidencia_ambigua.append((doc["_id"], id_gym, nombre, candidatos))

        print(f"Documentos sin id_membresia encontrados: {total}")
        print(f"  -> resueltos por concepto (prefijo + nombre exacto): {resueltos}")
        print(f"  -> SIN PREFIJO reconocible o sin id_gimnasio:        {len(sin_prefijo)}")
        print(f"  -> SIN COINCIDENCIA en TipoMembresia del gimnasio:   {len(sin_coincidencia)}")
        print(f"  -> COINCIDENCIA AMBIGUA (>1 TipoMembresia):          {len(coincidencia_ambigua)}")

        if sin_prefijo:
            print("     _id de ejemplo (sin prefijo):", [str(i) for i in sin_prefijo[:10]])
        if sin_coincidencia:
            print("     ejemplo (sin coincidencia):", sin_coincidencia[:10])
        if coincidencia_ambigua:
            print("     ejemplo (ambiguo):", coincidencia_ambigua[:10])

        if not args.apply:
            print("\n[DRY-RUN] No se escribio nada. Vuelve a correr con --apply para aplicar.")
            return

        aplicados = 0
        for i in range(0, len(operaciones), args.batch_size):
            lote = operaciones[i : i + args.batch_size]
            if lote:
                res = db.pagos.bulk_write(lote, ordered=False)
                aplicados += res.modified_count

        print(f"\n[APLICADO] {aplicados} documentos actualizados con id_membresia.")


if __name__ == "__main__":
    main()

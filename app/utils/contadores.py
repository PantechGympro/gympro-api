"""Contadores atomicos por gimnasio (p.ej. numero de socio).

Por que existe
--------------
`numero_socio` usaba hasta ahora `id_usuario_pg` -- el PK autoincremental de
la tabla `usuarios` de Postgres, COMPARTIDO por todos los roles de TODOS los
gimnasios (propietarios, administradores, entrenadores, recepcionistas y
socios comparten la misma secuencia). Por eso el primer socio de un
gimnasio nuevo podia salir con numero 209 o 501: no es un bug de ese socio,
es que esa secuencia nunca fue pensada como "numero de socio".

Este modulo da un numero de socio NUEVO, propio de cada gimnasio (1, 2,
3...), independiente de id_usuario_pg -- que se sigue usando tal cual para
login/roles/bitacora, sin tocarlo.
"""
from pymongo import ReturnDocument


def siguiente_numero_socio(mdb, id_gimnasio):
    """
    Devuelve el siguiente numero de socio para `id_gimnasio` (1, 2, 3...).

    Atomico a nivel de BD via $inc + upsert en un documento propio por
    gimnasio (coleccion `contadores`) -- dos altas simultaneas del mismo
    gimnasio nunca pueden terminar con el mismo numero, sin necesidad de
    ningun lock explicito en el codigo de la ruta.
    """
    doc = mdb.contadores.find_one_and_update(
        {"_id": f"numero_socio:{id_gimnasio}"},
        {"$inc": {"ultimo_numero_socio": 1}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return doc["ultimo_numero_socio"]

"""Contrato de datos (dic/2026, tras la mitigación de fechas-string en
Santa Ana): fecha_inicio/fecha_fin de miembro_membresia y fecha_pago de
pagos SIEMPRE deben quedar como datetime real en Mongo, nunca como texto
plano. 218/220 documentos de Santa Ana se corrompieron así porque
registrar_pago()/editar_pago() guardaban `.strftime('%Y-%m-%d')` antes de
insertar -- este test revienta en CI si alguien vuelve a hacerlo, en vez
de descubrirse meses después en producción."""
from datetime import datetime, timedelta, timezone

import pytest

pytestmark = pytest.mark.integration


def _assert_es_datetime(doc, *campos):
    for campo in campos:
        valor = doc.get(campo)
        if valor is not None:
            assert isinstance(valor, datetime), (
                f"{campo}={valor!r} quedó como {type(valor).__name__}, no datetime -- "
                f"¿algún caller está guardando con .strftime()/.isoformat() antes del insert/update?"
            )


@pytest.fixture()
def esc(fab, mdb, app):
    gym = fab.gimnasio("Gym Contrato")
    # fecha_apertura explicita y lejana: si se deja en None, el fallback de
    # _fecha_apertura_gimnasio() es gym.created_at (el instante en que este
    # fixture corre), y CUALQUIER backdate de prueba ("ayer") quedaria antes
    # de la apertura -- el Fix 4 del dueño (no fechar pagos antes de que la
    # sucursal abriera) rechazaria la prueba misma, no el bug que se quiere
    # probar aqui.
    from app.extensions import db
    from app.models.pg.gimnasio import Gimnasio
    from datetime import date
    with app.app_context():
        Gimnasio.query.filter_by(id=gym).update({"fecha_apertura": date(2020, 1, 1)})
        db.session.commit()
    _, h = fab.personal("Recepcionista", gym)
    miembro, *_ = fab.miembro(gym, con_cuenta=False)
    tm = fab.tipo_membresia(gym)
    return {"gym": gym, "h": h, "miembro": miembro, "tm": tm}


def test_registrar_pago_guarda_fechas_reales_en_miembro_membresia(client, mdb, esc):
    r = client.post("/api/pagos", json={
        "id_miembro": str(esc["miembro"]), "id_membresia": esc["tm"],
        "metodo_pago": "Efectivo", "tipo_pago": "inscripcion", "costo_inscripcion": 100,
    }, headers=esc["h"])
    assert r.status_code == 201, r.get_json()

    mm = mdb.miembro_membresia.find_one({"id_miembro": esc["miembro"]})
    assert mm is not None
    _assert_es_datetime(mm, "fecha_inicio", "fecha_fin")

    pago = mdb.pagos.find_one({"id_miembro": esc["miembro"]})
    assert pago is not None
    _assert_es_datetime(pago, "fecha_pago")


def test_editar_fecha_de_pago_no_corrompe_la_membresia_vigente(client, mdb, fab, esc):
    # Alta real (deja miembro_membresia + pago con fechas ya correctas).
    r = client.post("/api/pagos", json={
        "id_miembro": str(esc["miembro"]), "id_membresia": esc["tm"],
        "metodo_pago": "Efectivo", "tipo_pago": "inscripcion", "costo_inscripcion": 100,
    }, headers=esc["h"])
    assert r.status_code == 201, r.get_json()
    # registrar_pago() no devuelve el _id del pago en la respuesta (Pago.to_dict()
    # no lo incluye) -- se busca directo en Mongo, como ya hace el resto del test.
    pago_id = mdb.pagos.find_one({"id_miembro": esc["miembro"]})["_id"]

    # Corrige la fecha del pago (como haría recepción al notar un error de captura).
    ayer = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
    r2 = client.put(f"/api/pagos/{pago_id}", json={"fecha_pago": ayer}, headers=esc["h"])
    assert r2.status_code == 200, r2.get_json()

    mm = mdb.miembro_membresia.find_one({"id_miembro": esc["miembro"]})
    _assert_es_datetime(mm, "fecha_inicio", "fecha_fin")

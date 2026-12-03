"""El alta de un miembro devuelve su número de socio: una secuencia propia
de CADA gimnasio (1, 2, 3...), independiente de id_usuario_pg (el PK de
Postgres, compartido por todos los roles de todos los gimnasios -- ver
app/utils/contadores.py). Antes numero_socio era literalmente
id_usuario_pg, por eso el primer socio de un gimnasio nuevo podía salir
con un número de cientos (209, 501...)."""
import pytest

from app.extensions import db
from app.models.pg.plan_suscripcion import PlanSuscripcion
from app.models.pg.usuario import Usuario

pytestmark = pytest.mark.integration


@pytest.fixture()
def plan_amplio(app, fab):
    """Las bases de prueba arrancan sin planes ni el rol 'Miembro': un plan
    sin topes y el rol, que el alta busca por nombre."""
    with app.app_context():
        fab._rol("Miembro")
        db.session.add(PlanSuscripcion(nombre="basico", precio_mensual_mxn=54900, limites={}))
        db.session.commit()


@pytest.mark.parametrize("rol", ["Propietario", "Recepcionista"])
def test_alta_devuelve_numero_socio_propio_del_gimnasio(client, fab, app, mdb, plan_amplio, monkeypatch, rol):
    # Sin SMTP real: el correo de bienvenida no es lo que se prueba.
    monkeypatch.setattr("app.routes.owner_gym.miembros.enviar_credenciales_acceso", lambda *a, **k: True)
    gym = fab.gimnasio("Sede")
    _, h = fab.personal(rol, gym)

    r = client.post("/api/miembros", json={"nombre": "Ana Nueva", "email": "ana.nueva@prueba.test"}, headers=h)
    assert r.status_code == 201, r.get_json()
    d = r.get_json()

    with app.app_context():
        uid = Usuario.query.filter_by(email="ana.nueva@prueba.test").one().id
    # id_usuario_pg sigue siendo el id real de login en Postgres (no se toca).
    assert d["id_usuario_pg"] == uid
    # numero_socio es el primero de ESTE gimnasio: 1, sin importar cuántas
    # cuentas (de cualquier rol, de cualquier gimnasio) existan ya en el
    # sistema -- ya no depende de id_usuario_pg.
    assert d["numero_socio"] == 1
    # Es el mismo número que queda guardado en la ficha del miembro (el que ve la UI).
    assert mdb.miembros.find_one({"email": "ana.nueva@prueba.test"})["numero_socio"] == 1


def test_numero_socio_es_secuencial_y_aislado_por_gimnasio(client, fab, app, mdb, plan_amplio, monkeypatch):
    monkeypatch.setattr("app.routes.owner_gym.miembros.enviar_credenciales_acceso", lambda *a, **k: True)
    gym_a = fab.gimnasio("Sede A")
    gym_b = fab.gimnasio("Sede B")
    _, h_a = fab.personal("Propietario", gym_a)
    _, h_b = fab.personal("Propietario", gym_b)

    r1 = client.post("/api/miembros", json={"nombre": "Ana", "email": "ana@prueba.test"}, headers=h_a)
    r2 = client.post("/api/miembros", json={"nombre": "Beto", "email": "beto@prueba.test"}, headers=h_a)
    r3 = client.post("/api/miembros", json={"nombre": "Caro", "email": "caro@prueba.test"}, headers=h_b)

    # Secuencial dentro del mismo gimnasio (A): 1, 2...
    assert r1.get_json()["numero_socio"] == 1
    assert r2.get_json()["numero_socio"] == 2
    # El gimnasio B tiene su PROPIO contador: no hereda ni continúa el de A.
    assert r3.get_json()["numero_socio"] == 1

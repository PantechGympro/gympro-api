"""Backups automaticos programables (dic/2026): la pantalla "Programar
backups" del superadmin guardaba cron/tipo_default/full_dia/retener_dias en
Mongo, pero nada los leia para disparar nada -- el propio docstring del
endpoint lo admitia ("el scheduler se configura externamente"). Este archivo
prueba tick_backups_automaticos() (app/backups/service.py), el job que ahora
SI lee esa configuracion cada hora y decide si le toca correr."""
import pytest

from app.backups import service as backups_service

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _reset_backup_state():
    """backup_state es un dict a nivel de modulo (compartido entre pruebas) --
    se asegura que cada prueba arranque y termine con is_running=False."""
    backups_service.backup_state["is_running"] = False
    yield
    backups_service.backup_state["is_running"] = False


@pytest.fixture(autouse=True)
def _historial_aislado(tmp_path, monkeypatch):
    """load_history()/save_history() leen/escriben HISTORY_FILE -- un archivo
    REAL en disco, no una coleccion de Mongo que `limpiar_bases` ya limpia
    solo. Sin aislar esto, una prueba que escribe un "completado" de HOY
    contamina el archivo real del entorno y hace que OTRA prueba (o la
    siguiente corrida de la suite completa) encuentre "ya corrio hoy" sin
    haberlo disparado ella misma -- justo lo que paso la primera vez que se
    corrio este archivo junto con el resto de la suite."""
    monkeypatch.setattr(backups_service, "HISTORY_FILE", str(tmp_path / "backup_history.json"))
    monkeypatch.setattr(backups_service, "BACKUP_DIR", str(tmp_path))


def _set_ahora(monkeypatch, dt):
    monkeypatch.setattr(backups_service, "local_now_naive", lambda: dt)


def test_get_schedule_config_default_sin_guardar_nada(mdb):
    cfg = backups_service.get_schedule_config()
    assert cfg == {
        "enabled": True, "cron": "0 3 * * *",
        "tipo_default": "incremental", "full_dia": "sunday", "retener_dias": 30,
    }


def test_tick_omite_si_ya_hay_un_backup_en_curso(mdb, monkeypatch):
    backups_service.backup_state["is_running"] = True
    llamado = []
    monkeypatch.setattr(backups_service, "run_backup", lambda *a, **k: llamado.append(a))
    r = backups_service.tick_backups_automaticos(app=None)
    assert "omitido" in r
    assert llamado == []


def test_tick_omite_si_programacion_deshabilitada(mdb, monkeypatch):
    backups_service.save_schedule_config({**backups_service.get_schedule_config(), "enabled": False})
    llamado = []
    monkeypatch.setattr(backups_service, "run_backup", lambda *a, **k: llamado.append(a))
    r = backups_service.tick_backups_automaticos(app=None)
    assert "omitido" in r
    assert llamado == []


def test_tick_omite_si_no_es_la_hora_configurada(mdb, monkeypatch):
    from datetime import datetime
    backups_service.save_schedule_config({**backups_service.get_schedule_config(), "cron": "0 3 * * *"})
    _set_ahora(monkeypatch, datetime(2026, 12, 2, 7, 0))  # 7am, config dice 3am
    llamado = []
    monkeypatch.setattr(backups_service, "run_backup", lambda *a, **k: llamado.append(a))
    r = backups_service.tick_backups_automaticos(app=None)
    assert "omitido" in r
    assert llamado == []


def test_tick_dispara_incremental_en_dia_normal(mdb, monkeypatch):
    from datetime import datetime
    backups_service.save_schedule_config({
        "enabled": True, "cron": "0 3 * * *",
        "tipo_default": "incremental", "full_dia": "sunday", "retener_dias": 30,
    })
    # 2026-12-02 es miercoles -- no coincide con full_dia="sunday".
    _set_ahora(monkeypatch, datetime(2026, 12, 2, 3, 0))
    llamado = []
    monkeypatch.setattr(backups_service, "run_backup", lambda job_id, tipo, app: llamado.append(tipo))
    r = backups_service.tick_backups_automaticos(app=None)
    assert r.get("disparado") is True
    assert llamado == ["incremental"]


def test_tick_dispara_full_el_dia_configurado(mdb, monkeypatch):
    from datetime import datetime
    backups_service.save_schedule_config({
        "enabled": True, "cron": "0 3 * * *",
        "tipo_default": "incremental", "full_dia": "sunday", "retener_dias": 30,
    })
    # 2026-11-29 es domingo.
    _set_ahora(monkeypatch, datetime(2026, 11, 29, 3, 0))
    llamado = []
    monkeypatch.setattr(backups_service, "run_backup", lambda job_id, tipo, app: llamado.append(tipo))
    r = backups_service.tick_backups_automaticos(app=None)
    assert r.get("disparado") is True
    assert llamado == ["full"]


def test_tick_no_dispara_dos_veces_el_mismo_dia(mdb, monkeypatch):
    from datetime import datetime
    backups_service.save_schedule_config({**backups_service.get_schedule_config(), "cron": "0 3 * * *"})
    _set_ahora(monkeypatch, datetime(2026, 12, 2, 3, 0))
    llamado = []
    monkeypatch.setattr(backups_service, "run_backup", lambda job_id, tipo, app: llamado.append(tipo))

    r1 = backups_service.tick_backups_automaticos(app=None)
    assert r1.get("disparado") is True
    # Simula que run_backup() de verdad hubiera guardado el historial
    # (el stub de arriba no lo hace -- aqui se deja la huella a mano).
    backups_service.save_history({"date": "2026-12-02T03:00:00", "type": "incremental", "status": "completado"})

    r2 = backups_service.tick_backups_automaticos(app=None)
    assert "omitido" in r2
    assert llamado == ["incremental"]  # solo la primera llamada


def test_cleanup_old_backups_respeta_retener_dias(mdb, monkeypatch):
    """retener_dias=7: se conserva lo de los ultimos 7 dias, se purga el resto
    -- antes cleanup_old_backups() ignoraba este campo por completo."""
    hist = [
        {"date": "2026-12-01T03:00:00", "type": "incremental", "status": "completado", "files": {}},
        {"date": "2026-11-20T03:00:00", "type": "incremental", "status": "completado", "files": {}},
        {"date": "2026-10-01T03:00:00", "type": "full", "status": "completado", "files": {}},
    ]
    import json
    with open(backups_service.HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(hist, f)

    from datetime import datetime
    monkeypatch.setattr(backups_service, "local_now_naive", lambda: datetime(2026, 12, 2, 0, 0))
    backups_service.cleanup_old_backups(retener_dias=7)

    quedaron = backups_service.load_history()
    fechas = {h["date"] for h in quedaron}
    assert fechas == {"2026-12-01T03:00:00"}  # el unico dentro de 7 dias

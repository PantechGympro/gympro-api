"""
utils/duracion_membresia.py -- unica fuente de verdad para sumar la duracion
de un plan de membresia a una fecha de inicio.

TipoMembresia.duracion_meses es la CANTIDAD, no siempre "meses": se
interpreta junto con unidad_duracion ("dias" | "semanas" | "meses").
Usado tanto desde el modelo PG (TipoMembresia.fecha_fin_desde) como desde
pagos_pendientes.activar_renovacion, que no tiene el objeto ORM a la mano
(trabaja con el valor ya congelado en la solicitud de renovacion).
"""
from datetime import timedelta
from dateutil.relativedelta import relativedelta

UNIDADES_VALIDAS = ("dias", "semanas", "meses")


def sumar_duracion(inicio, cantidad: int, unidad: str):
    """Devuelve `inicio` (date o datetime) + la duracion, segun unidad."""
    cantidad = int(cantidad or 1)
    if unidad == "dias":
        return inicio + timedelta(days=cantidad)
    if unidad == "semanas":
        return inicio + timedelta(weeks=cantidad)
    # "meses" es el default: compatibilidad con planes ya existentes
    return inicio + relativedelta(months=cantidad)

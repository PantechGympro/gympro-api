"""043 -- Unidad de duracion por plan de membresia (dias/semanas/meses)

Revision ID: 043
Revises: 042
Create Date: 2026-11-28

Hasta ahora tipos_membresia.duracion_meses era siempre "cantidad de meses":
toda la cadena de pagos (pagos.py, pagos_online.py, pagos_pendientes.py)
asumia relativedelta(months=duracion) o duracion*30 dias al calcular
fecha_fin. El dueño pidio poder ofrecer planes "Semanal" y "Dia (Visita)",
que no son una fraccion de mes.

Se agrega unidad_duracion ("dias" | "semanas" | "meses") en vez de romper
el significado de duracion_meses: la columna existente pasa a ser la
CANTIDAD en esa unidad (1 "dia" = pase de un dia/visita, 2 "semanas", etc).
Todas las filas existentes son planes mensuales -> default 'meses', sin
cambiar ningun plan ya creado ni su fecha_fin ya calculada.
"""
from alembic import op
import sqlalchemy as sa

revision = "043"
down_revision = "042"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "tipos_membresia",
        sa.Column("unidad_duracion", sa.String(10), nullable=False, server_default="meses"),
    )
    op.create_check_constraint(
        "ck_tipos_membresia_unidad_duracion",
        "tipos_membresia",
        "unidad_duracion IN ('dias', 'semanas', 'meses')",
    )


def downgrade():
    op.drop_constraint("ck_tipos_membresia_unidad_duracion", "tipos_membresia", type_="check")
    op.drop_column("tipos_membresia", "unidad_duracion")

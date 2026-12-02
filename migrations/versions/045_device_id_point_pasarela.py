"""045 -- device_id_point en configuracion_pasarela

Revision ID: 045
Revises: 044
Create Date: 2026-12-01

Peticion explicita del dueño: imprimir en la terminal física Mercado Pago
Point el comprobante de un pago ya cobrado (ver owner_gym/pagos.py::
imprimir_pago_en_terminal). La Point Integration API de Mercado Pago no
identifica la terminal por las credenciales de la cuenta -- un mismo
access_token puede tener varias terminales vinculadas -- así que hace
falta guardar CUÁL terminal (su device_id) usa cada gimnasio. Se agrega
como columna nullable: todo gimnasio existente simplemente no tiene
terminal vinculada todavía, sin romper nada de lo que ya cobra online.

NOTA (hallazgo al escribir esta migración): el historial de este repo
tiene dos heads de Alembic -- esta migración ("045") y
"09bcc26b2064_add_imagenes_and_video_columns_to_..." (Revises: "015",
rama aparte que nunca se integró a la numeración secuencial). No se toca
aquí porque no es parte de este cambio, pero conviene resolverlo con
"alembic merge" antes de que alguien corra "flask db upgrade" con las dos
ramas sueltas y Alembic se queje de múltiples heads.
"""
from alembic import op
import sqlalchemy as sa

revision = "045"
down_revision = "044"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "configuracion_pasarela",
        sa.Column("device_id_point", sa.String(length=60), nullable=True),
    )


def downgrade():
    op.drop_column("configuracion_pasarela", "device_id_point")

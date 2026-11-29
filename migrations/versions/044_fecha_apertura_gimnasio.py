"""044 -- Fecha de apertura por gimnasio/sucursal

Revision ID: 044
Revises: 043
Create Date: 2026-11-28

Peticion explicita del dueño: la fecha de un pago (fecha_pago, manual o de
backdating -- ver owner_gym/pagos.py) no debe poder ser anterior a la
apertura de la sucursal donde se registra. Para eso cada sucursal necesita
SU PROPIA fecha de referencia, que puede no coincidir con `created_at`
(la fila pudo darse de alta en el sistema despues de que el negocio ya
abria fisicamente, o una sucursal puede capturarse con fecha retroactiva
al migrar datos de un sistema anterior) -- por eso es un campo propio,
editable, y no basta con created_at (inmutable, fecha tecnica del INSERT).

Backfill: para toda fila existente se copia created_at::date, que preserva
el comportamiento actual (nada que antes era valido se vuelve invalido) --
el dueño puede corregirla despues desde "Perfil del Gym" o la edicion de
sucursal si la apertura real fue antes.
"""
from alembic import op
import sqlalchemy as sa

revision = "044"
down_revision = "043"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "gimnasios",
        sa.Column("fecha_apertura", sa.Date(), nullable=True),
    )
    op.execute("UPDATE gimnasios SET fecha_apertura = created_at::date WHERE fecha_apertura IS NULL")


def downgrade():
    op.drop_column("gimnasios", "fecha_apertura")

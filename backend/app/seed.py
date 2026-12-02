"""Load starting data from backend/db/*.sql.

    python -m app.seed            load into an empty database (does nothing if it already has data)
    python -m app.seed --reset    delete everything (except supplier logins), recreate tables, load again
    python -m app.seed --fresh    delete everything, supplier logins too, recreate tables, load again

retailers.sql    sample shops that order on WhatsApp
seed.sql         sample suppliers: makers, their designs, stock and supplier accounts (SAMPLE_MAKERS=true, default)
demo_orders.sql  past orders for the sample suppliers (SEED_DEMO_ORDERS=true, default)
SAMPLE_SMALL=true keeps only one sample maker and two sample shops, with no past orders.

Your own maker is never preset: sign up on the website, approve it at /admin, then log in.
"""

import re
import sys
from pathlib import Path

from sqlmodel import Session, SQLModel, delete, select

from .core import config
from .core.db import engine, init_db
from .core.models import Maker, Product, Retailer, Stock, SupplierAccount

DB_DIR = Path(__file__).resolve().parents[1] / "db"


def run_sql_file(session: Session, path: Path) -> int:
    """Run every statement in a .sql file. Full-line '--' comments are ignored."""
    text = "\n".join(
        line for line in path.read_text(encoding="utf-8").splitlines() if not line.strip().startswith("--")
    )
    statements = [s.strip() for s in re.split(r";\s*(?:\n|$)", text) if s.strip()]
    conn = session.connection()
    if conn.dialect.name == "postgresql":
        conn.exec_driver_sql("SET TIME ZONE 'UTC'")  # times in the .sql files are UTC
    for stmt in statements:
        conn.exec_driver_sql(stmt)
    return len(statements)


def seed(session: Session) -> bool:
    """Load the SQL files into an empty database. Returns True if it loaded anything.
    Always gives orders from before order lines existed (and the SQL demo orders) their one line."""
    from .services.orders import migrate_legacy_orders

    if session.exec(select(Retailer)).first() or session.exec(select(Maker)).first():
        migrate_legacy_orders(session)
        return False
    run_sql_file(session, DB_DIR / "retailers.sql")
    if config.SAMPLE_MAKERS:
        run_sql_file(session, DB_DIR / "seed.sql")
        if config.SEED_DEMO_ORDERS and not config.SAMPLE_SMALL:
            run_sql_file(session, DB_DIR / "demo_orders.sql")
    if config.SAMPLE_SMALL:
        keep_small(session)
    use_my_phones(session)
    session.commit()
    from .services.accounts import relink_accounts

    relink_accounts(session)  # supplier logins kept by --reset point at their maker again
    migrate_legacy_orders(session)
    return True


SMALL_MAKERS = ("Kolhapur Chappal Kendra",)
SMALL_SHOPS = ("Pune Footwear House", "Nashik Heritage Store")


def keep_small(session: Session) -> None:
    """SAMPLE_SMALL: remove every sample maker and shop except SMALL_MAKERS and SMALL_SHOPS (no orders exist yet)."""
    session.flush()
    session.exec(delete(Retailer).where(Retailer.name.not_in(SMALL_SHOPS)))
    gone = [m.id for m in session.exec(select(Maker).where(Maker.name.not_in(SMALL_MAKERS)))]
    if gone:
        products = select(Product.id).where(Product.maker_id.in_(gone))
        session.exec(delete(Stock).where(Stock.product_id.in_(products)))
        session.exec(delete(Product).where(Product.maker_id.in_(gone)))
        session.exec(delete(SupplierAccount).where(SupplierAccount.maker_id.in_(gone)))
        session.exec(delete(Maker).where(Maker.id.in_(gone)))
    session.flush()


def use_my_phones(session: Session) -> None:
    """Swap the sample shops' numbers for your real retailer test phones (DEMO_RETAILER_PHONE, DEMO_RETAILER_PHONE_2)."""
    from .core.models import Order, Retailer

    for name, phone in (
        ("Pune Footwear House", config.DEMO_RETAILER_PHONE),
        ("Nashik Heritage Store", config.DEMO_RETAILER_PHONE_2),
    ):
        if not phone:
            continue
        r = session.exec(select(Retailer).where(Retailer.name == name)).first()
        if r:
            for o in session.exec(select(Order).where(Order.retailer_id == r.id)):
                o.retailer_phone = phone
                session.add(o)
            r.phone = phone
            session.add(r)


SAMPLE_NO_LOGIN = "sample-no-login"  # password_hash of the sample suppliers in seed.sql: they can't log in


def reset(keep_logins: bool = True) -> int:
    """Wipe and recreate all tables, but keep supplier logins (email, password, approval) unless keep_logins
    is False. Returns how many were kept. They are linked to their maker again when the data is loaded."""
    from sqlalchemy.exc import SQLAlchemyError

    from .core.models import SupplierAccount

    try:
        with Session(engine) as s:
            saved = [
                a.model_dump(exclude={"id", "maker_id"})
                for a in s.exec(select(SupplierAccount))
                if a.password_hash != SAMPLE_NO_LOGIN and keep_logins
            ]  # sample suppliers come back from seed.sql
    except SQLAlchemyError:  # an old database without the table
        saved = []
    SQLModel.metadata.drop_all(engine)
    init_db()
    with Session(engine) as s:
        for row in saved:
            s.add(SupplierAccount(**row))
        s.commit()
    return len(saved)


if __name__ == "__main__":
    if "--fresh" in sys.argv:
        reset(keep_logins=False)
        print("Database wiped and tables recreated (supplier logins deleted too).")
    elif "--reset" in sys.argv:
        kept = reset()
        print(f"Database wiped and tables recreated (kept {kept} supplier login(s)).")
    else:
        init_db()
    with Session(engine) as s:
        loaded = seed(s)
    if not loaded:
        print("Database already has data. Use --reset to start again.")
    else:
        print(
            "Loaded "
            + ("2 sample shops" if config.SAMPLE_SMALL else "sample retailers")
            + (
                (
                    ", sample supplier Kolhapur Chappal Kendra"
                    if config.SAMPLE_SMALL
                    else ", sample suppliers (Kolhapur Chappal Kendra, Patil Chappal Udyog)"
                )
                if config.SAMPLE_MAKERS
                else ""
            )
            + (
                " and their past orders"
                if config.SAMPLE_MAKERS and config.SEED_DEMO_ORDERS and not config.SAMPLE_SMALL
                else ""
            )
            + "."
        )
        print("Your maker: sign up on the website, approve it at /admin, then log in.")
    if loaded and config.DEMO_RETAILER_PHONE:
        print(f"Your retailer phone: Pune Footwear House = {config.DEMO_RETAILER_PHONE}")
    if loaded and config.DEMO_RETAILER_PHONE_2:
        print(f"Your second retailer phone: Nashik Heritage Store = {config.DEMO_RETAILER_PHONE_2}")

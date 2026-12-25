import os
from datetime import date, datetime, timedelta
import pyodbc
import win32com.client
from flask import current_app, g
from werkzeug.security import generate_password_hash
pyodbc.pooling = False


ACCESS_DDL = [
    """
    CREATE TABLE users (
        id COUNTER CONSTRAINT PK_users PRIMARY KEY,
        username TEXT(100) NOT NULL CONSTRAINT UQ_users_username UNIQUE,
        password_hash TEXT(255) NOT NULL,
        full_name TEXT(200) NOT NULL,
        role TEXT(30) NOT NULL,
        is_active INTEGER NOT NULL,
        created_at DATETIME NOT NULL
    )
    """,
    """
    CREATE TABLE clients (
        id COUNTER CONSTRAINT PK_clients PRIMARY KEY,
        user_id INTEGER NULL CONSTRAINT FK_clients_user REFERENCES users(id),
        full_name TEXT(200) NOT NULL,
        phone TEXT(50) NOT NULL,
        passport_data TEXT(50) NOT NULL CONSTRAINT UQ_clients_passport UNIQUE,
        address TEXT(255),
        created_at DATETIME NOT NULL
    )
    """,
    """
    CREATE TABLE categories (
        id COUNTER CONSTRAINT PK_categories PRIMARY KEY,
        name TEXT(150) NOT NULL CONSTRAINT UQ_categories_name UNIQUE,
        base_interest_rate DOUBLE NOT NULL,
        description TEXT(255)
    )
    """,
    """
    CREATE TABLE items (
        id COUNTER CONSTRAINT PK_items PRIMARY KEY,
        client_id INTEGER NULL CONSTRAINT FK_items_client REFERENCES clients(id),
        category_id INTEGER NOT NULL CONSTRAINT FK_items_category REFERENCES categories(id),
        title TEXT(200) NOT NULL,
        description LONGTEXT,
        item_condition TEXT(50) NOT NULL,
        weight_grams DOUBLE NULL,
        estimated_value DOUBLE NOT NULL,
        sale_price DOUBLE NULL,
        status TEXT(30) NOT NULL,
        created_at DATETIME NOT NULL
    )
    """,
    """
    CREATE TABLE pawn_tickets (
        id COUNTER CONSTRAINT PK_pawn_tickets PRIMARY KEY,
        ticket_number TEXT(50) NOT NULL CONSTRAINT UQ_tickets_number UNIQUE,
        item_id INTEGER NOT NULL CONSTRAINT FK_tickets_item REFERENCES items(id),
        client_id INTEGER NOT NULL CONSTRAINT FK_tickets_client REFERENCES clients(id),
        appraiser_id INTEGER NOT NULL CONSTRAINT FK_tickets_appraiser REFERENCES users(id),
        loan_amount DOUBLE NOT NULL,
        daily_interest_rate DOUBLE NOT NULL,
        issue_date DATETIME NOT NULL,
        due_date DATETIME NOT NULL,
        status TEXT(30) NOT NULL,
        total_paid DOUBLE NOT NULL,
        closed_at DATETIME NULL
    )
    """,
    """
    CREATE TABLE transactions (
        id COUNTER CONSTRAINT PK_transactions PRIMARY KEY,
        ticket_id INTEGER NULL CONSTRAINT FK_tx_ticket REFERENCES pawn_tickets(id),
        item_id INTEGER NULL CONSTRAINT FK_tx_item REFERENCES items(id),
        user_id INTEGER NOT NULL CONSTRAINT FK_tx_user REFERENCES users(id),
        operation_type TEXT(40) NOT NULL,
        amount DOUBLE NOT NULL,
        notes LONGTEXT,
        created_at DATETIME NOT NULL
    )
    """,
    "CREATE INDEX idx_items_status ON items (status)",
    "CREATE INDEX idx_items_category ON items (category_id)",
    "CREATE INDEX idx_items_client ON items (client_id)",
    "CREATE INDEX idx_tickets_status_due ON pawn_tickets (status, due_date)",
    "CREATE INDEX idx_tickets_client ON pawn_tickets (client_id)",
    "CREATE INDEX idx_transactions_created ON transactions (created_at)",
    "CREATE INDEX idx_transactions_ticket ON transactions (ticket_id)",
    "CREATE INDEX idx_clients_phone ON clients (phone)",
]


class DictRow(dict):
    """Row wrapper supporting both dict['col'] and row.col access in Jinja2."""
    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


def rows_to_dicts(cursor, rows):
    cols = [col[0] for col in cursor.description]
    return [DictRow(zip(cols, row)) for row in rows]


def row_to_dict(cursor, row):
    if row is None:
        return None
    cols = [col[0] for col in cursor.description]
    return DictRow(zip(cols, row))


def _connect_accdb(db_path):
    conn_str = (
        r"DRIVER={Microsoft Access Driver (*.mdb, *.accdb)};"
        f"DBQ={db_path};"
    )
    return pyodbc.connect(conn_str, autocommit=False)


def get_db():
    """Return a per-request MS Access pyodbc connection."""
    if "db" not in g:
        g.db = _connect_accdb(current_app.config["DATABASE"])
    return g.db


def close_db(e=None):
    """Close the per-request MS Access connection."""
    db = g.pop("db", None)
    if db is not None:
        db.close()


def fetch_all(db, sql, params=()):
    cur = db.cursor()
    cur.execute(sql, params)
    return rows_to_dicts(cur, cur.fetchall())


def fetch_one(db, sql, params=()):
    cur = db.cursor()
    cur.execute(sql, params)
    return row_to_dict(cur, cur.fetchone())


def fetch_scalar(db, sql, params=()):
    cur = db.cursor()
    cur.execute(sql, params)
    row = cur.fetchone()
    return row[0] if row else None


def execute_insert(db, sql, params=()):
    cur = db.cursor()
    cur.execute(sql, params)
    cur.execute("SELECT @@IDENTITY")
    new_id = cur.fetchone()[0]
    return int(new_id)


def init_db(app):
    """Create the .accdb file if missing, apply schema, and seed demo data."""
    db_path = app.config["DATABASE"]
    os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)

    if not os.path.exists(db_path):
        cat = win32com.client.Dispatch("ADOX.Catalog")
        cat.Create(f"Provider=Microsoft.ACE.OLEDB.12.0;Data Source={db_path};")
        cat = None

        conn = _connect_accdb(db_path)
        cur = conn.cursor()
        for stmt in ACCESS_DDL:
            cur.execute(stmt)
        conn.commit()
        _seed_data(conn)
        conn.commit()
        conn.close()
    else:
        conn = _connect_accdb(db_path)
        try:
            cnt = conn.cursor().execute("SELECT COUNT(*) FROM users").fetchone()[0]
            if cnt == 0:
                _seed_data(conn)
                conn.commit()
        finally:
            conn.close()


def refresh_overdue_tickets(db):
    """Mark active pawn tickets past their due date as overdue."""
    today_dt = datetime.combine(date.today(), datetime.min.time())
    cur = db.cursor()
    cur.execute(
        "UPDATE pawn_tickets SET status = 'overdue' WHERE status = 'active' AND due_date < ?",
        (today_dt,),
    )
    db.commit()


def _to_date(val):
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    return date.fromisoformat(str(val)[:10])


def calculate_ticket_debt(ticket_row):
    """Calculate days elapsed, accrued interest, and total redemption sum."""
    issue_dt = _to_date(ticket_row["issue_date"])
    today = date.today()
    days = max(1, (today - issue_dt).days)
    loan = float(ticket_row["loan_amount"])
    rate = float(ticket_row["daily_interest_rate"]) / 100.0
    total_interest = round(loan * rate * days, 2)
    already_paid = float(ticket_row["total_paid"])
    remaining_interest = max(0.0, round(total_interest - already_paid, 2))
    total_to_redeem = round(loan + remaining_interest, 2)
    return {
        "days": days,
        "total_interest": total_interest,
        "remaining_interest": remaining_interest,
        "total_to_redeem": total_to_redeem,
    }


def _seed_data(db):
    """Populate initial users, categories, clients, items, tickets, and transactions."""
    cur = db.cursor()
    now = datetime.now()
    today = date.today()

    users = [
        ("admin", generate_password_hash("admin123"), "Соколов Алексей Викторович", "admin", 1, now),
        ("appraiser", generate_password_hash("appraiser123"), "Морозова Елена Сергеевна", "appraiser", 1, now),
        ("client1", generate_password_hash("client123"), "Иванов Дмитрий Петрович", "client", 1, now),
    ]
    for u in users:
        cur.execute(
            "INSERT INTO users (username, password_hash, full_name, role, is_active, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            u,
        )

    categories = [
        ("Ювелирные изделия", 0.35, "Золото, серебро, драгоценные камни"),
        ("Электроника и гаджеты", 0.65, "Смартфоны, ноутбуки, планшеты, фототехника"),
        ("Часы", 0.45, "Наручные механические и швейцарские часы"),
        ("Электроинструмент", 0.70, "Перфораторы, шуруповёрты, измерительные приборы"),
        ("Меха и прочее", 0.60, "Шубы, антиквариат, музыкальные инструменты"),
    ]
    for c in categories:
        cur.execute(
            "INSERT INTO categories (name, base_interest_rate, description) VALUES (?, ?, ?)",
            c,
        )

    client1_user_id = cur.execute("SELECT id FROM users WHERE username = 'client1'").fetchone()[0]
    appraiser_id = cur.execute("SELECT id FROM users WHERE username = 'appraiser'").fetchone()[0]

    clients = [
        (client1_user_id, "Иванов Дмитрий Петрович", "+7 (999) 123-45-67", "4510 112233", "г. Москва, ул. Ленина, д. 12, кв. 4", now),
        (None, "Кузнецова Анна Игоревна", "+7 (916) 555-20-10", "4512 445566", "г. Москва, пр-т Мира, д. 45, кв. 18", now),
        (None, "Смирнов Сергей Олегович", "+7 (903) 777-88-99", "4509 778899", "г. Москва, ул. Тверская, д. 8, кв. 31", now),
    ]
    for cl in clients:
        cur.execute(
            "INSERT INTO clients (user_id, full_name, phone, passport_data, address, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            cl,
        )

    items = [
        (1, 1, "Золотое кольцо 585 пробы", "Вес 4.2 г, без вставок, классическое", "Отличное", 4.2, 24000.0, None, "pledged", now),
        (2, 2, "Смартфон iPhone 14 Pro 256GB", "Чёрный, полный комплект с коробкой", "Отличное", None, 58000.0, None, "pledged", now),
        (3, 3, "Часы Tissot PRX Powermatic 80", "Стальной браслет, синий циферблат", "Хорошее", None, 42000.0, 38500.0, "for_sale", now),
        (2, 4, "Перфоратор Bosch GBH 2-26", "В кейсе, рабочий, незначительные потёртости", "Хорошее", None, 11000.0, 9900.0, "for_sale", now),
        (1, 2, "Ноутбук MacBook Air M1", "8/256 GB, серый космос", "Хорошее", None, 46000.0, 46000.0, "sold", now),
        (3, 1, "Серебряная цепочка 925 пробы", "Плетение бисмарк, 28 г", "Удовлетворительное", 28.0, 5500.0, None, "redeemed", now),
    ]
    for it in items:
        cur.execute(
            """
            INSERT INTO items (client_id, category_id, title, description, item_condition, weight_grams, estimated_value, sale_price, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            it,
        )

    tickets = [
        ("ЗБ-2026-0001", 1, 1, appraiser_id, 18000.0, 0.35, today - timedelta(days=10), today + timedelta(days=20), "active", 0.0, None),
        ("ЗБ-2026-0002", 2, 2, appraiser_id, 42000.0, 0.65, today - timedelta(days=35), today - timedelta(days=5), "overdue", 1500.0, None),
        ("ЗБ-2026-0003", 3, 3, appraiser_id, 30000.0, 0.45, today - timedelta(days=60), today - timedelta(days=30), "forfeited", 0.0, now - timedelta(days=2)),
        ("ЗБ-2026-0004", 6, 3, appraiser_id, 4000.0, 0.35, today - timedelta(days=25), today - timedelta(days=10), "redeemed", 4140.0, now - timedelta(days=15)),
    ]
    for t in tickets:
        cur.execute(
            """
            INSERT INTO pawn_tickets (ticket_number, item_id, client_id, appraiser_id, loan_amount, daily_interest_rate, issue_date, due_date, status, total_paid, closed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            t,
        )

    transactions = [
        (1, 1, appraiser_id, "loan_issue", 18000.0, "Выдача займа по билету ЗБ-2026-0001", now),
        (2, 2, appraiser_id, "loan_issue", 42000.0, "Выдача займа по билету ЗБ-2026-0002", now),
        (2, 2, appraiser_id, "interest_payment", 1500.0, "Частичная оплата процентов по билету ЗБ-2026-0002", now),
        (3, 3, appraiser_id, "forfeit", 0.0, "Передача невыкупленного товара на реализацию", now),
        (None, 5, appraiser_id, "sale", 46000.0, "Продажа товара с витрины: Ноутбук MacBook Air M1", now),
        (4, 6, appraiser_id, "redemption", 4140.0, "Полный выкуп по билету ЗБ-2026-0004", now),
    ]
    for tx in transactions:
        cur.execute(
            """
            INSERT INTO transactions (ticket_id, item_id, user_id, operation_type, amount, notes, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            tx,
        )

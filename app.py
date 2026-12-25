import os
from datetime import date, datetime, timedelta
from functools import wraps
from flask import (
    Flask,
    flash,
    g,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

from currency import get_rates
from queries import REPORTS, ensure_queries, run_report
from db import (
    calculate_ticket_debt,
    close_db,
    execute_insert,
    fetch_all,
    fetch_one,
    fetch_scalar,
    get_db,
    init_db,
    refresh_overdue_tickets,
)


STATUS_LABELS = {
    "pledged": ("В залоге", "primary"),
    "redeemed": ("Выкуплен", "success"),
    "for_sale": ("На витрине", "warning"),
    "sold": ("Продан", "secondary"),
    "written_off": ("Списан", "dark"),
}

TICKET_STATUS_LABELS = {
    "active": ("Активен", "primary"),
    "redeemed": ("Выкуплен", "success"),
    "overdue": ("Просрочен", "danger"),
    "forfeited": ("На реализации", "warning"),
}

OP_LABELS = {
    "loan_issue": ("Выдача займа", "primary"),
    "interest_payment": ("Оплата процентов", "info"),
    "redemption": ("Выкуп залога", "success"),
    "forfeit": ("Передача на реализацию", "warning"),
    "sale": ("Продажа с витрины", "success"),
    "write_off": ("Списание товара", "dark"),
}

ROLE_LABELS = {
    "admin": "Администратор",
    "appraiser": "Товаровед-оценщик",
    "client": "Клиент",
}


def create_app(test_config=None):
    app = Flask(__name__)
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("FLASK_SECRET_KEY", "pawnshop-dev-secret-key-2026"),
        DATABASE=os.path.join(app.root_path, "lombard.accdb"),
    )
    if test_config:
        app.config.update(test_config)

    app.teardown_appcontext(close_db)
    init_db(app)
    ensure_queries(app.config["DATABASE"])

    @app.template_filter("fmt_date")
    def fmt_date(value):
        if value is None:
            return "—"
        if isinstance(value, (datetime, date)):
            return value.strftime("%Y-%m-%d")
        return str(value)[:10]

    @app.template_filter("fmt_dt")
    def fmt_dt(value):
        if value is None:
            return "—"
        if isinstance(value, datetime):
            return value.strftime("%Y-%m-%d %H:%M")
        return str(value)[:16]

    @app.context_processor
    def inject_helpers():
        return {
            "STATUS_LABELS": STATUS_LABELS,
            "TICKET_STATUS_LABELS": TICKET_STATUS_LABELS,
            "OP_LABELS": OP_LABELS,
            "ROLE_LABELS": ROLE_LABELS,
            "current_user": g.get("user"),
        }

    @app.before_request
    def load_logged_in_user():
        user_id = session.get("user_id")
        if user_id is None:
            g.user = None
        else:
            db = get_db()
            g.user = fetch_one(
                db,
                "SELECT id, username, full_name, role, is_active FROM users WHERE id = ?",
                (user_id,),
            )
            if g.user is None or not g.user["is_active"]:
                session.clear()
                g.user = None
            elif request.endpoint != "static":
                refresh_overdue_tickets(db)

    def login_required(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if g.user is None:
                return redirect(url_for("login"))
            return view(*args, **kwargs)
        return wrapped

    def role_required(*roles):
        def decorator(view):
            @wraps(view)
            def wrapped(*args, **kwargs):
                if g.user is None:
                    return redirect(url_for("login"))
                if g.user["role"] not in roles:
                    flash("Недостаточно прав для выполнения этого действия.", "danger")
                    return redirect(url_for("index"))
                return view(*args, **kwargs)
            return wrapped
        return decorator

    @app.route("/login", methods=("GET", "POST"))
    def login():
        if g.user is not None:
            return redirect(url_for("index"))
        if request.method == "POST":
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            db = get_db()
            user = fetch_one(db, "SELECT * FROM users WHERE username = ?", (username,))
            if user is None or not check_password_hash(user["password_hash"], password):
                flash("Неверный логин или пароль.", "danger")
            elif not user["is_active"]:
                flash("Учётная запись деактивирована.", "warning")
            else:
                session.clear()
                session["user_id"] = user["id"]
                flash(f"Добро пожаловать, {user['full_name']}!", "success")
                return redirect(url_for("index"))
        return render_template("login.html")

    @app.route("/logout")
    def logout():
        session.clear()
        flash("Вы вышли из системы.", "info")
        return redirect(url_for("login"))

    @app.route("/api/rates")
    @login_required
    def api_rates():
        data = get_rates()
        if data is None:
            return {"error": "Курсы временно недоступны"}, 503
        return data

    @app.route("/api/reports/<key>")
    @role_required("admin", "appraiser")
    def api_report(key):
        if key not in REPORTS:
            return {"error": "Нет такого отчёта"}, 404
        return run_report(get_db(), key)

    @app.route("/reports")
    @role_required("admin", "appraiser")
    def reports_page():
        db = get_db()
        return render_template("reports.html", reports=[run_report(db, key) for key in REPORTS])

    @app.route("/")
    @login_required
    def index():
        db = get_db()

        if g.user["role"] == "client":
            client = fetch_one(
                db, "SELECT * FROM clients WHERE user_id = ?", (g.user["id"],)
            )
            tickets = []
            if client:
                raw_tickets = fetch_all(
                    db,
                    """
                    SELECT t.*, i.title AS item_title, c.name AS category_name
                    FROM (pawn_tickets t
                    INNER JOIN items i ON i.id = t.item_id)
                    INNER JOIN categories c ON c.id = i.category_id
                    WHERE t.client_id = ?
                    ORDER BY t.id DESC
                    """,
                    (client["id"],),
                )
                for t in raw_tickets:
                    d = dict(t)
                    d["debt"] = calculate_ticket_debt(t)
                    tickets.append(d)
            showcase_count = fetch_scalar(
                db, "SELECT COUNT(*) FROM items WHERE status = 'for_sale'"
            ) or 0
            return render_template(
                "client_dashboard.html",
                client=client,
                tickets=tickets,
                showcase_count=showcase_count,
            )

        stats = {
            "active_tickets": fetch_scalar(
                db, "SELECT COUNT(*) FROM pawn_tickets WHERE status IN ('active', 'overdue')"
            ) or 0,
            "overdue_tickets": fetch_scalar(
                db, "SELECT COUNT(*) FROM pawn_tickets WHERE status = 'overdue'"
            ) or 0,
            "total_loaned": fetch_scalar(
                db, "SELECT SUM(loan_amount) FROM pawn_tickets WHERE status IN ('active', 'overdue')"
            ) or 0.0,
            "for_sale_count": fetch_scalar(
                db, "SELECT COUNT(*) FROM items WHERE status = 'for_sale'"
            ) or 0,
            "total_items": fetch_scalar(db, "SELECT COUNT(*) FROM items") or 0,
            "clients_count": fetch_scalar(db, "SELECT COUNT(*) FROM clients") or 0,
        }

        overdue_list = fetch_all(
            db,
            """
            SELECT TOP 5 t.*, i.title AS item_title, cl.full_name AS client_name, cl.phone AS client_phone
            FROM (pawn_tickets t
            INNER JOIN items i ON i.id = t.item_id)
            INNER JOIN clients cl ON cl.id = t.client_id
            WHERE t.status = 'overdue'
            ORDER BY t.due_date ASC
            """,
        )

        recent_ops = fetch_all(
            db,
            """
            SELECT TOP 8 tr.*, u.full_name AS user_name, i.title AS item_title, t.ticket_number
            FROM ((transactions tr
            INNER JOIN users u ON u.id = tr.user_id)
            LEFT JOIN items i ON i.id = tr.item_id)
            LEFT JOIN pawn_tickets t ON t.id = tr.ticket_id
            ORDER BY tr.id DESC
            """,
        )

        return render_template(
            "dashboard.html",
            stats=stats,
            overdue_list=overdue_list,
            recent_ops=recent_ops,
        )


    @app.route("/items")
    @role_required("admin", "appraiser")
    def items_list():
        db = get_db()
        q = request.args.get("q", "").strip()
        status_filter = request.args.get("status", "").strip()
        cat_filter = request.args.get("category_id", "").strip()

        sql = """
            SELECT i.*, c.name AS category_name, cl.full_name AS client_name
            FROM (items i
            INNER JOIN categories c ON c.id = i.category_id)
            LEFT JOIN clients cl ON cl.id = i.client_id
            WHERE 1=1
        """
        params = []
        if q:
            sql += " AND (i.title LIKE ? OR i.description LIKE ? OR cl.full_name LIKE ?)"
            like_q = f"%{q}%"
            params.extend([like_q, like_q, like_q])
        if status_filter:
            sql += " AND i.status = ?"
            params.append(status_filter)
        if cat_filter:
            sql += " AND i.category_id = ?"
            params.append(int(cat_filter))

        sql += " ORDER BY i.id DESC"
        items = fetch_all(db, sql, params)
        categories = fetch_all(db, "SELECT * FROM categories ORDER BY name")
        return render_template(
            "items.html",
            items=items,
            categories=categories,
            q=q,
            status_filter=status_filter,
            cat_filter=cat_filter,
        )

    @app.route("/items/new", methods=("GET", "POST"))
    @role_required("admin", "appraiser")
    def item_create():
        db = get_db()
        categories = fetch_all(db, "SELECT * FROM categories ORDER BY name")
        clients = fetch_all(db, "SELECT * FROM clients ORDER BY full_name")

        if request.method == "POST":
            title = request.form.get("title", "").strip()
            category_id = request.form.get("category_id", type=int)
            client_id = request.form.get("client_id", type=int) or None
            condition = request.form.get("condition", "Хорошее")
            weight_grams = request.form.get("weight_grams", type=float)
            estimated_value = request.form.get("estimated_value", type=float)
            sale_price = request.form.get("sale_price", type=float)
            status = request.form.get("status", "for_sale")
            description = request.form.get("description", "").strip()

            if not title or not category_id or estimated_value is None or estimated_value < 0:
                flash("Укажите название, категорию и корректную оценочную стоимость.", "danger")
            else:
                new_id = execute_insert(
                    db,
                    """
                    INSERT INTO items (client_id, category_id, title, description, item_condition, weight_grams, estimated_value, sale_price, status, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (client_id, category_id, title, description, condition, weight_grams, estimated_value, sale_price, status, datetime.now()),
                )
                db.commit()
                flash(f"Товар «{title}» успешно добавлен (ID #{new_id}).", "success")
                return redirect(url_for("items_list"))

        return render_template(
            "item_form.html",
            item=None,
            categories=categories,
            clients=clients,
        )

    @app.route("/items/<int:item_id>/edit", methods=("GET", "POST"))
    @role_required("admin", "appraiser")
    def item_edit(item_id):
        db = get_db()
        item = fetch_one(db, "SELECT * FROM items WHERE id = ?", (item_id,))
        if item is None:
            flash("Товар не найден.", "danger")
            return redirect(url_for("items_list"))

        categories = fetch_all(db, "SELECT * FROM categories ORDER BY name")
        clients = fetch_all(db, "SELECT * FROM clients ORDER BY full_name")

        if request.method == "POST":
            title = request.form.get("title", "").strip()
            category_id = request.form.get("category_id", type=int)
            client_id = request.form.get("client_id", type=int) or None
            condition = request.form.get("condition", "Хорошее")
            weight_grams = request.form.get("weight_grams", type=float)
            estimated_value = request.form.get("estimated_value", type=float)
            sale_price = request.form.get("sale_price", type=float)
            status = request.form.get("status", item["status"])
            description = request.form.get("description", "").strip()

            if not title or not category_id or estimated_value is None or estimated_value < 0:
                flash("Заполните обязательные поля корректно.", "danger")
            else:
                db.cursor().execute(
                    """
                    UPDATE items
                    SET client_id = ?, category_id = ?, title = ?, description = ?,
                        item_condition = ?, weight_grams = ?, estimated_value = ?, sale_price = ?, status = ?
                    WHERE id = ?
                    """,
                    (client_id, category_id, title, description, condition, weight_grams, estimated_value, sale_price, status, item_id),
                )
                db.commit()
                flash("Данные товара обновлены.", "success")
                return redirect(url_for("items_list"))

        return render_template(
            "item_form.html",
            item=item,
            categories=categories,
            clients=clients,
        )

    @app.route("/items/<int:item_id>/delete", methods=("POST",))
    @role_required("admin", "appraiser")
    def item_delete(item_id):
        db = get_db()
        item = fetch_one(db, "SELECT * FROM items WHERE id = ?", (item_id,))
        if item is None:
            flash("Товар не найден.", "danger")
            return redirect(url_for("items_list"))

        linked_ticket = fetch_one(
            db, "SELECT id, status FROM pawn_tickets WHERE item_id = ?", (item_id,)
        )
        cur = db.cursor()
        if linked_ticket:
            cur.execute("UPDATE items SET status = 'written_off' WHERE id = ?", (item_id,))
            cur.execute(
                """
                INSERT INTO transactions (ticket_id, item_id, user_id, operation_type, amount, notes, created_at)
                VALUES (?, ?, ?, 'write_off', 0, ?, ?)
                """,
                (linked_ticket["id"], item_id, g.user["id"], f"Списание товара «{item['title']}»", datetime.now()),
            )
            db.commit()
            flash("Товар привязан к залоговому билету, поэтому переведён в статус «Списан».", "warning")
        elif fetch_one(db, "SELECT id FROM transactions WHERE item_id = ?", (item_id,)):
            cur.execute("UPDATE items SET status = 'written_off' WHERE id = ?", (item_id,))
            cur.execute(
                """
                INSERT INTO transactions (ticket_id, item_id, user_id, operation_type, amount, notes, created_at)
                VALUES (NULL, ?, ?, 'write_off', 0, ?, ?)
                """,
                (item_id, g.user["id"], f"Списание товара «{item['title']}»", datetime.now()),
            )
            db.commit()
            flash("По товару есть операции в журнале, поэтому он переведён в статус «Списан».", "warning")
        else:
            cur.execute("DELETE FROM items WHERE id = ?", (item_id,))
            db.commit()
            flash(f"Товар «{item['title']}» удалён из базы.", "info")
        return redirect(url_for("items_list"))


    @app.route("/tickets")
    @role_required("admin", "appraiser")
    def tickets_list():
        db = get_db()
        status_filter = request.args.get("status", "").strip()
        q = request.args.get("q", "").strip()

        sql = """
            SELECT t.*, i.title AS item_title, cl.full_name AS client_name,
                   cl.phone AS client_phone, u.full_name AS appraiser_name
            FROM ((pawn_tickets t
            INNER JOIN items i ON i.id = t.item_id)
            INNER JOIN clients cl ON cl.id = t.client_id)
            INNER JOIN users u ON u.id = t.appraiser_id
            WHERE 1=1
        """
        params = []
        if status_filter:
            sql += " AND t.status = ?"
            params.append(status_filter)
        if q:
            sql += " AND (t.ticket_number LIKE ? OR i.title LIKE ? OR cl.full_name LIKE ?)"
            like_q = f"%{q}%"
            params.extend([like_q, like_q, like_q])
        sql += " ORDER BY t.id DESC"

        raw_tickets = fetch_all(db, sql, params)
        tickets = []
        for t in raw_tickets:
            d = dict(t)
            d["debt"] = calculate_ticket_debt(t)
            tickets.append(d)

        return render_template(
            "tickets.html",
            tickets=tickets,
            status_filter=status_filter,
            q=q,
        )

    @app.route("/tickets/new", methods=("GET", "POST"))
    @role_required("admin", "appraiser")
    def ticket_create():
        db = get_db()
        clients = fetch_all(db, "SELECT * FROM clients ORDER BY full_name")
        categories = fetch_all(db, "SELECT * FROM categories ORDER BY name")

        if request.method == "POST":
            client_id = request.form.get("client_id", type=int)
            category_id = request.form.get("category_id", type=int)
            item_title = request.form.get("item_title", "").strip()
            item_description = request.form.get("item_description", "").strip()
            condition = request.form.get("condition", "Хорошее")
            weight_grams = request.form.get("weight_grams", type=float)
            estimated_value = request.form.get("estimated_value", type=float)
            loan_amount = request.form.get("loan_amount", type=float)
            daily_rate = request.form.get("daily_interest_rate", type=float)
            days_term = request.form.get("days_term", type=int) or 30

            if (
                not client_id
                or not category_id
                or not item_title
                or not estimated_value
                or not loan_amount
                or loan_amount <= 0
            ):
                flash("Заполните все обязательные поля залогового билета.", "danger")
            else:
                if daily_rate is None:
                    cat = fetch_one(
                        db, "SELECT base_interest_rate FROM categories WHERE id = ?", (category_id,)
                    )
                    daily_rate = cat["base_interest_rate"] if cat else 0.5

                now = datetime.now()
                item_id = execute_insert(
                    db,
                    """
                    INSERT INTO items (client_id, category_id, title, description, item_condition, weight_grams, estimated_value, status, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'pledged', ?)
                    """,
                    (client_id, category_id, item_title, item_description, condition, weight_grams, estimated_value, now),
                )

                issue_dt = date.today()
                due_dt = issue_dt + timedelta(days=days_term)
                next_num = (fetch_scalar(db, "SELECT MAX(id) FROM pawn_tickets") or 0) + 1
                ticket_number = f"ЗБ-{issue_dt.year}-{next_num:04d}"

                ticket_id = execute_insert(
                    db,
                    """
                    INSERT INTO pawn_tickets (
                        ticket_number, item_id, client_id, appraiser_id,
                        loan_amount, daily_interest_rate, issue_date, due_date, status, total_paid
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', 0)
                    """,
                    (
                        ticket_number,
                        item_id,
                        client_id,
                        g.user["id"],
                        loan_amount,
                        daily_rate,
                        datetime.combine(issue_dt, datetime.min.time()),
                        datetime.combine(due_dt, datetime.min.time()),
                    ),
                )

                db.cursor().execute(
                    """
                    INSERT INTO transactions (ticket_id, item_id, user_id, operation_type, amount, notes, created_at)
                    VALUES (?, ?, ?, 'loan_issue', ?, ?, ?)
                    """,
                    (ticket_id, item_id, g.user["id"], loan_amount, f"Выдача займа по билету {ticket_number}", now),
                )
                db.commit()
                flash(f"Оформлен залоговый билет {ticket_number} на сумму {loan_amount:.2f} ₽.", "success")
                return redirect(url_for("tickets_list"))

        return render_template(
            "ticket_form.html",
            clients=clients,
            categories=categories,
        )

    @app.route("/tickets/<int:ticket_id>/extend", methods=("POST",))
    @role_required("admin", "appraiser")
    def ticket_extend(ticket_id):
        db = get_db()
        ticket = fetch_one(db, "SELECT * FROM pawn_tickets WHERE id = ?", (ticket_id,))
        if not ticket or ticket["status"] not in ("active", "overdue"):
            flash("Билет недоступен для продления.", "danger")
            return redirect(url_for("tickets_list"))

        amount = request.form.get("amount", type=float) or 0.0
        extra_days = request.form.get("extra_days", type=int) or 15
        if amount <= 0:
            flash("Сумма оплаты процентов должна быть больше нуля.", "danger")
            return redirect(url_for("tickets_list"))

        need = calculate_ticket_debt(ticket)["remaining_interest"]
        if amount < need:
            flash(f"Для продления нужно оплатить начисленные проценты: {need:.2f} ₽.", "danger")
            return redirect(url_for("tickets_list"))

        due_raw = ticket["due_date"]
        due_dt_only = due_raw.date() if isinstance(due_raw, datetime) else date.fromisoformat(str(due_raw)[:10])
        current_due = max(due_dt_only, date.today())
        new_due = current_due + timedelta(days=extra_days)

        cur = db.cursor()
        cur.execute(
            """
            UPDATE pawn_tickets
            SET total_paid = total_paid + ?, due_date = ?, status = 'active'
            WHERE id = ?
            """,
            (amount, datetime.combine(new_due, datetime.min.time()), ticket_id),
        )
        cur.execute(
            """
            INSERT INTO transactions (ticket_id, item_id, user_id, operation_type, amount, notes, created_at)
            VALUES (?, ?, ?, 'interest_payment', ?, ?, ?)
            """,
            (
                ticket_id,
                ticket["item_id"],
                g.user["id"],
                amount,
                f"Оплата процентов и продление билета {ticket['ticket_number']} до {new_due.isoformat()}",
                datetime.now(),
            ),
        )
        db.commit()
        flash(f"Билет {ticket['ticket_number']} продлён до {new_due.isoformat()}.", "success")
        return redirect(url_for("tickets_list"))

    @app.route("/tickets/<int:ticket_id>/redeem", methods=("POST",))
    @role_required("admin", "appraiser")
    def ticket_redeem(ticket_id):
        db = get_db()
        ticket = fetch_one(db, "SELECT * FROM pawn_tickets WHERE id = ?", (ticket_id,))
        if not ticket or ticket["status"] not in ("active", "overdue"):
            flash("Билет недоступен для выкупа.", "danger")
            return redirect(url_for("tickets_list"))

        debt = calculate_ticket_debt(ticket)
        paid_now = debt["total_to_redeem"]
        now = datetime.now()

        cur = db.cursor()
        cur.execute(
            """
            UPDATE pawn_tickets
            SET status = 'redeemed', total_paid = total_paid + ?, closed_at = ?
            WHERE id = ?
            """,
            (paid_now, now, ticket_id),
        )
        cur.execute("UPDATE items SET status = 'redeemed' WHERE id = ?", (ticket["item_id"],))
        cur.execute(
            """
            INSERT INTO transactions (ticket_id, item_id, user_id, operation_type, amount, notes, created_at)
            VALUES (?, ?, ?, 'redemption', ?, ?, ?)
            """,
            (ticket_id, ticket["item_id"], g.user["id"], paid_now, f"Полный выкуп по билету {ticket['ticket_number']}", now),
        )
        db.commit()
        flash(f"Залог по билету {ticket['ticket_number']} выкуплен ({paid_now:.2f} ₽).", "success")
        return redirect(url_for("tickets_list"))

    @app.route("/tickets/<int:ticket_id>/forfeit", methods=("POST",))
    @role_required("admin", "appraiser")
    def ticket_forfeit(ticket_id):
        db = get_db()
        ticket = fetch_one(db, "SELECT * FROM pawn_tickets WHERE id = ?", (ticket_id,))
        if not ticket or ticket["status"] != "overdue":
            flash("На реализацию можно передать только просроченный билет.", "danger")
            return redirect(url_for("tickets_list"))

        item = fetch_one(db, "SELECT * FROM items WHERE id = ?", (ticket["item_id"],))
        sale_price = request.form.get("sale_price", type=float)
        if not sale_price or sale_price <= 0:
            sale_price = round(float(item["estimated_value"]) * 0.9, 2)

        now = datetime.now()
        cur = db.cursor()
        cur.execute(
            "UPDATE pawn_tickets SET status = 'forfeited', closed_at = ? WHERE id = ?",
            (now, ticket_id),
        )
        cur.execute(
            "UPDATE items SET status = 'for_sale', sale_price = ? WHERE id = ?",
            (sale_price, item["id"]),
        )
        cur.execute(
            """
            INSERT INTO transactions (ticket_id, item_id, user_id, operation_type, amount, notes, created_at)
            VALUES (?, ?, ?, 'forfeit', 0, ?, ?)
            """,
            (
                ticket_id,
                item["id"],
                g.user["id"],
                f"Передача на реализацию ({ticket['ticket_number']}), цена витрины {sale_price:.2f} ₽",
                now,
            ),
        )
        db.commit()
        flash(f"Товар «{item['title']}» выставлен на витрину за {sale_price:.2f} ₽.", "warning")
        return redirect(url_for("showcase"))


    @app.route("/showcase")
    @login_required
    def showcase():
        db = get_db()
        cat_filter = request.args.get("category_id", "").strip()
        sql = """
            SELECT i.*, c.name AS category_name
            FROM items i
            INNER JOIN categories c ON c.id = i.category_id
            WHERE i.status = 'for_sale'
        """
        params = []
        if cat_filter:
            sql += " AND i.category_id = ?"
            params.append(int(cat_filter))
        sql += " ORDER BY i.id DESC"
        items = fetch_all(db, sql, params)
        categories = fetch_all(db, "SELECT * FROM categories ORDER BY name")
        return render_template(
            "showcase.html",
            items=items,
            categories=categories,
            cat_filter=cat_filter,
        )

    @app.route("/showcase/<int:item_id>/sell", methods=("POST",))
    @role_required("admin", "appraiser")
    def showcase_sell(item_id):
        db = get_db()
        item = fetch_one(db, "SELECT * FROM items WHERE id = ?", (item_id,))
        if not item or item["status"] != "for_sale":
            flash("Товар не находится на витрине.", "danger")
            return redirect(url_for("showcase"))

        final_price = request.form.get("sale_price", type=float) or item["sale_price"] or item["estimated_value"]
        cur = db.cursor()
        cur.execute(
            "UPDATE items SET status = 'sold', sale_price = ? WHERE id = ?",
            (final_price, item_id),
        )
        cur.execute(
            """
            INSERT INTO transactions (ticket_id, item_id, user_id, operation_type, amount, notes, created_at)
            VALUES (NULL, ?, ?, 'sale', ?, ?, ?)
            """,
            (item_id, g.user["id"], final_price, f"Продажа товара с витрины: {item['title']}", datetime.now()),
        )
        db.commit()
        flash(f"Товар «{item['title']}» продан за {final_price:.2f} ₽.", "success")
        return redirect(url_for("showcase"))


    @app.route("/clients", methods=("GET", "POST"))
    @role_required("admin", "appraiser")
    def clients_list():
        db = get_db()
        if request.method == "POST":
            full_name = request.form.get("full_name", "").strip()
            phone = request.form.get("phone", "").strip()
            passport_data = request.form.get("passport_data", "").strip()
            address = request.form.get("address", "").strip()

            if not full_name or not phone or not passport_data:
                flash("ФИО, телефон и паспортные данные обязательны.", "danger")
            else:
                try:
                    db.cursor().execute(
                        "INSERT INTO clients (full_name, phone, passport_data, address, created_at) VALUES (?, ?, ?, ?, ?)",
                        (full_name, phone, passport_data, address, datetime.now()),
                    )
                    db.commit()
                    flash(f"Клиент «{full_name}» зарегистрирован.", "success")
                    return redirect(url_for("clients_list"))
                except Exception:
                    flash("Клиент с такими паспортными данными уже существует.", "danger")

        q = request.args.get("q", "").strip()
        if q:
            like_q = f"%{q}%"
            clients = fetch_all(
                db,
                """
                SELECT cl.id, cl.full_name, cl.phone, cl.passport_data, cl.address, COUNT(t.id) AS ticket_count
                FROM clients cl
                LEFT JOIN pawn_tickets t ON t.client_id = cl.id
                WHERE cl.full_name LIKE ? OR cl.phone LIKE ? OR cl.passport_data LIKE ?
                GROUP BY cl.id, cl.full_name, cl.phone, cl.passport_data, cl.address
                ORDER BY cl.id DESC
                """,
                (like_q, like_q, like_q),
            )
        else:
            clients = fetch_all(
                db,
                """
                SELECT cl.id, cl.full_name, cl.phone, cl.passport_data, cl.address, COUNT(t.id) AS ticket_count
                FROM clients cl
                LEFT JOIN pawn_tickets t ON t.client_id = cl.id
                GROUP BY cl.id, cl.full_name, cl.phone, cl.passport_data, cl.address
                ORDER BY cl.id DESC
                """,
            )
        return render_template("clients.html", clients=clients, q=q)

    @app.route("/clients/<int:client_id>")
    @role_required("admin", "appraiser")
    def client_detail(client_id):
        db = get_db()
        client = fetch_one(db, "SELECT * FROM clients WHERE id = ?", (client_id,))
        if client is None:
            flash("Клиент не найден.", "danger")
            return redirect(url_for("clients_list"))

        tickets = fetch_all(
            db,
            """
            SELECT t.*, i.title AS item_title
            FROM pawn_tickets t
            INNER JOIN items i ON i.id = t.item_id
            WHERE t.client_id = ?
            ORDER BY t.id DESC
            """,
            (client_id,),
        )
        return render_template("client_detail.html", client=client, tickets=tickets)


    @app.route("/transactions")
    @role_required("admin", "appraiser")
    def transactions_list():
        db = get_db()
        op_filter = request.args.get("operation_type", "").strip()
        sql = """
            SELECT TOP 100 tr.*, u.full_name AS user_name, i.title AS item_title, t.ticket_number
            FROM ((transactions tr
            INNER JOIN users u ON u.id = tr.user_id)
            LEFT JOIN items i ON i.id = tr.item_id)
            LEFT JOIN pawn_tickets t ON t.id = tr.ticket_id
            WHERE 1=1
        """
        params = []
        if op_filter:
            sql += " AND tr.operation_type = ?"
            params.append(op_filter)
        sql += " ORDER BY tr.id DESC"
        transactions = fetch_all(db, sql, params)
        return render_template(
            "transactions.html",
            transactions=transactions,
            op_filter=op_filter,
        )


    @app.route("/users", methods=("GET", "POST"))
    @role_required("admin")
    def users_manage():
        db = get_db()
        if request.method == "POST":
            action = request.form.get("action", "create")
            if action == "create":
                username = request.form.get("username", "").strip()
                password = request.form.get("password", "")
                full_name = request.form.get("full_name", "").strip()
                role = request.form.get("role", "appraiser")
                client_id = request.form.get("client_id", type=int)
                if not username or not password or not full_name:
                    flash("Заполните все поля пользователя.", "danger")
                elif role == "client" and not fetch_one(
                    db, "SELECT id FROM clients WHERE id = ? AND user_id IS NULL", (client_id or 0,)
                ):
                    flash("Для роли «Клиент» выберите свободную карточку клиента.", "danger")
                else:
                    try:
                        user_id = execute_insert(
                            db,
                            "INSERT INTO users (username, password_hash, full_name, role, is_active, created_at) VALUES (?, ?, ?, ?, 1, ?)",
                            (username, generate_password_hash(password), full_name, role, datetime.now()),
                        )
                        if role == "client":
                            db.cursor().execute("UPDATE clients SET user_id = ? WHERE id = ?", (user_id, client_id))
                        db.commit()
                        flash(f"Пользователь {username} создан.", "success")
                    except Exception:
                        flash("Логин уже занят.", "danger")
            elif action == "toggle":
                uid = request.form.get("user_id", type=int)
                if uid and uid != g.user["id"]:
                    db.cursor().execute(
                        "UPDATE users SET is_active = IIF(is_active = 1, 0, 1) WHERE id = ?",
                        (uid,),
                    )
                    db.commit()
                    flash("Статус пользователя обновлён.", "info")
            return redirect(url_for("users_manage"))

        users = fetch_all(db, "SELECT * FROM users ORDER BY id")
        categories = fetch_all(db, "SELECT * FROM categories ORDER BY id")
        free_clients = fetch_all(db, "SELECT id, full_name FROM clients WHERE user_id IS NULL ORDER BY full_name")
        return render_template("users.html", users=users, categories=categories, free_clients=free_clients)

    @app.route("/categories/new", methods=("POST",))
    @role_required("admin")
    def category_create():
        db = get_db()
        name = request.form.get("name", "").strip()
        rate = request.form.get("base_interest_rate", type=float) or 0.5
        description = request.form.get("description", "").strip()
        if not name:
            flash("Укажите название категории.", "danger")
        else:
            try:
                db.cursor().execute(
                    "INSERT INTO categories (name, base_interest_rate, description) VALUES (?, ?, ?)",
                    (name, rate, description),
                )
                db.commit()
                flash(f"Категория «{name}» добавлена.", "success")
            except Exception:
                flash("Такая категория уже существует.", "danger")
        return redirect(url_for("users_manage"))

    @app.route("/categories/<int:category_id>/rate", methods=("POST",))
    @role_required("admin")
    def category_rate(category_id):
        rate = request.form.get("base_interest_rate", type=float)
        if rate is None or not 0 <= rate <= 100:
            flash("Укажите корректную ставку.", "danger")
        else:
            db = get_db()
            db.cursor().execute(
                "UPDATE categories SET base_interest_rate = ? WHERE id = ?", (rate, category_id)
            )
            db.commit()
            flash("Ставка обновлена. Она действует для новых билетов.", "success")
        return redirect(url_for("users_manage"))

    return app


app = create_app()

if __name__ == "__main__":
    app.run(debug=True, host="127.0.0.1", port=5000)

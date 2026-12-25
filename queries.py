"""Запросы Access: создаются в lombard.accdb и показываются на странице «Отчёты»."""
import os
from datetime import date

OPERATION = """Switch(operation_type='loan_issue','Выдача займа',
 operation_type='interest_payment','Оплата процентов', operation_type='redemption','Выкуп залога',
 operation_type='forfeit','Передача на реализацию', operation_type='sale','Продажа с витрины',
 operation_type='write_off','Списание товара')"""

# ключ: (название в Access, заголовки колонок, SQL)
REPORTS = {
    "overdue": ("Просроченные залоги",
        ["Билет", "Клиент", "Телефон", "Предмет", "Займ, ₽", "Срок до", "Дней просрочки"],
        """SELECT t.ticket_number, cl.full_name, cl.phone, i.title, t.loan_amount, t.due_date,
 DateDiff('d', t.due_date, Date()) AS days_late
FROM (pawn_tickets AS t INNER JOIN items AS i ON i.id = t.item_id)
 INNER JOIN clients AS cl ON cl.id = t.client_id
WHERE t.status IN ('active', 'overdue') AND t.due_date < Date()
ORDER BY t.due_date"""),
    "cashbox": ("Итоги по кассе", ["Операция", "Количество", "Сумма, ₽"],
        f"""SELECT {OPERATION} AS op_name, Count(*) AS op_count, Sum(amount) AS op_sum
FROM transactions GROUP BY {OPERATION}"""),
    "showcase": ("Товары на витрине", ["Товар", "Категория", "Состояние", "Оценка, ₽", "Цена, ₽"],
        """SELECT i.title, c.name, i.item_condition, i.estimated_value, i.sale_price
FROM items AS i INNER JOIN categories AS c ON c.id = i.category_id
WHERE i.status = 'for_sale' ORDER BY i.sale_price DESC"""),
    "clients": ("Клиенты и займы", ["Клиент", "Телефон", "Билетов", "Сумма займов, ₽"],
        """SELECT cl.full_name, cl.phone, Count(t.id) AS tickets, Sum(t.loan_amount) AS loans
FROM clients AS cl LEFT JOIN pawn_tickets AS t ON t.client_id = cl.id
GROUP BY cl.id, cl.full_name, cl.phone ORDER BY Count(t.id) DESC"""),
}

# запрос с параметром: Access сам спросит фамилию
BY_SURNAME = ("Залоги клиента по фамилии", """PARAMETERS [Введите фамилию клиента] Text ( 255 );
SELECT cl.full_name, t.ticket_number, i.title, t.loan_amount, t.issue_date, t.due_date
FROM (pawn_tickets AS t INNER JOIN clients AS cl ON cl.id = t.client_id)
 INNER JOIN items AS i ON i.id = t.item_id
WHERE cl.full_name LIKE [Введите фамилию клиента] & '*'
ORDER BY t.issue_date DESC""")


def ensure_queries(db_path):
    """Добавляет в базу недостающие запросы. Ошибка не мешает запуску сайта."""
    try:
        import win32com.client
        db = win32com.client.Dispatch("DAO.DBEngine.120").OpenDatabase(db_path)
        try:
            existing = {q.Name for q in db.QueryDefs}
            for name, sql in [(r[0], r[2]) for r in REPORTS.values()] + [BY_SURNAME]:
                if name not in existing:
                    db.CreateQueryDef(name, sql)
                    print(f"Access: добавлен запрос «{name}»")
        finally:
            db.Close()
    except Exception as exc:
        print(f"Не удалось создать запросы Access: {exc}")


def run_report(db, key):
    title, columns, sql = REPORTS[key]
    cur = db.cursor()
    cur.execute(sql)
    rows = [[v.strftime("%d.%m.%Y") if isinstance(v, date) else v for v in row] for row in cur.fetchall()]
    return {"title": title, "columns": columns, "rows": rows}


if __name__ == "__main__":
    ensure_queries(os.path.join(os.path.dirname(os.path.abspath(__file__)), "lombard.accdb"))
